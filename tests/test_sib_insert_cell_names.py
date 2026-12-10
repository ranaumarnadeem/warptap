"""insert_sib_network names each cell after a SIB, mux or instrument name, so names from
different parts of a network can meet: a SIB named aon_x gating an instrument and an always-on
instrument x both give warptap_aon_x_inst_0, and a SIB named mux_a gives the cell name of a
mux a. Insertion refuses such a network with SibInsertError, naming both owners, before it
changes the netlist. Module.add_cell alone would refuse only the second cell, with the
netlist already half changed.
"""

from __future__ import annotations

import copy
import json
import re

import pytest

from warptap.icl_model import InstrumentNode, PhysicalGraph, ScanArm, ScanMuxNode, SibNode
from warptap.netlist import Netlist
from warptap.sib_insert import SibInsertError, insert_sib_network
from warptap.yosys_io import ingest


def _r(name: str, width: int = 1) -> InstrumentNode:
    return InstrumentNode(name=name, width=width, capture_value=0)


def _mux(name: str, *arms) -> ScanMuxNode:
    """Arm k claims value k + 1; an InstrumentNode is a leaf arm, a tuple a nested chain."""
    return ScanMuxNode(name, select_width=2, arms=tuple(
        ScanArm((k + 1,), instrument=arm) if isinstance(arm, InstrumentNode)
        else ScanArm((k + 1,), nested=arm)
        for k, arm in enumerate(arms)
    ))


@pytest.fixture(scope="module")
def trivial_json(fixtures_dir, yosys_command):
    return ingest([fixtures_dir / "trivial.v"], "trivial", yosys_command=yosys_command)


def _insert(trivial_json, yosys_command, chain, **options) -> Netlist:
    netlist = Netlist.from_json(copy.deepcopy(trivial_json))
    insert_sib_network(
        netlist, "trivial", PhysicalGraph(chain=tuple(chain)), yosys_command=yosys_command,
        **options,
    )
    return netlist


_COLLISIONS = {
    "a SIB's instrument bit, then an always-on bit": (
        [SibNode("aon_x", _r("y", 2)), _r("x")], {},
        "warptap_aon_x_inst_0", "bit 0 of instrument 'y' (SIB 'aon_x')",
        "bit 0 of always-on instrument 'x'",
    ),
    "an always-on bit, then a SIB's instrument bit": (
        [_r("x", 2), SibNode("aon_x", _r("y"))], {},
        "warptap_aon_x_inst_0", "bit 0 of always-on instrument 'x'",
        "bit 0 of instrument 'y' (SIB 'aon_x')",
    ),
    "an always-on bit in a SIB's segment": (
        [SibNode("outer", None, nested=(_r("x"), _r("x2"))), SibNode("aon_x", _r("y"))], {},
        "warptap_aon_x_inst_0", "bit 0 of always-on instrument 'x'",
        "bit 0 of instrument 'y' (SIB 'aon_x')",
    ),
    "an always-on bit in a mux arm's nested chain": (
        [_mux("m", _r("a0"), (_r("x"), _r("x2"))), SibNode("aon_x", _r("y"))], {},
        "warptap_aon_x_inst_0", "bit 0 of always-on instrument 'x'",
        "bit 0 of instrument 'y' (SIB 'aon_x')",
    ),
    "a mux and a SIB": (
        [_mux("a", _r("a0"), _r("a1")), SibNode("mux_a", _r("m"))], {},
        "warptap_mux_a", "ScanMux 'a'", "SIB 'mux_a'",
    ),
    "a mux arm's instrument bit and a SIB's": (
        [_mux("m", _r("a0"), _r("a1")), SibNode("mux_m_arm0", _r("z"))], {},
        "warptap_mux_m_arm0_inst_0", "bit 0 of instrument 'a0' (ScanMux 'm' arm 0)",
        "bit 0 of instrument 'z' (SIB 'mux_m_arm0')",
    ),
    "two SIBs of one name": (
        [SibNode("s", _r("y")), SibNode("s", _r("z"))], {},
        "warptap_s_inst_0", "bit 0 of instrument 'y' (SIB 's')",
        "bit 0 of instrument 'z' (SIB 's')",
    ),
    "a SIB and the TAP controller": (
        [SibNode("tap_core", _r("t"))], {},
        "warptap_tap_core", "SIB 'tap_core'", "the TAP controller",
    ),
    "a SIB and the IJTAG_ACCESS decode": (
        [SibNode("ijtag_access_decode", _r("d"))], {},
        "warptap_ijtag_access_decode", "the network's instruction decode",
        "SIB 'ijtag_access_decode'",
    ),
    "a SIB and the EXTEST decode": (
        [SibNode("ijtag_extest_decode", _r("d"))], {"ijtag_access_opcode": None},
        "warptap_ijtag_extest_decode", "the network's instruction decode",
        "SIB 'ijtag_extest_decode'",
    ),
    "a SIB and the chip reset synchronizer": (
        [SibNode("chip_reset_sync", _r("c"))], {"chip_reset": "rst_n"},
        "warptap_chip_reset_sync", "the chip reset synchronizer", "SIB 'chip_reset_sync'",
    ),
    "a SIB and the chip reset inverter": (
        [SibNode("chip_reset_invert", _r("c"))],
        {"chip_reset": "rst_n", "chip_reset_active_low": False},
        "warptap_chip_reset_invert", "the chip reset inverter", "SIB 'chip_reset_invert'",
    ),
}


@pytest.mark.parametrize(
    ("chain", "options", "cell", "first", "second"),
    list(_COLLISIONS.values()),
    ids=list(_COLLISIONS),
)
def test_two_cells_of_one_name_are_refused_before_the_netlist_changes(
    trivial_json, yosys_command, chain, options, cell, first, second
):
    netlist = Netlist.from_json(copy.deepcopy(trivial_json))
    before = json.dumps(netlist.to_json())
    message = f"cell name {cell!r} would be used twice, for {first} and for {second}"
    with pytest.raises(SibInsertError, match=f"^{re.escape(message)}: rename one of them$"):
        insert_sib_network(
            netlist, "trivial", PhysicalGraph(chain=tuple(chain)), yosys_command=yosys_command,
            **options,
        )
    assert json.dumps(netlist.to_json()) == before


@pytest.mark.parametrize(
    ("chain", "options"),
    [
        # Instrument names are a namespace of their own: an always-on instrument may share a
        # SIB's name, and its cells (warptap_aon_x_inst_<k>) are not the SIB's (warptap_x...).
        ([_r("x", 2), SibNode("x", _r("y", 2))], {}),
        ([SibNode("ijtag_extest_decode", _r("d"))], {}),
        ([SibNode("ijtag_access_decode", _r("d"))], {"ijtag_access_opcode": None}),
        ([SibNode("chip_reset_sync", _r("c"))], {}),
        ([SibNode("chip_reset_invert", _r("c"))], {"chip_reset": "rst_n"}),
    ],
)
def test_names_that_only_look_alike_insert(trivial_json, yosys_command, chain, options):
    netlist = _insert(trivial_json, yosys_command, chain, **options)
    cells = netlist.to_json()["modules"]["trivial"]["cells"]
    assert "warptap_tap_core" in cells
