"""Pure-Python tests for SibNetworkRegister's always-on instruments: a bare InstrumentNode in a
chain, in the scan path whenever its segment is, with no select bit of its own. Drives
``capture()``/``shift()``/``update()`` directly and builds each round with
``sib_retarget.stage_open_sequence`` and ``sib_layout.compose_bits``, as
``PDLInterpreter.iApply`` does (the pattern of ``test_sib_model_scan_mux.py``). Capture values
and payloads are asymmetric, so a reversed bit order shows.

The model mirrors the RTL: an always-on instrument is the cells a SIB-gated leaf uses
(``instrument_write.v`` or ``bc1_shift_only.v``, bit 0 nearest TDI), capture and shift
ungated, and a WRITE register's commit gated by its segment: the network's instruction at the
top level, SIB S's ``nested_select`` in S's nested chain, ``arm_select[k]`` in arm k's.
"""

from __future__ import annotations

import random

import pytest

from warptap.icl_model import (
    InstrumentDirection,
    InstrumentNode,
    PhysicalGraph,
    ScanArm,
    ScanMuxNode,
    SibNode,
)
from warptap.sib_layout import compose_bits, layout_bit_length
from warptap.sib_model import SibNetworkRegister
from warptap.sib_retarget import stage_open_sequence


def _read(name: str, width: int, capture_value: int = 0) -> InstrumentNode:
    return InstrumentNode(name=name, width=width, capture_value=capture_value)


def _write(name: str, width: int) -> InstrumentNode:
    return InstrumentNode(
        name=name, width=width, capture_value=0, direction=InstrumentDirection.WRITE
    )


def _sib(name: str, width: int, capture_value: int = 0) -> SibNode:
    return SibNode(f"sib_{name}", _read(name, width, capture_value))


def _bits(value: int, width: int) -> list[int]:
    """``value`` LSB first: bit k at index k, as ``inst_shift_ff`` and ``inst_po`` hold it."""
    return [(value >> k) & 1 for k in range(width)]


def _shift_round(reg: SibNetworkRegister, bits_position_order: list[int], *, before_update=None):
    """One Capture-Shift-Update round. ``bits_position_order`` is in ``compose_bits``'s order
    (index 0 nearest TDI), so ``shift()`` takes it reversed. ``before_update`` runs between the
    last shift and Update-DR."""
    reg.capture()
    for bit in reversed(bits_position_order):
        reg.shift(bit)
    if before_update is not None:
        before_update()
    reg.update()


def _open_map(chain: tuple, states: list) -> dict:
    """The model's select state: every SIB whose po is set, every mux whose po isn't 0."""
    opened: dict = {}
    for node, state in zip(chain, states):
        if isinstance(node, ScanMuxNode):
            value = sum(b << k for k, b in enumerate(state.po))
            if value:
                opened[node.mux_name] = value
            for arm, arm_state in zip(node.arms, state.arms):
                opened.update(_open_map(arm.nested, arm_state.children or []))
        elif isinstance(node, SibNode):
            if state.sib_po:
                opened[node.sib_name] = 1
            opened.update(_open_map(node.nested, state.children or []))
    return opened


def _always_on(chain: tuple, states: list) -> dict:
    """Instrument name -> model state of every always-on register in ``chain``, at any depth."""
    found: dict = {}
    for node, state in zip(chain, states):
        if isinstance(node, InstrumentNode):
            found[node.name] = state
        elif isinstance(node, ScanMuxNode):
            for arm, arm_state in zip(node.arms, state.arms):
                found.update(_always_on(arm.nested, arm_state.children or []))
        else:
            found.update(_always_on(node.nested, state.children or []))
    return found


def _opened_register(chain: tuple, target: dict):
    """A reset register driven, round by round as PDLInterpreter.iApply drives it, until
    ``target`` (and every ancestor it needs) is open. Returns it, its graph and the open map
    it was left in."""
    graph = PhysicalGraph(chain=chain)
    reg = SibNetworkRegister(graph)
    reg.reset()
    prior: dict = {}
    for open_after in stage_open_sequence(graph, target):
        _shift_round(reg, compose_bits(graph, prior, open_after))
        prior = open_after
    assert len(reg._live_layout()) == layout_bit_length(graph, prior)
    return reg, graph, prior


