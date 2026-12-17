"""Pure-Python tests for static SIB bit-layout arithmetic (implementation_plan.md §7 Stage 5,
§3.3). No Yosys/RTL involved -- synthetic PhysicalGraph objects only, mirroring
test_sib_retarget.py's style.
"""

from __future__ import annotations

import copy
import random

import pytest

from warptap.icl_model import (
    InstrumentDirection,
    InstrumentNode,
    PhysicalGraph,
    ScanArm,
    ScanMuxNode,
    SibNode,
    iter_instruments,
)
from warptap.sib_layout import compose_bits, layout_bit_length
from warptap.sib_model import SibNetworkRegister


def _instrument(name: str, width: int, capture_value: int = 0) -> InstrumentNode:
    return InstrumentNode(name=name, width=width, capture_value=capture_value)


def _leaf_arm(value: int, name: str, width: int) -> ScanArm:
    return ScanArm(values=(value,), instrument=_instrument(name, width))


def test_all_closed_length_is_one_bit_per_sib():
    graph = PhysicalGraph(chain=(
        SibNode("sib_a", _instrument("a", width=3)),
        SibNode("sib_b", _instrument("b", width=5)),
        SibNode("sib_c", _instrument("c", width=1)),
    ))
    assert layout_bit_length(graph, frozenset()) == 3


def test_one_open_sib_adds_its_instrument_width():
    graph = PhysicalGraph(chain=(
        SibNode("sib_a", _instrument("a", width=3)),
        SibNode("sib_b", _instrument("b", width=5)),
    ))
    assert layout_bit_length(graph, frozenset({"sib_b"})) == 1 + (5 + 1)  # sib_a closed, sib_b open


def test_every_open_sib_contributes_independently():
    graph = PhysicalGraph(chain=(
        SibNode("sib_a", _instrument("a", width=3)),
        SibNode("sib_b", _instrument("b", width=5)),
    ))
    assert layout_bit_length(graph, frozenset({"sib_a", "sib_b"})) == (3 + 1) + (5 + 1)


def test_open_sib_name_not_in_graph_raises_no_error_and_has_no_effect():
    graph = PhysicalGraph(chain=(SibNode("sib_a", _instrument("a", width=3)),))
    assert layout_bit_length(graph, frozenset({"nonexistent"})) == 1


def test_layout_bit_length_matches_dtm2012_worked_example():
    """Zadegan, Ingelsson, Larsson, Carlsson, 'Reusing and Retargeting On-Chip Instrument
    Access Procedures in IEEE P1687', DTM 2012 -- SIB1 gates a 4-bit TDR1, SIB2 is a plain
    sibling. Phase 1 (nothing open yet) = 2 bits (SIB1 + SIB2, both closed). Phase 2 (SIB1
    open) = 6 bits (4-bit TDR1 + SIB1's own select bit + SIB2's still-closed sibling bit) --
    the single most concretely externally-verified number found in this stage's research."""
    graph = PhysicalGraph(chain=(
        SibNode("SIB1", _instrument("TDR1", width=4)),
        SibNode("SIB2", _instrument("Other", width=1)),
    ))
    assert layout_bit_length(graph, frozenset()) == 2
    assert layout_bit_length(graph, frozenset({"SIB1"})) == 6


def test_compose_bits_matches_dtm2012_worked_example_structure():
    graph = PhysicalGraph(chain=(
        SibNode("SIB1", _instrument("TDR1", width=4)),
        SibNode("SIB2", _instrument("Other", width=1)),
    ))
    # Phase 1: nothing physically open yet; SIB1 about to be asserted, SIB2 stays deasserted.
    phase1 = compose_bits(graph, frozenset(), frozenset({"SIB1"}), target_sib=None, payload_value=0)
    assert phase1 == [1, 0]

    # Phase 2: SIB1 now physically open; en=1 (bit 0 of TDR1) shifted in as the real payload.
    phase2 = compose_bits(
        graph, frozenset({"SIB1"}), frozenset({"SIB1"}), target_sib="SIB1", payload_value=0b0001
    )
    assert phase2 == [1, 0, 0, 0, 1, 0]
    assert len(phase2) == layout_bit_length(graph, frozenset({"SIB1"}))


def test_compose_bits_closed_slot_contributes_only_its_select_bit():
    graph = PhysicalGraph(chain=(SibNode("sib_a", _instrument("a", width=4)),))
    bits = compose_bits(graph, frozenset(), frozenset(), target_sib=None, payload_value=0xF)
    assert bits == [0]  # closed: no content bits reach the chain at all, payload ignored


