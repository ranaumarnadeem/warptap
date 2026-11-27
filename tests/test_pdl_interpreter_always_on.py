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
