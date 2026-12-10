"""The design the inout boundary-register tests share: ``tests/fixtures/two_state_pad.v``,
a 1-bit pad and a 2-bit bus the design drives through its own tri-state driver, with a
two-state boundary register on every port."""

from __future__ import annotations

from pathlib import Path
from typing import NamedTuple, Optional

from warptap.bsr_insert import insert_bsr
from warptap.bsr_plan import BsrPlan, build_bsr_plan
from warptap.netlist import Netlist
from warptap.yosys_io import ingest

TOP = "two_state_pad"


class InoutDesign(NamedTuple):
    netlist: Netlist
    plan: BsrPlan


def load(fixtures_dir: Path, yosys_command: str) -> Netlist:
    return Netlist.from_json(
        ingest([fixtures_dir / "two_state_pad.v"], TOP, yosys_command=yosys_command)
    )


def plan_for(netlist: Netlist, **options) -> BsrPlan:
    return build_bsr_plan(netlist.module(TOP), output_style="two_state", **options)


def build(fixtures_dir: Path, yosys_command: str, **options) -> InoutDesign:
    """The inserted design; ``options`` go to ``insert_bsr`` (``tdo_drive="low"``)."""
    netlist = load(fixtures_dir, yosys_command)
    plan = plan_for(netlist)
    options.setdefault("tdo_drive", "low")
    insert_bsr(netlist, TOP, plan, yosys_command=yosys_command, **options)
    return InoutDesign(netlist, plan)


def top_cells(design: InoutDesign) -> dict:
    return design.netlist.module(TOP).data["cells"]
