"""No duplicate top-level declarations in first-party JS — modules die on them.

static/app.js is loaded as an ES module and statically imports js/board.js,
so EVERY file in that import graph is parsed with module semantics: a
duplicate top-level `function`/`class`/`const`/`let` is a SyntaxError that
kills the whole app at boot (only the static sidebar HTML renders). A
duplicate _groupByName in board.js did exactly that — and `node --check`
missed it, because bare `--check` parses classic-script mode where duplicate
function declarations are legal.

This guard needs no node: it scans column-0 declarations per file. Nested
declarations are indented in this codebase, so column-0 is the top level.
"""
import re
from pathlib import Path

import pytest

_STATIC = Path(__file__).resolve().parent.parent / "static"

_DECL = re.compile(
    r"^(?:async\s+)?function\s+([A-Za-z_$][\w$]*)"
    r"|^class\s+([A-Za-z_$][\w$]*)"
    r"|^(?:const|let)\s+([A-Za-z_$][\w$]*)\s*[=;]",
    re.M,
)


def _js_files():
    files = [_STATIC / "app.js"]
    files += sorted((_STATIC / "js").rglob("*.js"))
    # static/lib is third-party/minified — not ours, not column-0 formatted.
    return [f for f in files if f.is_file() and "lib" not in f.parts]


@pytest.mark.parametrize("path", _js_files(), ids=lambda p: str(p.relative_to(_STATIC)))
def test_no_duplicate_toplevel_declarations(path):
    text = path.read_text(encoding="utf-8", errors="replace")
    seen, dupes = {}, []
    for m in _DECL.finditer(text):
        name = m.group(1) or m.group(2) or m.group(3)
        line = text.count("\n", 0, m.start()) + 1
        if name in seen:
            dupes.append(f"{name} (lines {seen[name]} and {line})")
        else:
            seen[name] = line
    assert not dupes, (
        f"{path.name}: duplicate top-level declaration(s): {'; '.join(dupes)} — "
        "fatal SyntaxError under ES-module parsing (app.js import graph)."
    )
