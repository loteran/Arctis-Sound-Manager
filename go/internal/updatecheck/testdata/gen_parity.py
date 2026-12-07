"""Writes parity.json: update_checker.py's answers under fake package
managers, a fake PATH, a fake GitHub API and a fake clock. Never runs a real
command nor opens a connection.
Run from the repo root: python3 go/internal/updatecheck/testdata/gen_parity.py"""
import io
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, 'src')
from arctis_sound_manager import update_checker as uc  # noqa: E402

MODULE = '/fake/site/arctis_sound_manager/update_checker.py'
uc.__file__ = MODULE
import site  # noqa: E402
site.getusersitepackages = lambda: '/nonexistent/user/site'

NOW = datetime(2026, 5, 4, 12, 0, 0, 123456, tzinfo=timezone.utc)


class FakeDT(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


uc.datetime = FakeDT

STATE = {}


def fake_run(argv, capture_output=True, text=True, timeout=None, **kw):
    STATE['calls'].append([list(argv), timeout])
    r = STATE['responses'].get(' '.join(argv), 'notfound')
    if r == 'notfound':
        raise FileNotFoundError(argv[0])
    if r == 'timeout':
        raise subprocess.TimeoutExpired(argv, timeout)
    return subprocess.CompletedProcess(argv, r[0], r[1], '')


subprocess.run = fake_run
uc.subprocess.run = fake_run


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_urlopen(req, timeout=None):
    STATE['urls'].append([req.full_url, dict(req.header_items()), timeout])
    body = STATE['github'].get(req.full_url)
    if body is None:
        raise OSError('network down')
    return Resp(json.dumps(body).encode())


uc.urllib.request.urlopen = fake_urlopen

M = '/fake/site/arctis_sound_manager/update_checker.py'
REL = lambda tag, wheel=True, draft=False: {
    'tag_name': tag, 'html_url': f'https://github.com/x/releases/tag/{tag}', 'draft': draft,
    'assets': ([{'name': 'other.tar.gz', 'browser_download_url': 'u0'},
                {'name': f'arctis_sound_manager-{tag}-py3-none-any.whl', 'browser_download_url': f'https://w/{tag}.whl'}]
               if wheel else [])}
LATEST = 'https://api.github.com/repos/loteran/Arctis-Sound-Manager/releases/latest'
BETA = 'https://api.github.com/repos/loteran/Arctis-Sound-Manager/releases?per_page=5'

SYSTEMS = {
    'none': ({}, []),
    'pacman_repo': ({'pacman -Q arctis-sound-manager': (0, 'arctis-sound-manager 1.7.10-1\n'),
                     'pacman -Si arctis-sound-manager': (0, 'Repository : asm\nName : arctis-sound-manager\nVersion         : 1:1.7.20-2\n'),
                     'rpm -q arctis-sound-manager': (1, '')}, ['paru']),
    'pacman_aur': ({'pacman -Q arctis-sound-manager': (0, 'x'),
                    'pacman -Si arctis-sound-manager': (1, '')}, ['yay']),
    'pacman_renamed': ({'pacman -Q arctis-sound-manager': (1, ''),
                        f'pacman -Qoq {M}': (0, 'asm-git\nother\n'),
                        'pacman -Si asm-git': (1, '')}, []),
    'rpm_copr': ({'rpm -q arctis-sound-manager': (1, ''),
                  f'rpm -qf --qf %{{NAME}} {M}': (0, 'python3-arctis-sound-manager'),
                  'dnf repoquery --quiet --available --latest-limit 1 --queryformat %{version} python3-arctis-sound-manager': (0, '1.7.9\n1.7.30\n'),
                  'dnf repoquery --installed --queryformat %{from_repo} python3-arctis-sound-manager': (0, 'copr:loteran\n')}, []),
    'rpm_hand': ({'rpm -q arctis-sound-manager': (0, 'x'),
                  f'rpm -qf --qf %{{NAME}} {M}': (1, ''),
                  'dnf repoquery --quiet --available --latest-limit 1 --queryformat %{version} arctis-sound-manager': (0, ''),
                  'dnf repoquery --installed --queryformat %{from_repo} arctis-sound-manager': (0, '@commandline\n')}, []),
    'apt_ppa': ({'dpkg -s arctis-sound-manager': (0, ''),
                 f'dpkg -S {M}': (0, 'arctis-sound-manager: /fake\n'),
                 'apt-cache policy arctis-sound-manager': (0, 'arctis-sound-manager:\n  Installed: 1.7.0-1\n  Candidate: 1.7.15-1ubuntu1\n  500 https://ppa x\n')}, ['konsole']),
    'apt_hand': ({'dpkg -s arctis-sound-manager': (0, ''),
                  'apt-cache policy arctis-sound-manager': (0, 'arctis-sound-manager:\n  Installed: 1.7.0\n  Candidate: (none)\n 100 /var/lib/dpkg/status\n')}, ['gnome-terminal', 'xterm']),
    'pipx': ({'pipx list --short': (0, 'arctis-sound-manager 1.7.0\nfoo 1\n'), 'pacman -Q arctis-sound-manager': 'timeout'}, ['pipx', 'kitty']),
    'multi': ({'pacman -Q arctis-sound-manager': (0, ''), 'pacman -Si arctis-sound-manager': (0, 'Version : 1.6.0-1\n'),
               'pipx list --short': (0, 'arctis-sound-manager'),
               'bash -c command -v -a asm-daemon 2>/dev/null': (0, '/opt/a/asm-daemon\n/opt/b/asm-daemon\n')}, ['pipx', 'foot']),
    'dup_same': ({'bash -c command -v -a asm-daemon 2>/dev/null': (0, '/opt/a/asm-daemon\n/opt/a/asm-daemon\n')}, ['xfce4-terminal']),
}
GITHUB = {
    'ok': {LATEST: REL('v1.8.0'), BETA: [REL('v1.9.0b', draft=True), REL('v1.8.1b')]},
    'old': {LATEST: REL('v1.0.0', wheel=False), BETA: [REL('v0.1', draft=True)]},
    'down': {},
}
CACHE = {
    'none': None,
    'fresh': {'last_check': '2026-05-04T06:00:00+00:00', 'latest_version': '1.9.9', 'release_url': 'cu', 'wheel_url': 'cw'},
    'stale': {'last_check': '2026-05-02T06:00:00.5+00:00', 'latest_version': '1.9.9', 'release_url': 'cu'},
    'bad': 'not json',
}

cases = []
tmp = Path(tempfile.mkdtemp(prefix='asm-update-parity-'))
for sname, (responses, which) in SYSTEMS.items():
    paths = {b: f'/usr/bin/{b}' for b in which}
    shutil.which = lambda b, paths=paths: paths.get(b)
    uc.shutil.which = shutil.which
    STATE.update(responses=responses, calls=[], urls=[], github={})
    out = {'system': sname, 'responses': {k: v for k, v in responses.items()}, 'which': which}
    out['methods'] = [m.name for m in uc.detect_all_install_methods()]
    out['per_method'] = {}
    for m in uc.InstallMethod:
        STATE['calls'] = []
        out['per_method'][m.name] = {
            'pkg': uc.installed_package_name(m),
            'cmd': uc.package_manager_command(m),
            'repo_setup': uc.repo_setup_command(m),
            'upgrade_source': uc.upgrade_source_available(m),
            'repo_version': uc.repo_available_version(m),
            'calls': STATE['calls'],
        }
    out['terminal'] = uc.build_terminal_cmd('sudo pacman -Syu x && asm-setup')
    out['checks'] = []
    for gname, gh in GITHUB.items():
        for cname, cache in CACHE.items():
            for current, force in [('1.7.15', False), ('1.7.15', True), ('1.7.0b', False), ('1.9.9', False), ('bogus', False)]:
                cf = tmp / f'cache-{len(cases)}-{len(out["checks"])}'
                if cache is not None:
                    cf.write_text(cache if isinstance(cache, str) else json.dumps(cache))
                uc._CACHE_FILE = cf
                STATE.update(calls=[], urls=[], github=gh)
                res = []
                w = uc.UpdateCheckWorker(current, force=force)
                w.result.connect(lambda a, b, c: res.append([a, b, c]))
                w.run()
                out['checks'].append({'github': gname, 'cache': cache, 'current': current, 'force': force,
                                      'result': res[0], 'urls': STATE['urls'],
                                      'cache_after': cf.read_text() if cf.exists() else None})
    cases.append(out)
shutil.rmtree(tmp)

vers = ['1.0.2b', '1.0.2', '1.0.3', '1.0.2a', '1.10.0', '1.9.99', ' 1.0.2 ', 'x', '1.0', '01.0.2', '1.0.2B']
gt = [[a, b, uc._version_gt(a, b)] for a in vers for b in vers]
norm = [[r, uc._normalize_pkg_version(r)] for r in ['1:1.4.12-1', '1.4.12-1', ' 2.0 ', '3:4', '', '1.2.3-4-5']]
Path('go/internal/updatecheck/testdata/parity.json').write_text(json.dumps(
    {'module': M, 'now': NOW.isoformat(), 'cases': cases, 'gt': gt, 'norm': norm}, indent=0, sort_keys=True))
print(len(cases), 'systems')
