"""Writes parity.json: gui/theme.py's user-theme save/import/export and
gui/theme_share.py's links, against a temporary themes folder.
Run from the repo root: python3 go/internal/gui/server/testdata/theme_editor/gen_parity.py"""
import base64
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, 'src')
from arctis_sound_manager.gui import theme, theme_share  # noqa: E402

D = Path(tempfile.mkdtemp(prefix='asm-theme-parity-'))
theme.USER_THEMES_DIR = D
SS = dict(theme.THEMES['steelseries'])


def files():
    return {f.name: f.read_text() for f in sorted(D.glob('*.ini'))}


def attempt(fn):
    try:
        return {'ok': fn()}
    except Exception as e:  # noqa: BLE001
        return {'err': f'{type(e).__name__}: {e}'}


out = {'slug': [[s, theme.slugify(s)] for s in ['My Theme', '  --Café Noir!! ', '', '日本', 'A_B c', 'x--y', 'Steelseries']]}

saves = []
for label, colors, tid in [
    ('My Theme', SS, None), ('My Theme', SS, None), ('My Theme', SS, None),
    ('steelseries', SS, None), ('System', SS, None), ('Édition', {**SS, 'ACCENT': '#abcdef'}, None),
    ('Partial', {'ACCENT': '#123456'}, None), ('Bad', {**SS, 'ACCENT': '#12345'}, None),
    ('Pct 50%', SS, None), ('Pct 50%%', SS, None), ('Edited', SS, 'my-theme'),
    ('Extra', {**SS, 'FOO': '#000000'}, None), ('Extra2', {**SS, 'FOO': 'red'}, None),
]:
    theme.reload_user_themes()
    saves.append({'label': label, 'colors': colors, 'id': tid,
                  'result': attempt(lambda: theme.save_user_theme(label, colors, tid)), 'files': files()})
out['saves'] = saves

imports = []
for text, stem in [
    ('[theme]\nname = Imported\n[colors]\n' + ''.join(f'{k} = {v}\n' for k, v in SS.items()), 'f1'),
    ('[colors]\n' + ''.join(f'{k} = {v}\n' for k, v in SS.items() if k not in theme.THEME_KEYS_OPTIONAL), 'no-name'),
    ('[theme]\nname = X\n', 'nocolors'),
    ('[colors]\nBG_MAIN = #zzzzzz\n', 'bad'),
    ('[colors]\n' + ''.join(f'{k} = {v}\n' for k, v in SS.items() if k != 'ACCENT'), 'missing'),
]:
    shutil.rmtree(D)
    D.mkdir()
    theme.reload_user_themes()
    src = Path(tempfile.mkdtemp()) / f'{stem}.ini'
    src.write_text(text)
    imports.append({'text': text, 'stem': stem, 'result': attempt(lambda: theme.import_theme_from_file(src)),
                    'files': files()})
out['imports'] = imports

AURORA = theme.THEMES['aurora']
links = []
for name, colors in [('Aurora', AURORA), ('Café ☕ "q"', SS), ('short', {**SS, 'ACCENT': '#abc'}),
                     ('old', {k: v for k, v in SS.items() if k not in theme.THEME_KEYS_OPTIONAL}),
                     ('broken', {k: v for k, v in SS.items() if k != 'BG_MAIN'}), ('bad', {**SS, 'BORDER': 'x'})]:
    links.append({'name': name, 'colors': colors, 'result': attempt(lambda: theme_share.build_theme_link(name, colors))})
out['links'] = links


def enc(obj, std=False):
    raw = json.dumps(obj).encode()
    return (base64.b64encode(raw).decode() if std else base64.urlsafe_b64encode(raw).rstrip(b'=').decode())


old = {k: v for k, v in SS.items() if k not in theme.THEME_KEYS_OPTIONAL}
decodes = []
for url in [
    links[0]['result']['ok'], links[1]['result']['ok'],
    'arctis-asm://import-theme?data=' + enc({'v': 1, 'name': 'Std', 'colors': SS}, std=True),
    'arctis-asm://import-theme?data=' + enc({'v': 1, 'name': 'Old', 'colors': old}),
    'arctis-asm://import-theme?data=' + enc({'v': 1, 'name': 42, 'colors': SS}),
    'arctis-asm://import-theme?data=' + enc({'name': 'x'}),
    'arctis-asm://import-theme?data=' + enc({'colors': SS}),
    'arctis-asm://import-theme?data=' + enc([1, 2]),
    'arctis-asm://import-theme?data=' + enc({'name': 'n', 'colors': [1]}),
    'arctis-asm://import-theme?data=' + enc({'name': 'n', 'colors': {**SS, 'ACCENT': 5}}),
    'arctis-asm://import-theme?data=' + enc({'name': 'n', 'colors': {**SS, 'ACCENT': None}}),
    'arctis-asm://import-theme', 'arctis-asm://import-theme?data=',
    'https://import-theme?data=x', 'arctis-asm://import?data=x', 'ARCTIS-ASM://import-theme?x=1',
    'not a url', '',
]:
    decodes.append({'url': url, 'is_link': theme_share.is_theme_link(url),
                    'result': attempt(lambda: theme_share.decode_theme_link(url))})
out['decodes'] = decodes
out['ini'] = theme.THEMES['aurora']
shutil.rmtree(D)
Path('go/internal/gui/server/testdata/theme_editor/parity.json').write_text(json.dumps(out, indent=0, ensure_ascii=False))