def test_compose_bits_open_non_target_slot_gets_dont_care_zero_content():
    graph = PhysicalGraph(chain=(
        SibNode("sib_a", _instrument("a", width=2)),
        SibNode("sib_b", _instrument("b", width=2)),
    ))
    # sib_a physically open (garbage content expected) but sib_b is the real target; sib_b
    # itself is closed here (not in open_now/open_after), contributing just its own bit.
    bits = compose_bits(
        graph, frozenset({"sib_a"}), frozenset({"sib_a"}), target_sib="sib_b", payload_value=0
    )
    assert bits == [0, 0, 1, 0]  # sib_a: 2 don't-care zero bits + its own select (asserted); sib_b: closed


def test_compose_bits_select_value_follows_open_after_not_open_now():
    """The core phase-1 property: a slot physically open right now (per open_now) but NOT
    desired open after this shift (per open_after) gets its select bit driven to 0, closing
    it -- even though its instrument content is still physically present and gets shifted
    through as don't-care garbage."""
    graph = PhysicalGraph(chain=(SibNode("sib_a", _instrument("a", width=3)),))
    bits = compose_bits(
        graph, frozenset({"sib_a"}), frozenset(), target_sib=None, payload_value=0
    )
    assert bits == [0, 0, 0, 0]  # 3 garbage content bits + select bit driven to 0 (closing it)


def test_compose_bits_can_open_a_sib_not_previously_physically_present():
    """The other core phase-1 property: a slot NOT physically open right now but desired
    open after this shift gets its select bit driven to 1 -- with zero content bits, since
    there's nothing physically in the chain there yet to shift through."""
    graph = PhysicalGraph(chain=(SibNode("sib_a", _instrument("a", width=3)),))
    bits = compose_bits(
        graph, frozenset(), frozenset({"sib_a"}), target_sib=None, payload_value=0
    )
    assert bits == [1]  # no content bits (not physically open yet), select bit asserted


def test_instrumentless_open_sib_raises_not_a_bare_crash():
    graph = PhysicalGraph(chain=(SibNode("sib_a", instrument=None),))
    with pytest.raises(NotImplementedError, match="sib_a"):
        layout_bit_length(graph, frozenset({"sib_a"}))
    with pytest.raises(NotImplementedError, match="sib_a"):
        compose_bits(graph, frozenset({"sib_a"}), frozenset({"sib_a"}))


def test_instrumentless_closed_sib_is_fine():
    """A closed SIB never touches its own instrument at all -- instrument=None must not
    raise as long as it's never opened."""
    graph = PhysicalGraph(chain=(SibNode("sib_a", instrument=None),))
    assert layout_bit_length(graph, frozenset()) == 1
    assert compose_bits(graph, frozenset(), frozenset()) == [0]


def _nested_graph() -> PhysicalGraph:
    inner = SibNode("sib_inner", _instrument("deep", width=3))
    outer = SibNode("sib_outer", instrument=None, nested=(inner,))
    return PhysicalGraph(chain=(outer,))


def test_closed_hierarchy_sib_contributes_only_its_own_bit():
    """Regardless of how much is nested inside, a closed hierarchy SIB is exactly as cheap
    as a closed leaf -- its nested content isn't part of the live chain at all."""
    assert layout_bit_length(_nested_graph(), frozenset()) == 1


def test_open_hierarchy_but_still_closed_nested_child():
    """Opening the hierarchy SIB alone (its own nested child still closed) exposes the
    child's own closed-bypass bit, plus the hierarchy SIB's own select bit -- matching the
    real RTL/cross-sim spike's own finding that a single round can only open one previously-
    closed level."""
    graph = _nested_graph()
    assert layout_bit_length(graph, frozenset({"sib_outer"})) == 1 + 1


def test_open_hierarchy_and_open_nested_child():
    graph = _nested_graph()
    opened = frozenset({"sib_outer", "sib_inner"})
    assert layout_bit_length(graph, opened) == (3 + 1) + 1  # deep's width + its own + outer's own


def test_compose_bits_closed_hierarchy_contributes_only_its_select_bit():
    graph = _nested_graph()
    bits = compose_bits(graph, frozenset(), frozenset(), target_sib=None, payload_value=0)
    assert bits == [0]


def test_compose_bits_open_hierarchy_recurses_into_nested_chain():
    """target_sib names the leaf SIB directly -- the recursive walk matches it at whatever
    depth it actually occurs, exactly as compose_bits already does for a flat chain, with
    the hierarchy SIB's own select bit appended after its nested chain's own bits."""
    graph = _nested_graph()
    opened = frozenset({"sib_outer", "sib_inner"})
    bits = compose_bits(graph, opened, opened, target_sib="sib_inner", payload_value=0b101)
    # inner: 3 payload content bits (LSB first) + inner's own select bit, then outer's own.
    assert bits == [1, 0, 1, 1, 1]