def _round_to(reg, graph, open_after: dict, *, target=None, payload=0, before_update=None):
    """One round from the model's current select state to ``open_after``, with ``target``'s
    cells, if they are on the path, fed ``payload``. Checks the model ends up in
    ``open_after``."""
    open_now = _open_map(graph.chain, reg._slots)
    bits = compose_bits(
        graph, open_now, open_after, target_instrument=target, payload_value=payload
    )
    _shift_round(reg, bits, before_update=before_update)
    assert _open_map(graph.chain, reg._slots) == open_after


# --- the live layout ---------------------------------------------------------------------------


def _arm_chain() -> tuple:
    """A mux whose arms are nested chains: arm 1 an always-on register beside a SIB, arm 2 two
    always-on registers in series; a SIB after the mux."""
    return (
        ScanMuxNode("mux_a", select_width=2, arms=(
            ScanArm(values=(1,), nested=(_read("p", 2, 0b01), _sib("q", 1, 1))),
            ScanArm(values=(2,), nested=(_read("r", 1, 1), _write("s", 2))),
        )),
        _sib("after", 2, 0b10),
    )


# (chain, what to open, the live length that leaves)
_SHAPES = {
    "top_level_head": (
        (_read("head", 3, 0b011), _sib("a", 2, 0b10), _sib("b", 1)),
        {"sib_a": 1},
        3 + (2 + 1) + 1,
    ),
    "top_level_middle": (
        (_sib("a", 2, 0b10), _write("mid", 3), _sib("b", 1, 1)),
        {"sib_a": 1, "sib_b": 1},
        (2 + 1) + 3 + (1 + 1),
    ),
    "top_level_tail": (
        (_sib("a", 2), _sib("b", 1), _read("tail", 2, 0b01)),
        {"sib_b": 1},
        1 + (1 + 1) + 2,
    ),
    "all_always_on": (
        (_read("p", 2, 0b01), _write("q", 3), _read("r", 1, 1)),
        {},
        2 + 3 + 1,
    ),
    "in_series_behind_a_sib": (
        (
            SibNode("sib_h", None, nested=(_read("s1", 2, 0b10), _write("s2", 3), _read("s3", 1, 1))),
            _sib("after", 1),
        ),
        {"sib_h": 1},
        (2 + 3 + 1 + 1) + 1,
    ),
    "beside_sibs_in_a_segment": (
        (SibNode("sib_h", None, nested=(_sib("x", 2, 0b01), _read("aon", 3, 0b110), _sib("y", 1))),),
        {"sib_x": 1},
        ((2 + 1) + 3 + 1) + 1,
    ),
    "beside_a_sib_in_a_mux_arm": (
        _arm_chain(),
        {"sib_q": 1, "sib_after": 1},
        (2 + (1 + 1) + 2) + (2 + 1),
    ),
    "in_series_in_a_mux_arm": (
        _arm_chain(),
        {"mux_a": 2, "sib_after": 1},
        (1 + 2 + 2) + (2 + 1),
    ),
    "after_a_selected_mux": (
        (
            ScanMuxNode("mux_a", select_width=2, arms=(
                ScanArm(values=(1,), instrument=_read("m1", 3, 0b011)),
                ScanArm(values=(2,), instrument=_read("m2", 2, 0b10)),
            )),
            _read("aon", 2, 0b01),
        ),
        {"mux_a": 1},
        (3 + 2) + 2,
    ),
}


@pytest.mark.parametrize("shape", list(_SHAPES))
def test_the_live_chain_is_a_delay_line_of_its_layout_length(shape):
    """Whatever is open, the network is a plain shift register of its live layout's length L:
    of 2L bits shifted in one scan, the second L come out as the first L went in."""
    chain, target, expected_length = _SHAPES[shape]
    reg, graph, opened = _opened_register(chain, target)
    length = layout_bit_length(graph, opened)
    assert length == expected_length
    rng = random.Random(shape)
    first = [rng.randint(0, 1) for _ in range(length)]
    second = [rng.randint(0, 1) for _ in range(length)]

    reg.capture()
    for bit in first:
        reg.shift(bit)
    assert [reg.shift(bit) for bit in second] == first


