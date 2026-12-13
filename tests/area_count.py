"""Cell counts for the area comparison (``test_tdr_area.py`` and the plain-JTAG guide): Yosys
generic cells after ``proc; opt; techmap; opt -fast``, the design flattened, so a count is the
whole top module's."""

from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path


def cell_count(verilog: str, top: str, yosys_command: str) -> int:
    with tempfile.TemporaryDirectory(prefix="warptap-area-") as tmp:
        path = Path(tmp) / "design.v"
        path.write_text(verilog, encoding="utf-8")
        script = (
            f"read_verilog {path}; hierarchy -top {top}; setattr -mod -unset keep_hierarchy; "
            "proc; flatten; opt; techmap; opt -fast; stat"
        )
        run = subprocess.run(
            [yosys_command, "-q", "-p", f"{script}; tee -o {tmp}/stat.txt stat"],
            capture_output=True, text=True, check=True,
        )
        del run
        text = (Path(tmp) / "stat.txt").read_text()
    match = re.search(r"^\s*(\d+)\s+cells\s*$", text, re.MULTILINE) or re.search(
        r"Number of cells:\s+(\d+)", text
    )
    assert match, text
    return int(match.group(1))