def _mux_graph() -> PhysicalGraph:
    """A 2-arm mux with a wider-than-strictly-needed select field (2 bits for 2 arms, values
    1 and 2 -- 0 and 3 are both implicit bypass), each arm a differently-sized leaf
    instrument, so arm1 vs arm2 content width is directly observable in the numbers."""
    mux = ScanMuxNode(
        "mux_a", select_width=2,
        arms=(_leaf_arm(1, "arm1_instr", width=3), _leaf_arm(2, "arm2_instr", width=2)),
    )
    return PhysicalGraph(chain=(mux,))


def test_bypassing_mux_contributes_only_its_select_width():
    graph = _mux_graph()
    assert layout_bit_length(graph, {}) == 2


def test_matched_mux_adds_the_matched_arms_own_width():
    graph = _mux_graph()
    assert layout_bit_length(graph, {"mux_a": 1}) == 2 + 3  # arm1
    assert layout_bit_length(graph, {"mux_a": 2}) == 2 + 2  # arm2


def test_a_value_matching_no_declared_arm_is_bypass_even_if_nonzero():
    """The direct generalization of a closed SibNode's own unmatched state: value 3 fits in
    this mux's 2-bit select field but isn't any declared arm's value, so it's bypass exactly
    like 0 would be -- not an error, not arm1, not arm2."""
    graph = _mux_graph()
    assert layout_bit_length(graph, {"mux_a": 3}) == 2


def test_compose_bits_bypassing_mux_has_no_content_only_select_field():
    """Phase-1-shaped: nothing physically open yet, targeting arm1 (value 1) after this
    shift. Select field is MSB first in position order: value 1 = 0b01 -> [0, 1]."""
    graph = _mux_graph()
    bits = compose_bits(graph, {}, {"mux_a": 1}, target_sib=None, payload_value=0)
    assert bits == [0, 1]
    assert len(bits) == layout_bit_length(graph, {})


def test_compose_bits_matched_mux_target_gets_real_payload():
    graph = _mux_graph()
    bits = compose_bits(
        graph, {"mux_a": 1}, {"mux_a": 1}, target_sib="mux_a", payload_value=0b101
    )
    # arm1: 3 payload content bits (LSB first) + select field (value 1 = 0b01, MSB first).
    assert bits == [1, 0, 1, 0, 1]
    assert len(bits) == layout_bit_length(graph, {"mux_a": 1})


def test_compose_bits_closing_an_open_arm_still_carries_its_content_as_dont_care():
    """Matches sib_layout's own documented finding from the RTL spike: closing (or
    switching) still carries the CURRENTLY matched arm's own content width as dummy cycles."""
    graph = _mux_graph()
    bits = compose_bits(graph, {"mux_a": 1}, {}, target_sib=None, payload_value=0xFF)
    # arm1's 3 content bits are don't-care zero (not the target), select field = 0 (bypass).
    assert bits == [0, 0, 0, 0, 0]
    assert len(bits) == layout_bit_length(graph, {"mux_a": 1})


def test_compose_bits_switching_arms_directly_carries_the_old_arms_content_not_the_new_arms():
    """The single most novel case this whole feature exists for: switching from arm1 to arm2
    in one round. Content bits are still arm1's own width (3), not arm2's (2) -- the
    currently-matched arm's content, never the target arm's -- while the select field encodes
    the NEW target (value 2 = 0b10, MSB first -> [1, 0])."""
    graph = _mux_graph()
    bits = compose_bits(graph, {"mux_a": 1}, {"mux_a": 2}, target_sib=None, payload_value=0)
    assert bits == [0, 0, 0, 1, 0]
    assert len(bits) == layout_bit_length(graph, {"mux_a": 1})  # arm1's width, not arm2's


def test_select_field_bit_order_is_msb_first_not_lsb_first():
    """A 3-bit select field with a non-palindromic value (6 = 0b110) makes the two possible
    orders unambiguous: MSB-first gives [1, 1, 0]; LSB-first would give [0, 1, 1]."""
    mux = ScanMuxNode(
        "mux_a", select_width=3,
        arms=(_leaf_arm(6, "a", width=1), _leaf_arm(7, "b", width=1)),
    )
    graph = PhysicalGraph(chain=(mux,))
    bits = compose_bits(graph, {}, {"mux_a": 6}, target_sib=None, payload_value=0)
    assert bits == [1, 1, 0]


