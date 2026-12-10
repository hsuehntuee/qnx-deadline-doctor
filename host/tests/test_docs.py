# SPDX-License-Identifier: MIT
"""The codelab's C sources in docs/codelab/src must match the code printed in the codelab."""

import re
from pathlib import Path

CODELAB = Path(__file__).resolve().parents[2] / "docs" / "codelab"


def test_codelab_sources_match_markdown():
    md = (CODELAB / "priority-inversion-qnx8-qemu.md").read_text(encoding="utf-8")
    blocks = re.findall(r"### 3\.\d `?([\w.]+)`?[^\n]*\n\n```c\n(.*?)```", md, re.S)
    assert {name for name, _ in blocks} == {"common.h", "server.c", "client.c", "hog.c"}
    for name, code in blocks:
        assert (CODELAB / "src" / name).read_text(encoding="utf-8") == code, (
            f"{name} differs from the codelab text; edit both (or re-extract)")


def test_secpol_files_compose():
    """qemu/build_secure_image.sh concatenates base + ddoc + demo: every type declared once."""
    root = Path(__file__).resolve().parents[2] / "target" / "secpol"
    base = (root / "mkqnximage-base.policy").read_text()
    ddoc = (root / "ddoc.policy").read_text()
    demo = (root / "ddoc-demo.policy").read_text()
    assert not [l for l in base.splitlines() if "ddoc" in l and not l.lstrip().startswith("#")]
    decl = re.findall(r"^type (\w+);", base + ddoc + demo, re.M)
    assert len(decl) == len(set(decl)) and {"ddocd_t", "ddoc_task_t"} <= set(decl)
    assert "allow_attach ddocd_t" in ddoc and "/dev/ddoc" in ddoc
