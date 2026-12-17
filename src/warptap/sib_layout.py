"""Static bit-layout arithmetic for SIB networks (implementation_plan.md §7 Stage 5, §3.3).
Pure functions of a :class:`~warptap.icl_model.PhysicalGraph` plus a *hypothetical* open-SIB
set -- "if exactly these SIBs were open, what would the live scan chain look like" -- with no
:class:`~warptap.sib_model.SibNetworkRegister` instance involved.

Mirrors ``sib_model.SibNetworkRegister._live_layout()``'s exact counting rule (a closed SIB
contributes 1 bit; an open SIB contributes its instrument's width bits then its own bit,
TDI-side-first) but as a *static* function of a caller-given open-set rather than a *live* read
of an already-constructed register's runtime ``sib_po`` state. ``PDLInterpreter.iApply`` needs
this static form specifically because phase 1's shift length must be computed from whatever
was open *before* this ``iApply`` -- before any register object reflecting the new state
exists.

An always-on instrument (a bare :class:`~warptap.icl_model.InstrumentNode` in a chain)
contributes its ``width`` bits wherever its chain is live, and has no select bit.

Deliberately not shared with ``_live_layout()`` -- exactly two occurrences (that live read,
this static one) is the textbook "rule of three" case for duplication over premature sharing,
the same reasoning ``sib_insert.py`` already gives for duplicating ``_import_template`` rather
than importing it from ``bsr_insert.py``.
"""

from __future__ import annotations

from typing import Mapping, Optional, Union

from warptap.icl_model import (
    ChainSlot,
    InstrumentDirection,
    InstrumentNode,
    PhysicalGraph,
    ScanArm,
    ScanMuxNode,
)


def _normalize_open(open_set: Union[frozenset, dict]) -> dict:
    """Accepts either the legacy ``frozenset[str]`` (a name's presence means "open," matching
    a :class:`~warptap.icl_model.SibNode`'s own binary po -- normalized here to value ``1``)
    or the richer ``dict[str, int]`` a :class:`~warptap.icl_model.ScanMuxNode` needs (name ->
    the specific value committed/targeted). A backward-compatible widening, not a breaking
    migration: every existing SIB-only call site keeps passing a plain frozenset/set of names
    unchanged; only new mux-touching code needs to pass a dict."""
    if isinstance(open_set, dict):
        return open_set
    return {name: 1 for name in open_set}


def _require_leaf_or_nested(owner: str, instrument, nested: tuple) -> None:
    """Every leaf slot (no nested sub-network) needs a real instrument to make sense of --
    the genuinely-incomplete case :class:`~warptap.icl_model.validate_physical_graph` also
    rejects at construction time, re-checked here too rather than crashing on ``None.width``.
    A hierarchy slot (``nested`` populated) never reaches the instrument-shaped branch at all
    -- see ``layout_bit_length``/``compose_bits``'s own recursive branch. Shared between a
    :class:`~warptap.icl_model.SibNode` and a :class:`~warptap.icl_model.ScanArm` -- both have
    the identical instrument-xor-nested shape."""
    if instrument is None and not nested:
        raise NotImplementedError(
            f"sib_layout requires every leaf slot to gate a real instrument "
            f"({owner} has neither an instrument nor a nested network)"
        )


def _matching_arm(mux: ScanMuxNode, value: int) -> Optional[ScanArm]:
    """The arm claiming ``value``, if any -- ``None`` means ``value`` is implicit bypass (no
    declared arm matches), the direct generalization of a closed SibNode's own unmatched
    state."""
    return next((arm for arm in mux.arms if value in arm.values), None)