def test_scan_mux_with_a_nested_arm_recurses_like_a_hierarchy_sib():
    """A mux arm can itself be a hierarchy slot -- matching arm0 alone doesn't cascade into
    ALSO opening sib_inner (it needs its own separate entry in the open-map/its own round),
    exactly mirroring test_open_hierarchy_but_still_closed_nested_child's own finding for a
    plain hierarchy SibNode."""
    inner = SibNode("sib_inner", _instrument("deep", width=3))
    mux = ScanMuxNode(
        "mux_a", select_width=1,
        arms=(ScanArm(values=(0,), nested=(inner,)), _leaf_arm(1, "b", width=1)),
    )
    graph = PhysicalGraph(chain=(mux,))
    assert layout_bit_length(graph, {"mux_a": 0}) == 1 + 1  # arm0 matched, sib_inner still closed
    assert layout_bit_length(graph, {}) == 1 + 1  # the same: a mux not named is at value 0
    opened = {"mux_a": 0, "sib_inner": 1}
    assert layout_bit_length(graph, opened) == 1 + (3 + 1)  # sib_inner open too: its full width
    bits = compose_bits(graph, opened, opened, target_sib="sib_inner", payload_value=0b110)
    # sib_inner: 3 payload bits (LSB first) + its own select bit (1), then mux_a's own
    # select field (1 bit, value 0).
    assert bits == [0, 1, 1, 1, 0]


def test_sib_nesting_a_scan_mux_recurses_the_other_direction():
    """The reverse composition -- a SibNode's own nested chain holding a ScanMuxNode -- uses
    the exact same recursive _walk, just entered from the SibNode branch instead."""
    mux = ScanMuxNode("mux_inner", select_width=1, arms=(_leaf_arm(0, "a", width=2), _leaf_arm(1, "b", width=1)))
    outer = SibNode("sib_outer", instrument=None, nested=(mux,))
    graph = PhysicalGraph(chain=(outer,))
    assert layout_bit_length(graph, frozenset()) == 1  # sib_outer closed: mux never reached
    opened = {"sib_outer": 1, "mux_inner": 0}
    assert layout_bit_length(graph, opened) == (2 + 1) + 1  # arm0's width + mux's select + outer's own


def test_scan_mux_arm_without_instrument_or_nested_raises():
    mux = ScanMuxNode(
        "mux_a", select_width=1,
        arms=(ScanArm(values=(0,)), _leaf_arm(1, "b", width=1)),
    )
    graph = PhysicalGraph(chain=(mux,))
    with pytest.raises(NotImplementedError, match="mux_a"):
        layout_bit_length(graph, {"mux_a": 0})
    with pytest.raises(NotImplementedError, match="mux_a"):
        compose_bits(graph, {"mux_a": 0}, {"mux_a": 0})


# --- always-on instruments: in the path whenever their segment is, no select bit ------------


def test_top_level_always_on_contributes_its_width_in_every_configuration():
    graph = PhysicalGraph(chain=(_instrument("aon", width=3), SibNode("sib_a", _instrument("a", width=2))))
    assert layout_bit_length(graph, frozenset()) == 3 + 1
    assert layout_bit_length(graph, frozenset({"sib_a"})) == 3 + (2 + 1)


def test_compose_bits_top_level_always_on_target_gets_the_payload_and_no_select_bit():
    graph = PhysicalGraph(chain=(_instrument("aon", width=3),))
    bits = compose_bits(graph, frozenset(), frozenset(), target_instrument="aon", payload_value=0b110)
    assert bits == [0, 1, 1]  # LSB first, nearest TDI
    assert len(bits) == layout_bit_length(graph, frozenset())


def test_top_level_always_on_slots_around_a_sib():
    graph = PhysicalGraph(chain=(
        _instrument("head", width=2),
        SibNode("sib_a", _instrument("a", width=3)),
        _instrument("tail", width=1),
    ))
    assert layout_bit_length(graph, frozenset()) == 2 + 1 + 1
    assert layout_bit_length(graph, frozenset({"sib_a"})) == 2 + (3 + 1) + 1
    # head: 2 zero bits; sib_a closed now, opened by this round; tail: the payload.
    bits = compose_bits(graph, frozenset(), {"sib_a": 1}, target_instrument="tail", payload_value=1)
    assert bits == [0, 0, 1, 1]


