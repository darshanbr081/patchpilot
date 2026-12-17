"""
app/ast_extractor.py
─────────────────────────────────────────────────────────────────────────────
AST-based deprecated code locator.

Enhancements in this version:
  • Wider context window for multi-line rewrites (requires_client_init rules
    get CONTEXT_LINES_BEFORE=0, CONTEXT_LINES_AFTER=20 to include full call).
  • Method-call detection for .dict(), .json(), .parse_obj() on any object.
  • Assignment detection for pydantic class Config nested class.
  • Deduplication respects context windows, not just node ranges.
"""

from __future__ import annotations

import ast
import logging
import textwrap
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# Default context padding
CONTEXT_LINES_BEFORE = 5
CONTEXT_LINES_AFTER  = 15

# Extra padding for rules that require injecting a client init line above
CLIENT_INIT_LINES_BEFORE = 2
CLIENT_INIT_LINES_AFTER  = 25


# ─── Data Model ───────────────────────────────────────────────────────────────

@dataclass
class DeprecationHit:
    """A single detected deprecated usage with surrounding source context."""
    rule_id: str
    library: str
    description: str
    deprecated_call: str
    replacement: str
    migration_guide: str

    # Source location
    file_path: str
    lineno: int
    end_lineno: int

    # Extracted code slice sent to the LLM
    context_start_line: int
    context_end_line: int
    code_snippet: str

    # Full rule data (carries example_before/after for prompt builder)
    rule_data: dict = field(default_factory=dict)

    # Full source (kept for patch application)
    full_source_lines: list[str] = field(default_factory=list, repr=False)


# ─── AST Visitor ──────────────────────────────────────────────────────────────

class DeprecationVisitor(ast.NodeVisitor):
    """Walks a parsed AST and records nodes that match deprecated patterns."""

    def __init__(self, rules: list[dict], source_lines: list[str]):
        self.rules = rules
        self.source_lines = source_lines
        self.hits: list[tuple[ast.AST, dict]] = []

    # ── Import detection ──────────────────────────────────────────────────────

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        """Detect: from langchain.chat_models import ChatOpenAI"""
        if node.module is None:
            self.generic_visit(node)
            return
        for rule in self.rules:
            if rule.get("pattern_type") not in ("import", "decorator_import"):
                continue
            deprecated = rule.get("deprecated_call", "")
            if f"from {node.module} import" in deprecated:
                for alias in node.names:
                    full_import = f"from {node.module} import {alias.name}"
                    if full_import in deprecated or alias.name in deprecated:
                        self.hits.append((node, rule))
                        break
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        """Detect: import openai"""
        for alias in node.names:
            for rule in self.rules:
                deprecated = rule.get("deprecated_call", "")
                if alias.name and alias.name in deprecated:
                    self.hits.append((node, rule))
        self.generic_visit(node)

    # ── Attribute / method call detection ─────────────────────────────────────

    def visit_Call(self, node: ast.Call) -> None:
        """
        Detect:
          • openai.ChatCompletion.create(...)
          • model.dict() / model.json() / model.parse_obj()
          • MyModel.parse_obj(data)
        """
        call_str = self._attr_chain(node.func)
        if call_str:
            for rule in self.rules:
                deprecated = rule.get("deprecated_call", "")
                if not deprecated:
                    continue
                # Full chain match (openai.ChatCompletion.create)
                if deprecated in call_str:
                    self.hits.append((node, rule))
                    continue
                # Suffix match for method_call rules (.dict(), .json(), etc.)
                if rule.get("pattern_type") == "method_call":
                    # Match any expression ending with the deprecated method
                    method = deprecated.lstrip(".")
                    if call_str.endswith(f".{method}") or call_str == method:
                        self.hits.append((node, rule))
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        """Detect: openai.api_key = ..., stripe.api_key = ..."""
        for target in node.targets:
            target_str = self._attr_chain(target)
            if target_str:
                for rule in self.rules:
                    if rule.get("pattern_type") == "global_assignment":
                        deprecated = rule.get("deprecated_call", "")
                        if deprecated and deprecated in target_str:
                            self.hits.append((node, rule))
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        """
        Detect pydantic v1 nested Config class:
          class MyModel(BaseModel):
              class Config:
                  orm_mode = True
        """
        for rule in self.rules:
            if rule.get("pattern_type") != "nested_class":
                continue
            deprecated = rule.get("deprecated_call", "")
            # Look for inner class named "Config" inside any class body
            for item in node.body:
                if isinstance(item, ast.ClassDef) and item.name == "Config":
                    if "class Config:" in deprecated or "Config" in deprecated:
                        self.hits.append((item, rule))
        self.generic_visit(node)

    # ── Helpers ───────────────────────────────────────────────────────────────

    @staticmethod
    def _attr_chain(node: ast.expr) -> str:
        """Reconstruct dotted attribute chain: openai.ChatCompletion.create"""
        if isinstance(node, ast.Attribute):
            parent = DeprecationVisitor._attr_chain(node.value)
            return f"{parent}.{node.attr}" if parent else node.attr
        if isinstance(node, ast.Name):
            return node.id
        return ""


