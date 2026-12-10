"""``to_bsdl(..., network=graph)``: the register REGISTER_ACCESS gives IJTAG_ACCESS, with the
network's length after a reset. The length is checked on the inserted RTL, and the file by two
tools warptap didn't write: UrJTAG and ebyst.

UrJTAG: set ``WARPTAP_URJTAG_CMD`` to a working ``jtag`` (nixpkgs' ``urjtag`` 2021.03 is one).
Ubuntu's 0.10 package crashes on every file, so a ``jtag`` on PATH is not picked up on its own.
"""

from __future__ import annotations

import os
import re
import subprocess

import pytest
from bsdl_reader import parse_bsdl, strict_problems
from test_scan_mux_downstream_cross_sim import _rtl_tdo_trace, _select_ijtag_access_ops

from warptap.bsdl_emit import BsdlEmitError, to_bsdl
from warptap.icl_model import InstrumentNode, PhysicalGraph, ScanArm, ScanMuxNode, SibNode
from warptap.netlist import Netlist
from warptap.sib_insert import insert_sib_network
from warptap.sib_overshift import default_sentinel_pattern
from warptap.tap_fsm import TapState
from warptap.tap_ir import GotoState, ShiftDR, bits_from_int
from warptap.tap_ir_play import shift_op_ranges
from warptap.yosys_io import ingest

MARGIN = 8


def _sib(name: str, width: int = 3) -> SibNode:
    return SibNode(f"sib_{name}", InstrumentNode(name, width, 0))


def _mux(first_value: int) -> ScanMuxNode:
    return ScanMuxNode("mux_a", select_width=2, arms=(
        ScanArm(values=(first_value,), instrument=InstrumentNode("p", 3, 0)),
        ScanArm(values=(2,), instrument=InstrumentNode("q", 1, 0)),
    ))


# (chain, its length after a reset, worked out by hand)
NETWORKS = {
    "flat": ((_sib("a"), _sib("b"), _sib("c")), 3),
    "nested": ((SibNode("sib_h", None, nested=(_sib("a"), _sib("b"))), _sib("c")), 2),
    "mux": ((_sib("a"), _mux(1)), 1 + 2),
    # The top-level always-on registers count; the one in the closed SIB's segment doesn't.
    "always_on": (
        (
            InstrumentNode("head", 2, 0),
            SibNode("sib_h", None, nested=(InstrumentNode("seg", 4, 0), _sib("a"))),
            InstrumentNode("tail", 1, 0),
        ),
        2 + 1 + 1,
    ),
    "mux_arm_on_value_0": ((_sib("a"), _mux(0)), 1 + 3 + 2),  # selected at reset, so on the path
}


def _emit(chain, **options) -> str:
    return to_bsdl("chip", tck_max_freq_hz=10e6, network=PhysicalGraph(chain=chain), **options)


@pytest.mark.parametrize("case", NETWORKS)
def test_ijtag_access_gets_a_register_of_the_reset_length(case):
    chain, length = NETWORKS[case]
    bsdl = parse_bsdl(_emit(chain))
    assert bsdl.register_access == {
        "DEVICE_ID": ["IDCODE"],
        "BYPASS": ["EXTEST", "SAMPLE", "PRELOAD"],
        "IJTAG_NETWORK": ["IJTAG_ACCESS"],
    }
    assert bsdl.register_lengths == {"IJTAG_NETWORK": length}
    assert f"its length after a reset, {length}, as IJTAG_NETWORK" in bsdl.design_warning
    assert "not declared in REGISTER_ACCESS" not in bsdl.design_warning
    assert strict_problems(_emit(chain), waive=("BOUNDARY_LENGTH", "BOUNDARY_REGISTER")) == []


def test_only_the_register_and_the_warning_change():
    def rest(text: str) -> str:
        return re.sub(r"  attribute (REGISTER_ACCESS|DESIGN_WARNING) .*?;\n\n", "", text, flags=re.DOTALL)

    plain = to_bsdl("chip", tck_max_freq_hz=10e6)
    assert "IJTAG_NETWORK" not in plain
    assert rest(_emit(NETWORKS["flat"][0])) == rest(plain)


def test_a_network_without_ijtag_access_or_without_bits_is_refused():
    with pytest.raises(BsdlEmitError, match="declares no IJTAG_ACCESS"):
        _emit(NETWORKS["flat"][0], ijtag_access_opcode=None)
    with pytest.raises(BsdlEmitError, match="empty"):
        _emit(())


@pytest.mark.parametrize("case", NETWORKS)
def test_the_declared_length_is_the_rtls_after_a_reset(
    case, fixtures_dir, yosys_command, iverilog_command, vvp_command
):
    """The first IJTAG_ACCESS scan after a reset returns the fed sentinel after exactly the
    declared number of bits."""
    chain, _ = NETWORKS[case]
    length = parse_bsdl(_emit(chain)).register_lengths["IJTAG_NETWORK"]
    raw = ingest([fixtures_dir / "wide_signal.v"], "wide_signal", yosys_command=yosys_command)
    netlist = Netlist.from_json(raw)
    insert_sib_network(
        netlist, "wide_signal", PhysicalGraph(chain=chain), yosys_command=yosys_command
    )
    sentinel = default_sentinel_pattern(MARGIN)
    ops = _select_ijtag_access_ops() + [
        GotoState(TapState.SHIFT_DR),
        ShiftDR(length + MARGIN, tdi=sentinel),
        GotoState(TapState.RUN_TEST_IDLE),
    ]
    trace = _rtl_tdo_trace(
        fixtures_dir, yosys_command, iverilog_command, vvp_command, netlist, ops
    )
    start, bits = shift_op_ranges(ops)[-1]
    assert trace[start + length : start + bits] == bits_from_int(sentinel, MARGIN)


def _urjtag(command: str, path) -> str:
    """One UrJTAG ``bsdl`` command's messages; it exits 0 even for a file it refuses."""
    run = subprocess.run(
        [os.environ["WARPTAP_URJTAG_CMD"], "-q"], input=f"bsdl {command} {path}\n",
        capture_output=True, text=True, timeout=60,
    )
    return run.stdout + run.stderr


@pytest.mark.skipif("WARPTAP_URJTAG_CMD" not in os.environ, reason="WARPTAP_URJTAG_CMD not set")
@pytest.mark.parametrize("with_network", [False, True])
def test_urjtag_lists_ijtag_access_once_it_has_a_register(with_network, tmp_path):
    chain, length = NETWORKS["flat"]
    path = tmp_path / "chip.bsd"
    path.write_text(_emit(chain) if with_network else to_bsdl("chip", tck_max_freq_hz=10e6))
    checked = _urjtag("test", path)
    assert "passed VHDL stage correctly" in checked and "passed BSDL stage correctly" in checked
    assert "-E-" not in checked, checked
    dump = _urjtag("dump", path)
    assert "instruction BYPASS 1111 BYPASS" in dump
    assert (f"register IJTAG_NETWORK {length}" in dump) == with_network, dump
    assert ("instruction IJTAG_ACCESS 1100 IJTAG_NETWORK" in dump) == with_network, dump


def test_ebyst_parses_the_file(tmp_path):
    """ebyst's grammar must match the whole file. Needs Python 3.13."""
    bsdl = pytest.importorskip("ebyst.bsdl")
    path = tmp_path / "chip.bsd"
    path.write_text(_emit(NETWORKS["flat"][0]))
    with open(path, encoding="utf-8") as fh:
        bsdl.BSDLFile.parse(fh)