@pytest.mark.parametrize("shape", list(_SHAPES))
def test_compose_bits_puts_each_always_on_bit_in_the_models_cell_for_it(shape):
    """For every always-on register on the path, bit k of a compose_bits payload sits at the
    position of the model's cell k, and nowhere else: compose_bits and the live layout agree
    cell by cell, not just on the length."""
    chain, target, _length = _SHAPES[shape]
    reg, graph, opened = _opened_register(chain, target)
    registers = _always_on(graph.chain, reg._slots)
    owner = {id(state): name for name, state in registers.items()}
    position = {
        (owner[id(ref.slot)], ref.bit): i
        for i, ref in enumerate(reg._live_layout())
        if id(ref.slot) in owner
    }
    live = sorted({name for name, _bit in position})
    assert live
    for name in live:
        base = compose_bits(graph, opened, opened, target_instrument=name, payload_value=0)
        for k in range(registers[name].width):
            bits = compose_bits(
                graph, opened, opened, target_instrument=name, payload_value=1 << k
            )
            changed = [i for i, (a, b) in enumerate(zip(bits, base)) if a != b]
            assert changed == [position[(name, k)]], (name, k)


# --- capture and reset -------------------------------------------------------------------------


def test_capture_shifts_a_read_register_out_last_bit_first():
    """After Capture-DR a READ always-on register holds its capture_value, and TDO shows it
    last bit first, as for a SIB-gated leaf: the tail register (0b01), sib_a's bit (open, 1),
    sib_a's instrument (0b10), then the head register (0b011)."""
    reg, _graph, _opened = _opened_register(
        (_read("head", 3, 0b011), _sib("a", 2, 0b10), _read("tail", 2, 0b01)), {"sib_a": 1}
    )
    reg.capture()
    assert [reg.shift(0) for _ in range(8)] == [0, 1] + [1] + [1, 0] + [0, 1, 1]


def test_capture_reads_a_write_register_back_from_its_last_commit():
    """A WRITE always-on register captures its inst_po (instrument_write.v's
    shift_ff <= po), so the scan after a write shows the written value, last bit first."""
    graph = PhysicalGraph(chain=(
        SibNode("sib_h", None, nested=(_write("ctl", 3), _sib("x", 1))),
    ))
    reg, _graph, _opened = _opened_register(graph.chain, {"sib_h": 1})
    _round_to(reg, graph, {"sib_h": 1}, target="ctl", payload=0b100)
    reg.capture()
    # sib_h's bit (open), sib_x's (closed), then ctl's bits 2, 1, 0.
    assert [reg.shift(0) for _ in range(5)] == [1, 0] + [1, 0, 0]


def _everywhere() -> PhysicalGraph:
    """Always-on READ and WRITE registers at the top level, in a SIB's segment beside a SIB,
    and in both arms' nested chains of a mux."""
    return PhysicalGraph(chain=(
        _read("top_r", 3, 0b011),
        _write("top_w", 2),
        SibNode("sib_h", None, nested=(_sib("x", 1), _read("seg_r", 2, 0b01), _write("seg_w", 3))),
        ScanMuxNode("mux_m", select_width=2, arms=(
            ScanArm(values=(1,), nested=(_read("arm1_r", 3, 0b110), _sib("y", 1))),
            ScanArm(values=(2,), nested=(_write("arm2_w", 2), _read("arm2_r", 1, 1))),
        )),
    ))


@pytest.mark.parametrize("method", ["capture", "capture_unselected"])
def test_capture_loads_every_always_on_register_on_the_path_or_not(method):
    """Neither cell gates capture_dr, so Capture-DR, under the network's instruction or not,
    loads every always-on register, its segment live or not (here sib_h is closed and mux_m
    bypassed): READ ones their capture_value, WRITE ones their inst_po. Unselected, the SIBs
    and the mux keep their state; selected, the top-level ones self-capture."""
    graph = _everywhere()
    reg = SibNetworkRegister(graph)
    reg.reset()
    registers = _always_on(graph.chain, reg._slots)
    expected = {"top_r": 0b011, "seg_r": 0b01, "arm1_r": 0b110, "arm2_r": 1}
    expected.update({"top_w": 0b10, "seg_w": 0b011, "arm2_w": 0b01})  # committed earlier
    for name in ("top_w", "seg_w", "arm2_w"):
        registers[name].inst_po = _bits(expected[name], registers[name].width)
    for name, state in registers.items():
        state.inst_shift_ff = [1 - b for b in _bits(expected[name], state.width)]
    sib_h, mux_m = reg._slots[2], reg._slots[3]
    sib_h.sib_shift_ff = 1
    mux_m.shift_ff = [1, 1]

    getattr(reg, method)()

    assert {name: state.inst_shift_ff for name, state in registers.items()} == {
        name: _bits(value, registers[name].width) for name, value in expected.items()
    }
    if method == "capture":
        assert (sib_h.sib_shift_ff, mux_m.shift_ff) == (0, [0, 0])
    else:
        assert (sib_h.sib_shift_ff, mux_m.shift_ff) == (1, [1, 1])


