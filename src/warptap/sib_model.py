"""Python behavioral model of an inserted SIB network (implementation_plan.md §7 Stage 4),
implementing ``warptap.tap_model``'s ``DataRegister`` protocol so it can be plugged into
``TapModel.register_data_register(model.network_instruction, ...)`` (IJTAG_ACCESS, or EXTEST
for a TAP inserted with ``ijtag_access_opcode=None``) -- the same extension point
``bsr_model.BoundaryScanRegister`` uses under EXTEST. Used by
``tests/test_sib_insert_cross_sim.py`` to cross-simulate against the real inserted RTL; not used
by ``sib_insert.py`` itself.

Unlike ``BoundaryScanRegister`` (a fixed-length chain), the live bit sequence here has a
*dynamic* length: a closed SIB contributes 1 bit, an open SIB contributes its instrument's
bits followed by its own bit. ``shift()`` therefore rebuilds the current layout fresh on every
call rather than caching a fixed-length list once -- simpler and always correct regardless of
when a slot's ``po`` last changed, at the cost of doing that O(network size) walk every shift,
which is fine at this project's scale.

**A nested slot's own ``select`` is gated by its PARENT's ``sib_po`` specifically, not
``sib_po & sib_shift_ff``** -- a real, empirically-found distinction (see
``rtl/sib_cell.v``'s own ``nested_active`` vs ``nested_select`` outputs, and
``tests/test_sib_insert_nested_cross_sim.py``): unlike ``instrument_write.v``'s ``select``
(which gates only its update-latch commit), ``sib_cell.v``'s own ``select`` gates its WHOLE
always-block (capture and shift too), so it must stay asserted for a parent's entire open
window, not flicker with the parent's own ``shift_ff`` while it mirrors varying content
mid-shift. Every recursive method below threads a ``parent_open`` flag downward for exactly
this reason -- ``True`` at the top level (every top-level slot's own ``select`` is the TAP's
decode of the network's instruction, and ``TapModel`` drives this register only under it), a
parent's own ``sib_po`` (or, for a mux parent, whether its own currently-matched arm is the one
being walked) one level down.

**A mux arm generalizes this the same way ``rtl/scan_mux_cell.v`` does** (multi-arm ScanMux
plan Phase 0/3): ``sib_shift_ff``/``sib_po`` become ``shift_ff``/``po`` lists of
``select_width`` bits; a hierarchy arm's own gating uses ``arm_active`` (matched *before* this
edge, gating the whole recursive walk, mirroring ``nested_active = old_po_match & select``)
for capture/the live layout, and ``stays_matched`` (matched both *before and after* this edge,
mirroring ``nested_select``/``arm_select = old_po_match & new_po_match & select``) for gating a
WRITE leaf arm's own update-latch commit -- re-derived from Phase 0's confirmed RTL semantics,
not assumed by analogy to the binary case. A leaf arm's own instrument capture is unconditional
regardless of which arm is matched, exactly like a plain leaf SIB's (neither
``instrument_write.v`` nor ``bc1_shift_only.v`` gates capture_dr on ``select`` at all).

**An always-on instrument** (a bare :class:`~warptap.icl_model.InstrumentNode` in a chain,
``_AlwaysOnState`` here) has the cells a SIB-gated leaf has (``instrument_write.v`` or
``bc1_shift_only.v``, chained bit 0 nearest TDI) and no SIB. It is in the live layout wherever
its chain is (the top-level chain always, a SIB's nested chain while the SIB is open, an arm's
nested chain while the arm is matched), with ``width`` bits there and no select bit. Its
reset, capture and shift are a leaf's, ungated. A WRITE one commits on Update-DR when
its segment's commit gate is on, which ``update`` threads down beside ``parent_open`` as
``commit``: the network's instruction decode at the top level, SIB S's ``nested_select`` in S's
nested chain, ``arm_select[k]`` in arm k's nested chain. Under an instruction that doesn't
select the network, only the trailing run of top-level always-on cells can still move bits to
TDO (``shift_unselected``).
"""

from __future__ import annotations

from typing import Iterator, List, Mapping, NamedTuple, Optional, Union

