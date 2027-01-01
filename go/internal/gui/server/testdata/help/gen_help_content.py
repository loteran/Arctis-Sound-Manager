"""Regenerate web/pages/help_content.json from help_page.HELP_CONTENT.

Run from the repository root:
    python3 go/internal/gui/server/testdata/help/gen_help_content.py
The literal is read with ast, so PySide6 is not needed.
"""
import ast
import json
import pathlib

SRC = pathlib.Path("src/arctis_sound_manager/gui/help_page.py")
OUT = pathlib.Path("go/internal/gui/web/pages/help_content.json")

tree = ast.parse(SRC.read_text(encoding="utf-8"))
for node in tree.body:
    if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "HELP_CONTENT":
        content = ast.literal_eval(node.value)
        break
    if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "HELP_CONTENT" for t in node.targets):
        content = ast.literal_eval(node.value)
        break
else:
    raise SystemExit("HELP_CONTENT not found")

OUT.write_text(json.dumps(content, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
print(f"{OUT}: {len(content)} languages")
