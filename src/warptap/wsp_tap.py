"""IEEE 1500 wrappers behind the 1149.1 TAP, the IEEE 1687 way: a chain of wrappers (WSI
into the first, each WSO into the next WSI, the last WSO out, the other WSP signals shared,
as :class:`~warptap.wsp1500_model.Wsp1500Chain` runs them) becomes a segment of the IJTAG
network behind a SIB, and its instructions are PDL, ``iWrite u_a.WIR <code>; iApply``,
retargeted onto the TAP like any other register's.

The segment is a :class:`~warptap.icl_model.ScanMuxNode` with a
:class:`~warptap.icl_model.Wsp1500Link`: the wrappers' own SelectWIR mux. Its 1-bit select
register (``rtl/scan_mux_cell.v``, after the wrappers on the scan path) drives SelectWIR;
value 1 puts the WIRs on the path, the first wrapper's nearest TDI, value 0 the WBYs. Both
arms are external registers, the host's cells: a WIR is a WRITE register whose shift stage
keeps its value at Capture-DR (``captures=False``) and takes effect on Update-DR, a WBY a
1-bit READ register that captures 0. ``rtl/wsp_link.v`` connects it: TCK is WRCK, the
network's reset WRSTN, and the TAP's DR strobes ShiftWR, CaptureWR and UpdateWR while the
segment is live. Reset leaves the select at 0 (the WBYs) and every WIR at WS_BYPASS.

Only the wrappers' parallel instructions and WS_BYPASS keep the WBYs on the WSO path; a
serial one (WS_EXTEST, WS_INTEST) puts the boundary register there, a length these external
registers don't model. :func:`check_parallel` refuses one. The integrity program can still
load them: given the wrappers it models the chain as it is (:class:`WspChainArm`) and runs
their 1500 test through the TAP (:mod:`warptap.wsp_tap_integrity`).
"""

from __future__ import annotations

from typing import Optional, Sequence, cast

from warptap.errors import WarptapError
from warptap.icl_model import (
    InstrumentDirection,
    InstrumentNode,
    ModuleInstance,
    ScanArm,
    ScanMuxNode,
    SibNode,
    Wsp1500Link,
)
from warptap.wsp1500_model import Value, Wrapper1500, Wsp1500Chain, WspCycle


class WspTapError(WarptapError):
    """A 1500 wrapper chain the network can't reach as asked."""


def wir_name(wrapper: Wrapper1500) -> str:
    """The instrument name of ``wrapper``'s WIR (instrument names are global)."""
    return f"{wrapper.name}_WIR"


def wby_name(wrapper: Wrapper1500) -> str:
    return f"{wrapper.name}_WBY"


def _arm(value: int, registers: list[InstrumentNode]) -> ScanArm:
    if len(registers) == 1:
        return ScanArm((value,), instrument=registers[0])
    return ScanArm((value,), nested=tuple(registers))


def wsp_segment(
    name: str,
    wrappers: Sequence[Wrapper1500],
    link: Wsp1500Link = Wsp1500Link(),
) -> tuple[SibNode, tuple[ModuleInstance, ...]]:
    """The SIB ``<name>_sib`` gating the wrapper chain ``wrappers`` (WSI side first) on
    ``link``'s host ports, and the instance tree under it: per wrapper ``<wrapper>.WIR`` and
    ``<wrapper>.WBY``, so PDL addresses them ``iTarget <wrapper>.WIR``. Put the SIB in a
    :class:`~warptap.icl_model.PhysicalGraph`'s chain and the instances under its root."""
    if not wrappers:
        raise WspTapError(f"segment {name!r}: no wrapper")
    names = [w.name for w in wrappers]
    if len(set(names)) != len(names):
        raise WspTapError(f"segment {name!r}: two wrappers named alike")
    wirs = [
        InstrumentNode(
            wir_name(w), w.ir_bits, 0, InstrumentDirection.WRITE,
            external=True, captures=False, forbidden=serial_codes(w),
        )
        for w in wrappers
    ]
    wbys = [InstrumentNode(wby_name(w), 1, 0, InstrumentDirection.READ, external=True)
            for w in wrappers]
    mux = ScanMuxNode(name, 1, (_arm(0, wbys), _arm(1, wirs)), link=link)
    tree = tuple(
        ModuleInstance(
            w.name,
            children=(
                ModuleInstance("WIR", instrument=wir_name(w)),
                ModuleInstance("WBY", instrument=wby_name(w)),
            ),
        )
        for w in wrappers
    )
    return SibNode(f"{name}_sib", None, nested=(mux,)), tree