def layout_bit_length(graph: PhysicalGraph, open_sibs: Union[frozenset, dict]) -> int:
    """Total live scan-chain length if exactly ``open_sibs`` were open/targeted (accepts
    either shape -- see :func:`_normalize_open`) and every other slot in ``graph.chain`` (at
    any nesting depth) were closed/bypassing. A name in ``open_sibs`` that doesn't match any
    slot in ``graph`` is silently irrelevant (mirrors ``compose_bits``'s own tolerance -- both
    functions only ever care about membership tests against real slots).

    An open hierarchy SIB (no instrument, a nested sub-network instead) contributes its own
    sub-chain's length (recursively, by the same rule one level deeper) plus its own select
    bit -- a closed SIB's nested content isn't part of the live chain at all, regardless of
    depth, exactly like a closed leaf's instrument content isn't.

    A :class:`~warptap.icl_model.ScanMuxNode` contributes its own ``select_width`` bits
    always, plus -- if ``open_sibs``'s value for this mux matches a declared arm -- that arm's
    own recursive content length. This is always the *currently matched* arm (``open_sibs``'s
    own value), never some other arm: a genuine finding from the RTL spike
    (``tests/test_scan_mux_cell_cross_sim.py``), not an assumption -- switching a mux to a
    different arm in one round still has to carry the currently-matched arm's own content
    width as extra (dummy) cycles, exactly mirroring how closing an open SIB still carries
    that SIB's own soon-to-be-abandoned content width rather than 0. A mux that ``open_sibs``
    doesn't name is at value 0, what its register holds after a reset and after any round that
    doesn't name it: an arm claiming 0 is then matched, and with no such arm the mux bypasses.

    An always-on instrument contributes its ``width`` bits wherever its chain is live: always
    at the top level, in a SIB's nested chain while that SIB is open, in an arm's nested chain
    while that arm is matched. It has no select bit."""
    open_map = _normalize_open(open_sibs)

    def _walk(chain: tuple[ChainSlot, ...]) -> int:
        total = 0
        for node in chain:
            if isinstance(node, InstrumentNode):
                total += node.width
            elif isinstance(node, ScanMuxNode):
                total += node.select_width
                value = open_map.get(node.mux_name, 0)
                arm = _matching_arm(node, value)
                if arm is not None:
                    if arm.nested:
                        total += _walk(arm.nested)
                    else:
                        _require_leaf_or_nested(
                            f"ScanMux {node.mux_name!r}'s matched arm (value {value})",
                            arm.instrument, arm.nested,
                        )
                        total += arm.instrument.width
            elif node.sib_name in open_map:
                if node.nested:
                    total += _walk(node.nested) + 1
                else:
                    _require_leaf_or_nested(f"SIB {node.sib_name!r}", node.instrument, node.nested)
                    total += node.instrument.width + 1
            else:
                total += 1
        return total

    return _walk(graph.chain)