def test_always_on_registers_in_series_behind_a_sib_count_only_while_it_is_open():
    graph = PhysicalGraph(chain=(
        SibNode("sib_h", None, nested=(_instrument("first", width=2), _instrument("second", width=3))),
    ))
    assert layout_bit_length(graph, frozenset()) == 1
    assert layout_bit_length(graph, frozenset({"sib_h"})) == 2 + 3 + 1
    opened = {"sib_h": 1}
    bits = compose_bits(graph, opened, opened, target_instrument="second", payload_value=0b011)
    # first: 2 zero bits; second: 3 payload bits, LSB first; then sib_h's own bit.
    assert bits == [0, 0, 1, 1, 0, 1]
    # Closed now: no content in the path, only sib_h's bit (opening it).
    assert compose_bits(graph, frozenset(), opened, target_instrument="second", payload_value=0b011) == [1]


def test_always_on_beside_sibs_in_a_segment():
    graph = PhysicalGraph(chain=(
        SibNode("sib_h", None, nested=(
            SibNode("sib_x", _instrument("x", width=2)),
            _instrument("aon", width=3),
            SibNode("sib_y", _instrument("y", width=1)),
        )),
    ))
    assert layout_bit_length(graph, {"sib_h": 1}) == 1 + 3 + 1 + 1
    opened = {"sib_h": 1, "sib_x": 1}
    assert layout_bit_length(graph, opened) == (2 + 1) + 3 + 1 + 1
    bits = compose_bits(graph, opened, opened, target_instrument="aon", payload_value=0b101)
    # sib_x: 2 zero bits and its bit; aon: the payload; sib_y: closed; sib_h's bit.
    assert bits == [0, 0, 1, 1, 0, 1, 0, 1]
    assert len(bits) == layout_bit_length(graph, opened)


def _mux_with_always_on_arms() -> PhysicalGraph:
    mux = ScanMuxNode("mux_a", select_width=2, arms=(
        ScanArm(values=(1,), nested=(_instrument("p", width=2), SibNode("sib_q", _instrument("q", width=1)))),
        ScanArm(values=(2,), nested=(_instrument("r", width=1), _instrument("s", width=2))),
    ))
    return PhysicalGraph(chain=(mux,))


def test_always_on_in_a_mux_arm_counts_only_while_the_arm_is_matched():
    graph = _mux_with_always_on_arms()
    assert layout_bit_length(graph, {}) == 2
    assert layout_bit_length(graph, {"mux_a": 1}) == 2 + 1 + 2  # p, sib_q closed, select
    assert layout_bit_length(graph, {"mux_a": 2}) == 1 + 2 + 2  # r, s, select
    bits = compose_bits(graph, {"mux_a": 2}, {"mux_a": 2}, target_instrument="s", payload_value=0b10)
    # r: 1 zero bit; s: the payload, LSB first; select field 2 = 0b10, MSB first.
    assert bits == [0, 0, 1, 1, 0]
    assert len(bits) == layout_bit_length(graph, {"mux_a": 2})


def test_target_instrument_places_the_payload_where_target_sib_does():
    graph = PhysicalGraph(chain=(
        SibNode("sib_a", _instrument("a", width=3)),
        ScanMuxNode("mux_m", select_width=2, arms=(_leaf_arm(1, "m1", width=2), _leaf_arm(2, "m2", width=3))),
    ))
    opened = {"sib_a": 1, "mux_m": 2}
    for sib, instrument in (("sib_a", "a"), ("mux_m", "m2")):
        by_instrument = compose_bits(graph, opened, opened, target_instrument=instrument, payload_value=0b101)
        assert by_instrument == compose_bits(graph, opened, opened, target_sib=sib, payload_value=0b101)
        assert by_instrument != compose_bits(graph, opened, opened)


def test_target_sib_and_target_instrument_together_raise():
    graph = PhysicalGraph(chain=(SibNode("sib_a", _instrument("a", width=1)),))
    with pytest.raises(ValueError, match="target_sib"):
        compose_bits(graph, {"sib_a": 1}, {"sib_a": 1}, target_sib="sib_a", target_instrument="a")


@pytest.mark.parametrize("target", [{"target_sib": "sib_a"}, {"target_instrument": "a"}])
def test_payloads_beside_another_target_raises(target):
    graph = PhysicalGraph(chain=(SibNode("sib_a", _instrument("a", width=1)),))
    with pytest.raises(ValueError, match="payloads"):
        compose_bits(graph, {"sib_a": 1}, {"sib_a": 1}, payloads={"a": 1}, **target)


def test_payloads_puts_each_targets_value_in_its_own_bits():
    """A SIB-gated target, an always-on one, one whose SIB is closed (nothing to put) and a name
    in no slot; one entry is target_instrument with that payload."""
    graph = PhysicalGraph(chain=(
        SibNode("sib_a", _instrument("a", width=3)),
        _instrument("b", width=2),
        SibNode("sib_c", _instrument("c", width=2)),
    ))
    opened = {"sib_a": 1}
    values = {"a": 0b011, "b": 0b10, "c": 0b11, "ghost": 1}
    assert compose_bits(graph, opened, opened, payloads=values) == [1, 1, 0, 1, 0, 1, 0]
    assert compose_bits(graph, opened, opened, payloads={"b": 0b01}) == compose_bits(
        graph, opened, opened, target_instrument="b", payload_value=0b01
    )