from warptap.icl_model import (
    InstrumentDirection,
    InstrumentNode,
    PhysicalGraph,
    ScanArm,
    ScanMuxNode,
    SibNode,
)


def _value_of(bits: List[int]) -> int:
    """``bits[k]`` = bit ``k`` (LSB at index 0), matching how ``inst_shift_ff``/``inst_po``
    are already indexed for instrument content."""
    return sum(b << k for k, b in enumerate(bits))


# One instrument's cells: a leaf SIB's, a leaf arm's or an always-on slot's ``width``,
# ``capture_value``, ``direction``, ``inst_shift_ff`` and ``inst_po``, bit k at index k.


def _clear_cells(cells) -> None:
    """``trst_n``: every shift and update flip-flop to 0."""
    cells.inst_shift_ff = [0] * cells.width
    cells.inst_po = [0] * cells.width


def _capture_cells(cells) -> None:
    """Capture-DR: a WRITE instrument's cells load ``inst_po`` (``instrument_write.v``'s
    ``shift_ff <= po``, reading back the last commit), a READ instrument's its
    ``capture_value``. Ungated: neither cell gates ``capture_dr`` on ``select``."""
    if cells.direction is InstrumentDirection.WRITE:
        if cells.captures:
            cells.inst_shift_ff = list(cells.inst_po)
        # else a 1500 WIR: its shift stage keeps what it holds
    else:
        cells.inst_shift_ff = [(cells.capture_value >> k) & 1 for k in range(cells.width)]


def _commit_cells(cells) -> None:
    """Update-DR with the cells' commit gate on: ``instrument_write.v``'s ``po <= shift_ff``.
    The caller decides the gate."""
    cells.inst_po = list(cells.inst_shift_ff)


_ChainState = Union["_SlotState", "_MuxSlotState", "_AlwaysOnState"]


def _make_chain(nodes: tuple) -> List[_ChainState]:
    return [_chain_state(n) for n in nodes]


def _chain_state(node) -> _ChainState:
    if isinstance(node, ScanMuxNode):
        return _MuxSlotState(node)
    if isinstance(node, InstrumentNode):
        return _AlwaysOnState(node)
    return _SlotState(node)


class _SlotState:
    __slots__ = (
        "sib_name", "sib_shift_ff", "sib_po",
        "children",  # the nested chain's slot states for a hierarchy slot, None for a leaf
        "width", "capture_value", "direction", "captures", "inst_shift_ff", "inst_po",  # leaf
    )

    def __init__(self, node: SibNode):
        self.sib_name = node.sib_name
        self.sib_shift_ff = 0
        self.sib_po = 0
        if node.nested:
            self.children: Optional[List] = _make_chain(node.nested)
            self.width = self.capture_value = self.direction = self.captures = None
            self.inst_shift_ff = self.inst_po = None
        elif node.instrument is not None:
            self.children = None
            self.width = node.instrument.width
            self.capture_value = node.instrument.capture_value
            self.direction = node.instrument.direction
            self.captures = node.instrument.captures
            self.inst_shift_ff = [0] * self.width
            self.inst_po = [0] * self.width  # WRITE-direction only; unused (stays 0) for READ
        else:
            raise NotImplementedError(
                f"SibNetworkRegister requires every SIB to gate an instrument or a nested "
                f"network ({node.sib_name!r} has neither)"
            )


class _ArmState:
    """One arm of a ``_MuxSlotState`` -- the same leaf-xor-hierarchy duality as ``_SlotState``,
    minus its own independent open/closed state: an arm's own "liveness" is entirely a
    function of the enclosing mux's current ``po`` decode, never tracked here directly."""

    __slots__ = (
        "values", "children",  # the nested chain's slot states for a hierarchy arm, else None
        "width", "capture_value", "direction", "captures", "inst_shift_ff", "inst_po",  # leaf
    )

    def __init__(self, arm: ScanArm):
        self.values = arm.values
        if arm.nested:
            self.children: Optional[List] = _make_chain(arm.nested)
            self.width = self.capture_value = self.direction = self.captures = None
            self.inst_shift_ff = self.inst_po = None
        elif arm.instrument is not None:
            self.children = None
            self.width = arm.instrument.width
            self.capture_value = arm.instrument.capture_value
            self.direction = arm.instrument.direction
            self.captures = arm.instrument.captures
            self.inst_shift_ff = [0] * self.width
            self.inst_po = [0] * self.width
        else:
            raise NotImplementedError(
                f"SibNetworkRegister requires every ScanMux arm to gate an instrument or a "
                f"nested network (an arm of mux {arm!r} has neither)"
            )


