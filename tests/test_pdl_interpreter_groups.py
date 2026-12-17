"""One iApply covers everything queued since the last one: every iWrite and iRead, whatever
instrument each was addressed to. Up to 0.0.9 it covered the current iTarget's instrument only.
A write queued for another one was not shifted, a read of another one was not compared, and of
two field reads of one register only the last was, all without an error; the write was then
shifted by whatever later iApply happened to target its instrument.

Played on TapModel + SibNetworkRegister, as tests/test_pdl_interpreter_scan_mux.py does. The
same on RTL is in tests/test_sib_insert_always_on_cross_sim.py, and on random networks in
tests/test_pdl_interpreter_fuzz.py.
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
from warptap.pdl_emit import to_pdl
from warptap.pdl_import import import_pdl
from warptap.pdl_interpreter import PDLInterpreter
from warptap.pdl_verify import check_reads
from warptap.sib_model import SibNetworkRegister
from warptap.sib_retarget import SibRetargetError
from warptap.tap_fsm import TapState
from warptap.tap_ir import GotoState, ShiftDR, ShiftIR, bits_from_int
from warptap.tap_ir_play import play
from warptap.tap_model import OPCODE_IJTAG_ACCESS, Instruction, TapModel

# Loads IJTAG_ACCESS, the instruction that selects the network of a TAP inserted with the
# defaults.
_SELECT = [
    GotoState(TapState.SHIFT_IR),
    ShiftIR(4, tdi=OPCODE_IJTAG_ACCESS),
    GotoState(TapState.RUN_TEST_IDLE),
]


def _write(name: str, width: int, **fields) -> InstrumentNode:
    return InstrumentNode(name, width, 0, InstrumentDirection.WRITE, **fields)


def _read(name: str, width: int, capture_value: int, **fields) -> InstrumentNode:
    return InstrumentNode(name, width, capture_value, InstrumentDirection.READ, **fields)


def _interpreter(*chain, extra: tuple = ()) -> PDLInterpreter:
    """Over a network of ``chain``; ``extra`` names instances of the top that hold no
    instrument."""
    graph = PhysicalGraph(chain=chain)
    validate_physical_graph(graph)
    names = [i.name for i in iter_instruments(graph.chain)] + list(extra)
    return PDLInterpreter(graph, ModuleInstance("top", tuple(ModuleInstance(n) for n in names)))


def _flat() -> PDLInterpreter:
    return _interpreter(
        SibNode("sib_a", _write("a", 4)),
        SibNode("sib_b", _write("b", 2)),
        SibNode("sib_c", _read("c", 3, 0b101)),
        SibNode("sib_d", _read("d", 2, 0b11)),
    )


def _mux() -> PDLInterpreter:
    """x, y and z each on an arm of mux_m, v behind a SIB beside it."""
    return _interpreter(
        ScanMuxNode("mux_m", 2, arms=(
            ScanArm((1,), instrument=_write("x", 3)),
            ScanArm((2,), nested=(_write("y", 2), SibNode("sib_z", _write("z", 2)))),
        )),
        SibNode("sib_v", _write("v", 2)),
    )


def _queue_writes(pdl: PDLInterpreter, **values: int) -> None:
    for name, value in values.items():
        pdl.iTarget(name)
        pdl.iWrite(value)


def _queue_reads(pdl: PDLInterpreter, **values: int) -> None:
    for name, value in values.items():
        pdl.iTarget(name)
        pdl.iRead(value)


def _passed(pdl: PDLInterpreter) -> list[bool]:
    """``pdl``'s whole program on the model: whether each scan that checks something passes."""
    tap = TapModel(has_idcode=True, ijtag_access_opcode=OPCODE_IJTAG_ACCESS)
    reg = SibNetworkRegister(pdl._graph)
    tap.register_data_register(Instruction.IJTAG_ACCESS, reg)
    tap.reset()
    reg.reset()
    tap.tick(0, 0)  # TEST_LOGIC_RESET -> RUN_TEST_IDLE settle
    ops = _SELECT + pdl.program
    return [r.passed for r in check_reads(ops, play(tap, ops))]


def _scans(ops: list) -> list[ShiftDR]:
    return [op for op in ops if isinstance(op, ShiftDR)]


def _checked_bits(ops: list) -> int:
    """How many TDO bits ``ops`` compare."""
    return sum(bin(op.mask).count("1") for op in _scans(ops) if op.mask is not None)


