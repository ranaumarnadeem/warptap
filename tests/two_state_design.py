"""The design the two-state boundary-register tests share: ``tests/fixtures/two_state.v``
with a boundary register on every port but ``clk``/``rst_n`` (and ``mode_in`` where an IJTAG
WRITE instrument takes that port over), and optionally an IJTAG network on the same TAP."""

from __future__ import annotations

from pathlib import Path
from typing import NamedTuple, Optional

from warptap.bsr_insert import insert_bsr
from warptap.bsr_plan import BsrPlan, build_bsr_plan
from warptap.icl_model import InstrumentDirection, ModuleInstance, PhysicalGraph, SignalBinding
from warptap.netlist import Netlist
from warptap.sib_plan import InstrumentSpec, build_sib_plan
from warptap.yosys_io import ingest, write_verilog_from_json

TOP = "two_state"
CLOCKS = frozenset({"clk"})
EXCLUDED = frozenset({"rst_n"})

SPECS = [
    InstrumentSpec(
        "mode_ctrl", width=1, capture_value=0,
        direction=InstrumentDirection.WRITE,
        signal_bits=(SignalBinding("mode_in", 0),),
    ),
    InstrumentSpec(
        "y_status", width=2, capture_value=0,
        direction=InstrumentDirection.READ,
        signal_bits=(SignalBinding("y", 0), SignalBinding("y", 1)),
    ),
]


class TwoState(NamedTuple):
    netlist: Netlist
    plan: BsrPlan
    graph: Optional[PhysicalGraph]
    root: Optional[ModuleInstance]


def load(fixtures_dir: Path, yosys_command: str) -> Netlist:
    return Netlist.from_json(
        ingest([fixtures_dir / "two_state.v"], TOP, yosys_command=yosys_command)
    )


def plan_for(netlist: Netlist, *, network: bool, style: str = "two_state") -> BsrPlan:
    excluded = EXCLUDED | ({"mode_in"} if network else frozenset())
    return build_bsr_plan(
        netlist.module(TOP), clock_ports=CLOCKS, excluded_ports=excluded, output_style=style
    )


def build(
    fixtures_dir: Path, yosys_command: str, *, network: bool = False, **options
) -> TwoState:
    """The inserted design; ``options`` go to ``insert_bsr`` (``tdo_drive="low"`` unless
    said otherwise)."""
    netlist = load(fixtures_dir, yosys_command)
    plan = plan_for(netlist, network=network)
    graph = root = None
    if network:
        graph, root = build_sib_plan(SPECS, top_name=TOP)
        options.setdefault("graph", graph)
    options.setdefault("tdo_drive", "low")
    insert_bsr(netlist, TOP, plan, yosys_command=yosys_command, **options)
    return TwoState(netlist, plan, graph, root)


def verilog_of(netlist: Netlist, yosys_command: str) -> str:
    return write_verilog_from_json(netlist.to_json(), yosys_command=yosys_command)