# --- held: a WRITE register's committed value, where this round's Update-DR commits it -------


def _write(name: str, width: int) -> InstrumentNode:
    return InstrumentNode(
        name=name, width=width, capture_value=0, direction=InstrumentDirection.WRITE
    )


def test_held_value_fills_a_top_level_always_on_write_register_in_every_round():
    """No SIB protects a top-level always-on WRITE register: its cells commit on every
    Update-DR of a network scan, so every round re-asserts its held value."""
    graph = PhysicalGraph(chain=(_write("ctrl", width=3), SibNode("sib_a", _instrument("a", width=2))))
    held = {"ctrl": 0b101}
    assert compose_bits(graph, frozenset(), {"sib_a": 1}, held=held) == [1, 0, 1, 1]
    opened = {"sib_a": 1}
    assert compose_bits(
        graph, opened, opened, target_instrument="a", payload_value=0b11, held=held
    ) == [1, 0, 1, 1, 1, 1]
    assert compose_bits(graph, opened, frozenset(), held=held) == [1, 0, 1, 0, 0, 0]


def test_held_value_fills_a_sib_gated_write_leaf_only_while_its_sib_stays_open():
    graph = PhysicalGraph(chain=(
        SibNode("sib_w", _write("w", width=2)),
        SibNode("sib_r", _instrument("r", width=1)),
    ))
    held = {"w": 0b10}
    # sib_w stays open while sib_r opens: w's cells commit, so they get w's held value.
    assert compose_bits(graph, {"sib_w": 1}, {"sib_w": 1, "sib_r": 1}, held=held) == [0, 1, 1, 1]
    # sib_w closes this round: its gate is off at Update-DR, so the 0 fill stays.
    assert compose_bits(graph, {"sib_w": 1}, {"sib_r": 1}, held=held) == [0, 0, 0, 1]
    # sib_w closed now: its content is not in the path.
    assert compose_bits(graph, frozenset(), {"sib_w": 1}, held=held) == [1, 0]


def test_held_values_skip_read_instruments_and_the_target():
    graph = PhysicalGraph(chain=(
        SibNode("sib_w", _write("w", width=2)),
        SibNode("sib_r", _instrument("r", width=2)),
    ))
    opened = {"sib_w": 1, "sib_r": 1}
    held = {"w": 0b11, "r": 0b11, "not_in_graph": 1}
    # r is READ, so its entry is ignored; w is the target, so the payload wins.
    assert compose_bits(
        graph, opened, opened, target_instrument="w", payload_value=0b01, held=held
    ) == [1, 0, 1, 0, 0, 1]


def test_held_value_fills_an_always_on_write_register_behind_a_sib_only_while_it_stays_open():
    graph = PhysicalGraph(chain=(
        SibNode("sib_h", None, nested=(_write("ctl", width=2), SibNode("sib_x", _instrument("x", width=1)))),
    ))
    held = {"ctl": 0b01}
    # sib_h stays open while sib_x opens: ctl commits, so it gets its held value.
    assert compose_bits(graph, {"sib_h": 1}, {"sib_h": 1, "sib_x": 1}, held=held) == [1, 0, 1, 1]
    # sib_h closes: the 0 fill stays.
    assert compose_bits(graph, {"sib_h": 1}, frozenset(), held=held) == [0, 0, 0, 0]


def test_held_follows_the_immediate_container_not_the_outer_sib():
    """The commit gate of content directly in SIB S is S's own nested_select (S open before
    and after the edge); the select an outer SIB feeds S is its old state, so the outer SIB
    closing in the same round doesn't stop the commit."""
    graph = PhysicalGraph(chain=(
        SibNode("sib_p", None, nested=(SibNode("sib_s", _write("w", width=2)),)),
    ))
    held = {"w": 0b11}
    opened = {"sib_p": 1, "sib_s": 1}
    # sib_p closes while sib_s's bit stays 1: w's cells still commit.
    assert compose_bits(graph, opened, {"sib_s": 1}, held=held) == [1, 1, 1, 0]
    # sib_s closes while sib_p stays open: they don't.
    assert compose_bits(graph, opened, {"sib_p": 1}, held=held) == [0, 0, 0, 1]