def _assert_nothing_queued(pdl: PDLInterpreter) -> None:
    assert (pdl._pending_writes, pdl._pending_reads) == ({}, {})


def test_two_writes_in_one_apply_both_arrive():
    pdl = _flat()
    _queue_writes(pdl, a=0b1011, b=0b01)
    ops = pdl.iApply()
    _assert_nothing_queued(pdl)
    assert len(_scans(ops)) == 2  # both SIBs open in one round, then one payload scan
    _queue_reads(pdl, a=0b1011)
    pdl.iApply()
    _queue_reads(pdl, b=0b01)
    pdl.iApply()
    assert _passed(pdl) == [True, True]


def test_each_targets_payload_is_shifted_into_its_own_cells():
    """READ registers too, which have no update latch: their bits are the ones written, as with
    one target."""
    pdl = _flat()
    _queue_writes(pdl, c=0b011, d=0b10)
    payload_scan = _scans(pdl.iApply())[-1]
    fed = bits_from_int(payload_scan.tdi, payload_scan.bits)
    # Nearest TDI first (fed last): sib_a and sib_b closed, then c and d, LSB first, each before
    # its SIB's select bit.
    assert fed[::-1] == [0, 0] + [1, 1, 0] + [1] + [0, 1] + [1]


@pytest.mark.parametrize("wrong", ["c", "d", None])
def test_two_reads_in_one_apply_are_both_checked(wrong):
    """A wrong expected value fails whichever of the two it is in, not only the last."""
    right = {"c": 0b101, "d": 0b11}
    pdl = _flat()
    _queue_reads(pdl, **{name: v ^ (name == wrong) for name, v in right.items()})
    ops = pdl.iApply()
    _assert_nothing_queued(pdl)
    assert _checked_bits(ops) == 3 + 2
    assert _passed(pdl) == [wrong is None]


def test_a_write_and_a_read_of_another_instrument_in_one_apply():
    pdl = _flat()
    _queue_writes(pdl, a=0b0110)
    _queue_reads(pdl, c=0b101)
    assert len(_scans(pdl.iApply())) == 2
    _queue_reads(pdl, a=0b0110)
    pdl.iApply()
    assert _passed(pdl) == [True, True]


def test_the_order_in_which_instruments_are_queued_does_not_change_a_shared_scan():
    one, other = _flat(), _flat()
    _queue_writes(one, a=0b1011, b=0b01)
    _queue_writes(other, b=0b01, a=0b1011)
    assert one.iApply() == other.iApply()


def test_an_instrument_queued_before_the_scope_moved_on_is_applied():
    """iTarget alone queues nothing, so the apply reaches a, not the current scope b."""
    pdl, alone = _flat(), _flat()
    _queue_writes(pdl, a=0b1011)
    pdl.iTarget("b")
    _queue_writes(alone, a=0b1011)
    assert pdl.iApply() == alone.iApply()


def test_an_apply_with_nothing_queued_reaches_the_current_scope():
    pdl = _flat()
    pdl.iTarget("b")
    assert len(_scans(pdl.iApply())) == 2
    assert pdl._currently_open == {"sib_b": 1}


def test_a_queued_write_never_turns_up_in_a_later_apply():
    pdl = _flat()
    _queue_writes(pdl, a=0b1011, b=0b01)
    pdl.iApply()
    _queue_writes(pdl, a=0)
    pdl.iApply()
    _queue_writes(pdl, b=0b10)
    pdl.iApply()
    _queue_reads(pdl, a=0, b=0b10)
    pdl.iApply()
    assert _passed(pdl) == [True]


def test_every_field_read_of_one_register_is_checked():
    """Two fields of one register, each read on its own: both are compared, and the bits neither
    names are not."""
    fields = (Alias("lo", 0, 1), Alias("mid", 2, 3), Alias("hi", 4, 5))
    for lo, hi, passes in ((0b01, 0b11, True), (0b11, 0b11, False), (0b01, 0b01, False)):
        pdl = _interpreter(SibNode("sib_s", _read("s", 6, 0b11_10_01, aliases=fields)))
        pdl.iTarget("s")
        pdl.iRead(lo, field="lo")
        pdl.iRead(hi, field="hi")
        ops = pdl.iApply()
        assert _checked_bits(ops) == 4
        assert _passed(pdl) == [passes]