def compose_bits(
    graph: PhysicalGraph,
    open_now: Union[frozenset, dict],
    open_after: Union[frozenset, dict],
    *,
    target_sib: str | None = None,
    target_instrument: str | None = None,
    payload_value: int = 0,
    payloads: Optional[Mapping[str, int]] = None,
    held: Optional[Mapping[str, int]] = None,
) -> list[int]:
    """TDI-nearest-first bit list (same convention as ``SibNetworkRegister._live_layout()``:
    per slot in ``graph.chain`` order, nearest TDI first) sized against ``open_now`` -- what's
    *physically* open/targeted right now (accepts either shape -- see :func:`_normalize_open`),
    which fixes how many bits actually exist to shift through, exactly
    ``layout_bit_length(graph, open_now)`` bits long -- with each slot's own select bit(s)
    *value* set to represent ``open_after``: whatever the network's select state should read
    as once this shift's Update-DR commits.

    These two sets are the same value in the common case (a shift that only re-asserts an
    already-open path to deliver payload -- Stage 5's phase 2) but genuinely differ when this
    very shift is the one *changing* which SIBs/muxes are open (Stage 5's phase 1: ``open_now``
    is whatever a prior ``iApply`` left open, ``open_after`` is the new target path, so every
    previously-open sibling's select bit is deliberately fed 0 -- closing it -- while the new
    target's own ancestors' select bits are fed 1, regardless of whether they were in
    ``open_now`` at all).

    Per SIB slot:
    - Physically open, a hierarchy slot (``node.nested`` populated): contributes its own
      sub-chain's bits (recursively, same rule one level deeper), then its own select bit.
    - Physically open, a leaf slot: contributes its instrument's ``width`` content bits (see
      the content rule below), then its own select bit.
    - Physically closed (``sib_name not in open_now``): contributes just its own select bit --
      there is no content (instrument or nested) in the chain to shift through.
    - Either way, the select bit itself is ``1`` if ``sib_name in open_after`` else ``0``.

    Per :class:`~warptap.icl_model.ScanMuxNode` slot:
    - Content bits, if ``open_now``'s value (0 if absent) matches a declared arm (the *currently matched*
      arm -- see ``layout_bit_length``'s own docstring for why, confirmed by the RTL spike):
      that arm's own recursive content, or its instrument's content bits, same rules as a SIB
      hierarchy/leaf slot above. No content at all if unmatched (bypassing), exactly like a
      closed SIB.
    - Then ``select_width`` select-field bits encoding ``open_after``'s value for this mux (0
      if absent) -- **MSB first** in this position-ordered list, the reverse of
      the LSB-first instrument-content convention above. Confirmed via
      ``tap_ir.py``'s own documented "position order is the exact reverse of chronological
      feed order" rule: the select field is one shared internal shift register (mirrors
      ``rtl/tap_core.v``'s own ``ir_shift``), not N independently-wired 1-bit cells the way
      instrument content is, so it has its own, genuinely different bit-to-position mapping --
      not an inconsistency, a real structural difference confirmed against
      ``tests/test_scan_mux_cell_cross_sim.py``'s own passing stimulus.

    Per always-on slot (a bare :class:`~warptap.icl_model.InstrumentNode` in a live chain):
    its ``width`` content bits (content rule below), and no select bit.

    Content rule: the target's content bits are the payload, LSB first (bit ``k`` is
    ``(payload_value >> k) & 1``, nearest TDI first, matching ``sib_insert.py``'s own per-bit
    wiring order). ``target_sib`` names the target by the slot that gates it: a leaf SIB, or a
    mux whose matched arm is a leaf. ``target_instrument`` names it by instrument name, which
    also reaches an always-on instrument. ``payloads`` gives any number of targets, instrument
    name to payload, for a scan that reaches several. At most one of the three may be given
    (``ValueError`` otherwise); a target whose content isn't live for ``open_now`` gets nothing.
    A non-target
    WRITE instrument named in ``held`` gets its held value, LSB first like the payload, where
    its cells commit on this round's Update-DR (below). Every other content bit is ``0``:
    don't-care for a READ instrument (``bc1_shift_only.v`` has no update latch) and for a WRITE
    instrument whose cells don't commit this round; a WRITE instrument whose cells do commit
    and that ``held`` doesn't name commits that 0.

    ``held`` maps an instrument name to the value that WRITE instrument last committed. A
    WRITE instrument's cells commit on this round's Update-DR exactly where their own gate
    stays live across the round (the RTL commit condition), and there they get the held value
    back:

    - an always-on instrument at the top level: always (its gate is the network's instruction
      decode, so it commits on every Update-DR of a network scan);
    - content whose immediate container is SIB S (S's own instrument, or an always-on
      instrument in S's nested chain): S open now and S in ``open_after`` (``sib_cell.v``'s
      ``nested_select``). An enclosing SIB's own state doesn't matter: the select it feeds S
      is its state before the edge;
    - content in arm k of mux M (the arm's own instrument, or an always-on instrument in its
      nested chain): arm k matched now (it is live) and the value this round shifts into M's
      select field (``open_after``'s value for M, 0 when absent) claimed by arm k too
      (``scan_mux_cell.v``'s ``arm_select``).

    Everywhere else the 0 fill stays: content whose gate opens, closes or switches arms this
    round doesn't commit. Names that match no WRITE instrument are ignored. With ``held``
    empty or absent, every content bit outside the target is ``0``, as before ``held``
    existed.
    """
    if sum(target is not None for target in (target_sib, target_instrument, payloads)) > 1:
        raise ValueError(
            "compose_bits takes one of target_sib, target_instrument and payloads "
            f"(got target_sib={target_sib!r}, target_instrument={target_instrument!r}, "
            f"payloads={payloads!r})"
        )
    if target_instrument is not None:
        payloads = {target_instrument: payload_value}
    target_values = payloads or {}
    open_now_map = _normalize_open(open_now)
    open_after_map = _normalize_open(open_after)
    held_values = held or {}

    def _content_bits(instrument, owner: str, gated_target: bool, commits: bool) -> list[int]:
        """``commits``: the instrument's own gate stays live across this round."""
        _require_leaf_or_nested(owner, instrument, ())
        if gated_target:
            value = payload_value
        elif instrument.name in target_values:
            value = target_values[instrument.name]
        elif (
            commits
            and instrument.direction is InstrumentDirection.WRITE
            and instrument.name in held_values
        ):
            value = held_values[instrument.name]
        else:
            return [0] * instrument.width
        return [(value >> k) & 1 for k in range(instrument.width)]

    def _walk(chain: tuple[ChainSlot, ...], commits: bool) -> list[int]:
        """One live chain; ``commits``: its container's gate stays live across this round."""
        bits: list[int] = []
        for node in chain:
            if isinstance(node, InstrumentNode):
                owner = f"always-on instrument {node.name!r}"
                bits.extend(_content_bits(node, owner, False, commits))
            elif isinstance(node, ScanMuxNode):
                value = open_now_map.get(node.mux_name, 0)
                arm = _matching_arm(node, value)
                target = open_after_map.get(node.mux_name, 0)
                if arm is not None:
                    # What the select field holds at Update-DR: the bits shifted in below.
                    arm_commits = (target & ((1 << node.select_width) - 1)) in arm.values
                    if arm.nested:
                        bits.extend(_walk(arm.nested, arm_commits))
                    else:
                        owner = f"ScanMux {node.mux_name!r}'s matched arm (value {value})"
                        is_target = node.mux_name == target_sib
                        bits.extend(_content_bits(arm.instrument, owner, is_target, arm_commits))
                bits.extend((target >> k) & 1 for k in range(node.select_width - 1, -1, -1))
            else:
                stays_open = node.sib_name in open_after_map
                select_bit = 1 if stays_open else 0
                if node.sib_name in open_now_map:
                    if node.nested:
                        bits.extend(_walk(node.nested, stays_open))
                    else:
                        owner = f"SIB {node.sib_name!r}"
                        is_target = node.sib_name == target_sib
                        bits.extend(_content_bits(node.instrument, owner, is_target, stays_open))
                bits.append(select_bit)
        return bits

    return _walk(graph.chain, True)