def test_held_value_fills_arm_content_only_while_the_arm_stays_selected():
    mux = ScanMuxNode("mux_a", select_width=2, arms=(
        ScanArm(values=(1,), instrument=_write("leaf_w", width=2)),
        ScanArm(values=(2,), nested=(_write("aon_w", width=1), _instrument("aon_r", width=1))),
    ))
    graph = PhysicalGraph(chain=(mux,))
    held = {"leaf_w": 0b10, "aon_w": 1}
    # Arm 1 stays selected: leaf_w commits, so it gets its held value.
    assert compose_bits(graph, {"mux_a": 1}, {"mux_a": 1}, held=held) == [0, 1, 0, 1]
    # Switching to arm 2: arm 1's gate is off at Update-DR, so the 0 fill stays.
    assert compose_bits(graph, {"mux_a": 1}, {"mux_a": 2}, held=held) == [0, 0, 1, 0]
    # Arm 2 stays selected: the always-on WRITE register in it gets its held value.
    assert compose_bits(graph, {"mux_a": 2}, {"mux_a": 2}, held=held) == [1, 0, 1, 0]
    # Bypass after this round (no entry: select value 0, no arm): the 0 fill stays.
    assert compose_bits(graph, {"mux_a": 2}, {}, held=held) == [0, 0, 0, 0]


def test_held_arm_rule_uses_the_select_value_this_round_shifts_in():
    """A mux missing from open_after gets select value 0 shifted in, so an arm claiming value
    0 stays selected and its WRITE content commits."""
    mux = ScanMuxNode("mux_a", select_width=1, arms=(
        ScanArm(values=(0,), instrument=_write("w0", width=1)),
        _leaf_arm(1, "r1", width=1),
    ))
    graph = PhysicalGraph(chain=(mux,))
    assert compose_bits(graph, {"mux_a": 0}, {}, held={"w0": 1}) == [1, 0]
    assert compose_bits(graph, {"mux_a": 0}, {"mux_a": 1}, held={"w0": 1}) == [0, 1]


def _slots(chain):
    for slot in chain:
        if isinstance(slot, ScanMuxNode):
            yield slot
            for arm in slot.arms:
                yield from _slots(arm.nested)
        elif isinstance(slot, SibNode):
            yield slot
            yield from _slots(slot.nested)


def _every_open(graph: PhysicalGraph, arm_index: int) -> dict:
    """Every SIB open, every mux on its ``arm_index``-th arm (the last arm if it has fewer)."""
    opened = {}
    for slot in _slots(graph.chain):
        if isinstance(slot, ScanMuxNode):
            opened[slot.mux_name] = slot.arms[min(arm_index, len(slot.arms) - 1)].values[0]
        else:
            opened[slot.sib_name] = 1
    return opened


def test_held_changes_nothing_without_write_instruments_or_when_empty():
    """Every READ-only graph in this file, every pairing of nothing open, everything open on
    the first arms and everything open on the second arms: an empty held, and a held naming
    every instrument, give exactly the bits of no held at all."""
    graphs = [
        PhysicalGraph(chain=(SibNode("sib_a", _instrument("a", width=3)), SibNode("sib_b", _instrument("b", width=5)))),
        _nested_graph(),
        _mux_graph(),
        PhysicalGraph(chain=(ScanMuxNode("mux_a", select_width=1, arms=(
            ScanArm(values=(0,), nested=(SibNode("sib_inner", _instrument("deep", width=3)),)),
            _leaf_arm(1, "b", width=1),
        )),)),
        PhysicalGraph(chain=(SibNode("sib_outer", instrument=None, nested=(ScanMuxNode(
            "mux_inner", select_width=1, arms=(_leaf_arm(0, "a", width=2), _leaf_arm(1, "b", width=1)),
        ),)),)),
    ]
    for graph in graphs:
        every = {ins.name: (1 << 16) - 1 for ins in iter_instruments(graph.chain)}
        opens = [{}, _every_open(graph, 0), _every_open(graph, 1)]
        for open_now in opens:
            for open_after in opens:
                plain = compose_bits(graph, open_now, open_after)
                assert compose_bits(graph, open_now, open_after, held={}) == plain
                assert compose_bits(graph, open_now, open_after, held=every) == plain


# The held rule against the Python model, whose WRITE commits mirror sib_cell.v's
# nested_select and scan_mux_cell.v's arm_select: SIB-gated and arm-gated leaves, and
# always-on registers at the top level, in a SIB's segment and in an arm's nested chain, with
# slots after the mux on the TDO side.