# ─── Context Window Extractor ─────────────────────────────────────────────────

def _extract_context(
    source_lines: list[str],
    lineno: int,
    end_lineno: int,
    requires_client_init: bool = False,
) -> tuple[int, int, str]:
    """
    Return (context_start, context_end, snippet).

    Rules that require injecting a client init line get a wider window so the
    LLM sees enough surrounding code to place it correctly.
    """
    total = len(source_lines)

    if requires_client_init:
        before = CLIENT_INIT_LINES_BEFORE
        after  = CLIENT_INIT_LINES_AFTER
    else:
        before = CONTEXT_LINES_BEFORE
        after  = CONTEXT_LINES_AFTER

    start = max(1, lineno - before)
    end   = min(total, end_lineno + after)

    snippet_lines = source_lines[start - 1 : end]
    snippet = textwrap.dedent("".join(snippet_lines))

    return start, end, snippet


# ─── Deduplication ────────────────────────────────────────────────────────────

def _deduplicate_hits(hits: list[DeprecationHit]) -> list[DeprecationHit]:
    """
    Remove hits whose *context windows* overlap — keep the first (outermost).
    Using context windows (not just node ranges) prevents the LLM from
    receiving overlapping code blocks that would produce conflicting patches.
    """
    seen_ranges: list[tuple[int, int]] = []
    deduped: list[DeprecationHit] = []

    for hit in sorted(hits, key=lambda h: h.lineno):
        overlaps = any(
            not (hit.context_end_line < s or hit.context_start_line > e)
            for s, e in seen_ranges
        )
        if not overlaps:
            deduped.append(hit)
            seen_ranges.append((hit.context_start_line, hit.context_end_line))

    return deduped


# ─── Public Entry Point ───────────────────────────────────────────────────────

def extract_deprecations(
    file_path: str,
    source_code: str,
    matched_rules: list[dict],
) -> list[DeprecationHit]:
    """
    Parse source_code and return deduplicated DeprecationHit objects.
    Returns [] if the file cannot be parsed.
    """
    try:
        tree = ast.parse(source_code, filename=file_path)
    except SyntaxError as exc:
        logger.warning("Cannot parse %s (SyntaxError: %s) — skipping", file_path, exc)
        return []

    source_lines = source_code.splitlines(keepends=True)
    if source_lines and not source_lines[-1].endswith("\n"):
        source_lines[-1] += "\n"

    visitor = DeprecationVisitor(rules=matched_rules, source_lines=source_lines)
    visitor.visit(tree)

    hits: list[DeprecationHit] = []

    for node, rule in visitor.hits:
        lineno: int     = getattr(node, "lineno", 1)
        end_lineno: int = getattr(node, "end_lineno", lineno)

        requires_client_init = bool(rule.get("requires_client_init", False))
        ctx_start, ctx_end, snippet = _extract_context(
            source_lines, lineno, end_lineno,
            requires_client_init=requires_client_init,
        )

        library        = rule.get("_library", "")
        migration_guide = rule.get("migration_guide", "")

        hit = DeprecationHit(
            rule_id=rule.get("id", "unknown"),
            library=library,
            description=rule.get("description", ""),
            deprecated_call=rule.get("deprecated_call", ""),
            replacement=rule.get("replacement", ""),
            migration_guide=migration_guide,
            file_path=file_path,
            lineno=lineno,
            end_lineno=end_lineno,
            context_start_line=ctx_start,
            context_end_line=ctx_end,
            code_snippet=snippet,
            rule_data=rule,
            full_source_lines=source_lines,
        )
        hits.append(hit)
        logger.debug(
            "Hit [%s] in %s at line %d–%d (ctx %d–%d)",
            rule.get("id"), file_path, lineno, end_lineno, ctx_start, ctx_end,
        )

    deduped = _deduplicate_hits(hits)
    logger.info(
        "AST extracted %d hit(s) from %s (%d before dedup)",
        len(deduped), file_path, len(hits),
    )
    return deduped