def test_reset_clears_every_always_on_register():
    graph = _everywhere()
    reg = SibNetworkRegister(graph)
    registers = _always_on(graph.chain, reg._slots)
    assert set(registers) == {"top_r", "top_w", "seg_r", "seg_w", "arm1_r", "arm2_w", "arm2_r"}
    for state in registers.values():
        state.inst_shift_ff = [1] * state.width
        state.inst_po = [1] * state.width
    reg.reset()
    for name, state in registers.items():
        assert (state.inst_shift_ff, state.inst_po) == ([0] * state.width, [0] * state.width), name


# --- WRITE commit gates ------------------------------------------------------------------------


def test_a_top_level_write_register_commits_on_every_update():
    """Its gate is the network's instruction decode, on for every Update-DR the model sees:
    whatever the round does to the SIBs around it, the value shifted in commits."""
    graph = PhysicalGraph(chain=(_sib("a", 2), _write("ctl", 3), _sib("b", 1)))
    reg = SibNetworkRegister(graph)
    reg.reset()
    ctl = _always_on(graph.chain, reg._slots)["ctl"]
    rounds = [
        ({"sib_a": 1}, 0b110),  # opens sib_a
        ({"sib_a": 1, "sib_b": 1}, 0b011),  # sib_a stays open, sib_b opens
        ({"sib_b": 1}, 0b100),  # sib_a closes
        ({}, 0b001),  # sib_b closes
        ({}, 0b010),  # nothing changes
    ]
    for open_after, value in rounds:
        _round_to(reg, graph, open_after, target="ctl", payload=value)
        assert ctl.inst_po == _bits(value, 3), open_after


def test_a_write_register_in_a_sib_segment_commits_only_while_the_sib_stays_open():
    """Its gate is the SIB's nested_select, open before and after the edge. On the round that
    opens the SIB its cells are off the path; the RTL's ungated cells hold whatever shifted
    through them there, so a value is poked into them, and it doesn't commit. On the round
    that closes the SIB the payload reaches them and doesn't commit either."""
    graph = PhysicalGraph(chain=(
        SibNode("sib_s", None, nested=(_write("w", 3), _sib("x", 1))),
        _sib("b", 1),
    ))
    reg = SibNetworkRegister(graph)
    reg.reset()
    w = _always_on(graph.chain, reg._slots)["w"]

    def poke():
        w.inst_shift_ff = [1, 0, 1]

    _round_to(reg, graph, {"sib_s": 1}, before_update=poke)  # opens sib_s
    assert w.inst_po == [0, 0, 0]
    _round_to(reg, graph, {"sib_s": 1}, target="w", payload=0b110)  # stays open
    assert w.inst_po == [0, 1, 1]
    _round_to(reg, graph, {"sib_s": 1, "sib_x": 1, "sib_b": 1}, target="w", payload=0b011)
    assert w.inst_po == [1, 1, 0]  # stays open while the SIBs beside and after it open
    _round_to(reg, graph, {"sib_b": 1}, target="w", payload=0b100)  # closes
    assert w.inst_po == [1, 1, 0]
    _round_to(reg, graph, {}, before_update=poke)  # stays closed
    assert w.inst_po == [1, 1, 0]


@pytest.mark.parametrize(
    ("open_after", "commits"),
    [({"sib_s": 1}, {"w": True, "v": False}), ({"sib_p": 1}, {"w": False, "v": True})],
    ids=["outer_closes_inner_stays", "inner_closes_outer_stays"],
)
def test_a_write_register_follows_its_own_sib_not_an_enclosing_one(open_after, commits):
    """w sits in sib_s's segment, v beside sib_s in sib_p's. sib_s's select is sib_p's state
    before the edge, so when sib_p closes while sib_s's bit stays 1, w commits and v doesn't;
    when sib_s closes while sib_p stays open, v commits and w doesn't."""
    chain = (
        SibNode("sib_p", None, nested=(
            SibNode("sib_s", None, nested=(_write("w", 2), _sib("x", 1))),
            _write("v", 2),
        )),
    )
    for name, expect in commits.items():
        reg, graph, _opened = _opened_register(chain, {"sib_s": 1})
        state = _always_on(graph.chain, reg._slots)[name]
        _round_to(reg, graph, open_after, target=name, payload=0b10)
        assert state.inst_po == (_bits(0b10, 2) if expect else [0, 0]), name