def _model_open_map(chain, states) -> dict:
    """The model's select state as an open map: every SIB whose po is set, every mux's value."""
    opened = {}
    for node, state in zip(chain, states):
        if isinstance(node, InstrumentNode):  # always on: no select state
            continue
        if isinstance(node, ScanMuxNode):
            opened[node.mux_name] = sum(b << k for k, b in enumerate(state.po))
            for arm, arm_state in zip(node.arms, state.arms):
                if arm.nested:
                    opened.update(_model_open_map(arm.nested, arm_state.children))
        else:
            if state.sib_po:
                opened[node.sib_name] = 1
            if node.nested:
                opened.update(_model_open_map(node.nested, state.children))
    return opened


def _model_committed(chain, states) -> dict:
    """Each WRITE register's committed value in the model: SIB-gated and arm-gated leaves and
    always-on registers."""
    values = {}
    for node, state in zip(chain, states):
        if isinstance(node, InstrumentNode):
            if node.direction is InstrumentDirection.WRITE:
                values[node.name] = sum(b << k for k, b in enumerate(state.inst_po))
            continue
        if isinstance(node, ScanMuxNode):
            owners = list(zip(node.arms, state.arms))
        else:
            owners = [(node, state)]
        for owner, owner_state in owners:
            if owner.nested:
                values.update(_model_committed(owner.nested, owner_state.children))
            elif owner.instrument.direction is InstrumentDirection.WRITE:
                values[owner.instrument.name] = sum(
                    b << k for k, b in enumerate(owner_state.inst_po)
                )
    return values


def _model_round(model: SibNetworkRegister, bits: list) -> None:
    """One DR scan of ``bits`` (position order: index 0 nearest TDI, so it is fed last)."""
    model.capture()
    for bit in reversed(bits):
        model.shift(bit)
    model.update()


def test_held_values_land_exactly_where_the_models_write_gates_commit():
    """A seeded random walk of rounds, each composed from the model's own select state with
    held set to the model's committed values and a random target: no non-target WRITE
    register ever changes, and wherever a held value lands, a different held value there is
    what the register commits. So held is applied exactly where the model commits."""
    graph = PhysicalGraph(chain=(
        SibNode("sib_w", _write("w_top", width=2)),
        ScanMuxNode("mux_m", select_width=2, arms=(
            ScanArm(values=(1,), instrument=_write("w_arm", width=2)),
            ScanArm(values=(2,), instrument=_instrument("r_arm", width=1)),
            ScanArm(values=(3,), nested=(
                _write("a_arm", width=2),
                SibNode("sib_q", _write("w_q", width=1)),
            )),
        )),
        _write("a_top", width=2),
        SibNode("sib_h", None, nested=(
            SibNode("sib_x", _write("w_deep", width=3)),
            _write("a_seg", width=3),
            SibNode("sib_r", _instrument("r", width=1)),
        )),
    ))
    widths = {"w_top": 2, "w_deep": 3, "w_arm": 2, "w_q": 1, "a_top": 2, "a_seg": 3, "a_arm": 2}
    rng = random.Random(1687)
    model = SibNetworkRegister(graph)
    model.reset()
    landed = 0
    landed_by = dict.fromkeys(widths, 0)
    for _ in range(300):
        open_now = _model_open_map(graph.chain, model._slots)
        held = _model_committed(graph.chain, model._slots)
        open_after = {
            name: 1
            for name in ("sib_w", "sib_h", "sib_x", "sib_r", "sib_q")
            if rng.random() < 0.6
        }
        if (mux_value := rng.randrange(4)):
            open_after["mux_m"] = mux_value
        target = rng.choice([None, *widths])
        payload = rng.randrange(1, 1 << widths[target]) if target else 0

        def compose(held_values):
            return compose_bits(
                graph, open_now, open_after,
                target_instrument=target, payload_value=payload, held=held_values,
            )

        bits = compose(held)
        for name in widths:
            if name == target:
                continue
            other = held[name] ^ ((1 << widths[name]) - 1)
            probe_bits = compose({**held, name: other})
            if probe_bits != bits:
                landed += 1
                landed_by[name] += 1
                probe = copy.deepcopy(model)
                _model_round(probe, probe_bits)
                assert _model_committed(graph.chain, probe._slots)[name] == other
        _model_round(model, bits)
        after = _model_committed(graph.chain, model._slots)
        assert {n: v for n, v in after.items() if n != target} == {
            n: v for n, v in held.items() if n != target
        }
        if target:
            assert after[target] in (held[target], payload)
    assert landed > 50  # the walk keeps WRITE registers live and committing, not just closed
    # Every WRITE register, the always-on ones included, gets its held value back on several
    # rounds.
    assert min(landed_by.values()) >= 10, landed_by