def test_a_later_read_of_the_same_bits_replaces_the_earlier_one():
    """As a later iWrite does: the register read whole, then one field read again."""
    fields = (Alias("lo", 0, 1), Alias("hi", 2, 3))
    for reads, passes in (
        ([(0b1000, None), (0b01, "lo")], True),
        ([(0b01, "lo"), (0b1000, None)], False),
        ([(0b00, "lo"), (0b01, "lo")], True),
    ):
        pdl = _interpreter(SibNode("sib_s", _read("s", 4, 0b1001, aliases=fields)))
        pdl.iTarget("s")
        for expected, field in reads:
            pdl.iRead(expected, field=field)
        pdl.iApply()
        assert _passed(pdl) == [passes]


def test_instruments_at_different_depths_share_the_payload_scan():
    """top is one level down, deep two, flat none (always on): as many opening rounds as the
    deepest needs, then one scan for all three."""
    pdl = _interpreter(
        SibNode("sib_top", _write("top", 2)),
        SibNode("sib_bank", None, nested=(
            SibNode("sib_deep", _write("deep", 3)), SibNode("sib_other", _read("other", 1, 1)),
        )),
        _write("flat", 2),
    )
    _queue_writes(pdl, deep=0b110, flat=0b01, top=0b10)
    assert len(_scans(pdl.iApply())) == 3
    _queue_reads(pdl, top=0b10, flat=0b01, deep=0b110, other=1)
    assert len(_scans(pdl.iApply())) == 1 + 1  # only sib_other is still closed
    assert _passed(pdl) == [True]


def test_arms_of_one_mux_take_a_scan_each():
    """x is on one arm of mux_m, y and z are on the other, v is beside the mux. x and y can't be
    on the path together, so the apply has two payload scans: the first for x, queued first, and
    v, which can share it; the second for y and z."""
    pdl = _mux()
    _queue_writes(pdl, x=0b101, y=0b10, v=0b01, z=0b11)
    ops = pdl.iApply()
    _assert_nothing_queued(pdl)
    assert pdl._currently_open == {"mux_m": 2, "sib_z": 1}

    first, second = _mux(), _mux()
    _queue_writes(first, x=0b101, v=0b01)
    opening = first.iApply()
    assert ops[: len(opening)] == opening
    second._currently_open = first._currently_open
    second._committed_writes = dict(first._committed_writes)
    _queue_writes(second, y=0b10, z=0b11)
    assert ops[len(opening):] == second.iApply()

    _queue_reads(pdl, z=0b11, x=0b101, y=0b10, v=0b01)
    assert len([op for op in pdl.iApply() if isinstance(op, ShiftDR) and op.tdo is not None]) == 2
    assert _passed(pdl) == [True, True]


def test_a_read_sees_what_the_register_held_before_the_apply():
    """The scan that writes a register captures it first, whichever scan of the apply it is."""
    pdl = _mux()
    _queue_writes(pdl, x=0b101, y=0b10)
    pdl.iApply()
    _queue_writes(pdl, x=0b010, y=0b01)
    _queue_reads(pdl, x=0b101, y=0b10)
    pdl.iApply()
    _queue_reads(pdl, x=0b010, y=0b01)
    pdl.iApply()
    assert _passed(pdl) == [True] * 4


def test_an_instance_with_no_instrument_queued_earlier_is_refused():
    """Nothing is emitted or recorded, and what else was queued is still queued: before, the
    write to the instance that holds no instrument was dropped without a word."""
    pdl = _interpreter(SibNode("sib_a", _write("a", 2)), extra=("ghost",))
    _queue_writes(pdl, ghost=1, a=0b10)
    recorded = list(pdl.history)
    with pytest.raises(SibRetargetError, match="ghost"):
        pdl.iApply()
    assert (pdl.program, pdl.history) == ([], recorded)
    assert pdl._pending_writes == {"ghost": 1, "a": 0b10}


def test_pdl_text_with_grouped_commands_replays_the_same(pdl_lexer_parser_classes):
    """What a commercial flow's PDL often looks like, and what to_pdl writes for a program built
    this way."""
    lexer, parser = pdl_lexer_parser_classes
    original = _flat()
    _queue_writes(original, a=0b1011, b=0b01)
    original.iApply()
    _queue_reads(original, a=0b1011, c=0b101, b=0b01)
    original.iApply()
    assert _passed(original) == [True]

    text = to_pdl(original.history, original._graph)
    assert text.count("iTarget") == 5 and text.count("iApply") == 2
    replayed = _flat()
    import_pdl(text, replayed, pdl_lexer_class=lexer, pdl_parser_class=parser)
    assert replayed.history == original.history
    assert replayed.program == original.program