def test_a_write_register_in_a_mux_arm_commits_only_while_the_arm_stays_selected():
    """Its gate is arm_select[k], the arm matched before and after the edge: not on the round
    that selects the arm (its cells are off the path; a value poked into them doesn't
    commit), not on one that switches away or bypasses the mux, and on every round the arm
    stays selected, whatever happens beside it."""
    graph = PhysicalGraph(chain=(
        ScanMuxNode("mux_a", select_width=2, arms=(
            ScanArm(values=(1,), nested=(_write("w", 2), _sib("q", 1))),
            ScanArm(values=(2,), instrument=_read("m2", 1)),
        )),
        _sib("after", 1),
    ))
    reg = SibNetworkRegister(graph)
    reg.reset()
    w = _always_on(graph.chain, reg._slots)["w"]

    def poke():
        w.inst_shift_ff = [1, 1]

    _round_to(reg, graph, {"mux_a": 1}, before_update=poke)  # selects arm 1
    assert w.inst_po == [0, 0]
    _round_to(reg, graph, {"mux_a": 1, "sib_after": 1}, target="w", payload=0b01)  # stays
    assert w.inst_po == [1, 0]
    _round_to(reg, graph, {"mux_a": 2}, target="w", payload=0b11)  # switches to arm 2
    assert w.inst_po == [1, 0]
    _round_to(reg, graph, {"mux_a": 1}, before_update=poke)  # back to arm 1
    assert w.inst_po == [1, 0]
    _round_to(reg, graph, {"mux_a": 1, "sib_q": 1}, target="w", payload=0b10)  # stays
    assert w.inst_po == [0, 1]
    _round_to(reg, graph, {}, target="w", payload=0b11)  # bypass
    assert w.inst_po == [0, 1]


@pytest.mark.parametrize(("name", "commits"), [("w", True), ("v", False)])
def test_a_write_register_in_a_mux_arm_follows_the_arm_not_an_enclosing_sib(name, commits):
    """The mux's select is the enclosing SIB's state before the edge, so when that SIB closes
    while the mux keeps the arm, the arm's register w commits; v, beside the mux in the SIB's
    own segment, doesn't."""
    chain = (
        SibNode("sib_p", None, nested=(
            ScanMuxNode("mux_a", select_width=2, arms=(
                ScanArm(values=(1,), nested=(_write("w", 2), _sib("q", 1))),
                ScanArm(values=(2,), instrument=_read("m2", 1)),
            )),
            _write("v", 2),
        )),
    )
    reg, graph, _opened = _opened_register(chain, {"mux_a": 1})
    state = _always_on(graph.chain, reg._slots)[name]
    _round_to(reg, graph, {"mux_a": 1}, target=name, payload=0b10)  # sib_p closes
    assert state.inst_po == (_bits(0b10, 2) if commits else [0, 0])


# --- shift_unselected: SAMPLE/PRELOAD in a TAP inserted with ijtag_access_opcode=None ---------


def _state(obj):
    """Every flip-flop and latch of the model's slot states, recursively, to compare."""
    if isinstance(obj, list):
        return [_state(item) for item in obj]
    if type(obj).__module__ == SibNetworkRegister.__module__:
        return {name: _state(getattr(obj, name)) for name in type(obj).__slots__}
    return obj


