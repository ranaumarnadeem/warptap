"""The IEEE 1500 integrity test of a wrapper chain behind the TAP (:mod:`warptap.wsp_tap`),
played through the TAP: the WSP-level tests of :mod:`warptap.wsp_integrity`, each WIR or
data register scan retargeted onto a DR scan of the network with the chain's SIB open, its
select register on the WIRs (value 1) or on the data registers (value 0). Unlike the rest of
the network's integrity program, it loads every WIR code, the serial ones included: a serial
instruction puts the wrapper's boundary register on the path, whose length the network model
then follows (:class:`~warptap.wsp_tap.WspChainArm`). So it tests the WIR decode, the serial
paths and the boundary cells' hold and capture under each instruction, which a program
loading parallel instructions alone can't see.

Tests, named ``wsp_<segment>_<test>``, after a TRST and the network's instruction:

- ``reset``: the chain's SIB opened, then a sentinel through the bypass registers, which
  must come out one shift late per wrapper (WRSTN cleared each WIR to WS_BYPASS).
- ``wir_length``: a sentinel through the WIRs, as many shifts late as they are long; the
  scan loads WS_BYPASS everywhere.
- ``<wrapper>_code_<bits>``: every code of the wrapper's WIR (only its instructions' own
  without ``exhaustive_opcodes``), the others in WS_BYPASS: loaded, then the data register
  it selects scanned with a sentinel and a tail -- the bypass bit twice (tails 1 then 0:
  the second scan shows the captured 0 where the first left a 1), or a serial instruction's
  boundary register three times (tails 0, 1, 0: a cell that holds where it should capture,
  or captures where it should hold, shows against the tail it was left), then idle.
- ``close``: WS_BYPASS everywhere, the select back on the bypass registers, the SIB closed.

A DR scan through the TAP always captures first and always updates last, so two tests of
the pin-level program have no counterpart: ``held_update`` (UpdateWR with the WIR
deselected; ``rtl/wsp_link.v`` raises it only with the WIRs selected) and ``wby_hold`` /
``capture_update`` (a register read back after a capture it should have ignored: the read's
own Capture-DR captures it again). The boundary cells' functional inputs (the ports and the
core, a SoC's nets) are unknown: the network's two lockstep models run with them at 0 and at
1, and a TDO bit that depends on them is no care. So the program sees a cell that captures
where it should hold (the tail it was left is lost), but not one that holds where it should
capture: what it should have captured is unknown.
"""

from __future__ import annotations

from typing import Optional, Sequence

from warptap.icl_model import InstrumentDirection, PhysicalGraph
from warptap.sib_model import (
    SibNetworkRegister,
    _ChainRef,
    _MuxSlotState,
    _muxes,
    _SlotState,
    _width,
)
from warptap.sib_overshift import default_sentinel_pattern
from warptap.tap_fsm import TapState
from warptap.tap_ir import GotoState, Runtest, ShiftDR, bits_from_int, bits_to_int
from warptap.tap_ir_play import to_cycles
from warptap.wsp1500_model import Wrapper1500
from warptap.wsp_tap import WspChainArm, WspTapError


