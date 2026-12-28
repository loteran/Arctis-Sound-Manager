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

# The Rust build only has hidraw; the Python version can also use libusb.
HIDRAW_ONLY = {
    "en": [
        ("USB (libusb or hidraw)", "USB (hidraw)"),
        ("""• Headset access (Settings): hidraw, the default, lets the kernel
  keep the headset's interfaces; libusb is ASM's former way. ASM
  falls back to libusb on its own if hidraw cannot open. udev rules
  written""", """• Headset access: ASM only uses hidraw, which lets the kernel keep
  the headset's interfaces. udev rules
  written"""),
    ],
    "fr": [
        ("USB (libusb ou hidraw)", "USB (hidraw)"),
        ("""• Accès au casque (Paramètres) : hidraw, par défaut, laisse le noyau
  garder les interfaces du casque ; libusb est l'ancienne méthode.
  ASM revient seul à libusb si hidraw ne s'ouvre pas. Les règles""", """• Accès au casque : ASM utilise uniquement hidraw, qui laisse le
  noyau garder les interfaces du casque. Les règles"""),
    ],
    "es": [
        ("USB (libusb o hidraw)", "USB (hidraw)"),
        ("""• Acceso a los auriculares (Ajustes): hidraw, por defecto, deja que el
  kernel conserve las interfaces; libusb es el método anterior. ASM
  vuelve solo a libusb si hidraw no se puede abrir. Las reglas udev""", """• Acceso a los auriculares: ASM solo usa hidraw, que deja que el
  kernel conserve las interfaces. Las reglas udev"""),
    ],
    "sv": [
        ("USB (libusb eller hidraw)", "USB (hidraw)"),
        ("""• Åtkomst till headset (Inställningar): hidraw, standard, låter
  kärnan behålla headsetets gränssnitt; libusb är ASM:s tidigare sätt.
  ASM faller tillbaka på libusb av sig självt om hidraw inte kan öppnas.
""", """• Åtkomst till headset: ASM använder bara hidraw, som låter kärnan
  behålla headsetets gränssnitt.
"""),
    ],
}
for lang, pairs in HIDRAW_ONLY.items():
    for old, new in pairs:
        sections = [s for s in content[lang]["sections"] if old in s["body"]]
        if len(sections) != 1:
            raise SystemExit(f"{lang}: text about libusb has changed: {old[:40]!r}")
        sections[0]["body"] = sections[0]["body"].replace(old, new)
if "libusb" in json.dumps(content):
    raise SystemExit("the help still mentions libusb")

OUT.write_text(json.dumps(content, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
print(f"{OUT}: {len(content)} languages")
