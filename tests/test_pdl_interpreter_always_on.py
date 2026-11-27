"""PDLInterpreter with always-on instruments: a bare InstrumentNode in a chain, in the scan path
whenever its segment is, with no select bit of its own. Python-model-only, as
test_pdl_interpreter_scan_mux.py: after a preamble that selects IJTAG_ACCESS, each iApply's ops
are played on TapModel + SibNetworkRegister as they are emitted, every read goes through
pdl_verify.check_reads, and the model's committed WRITE values are checked directly. Payloads
and capture values are asymmetric, so a reversed bit order shows.
"""

from __future__ import annotations

import pytest

from warptap.icl_model import (
    Alias,
    InstrumentDirection,
    InstrumentNode,
    ModuleInstance,
    PhysicalGraph,
    ScanArm,
    ScanMuxNode,
    SibNode,
    iter_instruments,
    validate_physical_graph,
)
from warptap.pdl_interpreter import PDLInterpreter
from warptap.pdl_verify import check_reads
from warptap.sib_layout import layout_bit_length
from warptap.sib_model import SibNetworkRegister
from warptap.tap_fsm import TapState
from warptap.tap_ir import GotoState, ShiftDR, ShiftIR
from warptap.tap_ir_play import play
from warptap.tap_model import OPCODE_IJTAG_ACCESS, Instruction, TapModel

IR_WIDTH = 4

# Loads IJTAG_ACCESS, the instruction that selects the network of a TAP inserted with the
# defaults.
_SELECT = [
    GotoState(TapState.SHIFT_IR),
    ShiftIR(IR_WIDTH, tdi=OPCODE_IJTAG_ACCESS),
    GotoState(TapState.RUN_TEST_IDLE),
]


def _read(name: str, width: int, capture_value: int, aliases: tuple = ()) -> InstrumentNode:
    return InstrumentNode(name=name, width=width, capture_value=capture_value, aliases=aliases)


def _write(name: str, width: int, aliases: tuple = ()) -> InstrumentNode:
    return InstrumentNode(
        name=name, width=width, capture_value=0, direction=InstrumentDirection.WRITE,
        aliases=aliases,
    )


def _value(bits: list) -> int:
    return sum(b << k for k, b in enumerate(bits))


def _committed(chain: tuple, states: list) -> dict:
    """Each WRITE register's committed value in the model, by instrument name: SIB-gated and
    arm-gated leaves and always-on registers."""
    values = {}
    for node, state in zip(chain, states):
        if isinstance(node, InstrumentNode):
            if node.direction is InstrumentDirection.WRITE:
                values[node.name] = _value(state.inst_po)
            continue
        owners = zip(node.arms, state.arms) if isinstance(node, ScanMuxNode) else [(node, state)]
        for owner, owner_state in owners:
            if owner.nested:
                values.update(_committed(owner.nested, owner_state.children))
            elif owner.instrument.direction is InstrumentDirection.WRITE:
                values[owner.instrument.name] = _value(owner_state.inst_po)
    return values


def _select_state(chain: tuple, states: list) -> dict:
    """Every SIB's po and every mux's value in the model, by name."""
    found = {}
    for node, state in zip(chain, states):
        if isinstance(node, ScanMuxNode):
            found[node.mux_name] = _value(state.po)
            for arm, arm_state in zip(node.arms, state.arms):
                if arm.nested:
                    found.update(_select_state(arm.nested, arm_state.children))
        elif isinstance(node, SibNode):
            found[node.sib_name] = state.sib_po
            if node.nested:
                found.update(_select_state(node.nested, state.children))
    return found


