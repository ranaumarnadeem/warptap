"""Python behavioral model of an inserted boundary-scan chain (implementation_plan.md §7
Stage 3), implementing ``warptap.tap_model``'s ``DataRegister`` protocol so it can be plugged
into ``TapModel.register_data_register(Instruction.EXTEST, ...)``: the extension point
``TapModelError`` already names. Used by ``tests/test_bsr_insert_cross_sim.py`` to
cross-simulate against the real inserted RTL; not used by ``bsr_insert.py`` itself, which only
ever emits RTL.
"""

from __future__ import annotations

from warptap.bsr_plan import BsrCell, BsrFunction, BsrPlan


class _CellState:
    __slots__ = ("cell", "shift_ff", "po")

    def __init__(self, cell: BsrCell):
        self.cell = cell
        self.shift_ff = 0
        self.po = 0


class BoundaryScanRegister:
    """Models the whole inserted chain as one ``DataRegister``, matching how
    ``tap_core.v`` sees it: a single serial path from TDI, through every
    :class:`~warptap.bsr_plan.BsrCell` in ``cell_number`` order, to
    ``external_dr_tdo``. ``plan.cells`` must contain only INPUT/CONTROL/OUTPUT3
    cells (v1 scope: BIDIR isn't modeled here yet, matching ``bsr_insert.py``)."""

    def __init__(self, plan: BsrPlan):
        for cell in plan.cells:
            if cell.function not in (
                BsrFunction.INPUT,
                BsrFunction.CONTROL,
                BsrFunction.OUTPUT3,
            ):
                raise NotImplementedError(
                    f"BoundaryScanRegister does not yet model {cell.function}"
                )
        self._states = [_CellState(c) for c in plan.cells]
        self._ports = {p.name: p for p in plan.ports}
        self._functional_inputs: dict[str, int] = {}

    def reset(self) -> None:
        """Zero every cell's shift/update state, matching rtl/bc1_full.v's and
        rtl/bc1_shift_only.v's own `trst_n` reset behavior. Callers driving this
        model alongside a TapModel should call this whenever they call
        TapModel.reset(), because TapModel.reset() resets only its own FSM/IR state and
        its built-in BYPASS/IDCODE registers, never a register plugged in with
        register_data_register()."""
        for state in self._states:
            state.shift_ff = 0
            state.po = 0

    def set_functional_inputs(self, values: dict[str, int]) -> None:
        """Set the live value each INPUT/OUTPUT3 cell observes, keyed by the cell's
        real ``port_name``: the whole port's value as an integer, its least significant bit
        the port's first bit in Yosys order (``d[0]`` of ``input [3:0] d``). Call this every
        cycle before ticking the owning ``TapModel``, mirroring how the real RTL's
        ``pi``/``func_in`` ports are continuously live, not just sampled once at capture
        time."""
        self._functional_inputs = values

    def _observed_value(self, cell: BsrCell) -> int:
        if cell.function is BsrFunction.CONTROL:
            return 1  # matches bsr_insert.py's fixed func_in for v1 control cells
        value = self._functional_inputs.get(cell.port_name, 0)
        if cell.bit is None:
            return value
        return (value >> self._ports[cell.port_name].position(cell.bit)) & 1

    def capture(self) -> None:
        for state in self._states:
            state.shift_ff = self._observed_value(state.cell)

    def shift(self, tdi: int) -> int:
        if not self._states:
            return tdi
        tdo = self._states[-1].shift_ff
        incoming = tdi
        for state in self._states:
            incoming, state.shift_ff = state.shift_ff, incoming
        return tdo

    def update(self) -> None:
        for state in self._states:
            if state.cell.function in (BsrFunction.CONTROL, BsrFunction.OUTPUT3):
                state.po = state.shift_ff

    def pin_drive_value(
        self, port_name: str, *, extest_mode: bool, bit: int | None = None
    ) -> int | str | None:
        """What ``port_name``'s real pin currently reads (bit ``bit`` of a multi-bit port,
        its HDL bit number): the driven ``0``/``1`` value, or ``"z"`` if tri-stated (its
        paired control cell's effective enable is 0). ``None`` if ``port_name`` isn't an
        OUTPUT3 port at all.

        Mirrors ``y = EN ? A : 1'bz`` with both ``A`` (the output3 cell's
        ``pin_out``) and ``EN`` (the control cell's ``pin_out``) independently
        following ``extest_mode ? po : func_in``. Outside EXTEST the control
        cell's ``func_in`` is the fixed constant ``1`` (v1, matching
        ``bsr_insert.py``), so the driver is always enabled in normal mode; under
        EXTEST, whether it's enabled depends on whatever was last shifted into the
        control cell's ``po`` via Update-DR, which starts disabled on reset
        (``safe_value=0``'s whole point), not enabled by default."""
        output_state = None
        control_state = None
        for state in self._states:
            if state.cell.bit != bit:
                continue
            if state.cell.function is BsrFunction.OUTPUT3 and state.cell.port_name == port_name:
                output_state = state
            elif (
                state.cell.function is BsrFunction.CONTROL
                and state.cell.port_name == f"{port_name}_oe"
            ):
                control_state = state
        if output_state is None:
            return None

        a_value = output_state.po if extest_mode else self._observed_value(output_state.cell)
        en_value = control_state.po if (extest_mode and control_state is not None) else 1
        return a_value if en_value else "z"