class _Planner:
    """The network as the scans leave it, the chain's functional inputs unknown: what each
    scan must feed to leave every cell as wanted."""

    def __init__(self, tap, graph: PhysicalGraph, segment: str, wrappers) -> None:
        self.model = tap.model()
        self.network = SibNetworkRegister(graph, {segment: WspChainArm(wrappers)})
        self.model.register_data_register(self.model.network_instruction, self.network)
        self.mux = next(m for m in _muxes(self.network._slots) if m.mux_name == segment)
        self.path = _sibs_to(self.network._slots, self.mux)
        if self.path is None:
            raise WspTapError(
                f"segment {segment!r} sits in a ScanMux arm: only SIBs may lead to it"
            )

    def lead_in(self, cycles: Sequence[tuple[int, int, int]]) -> None:
        for tms, tdi, trst_n in cycles:
            if not trst_n:
                self.model.reset()
                self.network.reset()
            else:
                self._tick(tms, tdi)

    def play(self, ops: Sequence[object]) -> None:
        for tms, tdi in to_cycles(list(ops)):
            self._tick(tms, tdi)

    def _tick(self, tms: int, tdi: int) -> None:
        self.model.tick(tms, tdi)
        self.network.end_tck()

    @property
    def select(self) -> int:
        """The chain mux's committed select: 1 on the WIRs."""
        return int(self.mux.po[0])

    def scan(
        self,
        *,
        select: int,
        chain: Optional[Sequence[int]] = None,
        fill: int = 0,
        margin: int,
        sib_open: int = 1,
    ) -> list[object]:
        """A DR scan that leaves the chain's bits ``chain`` (WSI side first; else ``fill``
        in every bit), its select at ``select`` and its SIBs at ``sib_open``, every other
        cell as committed, fed after a ``margin``-bit sentinel; played on the planner."""
        final: list[int] = []
        for ref in self.network._live_layout():
            if isinstance(ref, _ChainRef):
                bits = list(chain) if chain is not None else [fill] * _width(ref)
                if len(bits) != _width(ref):
                    raise WspTapError(
                        f"the chain holds {_width(ref)} bits now, not {len(bits)}"
                    )
                final += bits
            elif ref.slot is self.mux:
                final.append((select >> ref.bit) & 1)
            elif isinstance(ref.slot, _MuxSlotState):
                final.append(ref.slot.po[ref.bit])
            elif ref.bit is None:
                final.append(sib_open if ref.slot in self.path else ref.slot.sib_po)
            elif ref.slot.direction is InstrumentDirection.WRITE:
                final.append(ref.slot.inst_po[ref.bit])
            else:
                final.append(0)
        fed = bits_from_int(default_sentinel_pattern(margin), margin) + final[::-1]
        ops = [
            GotoState(TapState.SHIFT_DR),
            ShiftDR(len(fed), tdi=bits_to_int(fed)),
            GotoState(TapState.RUN_TEST_IDLE),
        ]
        self.play(ops)
        return ops

    def wirs(self, codes: Sequence[int], margin: int) -> list[object]:
        """Load ``codes`` (one per wrapper, WSI side first) into the WIRs and update them:
        the select moved onto the WIRs first if it isn't."""
        ops: list[object] = []
        if not self.select:
            ops += self.scan(select=1, margin=margin)
        bits: list[int] = []
        for wrapper, code in zip(self.mux_chain.wrappers, codes):
            bits += [(code >> k) & 1 for k in range(wrapper.ir_bits)]
        return ops + self.scan(select=1, chain=bits, margin=margin)

    def data(self, tail: int, margin: int) -> list[object]:
        """Scan the data registers the instructions select, left holding ``tail``: the
        select moved off the WIRs first if it is on them (that edge updates no WIR)."""
        ops: list[object] = []
        if self.select:
            ops += self.scan(select=0, margin=margin)
        return ops + self.scan(select=0, fill=tail, margin=margin)

    @property
    def mux_chain(self) -> WspChainArm:
        return self.mux.chain


def _sibs_to(slots: list, target: _MuxSlotState) -> Optional[list]:
    """The SIB states on the way down to ``target``, outermost first; None if a ScanMux arm
    is on the way (or ``target`` isn't there)."""
    for slot in slots:
        if slot is target:
            return []
        if isinstance(slot, _SlotState) and slot.children is not None:
            below = _sibs_to(slot.children, target)
            if below is not None:
                return [slot, *below]
    return None


def wsp_tap_tests(
    graph: PhysicalGraph,
    segment: str,
    wrappers: Sequence[Wrapper1500],
    tap,
    *,
    margin: int = 8,
    exhaustive_opcodes: bool = True,
    lead_in: Sequence[tuple[int, int, int]] = (),
    network_select: Sequence[object] = (),
) -> list:
    """The tests (see the module docstring) of the wrapper chain ``wrappers`` that the linked
    ScanMux ``segment`` of ``graph`` reaches, behind ``tap``: ``lead_in`` (a TRST lead-in)
    and ``network_select`` (the ops selecting the network's instruction) start the first."""
    from warptap.tap_integrity import IntegrityTest

    if margin < 2:
        raise WspTapError("a margin under 2 shows no length")
    wrappers = tuple(wrappers)
    plan = _Planner(tap, graph, segment, wrappers)
    tests: list = []

    def test(name: str, ops: list[object], first: Sequence[tuple[int, int, int]] = ()) -> None:
        tests.append(IntegrityTest(f"wsp_{segment}_{name}", tuple(first), tuple(ops)))

    plan.lead_in(lead_in)
    ops = list(network_select)
    plan.play(ops)
    ops += plan.scan(select=0, margin=margin)  # opens the SIB
    ops += plan.data(0, margin)
    test("reset", ops, lead_in)

    zeros = [0] * len(wrappers)
    test("wir_length", plan.wirs(zeros, margin))

    for k, wrapper in enumerate(wrappers):
        codes = (
            range(1 << wrapper.ir_bits)
            if exhaustive_opcodes
            else sorted(i.code for i in wrapper.instructions)
        )
        for code in codes:
            vector = list(zeros)
            vector[k] = code
            ops = plan.wirs(vector, margin)
            serial = wrapper.instruction(wrapper.instruction_of(code)).serial
            for tail in (0, 1, 0) if serial else (1, 0):
                ops += plan.data(tail, margin)
            ops.append(Runtest(2))
            plan.play([Runtest(2)])
            test(f"{wrapper.name}_code_{code:0{wrapper.ir_bits}b}", ops)

    ops = plan.wirs(zeros, margin) + plan.scan(select=0, margin=margin)
    ops += plan.scan(select=0, margin=margin, sib_open=0)
    test("close", ops)
    return tests