class _Network:
    """A PDLInterpreter over ``chain`` and the model its program plays on, each iApply's ops as
    they are emitted."""

    def __init__(self, chain: tuple):
        self.graph = PhysicalGraph(chain=chain)
        validate_physical_graph(self.graph)
        root = ModuleInstance(
            "top", children=tuple(ModuleInstance(i.name) for i in iter_instruments(chain))
        )
        self.pdl = PDLInterpreter(self.graph, root)
        self.tap = TapModel(has_idcode=True, ijtag_access_opcode=OPCODE_IJTAG_ACCESS)
        self.reg = SibNetworkRegister(self.graph)
        self.tap.register_data_register(Instruction.IJTAG_ACCESS, self.reg)
        self.tap.reset()
        self.reg.reset()
        self.tap.tick(0, 0)  # TEST_LOGIC_RESET -> RUN_TEST_IDLE settle
        self.observed = play(self.tap, _SELECT)

    def apply(self, name: str, *, write=None, read=None, field=None) -> list[ShiftDR]:
        """iTarget ``name``, then iWrite ``write`` and iRead ``read`` (each with ``field``) if
        given, then iApply, played on the model. Returns the apply's DR scans."""
        self.pdl.iTarget(name)
        if write is not None:
            self.pdl.iWrite(write, field=field)
        if read is not None:
            self.pdl.iRead(read, field=field)
        ops = self.pdl.iApply()
        self.observed += play(self.tap, ops)
        live = len(self.reg._live_layout())
        assert layout_bit_length(self.graph, self.pdl._currently_open) == live
        return [op for op in ops if isinstance(op, ShiftDR)]

    def reads(self) -> list[bool]:
        """Whether each read so far saw what it expected, in program order."""
        return [r.passed for r in check_reads(_SELECT + self.pdl.program, self.observed)]

    def committed(self) -> dict:
        return _committed(self.graph.chain, self.reg._slots)

    def select_state(self) -> dict:
        return _select_state(self.graph.chain, self.reg._slots)


# --- a top-level always-on target ---------------------------------------------------------------


def test_a_top_level_write_target_on_a_cold_start_needs_no_opening_round():
    """Nothing gates a top-level always-on register, so the first apply is one scan through
    the closed network: sib_a's bit, ctl's three, sib_b's bit. The payload commits and reads
    back, and nothing opens."""
    net = _Network((
        SibNode("sib_a", _read("a", 2, 0b10)),
        _write("ctl", 3),
        SibNode("sib_b", _write("b", 2)),
    ))
    assert [scan.bits for scan in net.apply("ctl", write=0b110)] == [1 + 3 + 1]
    assert net.committed() == {"ctl": 0b110, "b": 0}
    assert [scan.bits for scan in net.apply("ctl", read=0b110)] == [1 + 3 + 1]
    assert net.reads() == [True]
    assert net.select_state() == {"sib_a": 0, "sib_b": 0}


def test_a_top_level_read_register_reads_its_capture_value():
    """At the head and at the tail of the chain, with every SIB closed and then with sib_a
    left open between them, each in one scan. A read expecting head's value bit-reversed
    fails."""
    net = _Network((
        _read("head", 3, 0b011),
        SibNode("sib_a", _read("a", 2, 0b01)),
        _read("tail", 2, 0b10),
    ))
    assert len(net.apply("head", read=0b011)) == 1
    assert len(net.apply("tail", read=0b10)) == 1
    assert len(net.apply("a", read=0b01)) == 2
    assert len(net.apply("tail", read=0b10)) == 1
    assert len(net.apply("head", read=0b011)) == 1
    assert len(net.apply("head", read=0b110)) == 1
    assert net.reads() == [True, True, True, True, True, False]
    assert net.select_state() == {"sib_a": 1}