@pytest.mark.parametrize("sib_open", [True, False], ids=["sib_open", "sib_closed"])
def test_shift_unselected_shifts_the_trailing_run_from_the_frozen_sib_before_it(sib_open):
    """After sib_a, the run t1, t2 is all that moves: TDO shows t2's capture (0b011) and
    t1's (0b01), last bit first, then sib_a's frozen sib_shift_ff on every cycle, never tdi
    (fed its complement). Each cycle's bit is the tail before it. head, sib_a and sib_a's
    instrument don't move."""
    chain = (
        _read("head", 2, 0b10), _sib("a", 2, 0b10), _read("t1", 2, 0b01), _read("t2", 3, 0b011),
    )
    reg, _graph, _opened = _opened_register(chain, {"sib_a": 1} if sib_open else {})
    frozen = 1 if sib_open else 0
    reg.capture_unselected()
    before = _state(reg._slots[:2])
    tdo = []
    for _ in range(5 + 3):
        tail = reg.tail()
        tdo.append(reg.shift_unselected(1 - frozen))
        assert tdo[-1] == tail
    assert tdo == [0, 1, 1] + [0, 1] + [frozen] * 3
    assert _state(reg._slots[:2]) == before


@pytest.mark.parametrize("value", [1, 2])
def test_shift_unselected_feeds_the_trailing_run_from_a_frozen_muxs_select_bit_0(value):
    """After a selected mux the run's first cell is fed by the mux's so, bit 0 of its select
    register: 1 for value 1 (0b01), 0 for value 2 (0b10). The register's other bit and tdi
    (fed bit 0's complement) are the complement, so the stream shows which one feeds it. The
    mux and its arm don't move."""
    chain = (
        ScanMuxNode("mux_a", select_width=2, arms=(
            ScanArm(values=(1,), instrument=_read("m1", 3, 0b011)),
            ScanArm(values=(2,), instrument=_read("m2", 2, 0b10)),
        )),
        _read("t", 3, 0b011),
    )
    reg, _graph, _opened = _opened_register(chain, {"mux_a": value})
    reg.capture_unselected()
    before = _state(reg._slots[0])
    bit0 = value & 1
    assert [reg.shift_unselected(1 - bit0) for _ in range(3 + 3)] == [0, 1, 1] + [bit0] * 3
    assert _state(reg._slots[0]) == before


def test_shift_unselected_shifts_an_all_always_on_chain_from_tdi():
    """With no SIB or mux the whole chain is the trailing run, a plain shift register from
    TDI: TDO shows q's last commit (0b110) and p's capture (0b01), last bit first, then tdi
    five cycles late. Nothing commits."""
    graph = PhysicalGraph(chain=(_read("p", 2, 0b01), _write("q", 3)))
    reg = SibNetworkRegister(graph)
    reg.reset()
    _round_to(reg, graph, {}, target="q", payload=0b110)
    reg.capture_unselected()
    pattern = [1, 0, 0, 1, 1, 0, 1]
    assert [reg.shift_unselected(bit) for bit in pattern] == [1, 1, 0] + [0, 1] + pattern[:2]
    assert _always_on(graph.chain, reg._slots)["q"].inst_po == [0, 1, 1]


# (chain, what to open): the last top-level slot is a SIB or a mux.
_NO_TRAILING_RUN = {
    "sib_at_the_end": ((_read("head", 2, 0b01), _sib("a", 1, 1)), {"sib_a": 1}),
    "always_on_inside_the_last_sib": (
        (SibNode("sib_h", None, nested=(_sib("x", 1), _read("aon", 2, 0b10))),),
        {"sib_h": 1},
    ),
    "always_on_inside_the_last_mux": (
        (
            _read("head", 2, 0b01),
            ScanMuxNode("mux_a", select_width=2, arms=(
                ScanArm(values=(1,), instrument=_read("m1", 1)),
                ScanArm(values=(2,), nested=(_read("in_arm", 2, 0b10), _sib("q", 1))),
            )),
        ),
        {"mux_a": 2},
    ),
}


@pytest.mark.parametrize("shape", list(_NO_TRAILING_RUN))
def test_shift_unselected_without_a_trailing_run_moves_nothing_and_shows_the_tail(shape):
    """The last top-level slot's frozen so is TDO: every cycle shows tail() (1 after an open
    SIB, 0 after a mux on value 2), whatever tdi is, and no cell moves, the always-on ones
    before it or inside it included."""
    chain, target = _NO_TRAILING_RUN[shape]
    reg, _graph, _opened = _opened_register(chain, target)
    reg.capture_unselected()
    before = _state(reg._slots)
    tail = reg.tail()
    assert tail == (0 if shape == "always_on_inside_the_last_mux" else 1)
    assert [reg.shift_unselected(bit) for bit in (0, 1, 1, 0, 1)] == [tail] * 5
    assert _state(reg._slots) == before