class _MuxSlotState:
    __slots__ = ("mux_name", "select_width", "shift_ff", "po", "arms", "chain")

    def __init__(self, node: ScanMuxNode):
        self.mux_name = node.mux_name
        self.select_width = node.select_width
        self.shift_ff = [0] * node.select_width
        self.po = [0] * node.select_width
        self.arms = [_ArmState(arm) for arm in node.arms]
        # A linked mux's wrapper chain (SibNetworkRegister's ``chains``): both arms' content
        # then, stepped every TCK; None keeps the arms' own registers.
        self.chain = None


class _AlwaysOnState:
    """An always-on instrument in a chain: a leaf's instrument cells and nothing else, no SIB
    bit and no select of its own. The segment it sits in decides when it is in the live layout
    and when a WRITE one commits."""

    __slots__ = (
        "name", "width", "capture_value", "direction", "captures", "inst_shift_ff", "inst_po",
    )

    def __init__(self, node: InstrumentNode):
        self.name = node.name
        self.width = node.width
        self.capture_value = node.capture_value
        self.direction = node.direction
        self.captures = node.captures
        self.inst_shift_ff = [0] * node.width
        self.inst_po = [0] * node.width  # WRITE only; stays 0 for READ


class _CellRef(NamedTuple):
    slot: object  # _SlotState, _ArmState, _MuxSlotState or _AlwaysOnState: see _read/_write
    bit: Optional[int]  # index into the owning object's own bit array; None only for a
                          # _SlotState's own single sib_shift_ff (never for a mux or an arm)


class _ChainRef(NamedTuple):
    """A linked mux's wrapper chain on the scan path: all its current bits, WSI to WSO, as
    one entry of the live layout (its length depends on the wrappers' instructions)."""

    slot: _MuxSlotState

    @property
    def wir(self) -> int:
        """SelectWIR: the mux's select at value 1 (the layout lists it only while live)."""
        return int(_value_of(self.slot.po) == 1)


def _muxes(slots: List) -> Iterator[_MuxSlotState]:
    """Every mux state in ``slots``, nested ones included."""
    for slot in slots:
        if isinstance(slot, _MuxSlotState):
            yield slot
            for arm in slot.arms:
                if arm.children is not None:
                    yield from _muxes(arm.children)
        elif isinstance(slot, _SlotState) and slot.children is not None:
            yield from _muxes(slot.children)


def _width(ref) -> int:
    return ref.slot.chain.length(ref.wir) if isinstance(ref, _ChainRef) else 1


