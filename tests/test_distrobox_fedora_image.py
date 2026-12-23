"""Issue #476: the Silverblue/Kinoite container was pinned to fedora-toolbox:41
long after the COPR stopped building for Fedora 41, so every install failed at
`dnf copr enable`. The image must follow the host release instead."""
import re
from pathlib import Path

_DIR = Path(__file__).resolve().parent.parent / "scripts" / "distrobox"


def test_no_fixed_fedora_toolbox_tag():
    for name in ("silverblue.sh", "_common.sh"):
        text = (_DIR / name).read_text()
        assert not re.search(r"fedora-toolbox:\d", text), name


def test_image_is_resolved_before_the_container_is_created():
    text = (_DIR / "silverblue.sh").read_text()
    body = text.split("create_container() {", 1)[1]
    assert body.lstrip().startswith("pick_image")
    assert "/etc/os-release" in text and "repodata/repomd.xml" in text


def test_uninstall_drops_the_first_run_flag():
    assert ".setup_done" in (_DIR / "uninstall.sh").read_text()
