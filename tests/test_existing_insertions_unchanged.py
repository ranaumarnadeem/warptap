"""The boundary register's two-state output cell and the shared TAP are opt-in: every
insertion that doesn't ask for them builds the circuit it built before them. The golden
shapes (``netlist_shape``) were taken from warptap 0.0.7's own insertions of these designs.

Regenerate them only for a change that means to alter those insertions:
``WARPTAP_UPDATE_GOLDEN=1 pytest tests/test_existing_insertions_unchanged.py``."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from netlist_shape import shape

from warptap.bsr_insert import insert_bsr
from warptap.bsr_plan import build_bsr_plan
from warptap.icl_model import InstrumentDirection, SignalBinding
from warptap.netlist import Netlist
from warptap.sib_insert import insert_sib_network
from warptap.sib_plan import HierarchySpec, InstrumentSpec, build_sib_plan
from warptap.yosys_io import ingest

_GOLDEN = Path(__file__).resolve().parent / "fixtures" / "golden_netlist"

_SPECS = [
    InstrumentSpec(
        "ctrl_write", width=3, capture_value=0, direction=InstrumentDirection.WRITE,
        signal_bits=tuple(SignalBinding("ctrl_in", i) for i in range(3)),
    ),
    InstrumentSpec(
        "status_read", width=3, capture_value=0, direction=InstrumentDirection.READ,
        signal_bits=tuple(SignalBinding("status_out", i) for i in range(3)),
    ),
    HierarchySpec("h", (InstrumentSpec("stub", width=2, capture_value=2),)),
]

_SIB = {
    "sib_default": {},
    "sib_extest_low": {"ijtag_access_opcode": None, "tdo_drive": "low"},
    "sib_reset_idcode": {"chip_reset": "rst_n", "idcode_value": 0x12345679},
}
_BSR = {
    "bsr_default": ("trivial.v", "trivial", {}),
    "bsr_bidir": ("trivial_bidir.v", "trivial_bidir", {}),
    "bsr_low_idcode": ("wide_signal.v", "wide_signal",
                       {"tdo_drive": "low", "idcode_value": 0x12345679}),
}


def _check(name: str, netlist: Netlist, top: str) -> None:
    got = shape(json.loads(json.dumps(netlist.to_json())), top)
    golden = _GOLDEN / f"{name}.json"
    if os.environ.get("WARPTAP_UPDATE_GOLDEN") == "1":
        golden.parent.mkdir(parents=True, exist_ok=True)
        golden.write_text(json.dumps(got, indent=1) + "\n", encoding="utf-8")
    assert got == json.loads(golden.read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", sorted(_SIB))
def test_sib_insertion_is_unchanged(name, fixtures_dir, yosys_command):
    netlist = Netlist.from_json(
        ingest([fixtures_dir / "wide_signal.v"], "wide_signal", yosys_command=yosys_command)
    )
    graph, _root = build_sib_plan(_SPECS, top_name="wide_signal")
    insert_sib_network(netlist, "wide_signal", graph, yosys_command=yosys_command, **_SIB[name])
    _check(name, netlist, "wide_signal")


@pytest.mark.parametrize("name", sorted(_BSR))
def test_boundary_insertion_is_unchanged(name, fixtures_dir, yosys_command):
    fixture, top, options = _BSR[name]
    netlist = Netlist.from_json(ingest([fixtures_dir / fixture], top, yosys_command=yosys_command))
    plan = build_bsr_plan(
        netlist.module(top), clock_ports=frozenset({"clk"}),
        excluded_ports=frozenset({"rst_n"}),
    )
    insert_bsr(netlist, top, plan, yosys_command=yosys_command, **options)
    _check(name, netlist, top)