class SibNetworkRegister:
    """Models the whole inserted network as one ``DataRegister``, matching how ``tap_core.v``
    sees it: a single serial path from TDI, through every slot in ``graph.chain`` order
    (TDI-side-first, recursing into a hierarchy slot's own nested chain the same way -- or, for
    a mux, into its currently-matched arm's own content -- to ``external_dr_tdo``. An always-on
    slot puts its cells on that path wherever its chain is on it."""

    def __init__(self, graph: PhysicalGraph, chains: Optional[Mapping[str, object]] = None):
        """``chains``: for a linked ScanMux (``ScanMuxNode.link``), by its name, the model of
        the IEEE 1500 wrapper chain it reaches (:class:`~warptap.wsp_tap.WspChainArm`), in
        place of its arms' external WIR and WBY registers: it puts each wrapper's WIR, WBY
        or, under a serial instruction, boundary register on the path, and is stepped every
        TCK, WRCK being TCK (:meth:`end_tck` steps it in the TCKs the network doesn't)."""
        self._slots: List[_ChainState] = _make_chain(graph.chain)
        self._chains: list = []
        wanted = dict(chains or {})
        for mux in _muxes(self._slots):
            if mux.mux_name in wanted:
                mux.chain = wanted.pop(mux.mux_name)
                self._chains.append(mux.chain)
        if wanted:
            raise ValueError(f"no linked ScanMux named {sorted(wanted)}")

    def end_tck(self) -> None:
        """The end of a TCK period: a wrapper chain the network didn't step in it (a TCK
        outside Capture-DR, Shift-DR and Update-DR, or under another instruction) still sees
        WRCK, every WSP strobe low."""
        for chain in self._chains:
            if not chain.stepped:
                chain.idle()
            chain.stepped = False

    def reset(self) -> None:
        """Zero every slot's and instrument bit-cell's state, matching rtl/sib_cell.v's,
        rtl/scan_mux_cell.v's, rtl/bc1_shift_only.v's, and rtl/instrument_write.v's own
        `trst_n` reset behavior -- unconditional at every depth/every arm, since `trst_n`
        reaches every cell directly, ungated by any `select`. Always-on registers included."""
        self._reset_chain(self._slots)

    def _reset_chain(self, slots: List) -> None:
        for slot in slots:
            if isinstance(slot, _AlwaysOnState):
                _clear_cells(slot)
            elif isinstance(slot, _MuxSlotState):
                slot.shift_ff = [0] * slot.select_width
                slot.po = [0] * slot.select_width
                if slot.chain is not None:
                    slot.chain.reset()  # WRSTN is the network's reset
                    continue
                for arm in slot.arms:
                    if arm.children is not None:
                        self._reset_chain(arm.children)
                    else:
                        _clear_cells(arm)
            else:
                slot.sib_shift_ff = 0
                slot.sib_po = 0
                if slot.children is not None:
                    self._reset_chain(slot.children)
                else:
                    _clear_cells(slot)

    def capture(self) -> None:
        """A slot's own self-capture (``sib_shift_ff <= sib_po``, or a mux's whole
        ``shift_ff <= po`` list) happens only while its own ``select`` is live
        (``parent_open``, see module docstring) -- gated for a nested slot/arm, unconditional
        at the top level. A leaf instrument's own capture_dr response is unconditional
        regardless of depth or which arm is matched: neither ``instrument_write.v`` nor
        ``bc1_shift_only.v`` gates capture_dr on ``select`` at all (a named limitation, not a
        bug: see sib_insert.py's module docstring). An always-on instrument captures the same
        way, wherever it sits and whether or not its segment is live.

        READ slots capture ``capture_value`` (implementation_plan.md §7 Stage 9: for a
        signal-bound READ instrument, the test author sets this to whatever the real host
        signal is expected to hold at capture time -- no separate "live signal" concept
        needed here, matching rtl/bc1_shift_only.v's own fixed-``pi``-at-capture-time shape).
        WRITE slots self-capture ``inst_po`` instead, mirroring rtl/instrument_write.v's own
        ``shift_ff <= po`` -- what's read back is whatever was last committed, not a stub."""
        self._capture_chain(self._slots, parent_open=True)

    def _capture_chain(self, slots: List, *, parent_open: bool) -> None:
        for slot in slots:
            if isinstance(slot, _AlwaysOnState):
                _capture_cells(slot)
            elif isinstance(slot, _MuxSlotState):
                if slot.chain is not None:
                    # rtl/wsp_link.v: CaptureWR = capture_dr & select, SelectWIR = arm_active.
                    wir = int(parent_open and _value_of(slot.po) == 1)
                    slot.chain.step(selectwir=wir, capturewr=int(parent_open))
                if parent_open:
                    slot.shift_ff = list(slot.po)
                if slot.chain is not None:
                    continue
                matched_value = _value_of(slot.po)
                for arm in slot.arms:
                    arm_active = parent_open and matched_value in arm.values
                    if arm.children is not None:
                        self._capture_chain(arm.children, parent_open=arm_active)
                    else:
                        _capture_cells(arm)
            else:
                if parent_open:
                    slot.sib_shift_ff = slot.sib_po
                if slot.children is not None:
                    self._capture_chain(slot.children, parent_open=slot.sib_po)
                else:
                    _capture_cells(slot)

    def capture_unselected(self) -> None:
        """Capture-DR under an instruction that doesn't select the network (IDCODE, BYPASS, or
        SAMPLE/PRELOAD with ``ijtag_access_opcode=None``): ``tap_core`` raises ``capture_dr``
        for every instruction's DR scan and neither ``instrument_write.v`` nor
        ``bc1_shift_only.v`` gates it on ``select``, so every instrument's cells still capture
        (a leaf's, an arm's and an always-on register's), as in :meth:`capture`; every SIB and
        mux, unselected, keeps its state."""
        self._capture_leaves(self._slots)

    def _capture_leaves(self, slots: List) -> None:
        for slot in slots:
            if isinstance(slot, _AlwaysOnState):
                _capture_cells(slot)
            elif isinstance(slot, _MuxSlotState):
                if slot.chain is not None:
                    continue  # not live: end_tck idles it
                for arm in slot.arms:
                    if arm.children is not None:
                        self._capture_leaves(arm.children)
                    else:
                        _capture_cells(arm)
            elif slot.children is not None:
                self._capture_leaves(slot.children)
            else:
                _capture_cells(slot)

    def update(self) -> None:
        """A slot's own ``sib_po <= sib_shift_ff`` commit (or a mux's whole ``po <= shift_ff``
        list) happens only while its own ``select`` is live (``parent_open``), matching
        ``sib_cell.v``'s/``scan_mux_cell.v``'s own ``if(select) ... if(update_dr) po<=shift_ff``.
        A WRITE leaf's instrument also commits its shifted-in bits to ``inst_po`` here,
        mirroring ``instrument_write.v``'s ``po <= shift_ff`` -- gated by ``stays_open``
        (``parent_open & sib_po & sib_shift_ff`` for a SIB, or ``parent_open & arm_matched_
        before & arm_matched_after`` for a mux arm -- Phase 0's confirmed ``arm_select``
        semantics): this slot's own select live, AND open/matched both *before* and *after*
        this edge. ``po``/matched-before alone would still let the very edge that *closes* a
        SIB (or *switches a mux away from* an arm) commit garbage -- phase 1's retargeting
        shift feeds every non-target slot's content 0 as "don't care, no lasting effect"
        (sib_layout.compose_bits's own documented assumption, true only for an instrument with
        no update latch). ``shift_ff``/the about-to-commit value is exactly what's about to
        become the new po this same edge, so requiring both makes this true only while a slot
        stays open/an arm stays matched across the edge -- never while it's opening, closing,
        or switching (see rtl/instrument_write.v's own docs for the full story). A READ slot's
        instrument has no update-latch at all (rtl/bc1_shift_only.v has no ``update_dr`` port)
        -- nothing written via iWrite to a READ instrument ever persists, unchanged from
        Stage 5.

        A nested slot's/arm's own children see this slot's PRE-edge state (``old_po``/
        ``matched_before`` below), not the value just committed this same edge -- every
        flip-flop in the real RTL reads pre-edge combinational values simultaneously; a
        child's own ``select`` is no different.

        An always-on WRITE register has no SIB of its own, so it commits under its segment's
        commit gate, threaded down as ``commit`` beside ``parent_open``. At the top level the
        gate is the network's instruction decode, on whenever this runs, so it commits on
        every update. In SIB S's nested chain it is S's ``nested_select`` (``stays_open`` in
        the code); in arm k's nested chain, ``arm_select[k]`` (``stays_matched``). So in a
        segment it commits only while the segment stays live across the edge, never on the
        edge that opens or closes it or switches the mux to or from the arm. The gate is the
        immediate container's alone: an enclosing SIB that closes on the same edge still gives
        S its pre-edge state as ``select``, so S's content commits if S's own bit stays 1,
        the same rule a SIB-gated leaf already follows."""
        self._update_chain(self._slots, parent_open=True, commit=True)

    def _update_chain(self, slots: List, *, parent_open: bool, commit: bool) -> None:
        """``parent_open``: the ``select`` of the SIB and mux cells in ``slots``. ``commit``:
        the commit gate of the always-on WRITE registers in ``slots``."""
        for slot in slots:
            if isinstance(slot, _AlwaysOnState):
                if slot.direction is InstrumentDirection.WRITE and commit:
                    _commit_cells(slot)
            elif isinstance(slot, _MuxSlotState):
                matched_before = _value_of(slot.po)
                matched_after = _value_of(slot.shift_ff)
                if slot.chain is not None:
                    # rtl/wsp_link.v: UpdateWR = update_dr & arm_select of value 1 (the mux
                    # stays on the WIRs across the edge); the WIRs take it on WRCK's falling
                    # edge, before the select moves.
                    wir = parent_open and matched_before == 1
                    slot.chain.step(
                        selectwir=int(wir), updatewr=int(wir and matched_after == 1)
                    )
                if parent_open:
                    slot.po = list(slot.shift_ff)
                if slot.chain is not None:
                    continue
                for arm in slot.arms:
                    arm_matched_before = parent_open and matched_before in arm.values
                    stays_matched = arm_matched_before and matched_after in arm.values
                    if arm.children is not None:
                        self._update_chain(
                            arm.children, parent_open=arm_matched_before, commit=stays_matched
                        )
                    elif arm.direction is InstrumentDirection.WRITE and stays_matched:
                        _commit_cells(arm)
            else:
                old_po = slot.sib_po
                stays_open = parent_open and old_po and slot.sib_shift_ff
                if parent_open:
                    slot.sib_po = slot.sib_shift_ff
                if slot.children is not None:
                    self._update_chain(
                        slot.children, parent_open=parent_open and old_po, commit=stays_open
                    )
                elif slot.direction is InstrumentDirection.WRITE and stays_open:
                    _commit_cells(slot)

    def _live_layout(self) -> list[_CellRef]:
        """TDI-side-first list of every currently-live flip-flop: a closed/bypassing slot
        contributes just its own bit(s); an open leaf contributes its instrument's bits (index
        order, nearest nested_si first) then its own bit; an open hierarchy slot recurses into
        its own nested chain (same rule, one level deeper) then its own bit; a mux contributes
        its currently-matched arm's own content (recursively, same rules) then its own
        select-field bits -- mirrors the physical scan-splice topology rtl/sib_cell.v's
        `po ? nested_so : si` mux (and rtl/scan_mux_cell.v's own N-arm generalization) creates
        at any nesting depth. An always-on slot in a live chain contributes its instrument's
        bits in index order, nearest TDI first, and no select bit."""
        return self._live_layout_chain(self._slots)

    def _live_layout_chain(self, slots: List) -> list[_CellRef]:
        layout: list[_CellRef] = []
        for slot in slots:
            if isinstance(slot, _AlwaysOnState):
                layout.extend(_CellRef(slot, k) for k in range(slot.width))
            elif isinstance(slot, _MuxSlotState):
                matched_value = _value_of(slot.po)
                arm = next((a for a in slot.arms if matched_value in a.values), None)
                if slot.chain is not None:
                    layout.append(_ChainRef(slot))
                elif arm is not None:
                    if arm.children is not None:
                        layout.extend(self._live_layout_chain(arm.children))
                    else:
                        layout.extend(_CellRef(arm, k) for k in range(arm.width))
                # MSB first (descending k): rtl/scan_mux_cell.v's own shift register loads
                # fresh content at shift_ff[SEL_WIDTH-1] every cycle, cascading toward bit 0
                # (mirrors rtl/tap_core.v's ir_shift) -- the opposite of instrument content's
                # own ascending/LSB-first convention just above, which is N independently
                # chained 1-bit cells, not one shared register. Getting this backwards was
                # caught directly by this file's own tests (test_sib_model_scan_mux.py),
                # not just reasoned here -- see that file's own docstring.
                layout.extend(_CellRef(slot, k) for k in range(slot.select_width - 1, -1, -1))
            else:
                if slot.sib_po:
                    if slot.children is not None:
                        layout.extend(self._live_layout_chain(slot.children))
                    else:
                        layout.extend(_CellRef(slot, k) for k in range(slot.width))
                layout.append(_CellRef(slot, None))
        return layout

    @staticmethod
    def _read(ref) -> int:
        if isinstance(ref, _ChainRef):
            return ref.slot.chain.wso(ref.wir)  # the chain's WSO, before the edge
        if isinstance(ref.slot, _MuxSlotState):
            return ref.slot.shift_ff[ref.bit]
        if ref.bit is None:
            return ref.slot.sib_shift_ff
        return ref.slot.inst_shift_ff[ref.bit]

    @staticmethod
    def _write(ref, value: int) -> None:
        if isinstance(ref, _ChainRef):
            # rtl/wsp_link.v: ShiftWR = shift_dr & select; ``value`` is WSI.
            ref.slot.chain.step(selectwir=ref.wir, shiftwr=1, wsi=value)
        elif isinstance(ref.slot, _MuxSlotState):
            ref.slot.shift_ff[ref.bit] = value
        elif ref.bit is None:
            ref.slot.sib_shift_ff = value
        else:
            ref.slot.inst_shift_ff[ref.bit] = value

    def _shift_cells(self, cells: list[_CellRef], incoming: int) -> int:
        """One Shift-DR cycle through ``cells``, TDI side first: each cell takes the bit of the
        cell before it, the first takes ``incoming``. Returns the last cell's bit from before
        the shift, which is what TDO shows during this cycle."""
        values = [self._read(ref) for ref in cells]
        for ref, value in zip(cells, values):
            self._write(ref, incoming)
            incoming = value
        return values[-1]

    def shift(self, tdi: int) -> int:
        layout = self._live_layout()
        if not layout:
            return tdi
        return self._shift_cells(layout, tdi)

    def shift_unselected(self, tdi: int) -> int:
        """One Shift-DR cycle under an instruction that doesn't select the network:
        SAMPLE/PRELOAD in a TAP inserted with ``ijtag_access_opcode=None``, where ``tap_core``
        puts the network's tail on TDO. Returns the TDO bit as :meth:`shift` does, the tail
        before this cycle's shift.

        No SIB or mux cell moves (its ``select`` is off), and every instrument cell shifts
        (``shift_dr`` reaches them ungated). TDO is the last top-level slot's ``so``, so the
        only cells that can reach it are the trailing run of top-level always-on registers,
        the ones after the last top-level SIB or mux. That run is what this shifts: its first
        cell is fed by the frozen ``so`` of the slot before it (a SIB's ``sib_shift_ff``, a
        mux's ``shift_ff[0]``), or by ``tdi`` when every top-level slot is always on. Without
        such a run nothing moves and this returns :meth:`tail` (which raises for an empty
        network).

        The other instrument cells shift in the RTL too, and this leaves them alone. While the
        network isn't selected a frozen SIB or mux keeps them off TDO, and nothing commits
        (every WRITE commit gate includes the decode of the network's instruction). Before the
        next network scan can shift or commit anything, its Capture-DR reloads every
        instrument cell, so what these cells held after an unselected scan is never seen."""
        start = len(self._slots)
        while start and isinstance(self._slots[start - 1], _AlwaysOnState):
            start -= 1
        run = [_CellRef(slot, k) for slot in self._slots[start:] for k in range(slot.width)]
        if not run:
            return self.tail()
        if start == 0:
            feed = tdi
        else:
            before = self._slots[start - 1]
            feed = self._read(_CellRef(before, 0 if isinstance(before, _MuxSlotState) else None))
        return self._shift_cells(run, feed)

    def live_bit_length(self) -> int:
        """How many bits are on the scan path now: on a new or reset register, the network's
        length after a reset, every SIB closed and every mux at value 0 (an arm that claims
        value 0 is then selected, and its content counts). A wrapper chain counts the bits
        its wrappers put on the path now."""
        return sum(_width(ref) for ref in self._live_layout())

    def tail(self) -> int:
        """The bit at the network's TDO end, what the next :meth:`shift` presents at TDO,
        without shifting. In a TAP inserted with ``ijtag_access_opcode=None``, ``tap_core``
        puts it on TDO under SAMPLE/PRELOAD too, which doesn't select the network; there
        :meth:`shift_unselected` gives each cycle's TDO bit."""
        layout = self._live_layout()
        if not layout:
            raise ValueError("an empty network has no tail")
        return self._read(layout[-1])
