# Contributing to PatchPilot

Thank you for taking the time to contribute! PatchPilot grows through community
additions — especially new deprecation rules and library support.

---

## Ways to contribute

### 1. Add deprecation rules (most valuable)

The file `rules/deprecations.json` is the brain of PatchPilot. If you know of
a deprecated API in a popular Python library, open a PR to add a rule.

**Rule schema:**
```json
{
  "id": "<library>-<3-digit-number>",
  "deprecated_since": "<version>",
  "description": "<one sentence explaining the change>",
  "pattern_type": "import | attribute_call | method_call | global_assignment | decorator_import | nested_class | kwarg",
  "module": "<top-level module>",
  "deprecated_call": "<exact string that appears in source code>",
  "replacement": "<the replacement string>",
  "requires_client_init": false,
  "example_before": "<short before snippet>",
  "example_after": "<short after snippet>"
}
```

**Rules for a good deprecation rule:**
- `deprecated_call` must be a substring that appears verbatim in Python source.
- `example_before` and `example_after` must be valid, runnable Python snippets.
- Only include **breaking changes** — APIs that were actually removed, not just warned.
- Test your rule against a real file before submitting.

### 2. Report a false positive

If PatchPilot opened a PR with an incorrect patch, open an issue with:
- The original code snippet
- The incorrect patch that was generated
- The rule ID (e.g. `openai-001`)

### 3. Report a missed deprecation

If PatchPilot missed a deprecated call in your repo, open an issue with:
- The library and version
- The deprecated pattern that wasn't caught
- A link to the library's migration guide

### 4. Improve the LLM prompt

The prompt in `app/patcher.py` (`SYSTEM_PROMPT` and `build_prompt()`) drives
patch quality. If you find prompt changes that improve pass rates, submit a PR
with before/after examples.

---

## Development setup

```bash
git clone https://github.com/darshanbr081/patchpilot.git
cd patchpilot
python -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
# Fill in .env with your GitHub App credentials and LLM key
uvicorn app.main:app --reload --reload-dir app --port 8000
```

---

## Pull request checklist

- [ ] Rule IDs follow the `<library>-<3-digit-number>` format
- [ ] `deprecated_call` is an exact source substring (not a regex)
- [ ] Both `example_before` and `example_after` are valid Python
- [ ] `deprecations.json` is valid JSON (`python -m json.tool rules/deprecations.json`)
- [ ] No secrets or credentials in the diff

---

## Commit style

```
feat(rules): add sqlalchemy-007 — Session.query bulk delete
fix(patcher): handle multi-line f-string in snippet
docs: update README install instructions
```

---

## License

By contributing, you agree your contributions will be licensed under the MIT License.