class WspChainArm:
    """The wrapper chain a linked ScanMux reaches, as
    :class:`~warptap.sib_model.SibNetworkRegister` steps it (its ``chains``): a
    :class:`~warptap.wsp1500_model.Wsp1500Chain` driven by ``rtl/wsp_link.v``'s signals, one
    step a TCK, WRCK being TCK. ``cfi`` is every boundary cell's functional input: 0, 1, or
    None for unknown. Unlike the arms' external registers it models the boundary registers a
    serial instruction puts on the path.

    WRSTN clears each WIR's update stage and WBY (:meth:`reset`); with ``wir_reset`` its
    shift stage too (FaultFlow's ``[wrap] wir_reset``), else that is unknown after."""

    def __init__(
        self,
        wrappers: Sequence[Wrapper1500],
        cfi: Optional[int] = None,
        *,
        wir_reset: bool = False,
    ) -> None:
        self.wrappers = tuple(wrappers)
        self.chain = Wsp1500Chain(self.wrappers)
        self._cfis = [tuple([cfi] * len(w.cells)) for w in self.wrappers]
        self.wir_reset = wir_reset
        self.stepped = False

    def step(
        self,
        *,
        selectwir: int,
        shiftwr: int = 0,
        capturewr: int = 0,
        updatewr: int = 0,
        wsi: Value = 0,
        wrstn: int = 1,
    ) -> None:
        """One TCK: the WSP's signals as ``rtl/wsp_link.v`` drives them (``wsi`` may be
        None, an unknown bit)."""
        cycle = WspCycle(
            wrstn=wrstn, selectwir=selectwir, shiftwr=shiftwr, capturewr=capturewr,
            updatewr=updatewr, wsi=cast(int, wsi),
        )
        self.chain.step(cycle, self._cfis)
        self.stepped = True

    def idle(self) -> None:
        """A TCK with every WSP strobe low."""
        self.step(selectwir=0)

    def reset(self) -> None:
        """A TCK with WRSTN low (the network's reset, a period of its own)."""
        self.step(selectwir=0, wrstn=0)
        self.stepped = False
        for sim in self.chain.sims:
            sim.shift = [0 if self.wir_reset else None] * sim.wrapper.ir_bits

    def wso(self, selectwir: int) -> Value:
        """The chain's WSO now, before the coming edge."""
        return self.chain.wso(WspCycle(selectwir=selectwir), self._cfis)

    def length(self, selectwir: int) -> int:
        """The bits the chain puts on the path: every WIR with SelectWIR, else each
        wrapper's WBY, or its boundary register under a serial instruction."""
        total = 0
        for sim in self.chain.sims:
            if selectwir:
                total += sim.wrapper.ir_bits
                continue
            name = sim.instruction
            if name is None:
                raise WspTapError(f"{sim.wrapper.name}'s instruction is unknown: no length")
            serial = sim.wrapper.instruction(name).serial
            total += len(sim.wrapper.cells) if serial else 1
        return total

    def instructions(self) -> tuple[Optional[str], ...]:
        """Each wrapper's instruction in force (None while unknown)."""
        return tuple(sim.instruction for sim in self.chain.sims)


def serial_codes(wrapper: Wrapper1500) -> frozenset:
    """The WIR codes that put a serial instruction in force: the values its register must
    never commit behind the TAP."""
    return frozenset(i.code for i in wrapper.instructions if i.serial)


def check_parallel(wrapper: Wrapper1500, instruction: str | int) -> int:
    """The code of ``instruction`` (a name or a code) for ``wrapper``, refused when it is
    serial: behind the TAP the WBYs must stay on the WSO path."""
    code = wrapper.instruction(instruction).code if isinstance(instruction, str) else instruction
    found = wrapper.instruction(wrapper.instruction_of(code))
    if found.serial:
        raise WspTapError(
            f"{wrapper.name}: {found.name} is serial (its boundary register on WSO); behind "
            "the TAP only the parallel instructions and WS_BYPASS"
        )
    return code