def test_a_top_level_target_after_a_selected_mux_scans_through_its_arm():
    """mux_a stays on the arm the previous apply selected, so the always-on registers' scans
    pass through m1's content and mux_a's select register first."""
    net = _Network((
        ScanMuxNode("mux_a", select_width=2, arms=(
            ScanArm(values=(1,), instrument=_read("m1", 3, 0b011)),
            ScanArm(values=(2,), instrument=_read("m2", 2, 0b10)),
        )),
        _write("aon_w", 2),
        _read("aon_r", 2, 0b01),
        SibNode("sib_after", _read("after", 2, 0b10)),
    ))
    net.apply("m1", read=0b011)
    assert [scan.bits for scan in net.apply("aon_w", write=0b10)] == [3 + 2 + 2 + 2 + 1]
    assert net.committed() == {"aon_w": 0b10}
    net.apply("aon_w", read=0b10)
    net.apply("aon_r", read=0b01)
    assert net.select_state() == {"mux_a": 1, "sib_after": 0}
    net.apply("after", read=0b10)
    assert net.reads() == [True] * 4


def test_fields_of_top_level_always_on_registers():
    """iWrite with field= merges into the WRITE register's committed value, and iRead with
    field= checks only that field, of a WRITE register and of a READ one. A read expecting the
    wrong value of a field fails."""
    net = _Network((
        _write("ctl", 4, aliases=(Alias("lo", 0, 1), Alias("hi", 2, 3))),
        SibNode("sib_a", _read("a", 1, 1)),
        _read("stat", 4, 0b1001, aliases=(Alias("flag", 0, 0), Alias("code", 1, 3))),
    ))
    net.apply("ctl", write=0b10, field="lo")
    assert net.committed() == {"ctl": 0b0010}
    net.apply("ctl", write=0b11, field="hi")  # a fresh apply: lo keeps its committed value
    assert net.committed() == {"ctl": 0b1110}
    net.apply("ctl", read=0b11, field="hi")
    net.apply("ctl", read=0b10, field="lo")
    net.apply("ctl", read=0b01, field="lo")
    net.apply("stat", read=0b100, field="code")
    net.apply("stat", read=1, field="flag")
    assert net.reads() == [True, True, False, True, True]


# --- an always-on target inside a segment ------------------------------------------------------

# (chain, the READ registers read first and their capture values, the always-on WRITE target,
# its payload)
_IN_A_SEGMENT = {
    "in_series_behind_a_sib": (
        (
            SibNode("sib_h", None, nested=(
                _read("s1", 2, 0b10), _write("s2", 3), _read("s3", 2, 0b01),
            )),
            SibNode("sib_x", _read("x", 1, 1)),
        ),
        {"s1": 0b10, "s3": 0b01, "x": 1},
        "s2",
        0b011,
    ),
    "beside_sibs_in_a_sibs_segment": (
        (
            SibNode("sib_s", None, nested=(
                SibNode("sib_x", _read("x", 2, 0b01)),
                _write("aon", 3),
                SibNode("sib_y", _read("y", 2, 0b10)),
            )),
        ),
        {"x": 0b01, "y": 0b10},
        "aon",
        0b110,
    ),
    "in_a_mux_arms_nested_chain": (
        (
            ScanMuxNode("mux_a", select_width=2, arms=(
                ScanArm(values=(1,), nested=(SibNode("sib_q", _read("q", 2, 0b10)), _write("aon", 3))),
                ScanArm(values=(2,), instrument=_read("m2", 2, 0b01)),
            )),
            SibNode("sib_after", _read("after", 2, 0b01)),
        ),
        {"m2": 0b01, "after": 0b01, "q": 0b10},
        "aon",
        0b011,
    ),
}


@pytest.mark.parametrize("shape", list(_IN_A_SEGMENT))
def test_an_always_on_target_in_a_segment_takes_the_payload(shape):
    """The payload lands in the always-on register, wherever in its segment it sits, and reads
    back. The READ registers around it read their capture values."""
    chain, neighbors, target, payload = _IN_A_SEGMENT[shape]
    net = _Network(chain)
    for name, capture_value in neighbors.items():
        net.apply(name, read=capture_value)
    net.apply(target, write=payload)
    assert net.committed() == {target: payload}
    net.apply(target, read=payload)
    assert net.reads() == [True] * (len(neighbors) + 1)