class _BoundaryView:
    """A :class:`TwoStateBoundaryRegister` as the data register of one instruction: under
    EXTEST the output cells capture what they drive."""

    def __init__(self, register: "TwoStateBoundaryRegister", extest: bool) -> None:
        self._register = register
        self._extest = extest

    def capture(self) -> None:
        self._register.capture(extest=self._extest)

    def shift(self, tdi: int) -> int:
        return self._register.shift(tdi)

    def update(self) -> None:
        self._register.update()


class TwoStateBoundaryRegister:
    """A two-state plan's chain (``build_bsr_plan(output_style="two_state")``): per cell a
    shift bit, and for an output or an inout's cells an update stage. Input pins take the
    values :meth:`set_pin` gives them (0 until set); the design's own drive of every output --
    and of an inout's enable and data -- is ``core`` (0 or 1), unknown to this model, so run
    two with 0 and 1 and trust only what they agree on. Register ``view(extest=True)`` with
    ``TapModel`` under EXTEST and ``view(extest=False)`` under SAMPLE_PRELOAD.

    An inout's pad is driven by the register under EXTEST while its control cell's update
    stage is 1, with its bidir cell's; otherwise by the tester, which :meth:`set_pad` says
    (None: it doesn't drive, the pad floats). The bidir cell captures the pad, the control
    cell the enable the pad's driver reads. Outside EXTEST both depend on the design, and
    so does a floating pad: ``core`` stands for them."""

    def __init__(self, plan: BsrPlan, *, core: int = 0) -> None:
        if plan.output_style != "two_state":
            raise NotImplementedError("TwoStateBoundaryRegister models a two_state plan")
        self.cells = list(plan.cells)
        self._core = core & 1
        self._pins: dict[tuple[str, int | None], int] = {}
        self._pads: dict[tuple[str, int | None], int | None] = {}
        self._shift = [0] * len(self.cells)
        self._update = [0] * len(self.cells)

    def reset(self) -> None:
        """TRST: every shift bit and update stage 0."""
        self._shift = [0] * len(self.cells)
        self._update = [0] * len(self.cells)

    def view(self, *, extest: bool) -> _BoundaryView:
        return _BoundaryView(self, extest)

    def set_pin(self, port_name: str, bit: int | None, value: int) -> None:
        self._pins[(port_name, bit)] = value & 1

    def set_pad(self, port_name: str, bit: int | None, value: int | None) -> None:
        """What the tester drives onto an inout pad (None: nothing)."""
        self._pads[(port_name, bit)] = None if value is None else value & 1

    def drives(self, index: int, *, extest: bool) -> bool:
        """Whether the register drives the pad of bidir cell ``index``: under EXTEST, with
        its control cell's update stage at 1. Outside EXTEST the design drives it, if at
        all, which this model doesn't know."""
        control = self.cells[index].disable_cell_index
        return bool(extest and control is not None and self._update[control])

    def pin_value(self, index: int, *, extest: bool) -> int:
        """What cell ``index`` captures: an output's pin (its update stage under EXTEST, else
        the design's drive), an inout's pad, or the enable of an inout's driver (see the
        class)."""
        cell = self.cells[index]
        if cell.function is BsrFunction.CONTROL:
            return self._update[index] if extest else self._core
        if cell.function is BsrFunction.BIDIR:
            if self.drives(index, extest=extest):
                return self._update[index]
            tester = self._pads.get((cell.port_name, cell.bit))
            return self._core if not extest or tester is None else tester
        return self._update[index] if extest else self._core

    def capture(self, *, extest: bool) -> None:
        for i, cell in enumerate(self.cells):
            if cell.function in (BsrFunction.INPUT, BsrFunction.CLOCK):
                self._shift[i] = self._pins.get((cell.port_name, cell.bit), 0)
            else:
                self._shift[i] = self.pin_value(i, extest=extest)

    def shift(self, tdi: int) -> int:
        if not self.cells:
            return tdi
        tdo = self._shift[-1]
        self._shift = [tdi & 1, *self._shift[:-1]]
        return tdo

    def update(self) -> None:
        for i, cell in enumerate(self.cells):
            if cell.function in (BsrFunction.OUTPUT2, BsrFunction.CONTROL, BsrFunction.BIDIR):
                self._update[i] = self._shift[i]
