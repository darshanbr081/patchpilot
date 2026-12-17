"""
app/ast_extractor.py
─────────────────────────────────────────────────────────────────────────────
AST-based deprecated code locator.

Responsibilities:
  • Use Python's built-in `ast` module to parse source files.
  • Walk the AST to find exact line numbers of:
      – Deprecated import statements  (ImportFrom, Import nodes)
      – Deprecated function/method calls  (Call nodes via Attribute chains)
      – Deprecated method calls on model instances  (.dict(), .json(), etc.)
      – Deprecated global assignments  (openai.api_key = ...)
  • Extract only the relevant 15–30 lines of context around each hit.
  • Return structured DeprecationHit objects for the patcher.

This scoping strategy sends the LLM only a small code slice, cutting token
costs by 90%+ and preventing unintended full-file rewrites.
"""

from __future__ import annotations

import ast
import logging
import textwrap
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# Lines of context to include above/below a detected hit
CONTEXT_LINES_BEFORE = 5
CONTEXT_LINES_AFTER = 10


# ─── Data Models ──────────────────────────────────────────────────────────────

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
    """
    Walks a parsed AST and records nodes that match deprecated patterns.
    """

    def __init__(self, rules: list[dict], source_lines: list[str]):
        self.rules = rules
        self.source_lines = source_lines
        self.hits: list[tuple[ast.AST, dict]] = []   # (node, rule)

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
            # Match "from <module> import <name>"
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

    # ── Attribute call detection ───────────────────────────────────────────────

    def visit_Call(self, node: ast.Call) -> None:
        """Detect: openai.ChatCompletion.create(...), model.dict(), etc."""
        call_str = self._attr_chain(node.func)
        if call_str:
            for rule in self.rules:
                deprecated = rule.get("deprecated_call", "")
                if deprecated and deprecated in call_str:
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

    # ── Helpers ───────────────────────────────────────────────────────────────

    @staticmethod
    def _attr_chain(node: ast.expr) -> str:
        """
        Recursively reconstruct dotted attribute chains from AST nodes.
        e.g.  openai.ChatCompletion.create  →  "openai.ChatCompletion.create"
        """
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
) -> tuple[int, int, str]:
    """
    Return (context_start, context_end, snippet) for a node spanning
    [lineno, end_lineno] (both 1-indexed).

    Pads with CONTEXT_LINES_BEFORE lines above and CONTEXT_LINES_AFTER below,
    clamped to file boundaries.
    """
    total = len(source_lines)
    start = max(1, lineno - CONTEXT_LINES_BEFORE)
    end = min(total, end_lineno + CONTEXT_LINES_AFTER)

    snippet_lines = source_lines[start - 1 : end]  # convert to 0-indexed slice
    # Dedent so the LLM doesn't have to handle deep indentation
    snippet = textwrap.dedent("".join(snippet_lines))

    return start, end, snippet


# ─── Deduplication ────────────────────────────────────────────────────────────

def _deduplicate_hits(hits: list[DeprecationHit]) -> list[DeprecationHit]:
    """
    Remove hits whose line ranges overlap — keep the first (outermost) match.
    This prevents the LLM from receiving the same code block twice when both
    an import and a call are detected in the same region.
    """
    seen_ranges: list[tuple[int, int]] = []
    deduped: list[DeprecationHit] = []

    for hit in sorted(hits, key=lambda h: h.lineno):
        overlaps = any(
            not (hit.end_lineno < s or hit.lineno > e)
            for s, e in seen_ranges
        )
        if not overlaps:
            deduped.append(hit)
            seen_ranges.append((hit.lineno, hit.end_lineno))

    return deduped


# ─── Public Entry Point ───────────────────────────────────────────────────────

def extract_deprecations(
    file_path: str,
    source_code: str,
    matched_rules: list[dict],
) -> list[DeprecationHit]:
    """
    Parse `source_code` and return a list of DeprecationHit objects, one per
    distinct deprecated usage.

    Args:
        file_path:     The repo-relative file path (for logging/PR context).
        source_code:   Full Python source text.
        matched_rules: Rules pre-filtered by scanner.py (already confirmed to
                       match via string search — AST provides exact line numbers).

    Returns:
        List of DeprecationHit objects, deduplicated and sorted by line number.
        Returns [] if the file cannot be parsed (syntax errors etc.).
    """
    try:
        tree = ast.parse(source_code, filename=file_path)
    except SyntaxError as exc:
        logger.warning("Cannot parse %s (SyntaxError: %s) — skipping", file_path, exc)
        return []

    source_lines = source_code.splitlines(keepends=True)
    # Ensure last line has a newline for consistent slicing
    if source_lines and not source_lines[-1].endswith("\n"):
        source_lines[-1] += "\n"

    visitor = DeprecationVisitor(rules=matched_rules, source_lines=source_lines)
    visitor.visit(tree)

    hits: list[DeprecationHit] = []

    for node, rule in visitor.hits:
        lineno: int = getattr(node, "lineno", 1)
        end_lineno: int = getattr(node, "end_lineno", lineno)

        ctx_start, ctx_end, snippet = _extract_context(source_lines, lineno, end_lineno)

        # Resolve migration guide — stored at library level in deprecations.json
        # but rules carry a _library key injected by scanner.py
        library = rule.get("_library", "")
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
            "Hit [%s] in %s at line %d–%d",
            rule.get("id"), file_path, lineno, end_lineno,
        )

    deduped = _deduplicate_hits(hits)
    logger.info(
        "AST extracted %d hit(s) from %s (%d before dedup)",
        len(deduped), file_path, len(hits),
    )
    return deduped
