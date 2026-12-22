"""JTAG network-integrity patterns: the TCK-level program a production flow plays through the
TAP to test the TAP itself and the IJTAG network behind it, with the TDO it expects.

The TAP and the network are usually left out of scan (they run on TCK/TRST), and are tested
through TCK instead, with patterns derived from the network's own description. The program
here runs, in order:

1. ``reset_instruction``: TRST, then a DR scan of the reset instruction's register -- IDCODE
   (its value, then the fed sentinel after 32 bits), or BYPASS without one;
2. ``instruction_register``: the IR's capture pattern, then the fed sentinel after
   ``ir_width`` bits (its length); the scan loads BYPASS;
3. ``bypass``: BYPASS's captured 0 and one-bit delay;
4. ``opcode_<bits>``: every unimplemented opcode behaving as BYPASS (``exhaustive_opcodes``);
5. ``idcode``: an explicit IDCODE load (with IDCODE);
6. the TAP's own state machine and registers (``tap_paths``), each a raw TCK sequence:
   ``dr_paths`` (Run-Test/Idle held, a DR scan paused mid-register and resumed, Exit2-DR ->
   Update-DR, Update-DR -> Select-DR, Capture-DR -> Exit1-DR without a shift, then the
   register read whole again), ``ir_paths`` (the same for the IR, then Update-IR ->
   Select-DR), ``ir_capture_update`` (Capture-IR -> Exit1-IR -> Update-IR loads the capture
   pattern), ``select_ir_reset`` (Select-IR-Scan -> Test-Logic-Reset, held);
   ``idcode_hold``/``bypass_hold``/``ir_hold`` (each register held in Pause-DR/Pause-IR at
   0 and at 1 in every bit); ``idcode_capture``/``bypass_capture`` (each register captured
   while it holds the complement of its capture value). With the rest of the program, every
   one of the 32 TAP state transitions is taken;
7. ``network_closed``: the network's instruction (IJTAG_ACCESS, or EXTEST for a TAP without an
   ``ijtag_access_opcode``) with every SIB closed -- the network's length and continuity, by
   an over-shift probe (:mod:`warptap.sib_overshift`);
8. ``open_<slot>``: each SIB, and each ScanMux arm, opened alone from an all-closed network
   and probed the same way; then ``open_all``, every SIB outside a mux at once;
9. the network holding still (``network_hold``): ``extest`` and then ``sample_preload``, each a
   scan through BYPASS (without an ``ijtag_access_opcode``, only ``sample_preload``, where
   SAMPLE/PRELOAD puts the network's tail on TDO without selecting the network, so nothing
   moves but a trailing run of always-on registers, below), then ``network_hold`` (one scan
   through the network as the probes left it, paused holding an alternating pattern and then
   its complement, which ends by closing every SIB);
10. ``write_gate_<instrument>``: each WRITE instrument behind a SIB or a ScanMux arm, or in the
    segment of one, holding its value through the edge that closes it (``write_gate``, below);
11. ``write_readback_<instrument>``: each WRITE instrument, an always-on one included, written
    with an alternating pattern P and read back (Capture-DR captures what it last committed),
    then ~P, then 0 (``write_readback``);
12. ``tms_reset``: five TMS=1 cycles (no TRST), then the reset instruction's scan again --
    IEEE 1149.1's Test-Logic-Reset reload.

Every probe starts from an all-closed network: :func:`~warptap.sib_retarget.
stage_open_sequence` leaves an already-open SIB it isn't asked about open, so each probe is
preceded by one scan that closes whatever the last one opened.

``write_gate`` tests what a write and its read can't: while its gate is live a WRITE bit's
two flops hold the same value at every Update-DR and Capture-DR, so one that commits when it
shouldn't, or doesn't capture, reads back right. The edge that closes the register is the one
that must not commit, so the register, holding all 1s and then all 0s, is closed by a scan
that feeds it the complement, opened again by one that feeds as many extra bits of the
complement first (a closed register's cells still shift, so each holds the wrong value before
the capture), and read. It ends closed, at 0.

An always-on register, a bare :class:`~warptap.icl_model.InstrumentNode` in a chain (in the
scan path whenever its segment is, with no select bit), gets no probe of its own. Its cells
reach TDO in every scan that has its segment live: every network scan, for one at the top
level; for one in a SIB's segment or a mux arm's nested chain, the probes that open that SIB
or select that arm, those of the SIBs inside it, and the scans after them until the segment
closes again. Probes and close scans feed 0 into all the content on their path, so they commit
0 into each always-on WRITE register whose gate stays live across them: one at the top level
on every network scan, one in a segment while the scan keeps the segment live. The
:class:`~warptap.pdl_interpreter.PDLInterpreter` that builds ``write_readback`` therefore finds
the network as it assumes, all closed (after ``write_gate`` or ``network_hold``, or after one
close scan without them) with every WRITE register 0. With EXTEST selecting the network,
SAMPLE/PRELOAD shifts the run of top-level always-on registers after the last top-level SIB or
mux (:meth:`~warptap.sib_model.SibNetworkRegister.shift_unselected`): ``sample_preload`` shows
their captured bits, then what feeds the run (the frozen ``so`` of the slot before it, or TDI
when every top-level slot is always on), and is longer by the run's width.

The expected TDO comes from :class:`~warptap.tap_model.TapModel` with
:class:`~warptap.sib_model.SibNetworkRegister` registered under the network's instruction, and
under SAMPLE/PRELOAD the network's tail
(:meth:`~warptap.sib_model.SibNetworkRegister.shift_unselected`; BYPASS with IJTAG_ACCESS),
stepped through every TCK cycle. A READ instrument bound to a design signal (a *live* one,
always-on or not) captures a value the model can't know, so two models run in lockstep, their
live instruments capturing all 0s and all 1s; a TDO bit on which they disagree carries a live
value and is don't-care (``care=False``). Every scan through the network shifts at least its
live length, so the fed bits replace all of the chain's content: a captured value reaches TDO
but never a SIB's state or a WRITE register's commit, and the two models only ever disagree
bit-for-bit. ``live_values`` pins a live instrument to a known value instead.

**A boundary register** (``boundary``, a two-state plan, with ``TapConfig.has_boundary``) adds
design pins: the program drives every boundary input pin and expects what every output pin
reads while EXTEST drives it, a *version 2* program (:class:`PinColumn`). Before
``tms_reset`` it runs:

- ``boundary_sample``: SAMPLE captures the driven input pins, and the register's length shows
  in the sentinel;
- ``boundary_extest``: PRELOAD, then EXTEST with each value loaded into the output cells
  read at the pins and captured back, while the input cells capture pins that change;
- ``boundary_isolation``: DR scans under IDCODE, BYPASS and IJTAG_ACCESS leave what PRELOAD
  set (the register captures and updates under its own instructions only);
- ``boundary_hold``: a scan paused in the middle of the register and resumed;
- ``boundary_reset``: TRST clears the update stages;
- ``boundary_clock_reset`` (with clock cells or ``reset_pins``): SAMPLE captures the resets
  at both levels and the clocks at 0 and 1, the resets asserted while a clock moves.

An output is don't-care wherever EXTEST doesn't drive it -- the design does, which two
lockstep models (driving 0 and 1) can't know. Under SAMPLE the output cells capture the
design's value, so those bits are don't-care too.

What the program can't see: whatever a TAP register does while another instruction is
selected (every DR read starts with a capture), decodes of the opcodes Update-IR never
latches (it normalizes every unimplemented one to BYPASS), TDO outside the shift states,
and mostly a SIB's capture (it recaptures the state it last committed, which its shift bit
normally already holds). Nor, for a WRITE register with no edge that closes it (an always-on
one at the top level, or one in an arm on value 0), its commit gate and its capture. A fault
simulator grading the program finds those faults undetected.

A consumer plays :attr:`IntegrityProgram.cycles` one TCK period each: TMS, TDI and TRST_N
applied for the period, TDO sampled before its rising edge on a ``shift`` cycle, and passes
what it saw to :func:`check_integrity`. :meth:`IntegrityProgram.to_json` writes the same
program as a self-contained file for a consumer without warptap (FaultFlow's ``jtag``
command).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, NamedTuple, Optional, Sequence, Union

from warptap.bsr_model import TwoStateBoundaryRegister
from warptap.bsr_plan import BsrFunction, BsrPlan
from warptap.errors import WarptapError
from warptap.icl_model import (
    InstrumentDirection,
    InstrumentNode,
    ModuleInstance,
    PhysicalGraph,
    ScanMuxNode,
    SibNode,
    iter_instruments,
    validate_physical_graph,
)
from warptap.pdl_interpreter import PDLInterpreter
from warptap.sib_layout import compose_bits, layout_bit_length
from warptap.sib_model import SibNetworkRegister
from warptap.sib_overshift import build_overshift_ops, default_sentinel_pattern
from warptap.sib_retarget import open_path_to, stage_open_sequence
from warptap.tap_fsm import TapState
from warptap.tap_ir import GotoState, Runtest, ShiftDR, ShiftIR, bits_from_int, bits_to_int
from warptap.tap_ir_play import shift_op_ranges, to_cycles
from warptap.tap_model import (
    DEFAULT_IR_WIDTH,
    IDCODE_VALUE,
    OPCODE_EXTEST,
    OPCODE_IDCODE,
    OPCODE_IJTAG_ACCESS,
    OPCODE_SAMPLE_PRELOAD,
    Instruction,
    TapModel,
    bypass_opcode,
    idcode_value_error,
    ijtag_access_opcode_error,
)

PROGRAM_FORMAT = "warptap-tck-program"
PROGRAM_VERSION = 1
PROGRAM_VERSION_PINS = 2  # version 1 plus the design pins to drive and to check

# (tms, tdi, trst_n) per TCK cycle; both end in Run-Test/Idle.
TRST_LEAD_IN: tuple[tuple[int, int, int], ...] = ((0, 0, 0), (0, 0, 0), (0, 0, 1))
TMS_RESET_LEAD_IN: tuple[tuple[int, int, int], ...] = ((1, 0, 1),) * 5 + ((0, 0, 1),)

_IrOp = Union[GotoState, ShiftIR, ShiftDR, Runtest]

# Raw (tms, tdi) cycles for the paths tap_ir_play doesn't navigate (Pause, Exit2, ...).
_TO_SHIFT_DR = ((1, 0), (0, 0), (0, 0))  # Run-Test/Idle -> Select-DR -> Capture-DR -> Shift-DR
_TO_SHIFT_IR = ((1, 0), (1, 0), (0, 0), (0, 0))  # ... -> Select-IR -> Capture-IR -> Shift-IR
_EXIT1_TO_IDLE = ((1, 0), (0, 0))  # Exit1 -> Update -> Run-Test/Idle
# Exit1 -> Pause, held two more cycles -> Exit2 -> Shift again (DR or IR alike).
_PAUSE_AND_RESUME = ((0, 0), (0, 0), (0, 0), (1, 0), (0, 0))


def _raw(pairs: Iterable[tuple[int, int]]) -> tuple[tuple[int, int, int], ...]:
    return tuple((tms, tdi, 1) for tms, tdi in pairs)


def _shift_cycles(bits: Sequence[int]) -> list[tuple[int, int]]:
    """Shift-IR/Shift-DR cycles feeding ``bits``, the last one exiting to Exit1."""
    return [(int(k == len(bits) - 1), bit) for k, bit in enumerate(bits)]


def _ir_load(opcode: int, ir_width: int) -> list[tuple[int, int]]:
    return [*_TO_SHIFT_IR, *_shift_cycles(bits_from_int(opcode, ir_width)), *_EXIT1_TO_IDLE]


def _dr_scan_cycles(bits: int, tdi: int) -> list[tuple[int, int]]:
    return [*_TO_SHIFT_DR, *_shift_cycles(bits_from_int(tdi, bits)), *_EXIT1_TO_IDLE]


class _NetworkTail:
    """SAMPLE/PRELOAD's data register in a TAP whose network EXTEST selects: tap_core puts the
    network's tail on TDO. The network isn't selected, so nothing updates and no SIB or mux
    moves. Every instrument's cells capture
    (:meth:`~warptap.sib_model.SibNetworkRegister.capture_unselected`), and the trailing run of
    top-level always-on registers, the only cells between TDO and a frozen ``so`` (or TDI),
    shifts (:meth:`~warptap.sib_model.SibNetworkRegister.shift_unselected`); without such a
    run TDO is the frozen tail for the whole scan."""

    def __init__(self, network: SibNetworkRegister) -> None:
        self._network = network

    def capture(self) -> None:
        self._network.capture_unselected()

    def shift(self, tdi: int) -> int:
        return self._network.shift_unselected(tdi)

    def update(self) -> None:
        pass


class TapIntegrityError(WarptapError):
    """Raised for a program that can't be built from the given network and options, or an
    observed TDO stream that doesn't match the program's length."""


@dataclass(frozen=True)
class TapConfig:
    """The TAP the program targets -- ``rtl/tap_core.v``'s parameters. Its opcodes are
    :mod:`warptap.tap_model`'s (EXTEST 0, IDCODE 1, SAMPLE_PRELOAD 2, BYPASS all 1s), plus
    IJTAG_ACCESS at ``ijtag_access_opcode``: the network's instruction, with EXTEST and
    SAMPLE/PRELOAD decoding to BYPASS. The default,
    :data:`~warptap.tap_model.OPCODE_IJTAG_ACCESS`, is what
    :func:`~warptap.sib_insert.insert_sib_network` inserts by default;
    ``ijtag_access_opcode=None`` is a TAP whose network EXTEST selects, inserted with the same
    ``None``.

    ``has_boundary`` is a TAP with a two-state boundary register
    (``insert_bsr`` of a two-state plan): EXTEST and SAMPLE/PRELOAD select it, with or without
    an IJTAG network beside it on IJTAG_ACCESS. Without a network such a TAP has no
    IJTAG_ACCESS (``ijtag_access_opcode=None``)."""

    ir_width: int = DEFAULT_IR_WIDTH
    has_idcode: bool = True
    idcode_value: int = IDCODE_VALUE
    ijtag_access_opcode: Optional[int] = OPCODE_IJTAG_ACCESS
    has_boundary: bool = False

    def __post_init__(self) -> None:
        if self.has_idcode and (problem := idcode_value_error(self.idcode_value)):
            raise TapIntegrityError(problem)
        if self.ijtag_access_opcode is not None and (
            problem := ijtag_access_opcode_error(self.ijtag_access_opcode, self.ir_width)
        ):
            raise TapIntegrityError(problem)

    def implemented_opcodes(self) -> frozenset[int]:
        if self.ijtag_access_opcode is None:
            opcodes = {OPCODE_EXTEST, OPCODE_SAMPLE_PRELOAD, bypass_opcode(self.ir_width)}
        else:
            opcodes = {self.ijtag_access_opcode, bypass_opcode(self.ir_width)}
            if self.has_boundary:
                opcodes |= {OPCODE_EXTEST, OPCODE_SAMPLE_PRELOAD}
        if self.has_idcode:
            opcodes.add(OPCODE_IDCODE)
        return frozenset(opcodes)

    def network_opcode(self) -> int:
        """The opcode that selects the network: IJTAG_ACCESS's, or EXTEST's without one."""
        return OPCODE_EXTEST if self.ijtag_access_opcode is None else self.ijtag_access_opcode

    def model(self) -> TapModel:
        return TapModel(
            ir_width=self.ir_width,
            has_idcode=self.has_idcode,
            idcode_value=self.idcode_value,
            ijtag_access_opcode=self.ijtag_access_opcode,
            has_boundary=self.has_boundary,
        )


class PinColumn(NamedTuple):
    """One design pin of a version 2 program: ``value`` is one ``0``/``1`` per TCK cycle,
    driven for the period (an input), or what the pin reads before its rising edge where
    ``care`` is 1 (an output; ``value`` is 0 where it is 0). An inout is both, at different
    times: driven where ``drive`` is 1, read where ``care`` is 1."""

    port: str
    bit: Optional[int]  # the HDL bit number of a vector port, None for a 1-bit port
    direction: str  # "input" | "output" | "inout"
    value: str
    care: str = ""  # outputs and inouts only
    # An inout's ``drive``: 1 where the tester drives ``value`` onto the pad (the register
    # has released it), 0 where it doesn't. ``care`` is 1 where the pad is checked against
    # ``value`` (the register drives it); the two are never both 1.
    drive: str = ""

    @property
    def name(self) -> str:
        return self.port if self.bit is None else f"{self.port}[{self.bit}]"


class TckCycle(NamedTuple):
    tms: int
    tdi: int
    trst_n: int
    shift: bool  # resident in Shift-IR/Shift-DR for the period: TDO carries a bit
    tdo: int  # expected TDO; 0 unless ``shift``
    care: bool  # ``shift`` and the expected TDO doesn't depend on a live instrument
    test: str


class IntegrityTest(NamedTuple):
    name: str
    lead_in: tuple[tuple[int, int, int], ...]  # (tms, tdi, trst_n), ending in Run-Test/Idle
    ops: tuple[_IrOp, ...]  # played from Run-Test/Idle; empty for a program read from JSON
    pins: tuple[tuple[int, ...], ...] = ()  # the input pins' values per lead_in cycle


class IntegrityFailure(NamedTuple):
    test: str
    cycle: int  # index into IntegrityProgram.cycles
    expected: int
    observed: int  # -1 for anything other than 0 or 1 (an unknown value)
    pin: str = "tdo"  # or the output pin of a version 2 program


class IntegrityResult(NamedTuple):
    passed: bool
    compared: int  # care cycles compared
    failures: tuple[IntegrityFailure, ...]  # the first mismatch of each failing test


@dataclass(frozen=True)
class IntegrityProgram:
    tap: TapConfig
    tests: tuple[IntegrityTest, ...]
    cycles: tuple[TckCycle, ...]
    pins: tuple[PinColumn, ...] = ()  # a boundary design's: version 2

    def test_ranges(self) -> list[tuple[str, int, int]]:
        """``(name, start, stop)`` of each test's cycles, in program order."""
        ranges: list[tuple[str, int, int]] = []
        for index, cycle in enumerate(self.cycles):
            if ranges and ranges[-1][0] == cycle.test:
                ranges[-1] = (cycle.test, ranges[-1][1], index + 1)
            else:
                ranges.append((cycle.test, index, index + 1))
        return ranges

    def to_json(self) -> dict[str, Any]:
        """The program as JSON data: ``tap``, ``tests`` (name and cycle range), and one
        string of ``0``/``1`` per cycle field -- ``tms``, ``tdi``, ``trst_n``, ``shift``,
        ``tdo``, ``care`` -- each character one TCK cycle. ``tap`` has an
        ``ijtag_access_opcode`` only for a TAP with one; a ``tap`` without it, as every program
        for a TAP whose network EXTEST selects has, reads back as that TAP.

        A program with design pins is version 2: ``tap`` has ``has_boundary`` and ``pins``
        lists each pin (``port``, ``bit``, ``direction``, ``value``, and an output's
        ``care``), columns as the others (:class:`PinColumn`)."""

        def column(field: str) -> str:
            return "".join(str(int(getattr(cycle, field))) for cycle in self.cycles)

        tap: dict[str, Any] = {
            "ir_width": self.tap.ir_width,
            "has_idcode": self.tap.has_idcode,
            "idcode_value": self.tap.idcode_value,
        }
        if self.tap.ijtag_access_opcode is not None:
            tap["ijtag_access_opcode"] = self.tap.ijtag_access_opcode
        if self.tap.has_boundary:
            tap["has_boundary"] = True
        data = {
            "format": PROGRAM_FORMAT,
            "version": PROGRAM_VERSION_PINS if self.pins else PROGRAM_VERSION,
            "tap": tap,
            "tests": [
                {"name": name, "start": start, "stop": stop}
                for name, start, stop in self.test_ranges()
            ],
            **{field: column(field) for field in ("tms", "tdi", "trst_n", "shift", "tdo", "care")},
        }
        if self.pins:
            data["pins"] = [
                {
                    "port": pin.port,
                    "bit": pin.bit,
                    "direction": pin.direction,
                    "value": pin.value,
                    **({"care": pin.care} if pin.direction in ("output", "inout") else {}),
                    **({"drive": pin.drive} if pin.direction == "inout" else {}),
                }
                for pin in self.pins
            ]
        return data

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> IntegrityProgram:
        """The inverse of :meth:`to_json`. The tests carry only their names -- the cycles
        are the program."""
        version = data.get("version")
        if data.get("format") != PROGRAM_FORMAT or version not in (
            PROGRAM_VERSION,
            PROGRAM_VERSION_PINS,
        ):
            raise TapIntegrityError(
                f"not a {PROGRAM_FORMAT} v{PROGRAM_VERSION} or v{PROGRAM_VERSION_PINS} file "
                f"(format={data.get('format')!r}, version={version!r})"
            )
        columns = {f: str(data[f]) for f in ("tms", "tdi", "trst_n", "shift", "tdo", "care")}
        count = len(columns["tms"])
        if any(len(c) != count or set(c) - {"0", "1"} for c in columns.values()):
            raise TapIntegrityError("cycle columns must be equal-length strings of 0/1")
        test_of = [""] * count
        for entry in data["tests"]:
            for index in range(int(entry["start"]), int(entry["stop"])):
                test_of[index] = str(entry["name"])
        cycles = tuple(
            TckCycle(
                tms=int(columns["tms"][i]),
                tdi=int(columns["tdi"][i]),
                trst_n=int(columns["trst_n"][i]),
                shift=columns["shift"][i] == "1",
                tdo=int(columns["tdo"][i]),
                care=columns["care"][i] == "1",
                test=test_of[i],
            )
            for i in range(count)
        )
        tap = data["tap"]
        ijtag_access_opcode = tap.get("ijtag_access_opcode")
        pins: list[PinColumn] = []
        if version == PROGRAM_VERSION_PINS:
            for entry in data["pins"]:
                pin = PinColumn(
                    port=str(entry["port"]),
                    bit=None if entry["bit"] is None else int(entry["bit"]),
                    direction=str(entry["direction"]),
                    value=str(entry["value"]),
                    care=str(entry.get("care", "")),
                    drive=str(entry.get("drive", "")),
                )
                strings = [pin.value]
                strings += [pin.care] if pin.direction in ("output", "inout") else []
                strings += [pin.drive] if pin.direction == "inout" else []
                if pin.direction not in ("input", "output", "inout") or any(
                    len(s) != count or set(s) - {"0", "1"} for s in strings
                ):
                    raise TapIntegrityError(f"malformed pin column {pin.name!r}")
                if pin.direction == "inout" and any(
                    c == "1" and d == "1" for c, d in zip(pin.care, pin.drive)
                ):
                    raise TapIntegrityError(f"pin {pin.name!r} is driven where it is checked")
                pins.append(pin)
        return cls(
            tap=TapConfig(
                ir_width=int(tap["ir_width"]),
                has_idcode=bool(tap["has_idcode"]),
                idcode_value=int(tap["idcode_value"]),
                ijtag_access_opcode=(
                    None if ijtag_access_opcode is None else int(ijtag_access_opcode)
                ),
                has_boundary=bool(tap.get("has_boundary", False)),
            ),
            tests=tuple(
                IntegrityTest(str(entry["name"]), (), ()) for entry in data["tests"]
            ),
            cycles=cycles,
            pins=tuple(pins),
        )


def select_instruction(opcode: int, *, ir_width: int = DEFAULT_IR_WIDTH) -> list[_IrOp]:
    """Run-Test/Idle -> shift ``opcode`` into the instruction register -> Run-Test/Idle."""
    if not 0 <= opcode < (1 << ir_width):
        raise ValueError(f"opcode {opcode:#x} does not fit a {ir_width}-bit instruction register")
    return [
        GotoState(TapState.SHIFT_IR),
        ShiftIR(ir_width, tdi=opcode),
        GotoState(TapState.RUN_TEST_IDLE),
    ]


def build_integrity_program(
    graph: PhysicalGraph,
    root: ModuleInstance,
    *,
    tap: TapConfig = TapConfig(),
    live: Optional[Iterable[str]] = None,
    live_values: Optional[Mapping[str, int]] = None,
    margin: int = 8,
    exhaustive_opcodes: bool = True,
    write_readback: bool = True,
    tap_paths: bool = True,
    network_hold: bool = True,
    write_gate: bool = True,
    boundary: Optional[BsrPlan] = None,
    reset_pins: Optional[Mapping[str, int]] = None,
    wsp_chains: Optional[Mapping[str, Sequence[Any]]] = None,
    wsp_wir_reset: bool = False,
) -> IntegrityProgram:
    """The integrity program for ``graph`` (and ``root``, its dotted-address tree, for the
    write/readback tests) behind a TAP configured as ``tap``.

    ``wsp_chains``: for a linked ScanMux (:mod:`warptap.wsp_tap`), by its name, the IEEE
    1500 wrappers (:class:`~warptap.wsp1500_model.Wrapper1500`, WSI side first, with their
    boundary cells) of the chain it reaches. The program then models that chain as it is,
    its boundary registers included, and before ``tms_reset`` runs its 1500 integrity test
    through the TAP (:mod:`warptap.wsp_tap_integrity`), every WIR code loaded.
    ``wsp_wir_reset``: the network's reset clears each WIR's shift stage too (else the
    program takes it as unknown after a reset).

    ``boundary`` is the two-state plan ``insert_bsr`` gave the design, with a ``tap`` that
    ``has_boundary``: the program is then version 2, driving every boundary input pin and
    checking every boundary output pin while EXTEST drives it, and ends with the
    ``boundary_*`` tests (see the module docstring). ``graph`` may be empty (no IJTAG
    network, ``ijtag_access_opcode=None``).

    ``reset_pins`` names the boundary input pins that reset the chip, each with the level
    that asserts it: they are asserted during every TRST and released otherwise (not
    driven with the other pins' patterns). With them, or with clock cells
    (``observe_clocks``), a last ``boundary_clock_reset`` test samples the resets at both
    levels and the clocks at 0 and 1, the resets asserted while any clock moves.

    ``live`` names the READ instruments whose capture depends on the design; the default is
    every READ instrument bound to a design signal. ``live_values`` gives the captured value
    of some of them, which makes their bits care bits. ``margin`` is the number of sentinel
    bits fed past each register's length (at least 1: a register's length shows only when a
    fed bit comes back out). ``exhaustive_opcodes``, ``write_readback``, ``tap_paths``,
    ``network_hold`` and ``write_gate`` each include a group of tests (see the module
    docstring)."""
    if margin < 1:
        raise TapIntegrityError(f"margin must be >= 1, got {margin}")
    _check_boundary(graph, tap, boundary)
    resets = _check_reset_pins(boundary, reset_pins)
    validate_physical_graph(graph)
    instruments = {ins.name: ins for ins in iter_instruments(graph.chain)}
    live_names = _live_instruments(instruments, live)
    values = dict(live_values or {})
    unknown = sorted(set(values) - live_names)
    if unknown:
        raise TapIntegrityError(f"live_values names instruments that aren't live: {unknown}")
    for name, value in values.items():
        if not 0 <= value < (1 << instruments[name].width):
            raise TapIntegrityError(
                f"live value {value:#x} does not fit {name!r}'s {instruments[name].width} bits"
            )
    low = {n: values.get(n, 0) for n in live_names}
    high = {n: values.get(n, (1 << instruments[n].width) - 1) for n in live_names}
    tests = _integrity_tests(
        graph,
        root,
        instruments,
        tap,
        margin,
        exhaustive_opcodes=exhaustive_opcodes,
        write_readback=write_readback,
        tap_paths=tap_paths,
        network_hold=network_hold,
        write_gate=write_gate,
    )
    chains = dict(wsp_chains or {})
    if chains:
        from warptap.wsp_tap_integrity import wsp_tap_tests

        network = select_instruction(tap.network_opcode(), ir_width=tap.ir_width)
        for segment, wrappers in chains.items():
            # Before tms_reset, which stays last.
            tests[-1:-1] = wsp_tap_tests(
                graph,
                segment,
                wrappers,
                tap,
                margin=margin,
                exhaustive_opcodes=exhaustive_opcodes,
                lead_in=TRST_LEAD_IN,
                network_select=network,
            )
    if boundary is not None:
        # Before tms_reset, which stays last.
        tests[-1:-1] = _boundary_tests(graph, tap, boundary, margin, resets)
    cycles, pins = _expected_cycles(
        tests,
        tap,
        PhysicalGraph(chain=_recaptured(graph.chain, low)),
        PhysicalGraph(chain=_recaptured(graph.chain, high)),
        boundary,
        resets,
        chains,
        wsp_wir_reset,
    )
    return IntegrityProgram(tap=tap, tests=tuple(tests), cycles=tuple(cycles), pins=pins)


def check_integrity(
    program: IntegrityProgram,
    observed_tdo: Sequence[object],
    observed_pins: Optional[Mapping[str, Sequence[object]]] = None,
) -> IntegrityResult:
    """Compare ``observed_tdo`` (one TDO value per program cycle) with the expected TDO on
    every care cycle, and for a version 2 program ``observed_pins`` -- every output pin's
    value per cycle, by :attr:`PinColumn.name` -- with what it expects of them, naming the
    first mismatch of each failing test."""
    if len(observed_tdo) != len(program.cycles):
        raise TapIntegrityError(
            f"observed {len(observed_tdo)} TDO values for a {len(program.cycles)}-cycle program"
        )
    outputs = [pin for pin in program.pins if pin.direction in ("output", "inout")]
    seen_pins = dict(observed_pins or {})
    for pin in outputs:
        if len(seen_pins.get(pin.name, ())) != len(program.cycles):
            raise TapIntegrityError(
                f"the program expects output pin {pin.name!r}: give its value in every one of "
                f"the {len(program.cycles)} cycles (observed_pins)"
            )

    def value_of(seen: object) -> int:
        return int(seen) if isinstance(seen, int) and seen in (0, 1) else -1

    failures: list[IntegrityFailure] = []
    failed: set[str] = set()
    compared = 0
    for index, (cycle, seen) in enumerate(zip(program.cycles, observed_tdo)):
        checks = [("tdo", cycle.tdo, seen)] if cycle.care else []
        checks += [
            (pin.name, int(pin.value[index]), seen_pins[pin.name][index])
            for pin in outputs
            if pin.care[index] == "1"
        ]
        for name, expected, got in checks:
            compared += 1
            value = value_of(got)
            if value != expected and cycle.test not in failed:
                failed.add(cycle.test)
                failures.append(IntegrityFailure(cycle.test, index, expected, value, name))
    return IntegrityResult(passed=not failures, compared=compared, failures=tuple(failures))


def _check_boundary(
    graph: PhysicalGraph, tap: TapConfig, boundary: Optional[BsrPlan]
) -> None:
    if boundary is None:
        if tap.has_boundary:
            raise TapIntegrityError("a TapConfig with has_boundary needs the boundary plan")
        return
    if not tap.has_boundary:
        raise TapIntegrityError("a boundary plan needs TapConfig(has_boundary=True)")
    if boundary.output_style != "two_state":
        raise TapIntegrityError(
            "the boundary program covers a two_state plan "
            f"(build_bsr_plan(output_style='two_state')), not {boundary.output_style!r}"
        )
    if not boundary.cells:
        raise TapIntegrityError("the boundary plan has no cells")
    if graph.chain and tap.ijtag_access_opcode is None:
        raise TapIntegrityError(
            "beside a boundary register the IJTAG network is behind IJTAG_ACCESS: give its "
            "ijtag_access_opcode"
        )
    if not graph.chain and tap.ijtag_access_opcode is not None:
        raise TapIntegrityError(
            "a boundary register without an IJTAG network has no IJTAG_ACCESS: pass "
            "TapConfig(ijtag_access_opcode=None)"
        )


def _check_reset_pins(
    boundary: Optional[BsrPlan], reset_pins: Optional[Mapping[str, int]]
) -> dict[str, int]:
    resets = dict(reset_pins or {})
    if not resets:
        return {}
    if boundary is None:
        raise TapIntegrityError("reset_pins are boundary pins: pass the boundary plan")
    inputs = {c.port_name for c in boundary.cells if c.function is BsrFunction.INPUT}
    unknown = sorted(set(resets) - inputs)
    if unknown:
        raise TapIntegrityError(
            f"reset_pins {', '.join(unknown)}: not an input cell of the boundary plan"
        )
    for name, level in resets.items():
        if level not in (0, 1):
            raise TapIntegrityError(f"reset_pins {name!r}: the asserting level is 0 or 1")
    return resets


def _driven_cells(plan: BsrPlan) -> list:
    """The cells whose pins the program drives, in chain order: a column each. An inout's
    pad is driven (by the tester) wherever the register has released it."""
    return [
        c
        for c in plan.cells
        if c.function in (BsrFunction.INPUT, BsrFunction.CLOCK, BsrFunction.BIDIR)
    ]


class _Script:
    """A boundary test's raw TCK cycles, with the input pins' values for each."""

    def __init__(self, inputs: int) -> None:
        self._cycles: list[tuple[int, int, int]] = []
        self._pins: list[tuple[int, ...]] = []
        self._drive: tuple[int, ...] = (0,) * inputs

    def drive(self, values: Sequence[int]) -> None:
        self._drive = tuple(values)

    def raw(self, pairs: Iterable[tuple[int, int]]) -> None:
        for tms, tdi in pairs:
            self._cycles.append((tms, tdi, 1))
            self._pins.append(self._drive)

    def reset(self) -> None:
        for cycle in TRST_LEAD_IN:
            self._cycles.append(cycle)
            self._pins.append(self._drive)

    def test(self, name: str) -> IntegrityTest:
        return IntegrityTest(name, tuple(self._cycles), (), tuple(self._pins))


def _boundary_tests(
    graph: PhysicalGraph,
    tap: TapConfig,
    plan: BsrPlan,
    margin: int,
    resets: Mapping[str, int],
) -> list[IntegrityTest]:
    """The two-state boundary register's tests (see the module docstring), as raw TCK
    sequences. A shift's first bit ends in the last cell, nearest TDO."""
    ir_width = tap.ir_width
    count = len(plan.cells)
    driven = _driven_cells(plan)
    clocks = [c for c in driven if c.function is BsrFunction.CLOCK]
    data_pins = [
        c for c in driven
        if c.function in (BsrFunction.INPUT, BsrFunction.BIDIR) and c.port_name not in resets
    ]
    # The cells whose pins the register drives under EXTEST: outputs, and an inout's data
    # cell, whose control cell must hold 1 (load) for the register to drive the pad.
    outputs = [
        i
        for i, c in enumerate(plan.cells)
        if c.function in (BsrFunction.OUTPUT2, BsrFunction.BIDIR)
    ]
    controls = [c.disable_cell_index for c in plan.cells if c.function is BsrFunction.BIDIR]
    p = [(k + 1) % 2 for k in range(len(data_pins))]  # 1010...
    q = [(k + 1) % 2 for k in range(len(outputs))]
    not_p, not_q = [1 - v for v in p], [1 - v for v in q]
    zeros_in, ones_in = [0] * len(data_pins), [1] * len(data_pins)
    zeros_out, ones_out = [0] * len(outputs), [1] * len(outputs)

    def pins(values: Sequence[int], clock: int = 0, asserted: bool = False) -> list[int]:
        """A drive vector: ``values`` on the data pins, ``clock`` on every clock, and
        the reset pins asserted or released."""
        left = iter(values)
        vector = []
        for cell in driven:
            if cell.function is BsrFunction.CLOCK:
                vector.append(clock)
            elif cell.port_name in resets:
                level = resets[cell.port_name]
                vector.append(level if asserted else 1 - level)
            else:
                vector.append(next(left))
        return vector

    def load(values: Sequence[int]) -> int:
        """TDI value that leaves ``values`` in the output cells' shift bits. An inout's
        control cell holds 1 -- the register drives its pad -- unless every value is 0,
        which releases the pads."""
        cells = [0] * count
        for index, value in zip(outputs, values):
            cells[index] = value
        for index in controls:
            cells[index] = int(any(values))
        return bits_to_int(list(reversed(cells)))

    def ir(script: _Script, opcode: int) -> None:
        script.raw(_ir_load(opcode, ir_width))

    def dr(script: _Script, bits: int, tdi: int) -> None:
        script.raw(_dr_scan_cycles(bits, tdi))

    length = count + margin
    sentinel = default_sentinel_pattern(length)
    tests = []

    # SAMPLE captures every input pin; the length shows in the sentinel coming back.
    s = _Script(len(driven))
    s.drive(pins(p))
    ir(s, OPCODE_SAMPLE_PRELOAD)
    dr(s, length, sentinel)
    s.drive(pins(not_p))
    dr(s, length, sentinel)
    tests.append(s.test("boundary_sample"))

    # PRELOAD then EXTEST: the pins show the update stages, which the outputs capture back,
    # while the input cells capture the pins.
    s = _Script(len(driven))
    s.drive(pins(p))
    ir(s, OPCODE_SAMPLE_PRELOAD)
    dr(s, count, load(q))
    ir(s, OPCODE_EXTEST)
    s.drive(pins(not_p))
    dr(s, count, load(not_q))
    s.drive(pins(p))
    dr(s, count, load(zeros_out))
    dr(s, count, load(ones_out))
    s.drive(pins(ones_in))
    dr(s, count, load(zeros_out))
    if controls:
        dr(s, count, load(zeros_out))  # the pads were released: the tester drives them 1
    s.drive(pins(zeros_in))
    dr(s, length, sentinel)
    tests.append(s.test("boundary_extest"))

    # Scans under every other instruction leave what PRELOAD set: the register's capture
    # and update are the instruction's.
    s = _Script(len(driven))
    s.drive(pins(p))
    ir(s, OPCODE_SAMPLE_PRELOAD)
    dr(s, count, load(q))
    if tap.has_idcode:
        ir(s, OPCODE_IDCODE)
        bits = max(length, 32)
        dr(s, bits, (1 << bits) - 1)
    ir(s, bypass_opcode(ir_width))
    dr(s, length, (1 << length) - 1)
    if graph.chain:
        # All zeros: whatever is open in the network closes, and the only WRITE registers
        # that commit, always-on ones at the top level, commit 0.
        ir(s, tap.network_opcode())
        widths = sum(i.width for i in iter_instruments(graph.chain))
        bits = length + widths + 4 * len(_probe_targets(graph.chain))
        dr(s, bits, 0)
    ir(s, OPCODE_EXTEST)
    s.raw([(0, 0), (0, 0)])
    dr(s, count, load(q))
    tests.append(s.test("boundary_isolation"))

    # A scan paused in the middle of the register and resumed.
    s = _Script(len(driven))
    s.drive(pins(p))
    ir(s, OPCODE_EXTEST)
    data = bits_from_int(load(not_q), count)
    half = max(1, count // 2)
    s.raw(_TO_SHIFT_DR)
    s.raw(_shift_cycles(data[:half]))
    s.raw(_PAUSE_AND_RESUME)
    if data[half:]:
        s.raw(_shift_cycles(data[half:]))
    s.raw(_EXIT1_TO_IDLE)
    dr(s, count, load(zeros_out))
    tests.append(s.test("boundary_hold"))

    # TRST clears the update stages: EXTEST drives 0 until a PRELOAD.
    s = _Script(len(driven))
    s.drive(pins(p))
    ir(s, OPCODE_SAMPLE_PRELOAD)
    dr(s, count, load(ones_out))
    ir(s, OPCODE_EXTEST)
    s.raw([(0, 0), (0, 0)])
    s.reset()
    ir(s, OPCODE_EXTEST)
    s.raw([(0, 0), (0, 0)])
    dr(s, count, load(zeros_out))
    tests.append(s.test("boundary_reset"))

    # The clock and reset pins, last: the chip reset clears what the network holds. The
    # resets stay asserted while the clocks move, so the design is never clocked.
    if clocks or resets:
        s = _Script(len(driven))
        s.drive(pins(p))
        ir(s, OPCODE_SAMPLE_PRELOAD)
        s.drive(pins(p, asserted=True))
        dr(s, count, load(zeros_out))
        if clocks:
            s.drive(pins(p, clock=1, asserted=True))
            dr(s, count, load(zeros_out))
            s.drive(pins(p, asserted=True))
            s.raw([(0, 0), (0, 0)])  # the clocks fall, still reset
        s.drive(pins(p))
        dr(s, count, load(zeros_out))
        tests.append(s.test("boundary_clock_reset"))
    return tests


def _live_instruments(
    instruments: Mapping[str, InstrumentNode], live: Optional[Iterable[str]]
) -> set[str]:
    if live is None:
        return {
            name
            for name, ins in instruments.items()
            if ins.direction is InstrumentDirection.READ and ins.signal_bits
        }
    names = set(live)
    unknown = sorted(n for n in names if n not in instruments)
    if unknown:
        raise TapIntegrityError(f"live names unknown instruments: {unknown}")
    writes = sorted(n for n in names if instruments[n].direction is InstrumentDirection.WRITE)
    if writes:
        raise TapIntegrityError(
            f"live names WRITE instruments, which capture their own last write: {writes}"
        )
    return names


def _recaptured(chain: tuple, capture_of: Mapping[str, int]) -> tuple:
    """``chain`` with each instrument named in ``capture_of`` capturing that value, an
    always-on one included."""

    def instrument(ins: Optional[InstrumentNode]) -> Optional[InstrumentNode]:
        if ins is not None and ins.name in capture_of:
            return ins._replace(capture_value=capture_of[ins.name])
        return ins

    slots: list = []
    for slot in chain:
        if isinstance(slot, InstrumentNode):  # always on
            slots.append(instrument(slot))
        elif isinstance(slot, ScanMuxNode):
            arms = tuple(
                arm._replace(
                    instrument=instrument(arm.instrument),
                    nested=_recaptured(arm.nested, capture_of),
                )
                for arm in slot.arms
            )
            slots.append(slot._replace(arms=arms))
        else:
            slots.append(
                slot._replace(
                    instrument=instrument(slot.instrument),
                    nested=_recaptured(slot.nested, capture_of),
                )
            )
    return tuple(slots)


def _probe_targets(chain: tuple) -> list[tuple[str, Union[frozenset, dict]]]:
    """(name, open-set) for every SIB and every ScanMux arm, depth first. An always-on
    register has none: it is on the path in every probe that has its segment live."""
    targets: list[tuple[str, Union[frozenset, dict]]] = []
    for slot in chain:
        if isinstance(slot, InstrumentNode):  # always on
            continue
        if isinstance(slot, ScanMuxNode):
            for arm in slot.arms:
                value = arm.values[0]
                targets.append((f"{slot.mux_name}_{value}", {slot.mux_name: value}))
                targets.extend(_probe_targets(arm.nested))
        else:
            targets.append((slot.sib_name, frozenset({slot.sib_name})))
            targets.extend(_probe_targets(slot.nested))
    return targets


def _sibs_outside_muxes(chain: tuple) -> list[str]:
    names: list[str] = []
    for slot in chain:
        if isinstance(slot, SibNode):
            names.append(slot.sib_name)
            names.extend(_sibs_outside_muxes(slot.nested))
    return names


def _opened(graph: PhysicalGraph, target: Union[frozenset, dict]) -> dict:
    """What's physically open once ``target`` is reached from an all-closed network: the
    target plus its ancestors. Nothing for a mux arm claiming value 0 that needs no ancestor
    opened: it is selected with the network all closed."""
    rounds = stage_open_sequence(graph, target)
    return dict(rounds[-1]) if rounds else {}


def _close_all(graph: PhysicalGraph, opened: Union[frozenset, dict]) -> list[_IrOp]:
    """One DR scan, under the network's instruction, that closes every SIB (and bypasses every
    mux) open in ``opened``, content fed 0. A WRITE register behind a SIB or an arm, or in the
    segment of one, doesn't commit on the edge that closes it. A top-level always-on WRITE
    register commits that 0, as it does on every network scan."""
    if not opened:
        return []
    bits = compose_bits(graph, opened, {}, target_sib=None, payload_value=0)
    return [
        GotoState(TapState.SHIFT_DR),
        ShiftDR(layout_bit_length(graph, opened), tdi=bits_to_int(list(reversed(bits)))),
        GotoState(TapState.RUN_TEST_IDLE),
    ]


def _dotted_address(root: ModuleInstance, name: str) -> str:
    paths: list[str] = []

    def walk(node: ModuleInstance, prefix: str) -> None:
        for child in node.children:
            dotted = f"{prefix}.{child.name}" if prefix else child.name
            if child.instrument_name == name:
                paths.append(dotted)
            walk(child, dotted)

    walk(root, "")
    if len(paths) != 1:
        raise TapIntegrityError(
            f"instrument {name!r} has {len(paths)} addresses under {root.name!r}, need one"
        )
    return paths[0]


def _alternating(width: int) -> int:
    """0b...0101: bit 0 set, every other bit after it."""
    return sum(1 << k for k in range(0, width, 2))


def _dr_scan(bits: int, tdi: int) -> list[_IrOp]:
    return [
        GotoState(TapState.SHIFT_DR),
        ShiftDR(bits, tdi=tdi),
        GotoState(TapState.RUN_TEST_IDLE),
    ]


def _tap_path_tests(tap: TapConfig, margin: int) -> list[IntegrityTest]:
    """The TAP's state machine and its own registers, as raw TCK sequences. The reset
    instruction's register (IDCODE, or BYPASS without one) carries the DR paths."""
    ir_width = tap.ir_width
    reset_opcode = OPCODE_IDCODE if tap.has_idcode else bypass_opcode(ir_width)
    reset_bits = (32 if tap.has_idcode else 1) + margin
    sentinel = default_sentinel_pattern(reset_bits)
    fed = bits_from_int(sentinel, reset_bits)
    split = max(1, reset_bits // 4)
    tests = []

    seq = _ir_load(reset_opcode, ir_width) + [(0, 0), (0, 0)]  # Run-Test/Idle held
    seq += [*_TO_SHIFT_DR, *_shift_cycles(fed[:split]), *_PAUSE_AND_RESUME]
    seq += _shift_cycles(fed[split:])
    seq += [(0, 0), (1, 0), (1, 0)]  # Exit1 -> Pause -> Exit2 -> Update
    seq += [(1, 0), (0, 0), (1, 0), (1, 0), (0, 0)]  # -> Select -> Capture -> Exit1 -> Update
    seq += _dr_scan_cycles(reset_bits, sentinel)  # -> Idle; the register read whole again
    tests.append(IntegrityTest("dr_paths", _raw(seq), ()))

    ones = [1] * (ir_width + margin)  # BYPASS, fed through the IR's length
    split = max(1, ir_width // 2)
    seq = [*_TO_SHIFT_IR, *_shift_cycles(ones[:split]), *_PAUSE_AND_RESUME]
    seq += _shift_cycles(ones[split:])
    seq += [(0, 0), (1, 0), (1, 0)]  # Exit1-IR -> Pause-IR -> Exit2-IR -> Update-IR
    seq += [(1, 0), (0, 0), (0, 0)]  # Update-IR -> Select-DR -> Capture-DR -> Shift-DR
    seq += _shift_cycles(bits_from_int(default_sentinel_pattern(1 + margin), 1 + margin))
    seq += _EXIT1_TO_IDLE
    tests.append(IntegrityTest("ir_paths", _raw(seq), ()))

    # Capture-IR -> Exit1-IR -> Update-IR: the capture pattern itself is loaded.
    seq = [(1, 0), (1, 0), (0, 0), (1, 0), (1, 0), (0, 0)]
    seq += _dr_scan_cycles(reset_bits, sentinel)
    tests.append(IntegrityTest("ir_capture_update", _raw(seq), ()))

    # Select-IR-Scan -> Test-Logic-Reset, held there, from BYPASS.
    seq = _ir_load(bypass_opcode(ir_width), ir_width) + [(1, 0), (1, 0), (1, 0), (1, 0), (0, 0)]
    seq += _dr_scan_cycles(reset_bits, sentinel)
    tests.append(IntegrityTest("select_ir_reset", _raw(seq), ()))

    # Each register held in Pause at 0 and at 1 in every bit: an alternating pattern, then
    # its complement, each pushed out by the next.
    if tap.has_idcode:
        pattern = _alternating(32)
        seq = _ir_load(OPCODE_IDCODE, ir_width) + list(_TO_SHIFT_DR)
        seq += [*_shift_cycles(bits_from_int(pattern, 32)), *_PAUSE_AND_RESUME]
        seq += [*_shift_cycles(bits_from_int(~pattern, 32)), *_PAUSE_AND_RESUME]
        seq += [*_shift_cycles(bits_from_int(sentinel, reset_bits)), *_EXIT1_TO_IDLE]
        tests.append(IntegrityTest("idcode_hold", _raw(seq), ()))
    seq = _ir_load(bypass_opcode(ir_width), ir_width) + list(_TO_SHIFT_DR)
    seq += [*_shift_cycles([1]), *_PAUSE_AND_RESUME, *_shift_cycles([0, 0])]
    seq += [*_PAUSE_AND_RESUME, *_shift_cycles([1, 1]), *_EXIT1_TO_IDLE]
    tests.append(IntegrityTest("bypass_hold", _raw(seq), ()))
    pattern = _alternating(ir_width)
    seq = [*_TO_SHIFT_IR, *_shift_cycles(bits_from_int(pattern, ir_width)), *_PAUSE_AND_RESUME]
    seq += [*_shift_cycles(bits_from_int(~pattern, ir_width)), *_PAUSE_AND_RESUME]
    seq += [*_shift_cycles(ones), *_EXIT1_TO_IDLE]
    tests.append(IntegrityTest("ir_hold", _raw(seq), ()))

    # Each register captured while it holds the complement of what it captures.
    if tap.has_idcode:
        seq = _ir_load(OPCODE_IDCODE, ir_width) + _dr_scan_cycles(32, ~tap.idcode_value)
        seq += _dr_scan_cycles(reset_bits, sentinel)
        tests.append(IntegrityTest("idcode_capture", _raw(seq), ()))
    seq = _ir_load(bypass_opcode(ir_width), ir_width) + _dr_scan_cycles(2, 0b11)
    seq += _dr_scan_cycles(1 + margin, default_sentinel_pattern(1 + margin))
    tests.append(IntegrityTest("bypass_capture", _raw(seq), ()))
    return tests


def _trailing_always_on_bits(graph: PhysicalGraph) -> int:
    """The width of the run of top-level always-on registers after the last top-level SIB or
    mux (the whole chain's, if every top-level slot is always on): what SAMPLE/PRELOAD shifts
    when EXTEST selects the network."""
    bits = 0
    for slot in reversed(graph.chain):
        if not isinstance(slot, InstrumentNode):
            break
        bits += slot.width
    return bits


def _network_hold_tests(
    graph: PhysicalGraph, opened: Union[frozenset, dict], tap: TapConfig, margin: int
) -> list[IntegrityTest]:
    """SAMPLE/PRELOAD (with IJTAG_ACCESS, EXTEST and then SAMPLE/PRELOAD, both BYPASS there),
    then one scan under the network's instruction, paused through the network as ``opened``
    (what the probes left open), holding an alternating pattern and then its complement; the
    scan ends by closing every SIB.

    The board scans are ``len(graph.chain) + margin`` bits long, plus the width of the
    trailing run of top-level always-on registers. With EXTEST selecting the network,
    SAMPLE/PRELOAD shifts that run: TDO shows its captured bits, then what feeds it (the
    frozen ``so`` before it, or TDI) for the other ``len(graph.chain) + margin`` bits."""
    ir_width = tap.ir_width
    tests = []
    bits = len(graph.chain) + _trailing_always_on_bits(graph) + margin
    board = [("sample_preload", OPCODE_SAMPLE_PRELOAD)]
    if tap.ijtag_access_opcode is not None:
        board.insert(0, ("extest", OPCODE_EXTEST))
    for name, opcode in board:
        seq = _ir_load(opcode, ir_width)
        seq += _dr_scan_cycles(bits, default_sentinel_pattern(bits))
        tests.append(IntegrityTest(name, _raw(seq), ()))

    length = layout_bit_length(graph, opened)
    pattern = _alternating(length)
    close = list(reversed(compose_bits(graph, opened, {}, target_sib=None, payload_value=0)))
    seq = _ir_load(tap.network_opcode(), ir_width) + list(_TO_SHIFT_DR)
    seq += [*_shift_cycles(bits_from_int(pattern, length)), *_PAUSE_AND_RESUME]
    seq += [*_shift_cycles(bits_from_int(~pattern, length)), *_PAUSE_AND_RESUME]
    seq += [*_shift_cycles(close), *_EXIT1_TO_IDLE]
    tests.append(IntegrityTest("network_hold", _raw(seq), ()))
    return tests


def _write_gate_ops(graph: PhysicalGraph, ins: InstrumentNode) -> list[_IrOp]:
    """The WRITE register ``ins`` closed holding all 1s, then all 0s, each time by a scan that
    feeds it the complement, then opened by one that fills it with the complement before its
    capture, and read. From an all-closed network with every WRITE register 0, and back to it.
    Nothing for a register that closing every SIB and mux doesn't close: always on at the top
    level, or in an arm on value 0."""
    path = {step.name: step.value for step in open_path_to(graph, ins.name)}
    if not path or not list(path.values())[-1]:
        return []
    rounds = stage_open_sequence(graph, path)
    opened = rounds[-1]
    ones = (1 << ins.width) - 1

    def scan(now: dict, after: dict, value: int, lead: Sequence[int] = ()) -> list[_IrOp]:
        """One scan taking the network from ``now`` to ``after``, the register fed ``value``
        and every other register 0, after the ``lead`` bits, which run past the chain."""
        bits = compose_bits(
            graph, now, after, target_instrument=ins.name, payload_value=value
        )
        fed = [*lead, *reversed(bits)]
        return _dr_scan(len(fed), bits_to_int(fed))

    def reopen(fill: int) -> list[_IrOp]:
        ops: list[_IrOp] = []
        now: dict = {}
        for after in rounds:
            last = after is opened
            ops += scan(now, after, 0, [fill] * ins.width if last else ())
            now = after
        return ops

    ops = reopen(0) + scan(opened, opened, ones) + scan(opened, {}, 0)
    ops += reopen(0) + scan(opened, opened, 0) + scan(opened, {}, ones)  # reads the 1s
    ops += reopen(1) + scan(opened, opened, 0) + scan(opened, {}, 0)  # reads the 0s
    return ops


def _integrity_tests(
    graph: PhysicalGraph,
    root: ModuleInstance,
    instruments: Mapping[str, InstrumentNode],
    tap: TapConfig,
    margin: int,
    *,
    exhaustive_opcodes: bool,
    write_readback: bool,
    tap_paths: bool,
    network_hold: bool,
    write_gate: bool,
) -> list[IntegrityTest]:
    ir_width = tap.ir_width
    reset_dr = 32 if tap.has_idcode else 1

    def sentinel_scan(register_bits: int) -> list[_IrOp]:
        return _dr_scan(register_bits + margin, default_sentinel_pattern(register_bits + margin))

    tests = [IntegrityTest("reset_instruction", TRST_LEAD_IN, tuple(sentinel_scan(reset_dr)))]

    # The sentinel first, then BYPASS's opcode: what Update-IR loads is the last fed bits.
    fed = bits_from_int(default_sentinel_pattern(margin), margin) + [1] * ir_width
    ir_scan = [
        GotoState(TapState.SHIFT_IR),
        ShiftIR(ir_width + margin, tdi=bits_to_int(fed)),
        GotoState(TapState.RUN_TEST_IDLE),
    ]
    tests.append(IntegrityTest("instruction_register", (), tuple(ir_scan)))
    tests.append(IntegrityTest("bypass", (), tuple(sentinel_scan(1))))

    if exhaustive_opcodes:
        for opcode in range(1 << ir_width):
            if opcode not in tap.implemented_opcodes():
                ops = select_instruction(opcode, ir_width=ir_width) + sentinel_scan(1)
                tests.append(IntegrityTest(f"opcode_{opcode:0{ir_width}b}", (), tuple(ops)))

    if tap.has_idcode:
        ops = select_instruction(OPCODE_IDCODE, ir_width=ir_width) + sentinel_scan(32)
        tests.append(IntegrityTest("idcode", (), tuple(ops)))

    if tap_paths:
        tests.extend(_tap_path_tests(tap, margin))

    if graph.chain:
        network = select_instruction(tap.network_opcode(), ir_width=ir_width)
        probe = build_overshift_ops(graph, frozenset(), margin=margin)
        tests.append(IntegrityTest("network_closed", (), tuple(network + probe)))
        opened: dict = {}
        targets = _probe_targets(graph.chain)
        every_sib = _sibs_outside_muxes(graph.chain)
        if len(every_sib) > 1:
            targets.append(("all", frozenset(every_sib)))
        for name, target in targets:
            ops = _close_all(graph, opened) + build_overshift_ops(graph, target, margin=margin)
            opened = _opened(graph, target)
            tests.append(IntegrityTest(f"open_{name}", (), tuple(ops)))

        if network_hold:
            tests.extend(_network_hold_tests(graph, opened, tap, margin))
            opened = {}  # network_hold closes every SIB

        writes = [i for i in instruments.values() if i.direction is InstrumentDirection.WRITE]
        for ins in writes:
            ones = (1 << ins.width) - 1
            committed = {ones, 0, _alternating(ins.width), _alternating(ins.width) ^ ones}
            clash = sorted(committed & set(ins.forbidden))
            if clash:
                raise TapIntegrityError(
                    f"{ins.name}'s tests would commit {', '.join(f'{v:#b}' for v in clash)}, "
                    "which it must never take"
                )
        # write_gate and the interpreter start from an all-closed network with every WRITE
        # register 0. network_hold, or the close scan here, leaves it all closed, and the tests
        # before commit nothing but 0: their scans feed 0 into all the content on their path, so
        # an always-on WRITE register that commits on them commits 0.
        closing = _close_all(graph, opened)
        if write_gate:
            for ins in writes:
                ops = _write_gate_ops(graph, ins)
                if ops:
                    tests.append(IntegrityTest(f"write_gate_{ins.name}", (), tuple(closing + ops)))
                    closing = []

        if write_readback and writes:
            pdl = PDLInterpreter(graph, root)
            for ins in writes:
                start = len(pdl.program)
                dotted = _dotted_address(root, ins.name)
                pattern = _alternating(ins.width)
                for value in (pattern, pattern ^ ((1 << ins.width) - 1), 0):
                    pdl.iTarget(dotted)
                    pdl.iWrite(value)
                    pdl.iApply()
                    pdl.iTarget(dotted)
                    pdl.iRead(value)
                    pdl.iApply()
                ops = closing + list(pdl.program[start:])
                closing = []
                tests.append(IntegrityTest(f"write_readback_{ins.name}", (), tuple(ops)))

    tests.append(IntegrityTest("tms_reset", TMS_RESET_LEAD_IN, tuple(sentinel_scan(reset_dr))))
    return tests


class _Pins:
    """The pin columns of a boundary design's program, built cycle by cycle: the input
    pins as driven, each output pin's value where both lockstep boundary models agree
    that EXTEST drives it, and each inout pad's: driven by the tester under EXTEST while the
    register has released it (the drive vector's value for it), else checked against the
    value the register drives."""

    def __init__(
        self,
        plan: BsrPlan,
        registers: Sequence[TwoStateBoundaryRegister],
        resets: Mapping[str, int],
    ) -> None:
        self.plan = plan
        self.registers = list(registers)
        self.inputs = _driven_cells(plan)
        self.index_of = [plan.cells.index(c) for c in self.inputs]
        self.pads = {k for k, c in enumerate(self.inputs) if c.function is BsrFunction.BIDIR}
        self.pad_drive: dict[int, list[str]] = {k: [] for k in self.pads}
        self.pad_care: dict[int, list[str]] = {k: [] for k in self.pads}
        self.outputs = [
            i for i, c in enumerate(plan.cells) if c.function is BsrFunction.OUTPUT2
        ]
        self.driven: list[list[str]] = [[] for _ in self.inputs]
        self.values: list[list[str]] = [[] for _ in self.outputs]
        self.cares: list[list[str]] = [[] for _ in self.outputs]
        # A pin no test drives idles: 0, or released for a reset.
        self.asserted = {
            i: resets[c.port_name]
            for i, c in enumerate(self.inputs)
            if c.port_name in resets
        }
        self.idle = [
            1 - self.asserted[i] if i in self.asserted else 0
            for i in range(len(self.inputs))
        ]

    def cycle(
        self, drive: Sequence[int], models: Sequence[TapModel], trst_n: int = 1
    ) -> None:
        """One TCK period, before its rising edge: ``drive`` the input pins and the pads,
        and record what the outputs read. The resets are asserted while TRST is."""
        values = list(drive) if drive else list(self.idle)
        if not trst_n:
            for index, level in self.asserted.items():
                values[index] = level
        extest = models[0].instruction is Instruction.EXTEST
        for k, (column, cell, value) in enumerate(zip(self.driven, self.inputs, values)):
            if k not in self.pads:
                column.append(str(value))
                for register in self.registers:
                    register.set_pin(cell.port_name, cell.bit, value)
                continue
            index = self.index_of[k]
            chip = self.registers[0].drives(index, extest=extest)
            if chip != self.registers[1].drives(index, extest=extest):
                raise TapIntegrityError(
                    f"the boundary models disagree on whether pad {cell.port_name!r} is driven"
                )
            # Outside EXTEST the design drives the pad, which the models don't know: the tester
            # leaves it alone. Under EXTEST it drives the pad the register has released.
            tester = extest and not chip
            for register in self.registers:
                register.set_pad(cell.port_name, cell.bit, value if tester else None)
            driven = str(value) if tester else "0"
            if chip:
                driven = str(self.registers[0].pin_value(index, extest=extest))
            column.append(driven)
            self.pad_drive[k].append("1" if tester else "0")
            self.pad_care[k].append("1" if chip else "0")
        for value_column, care_column, index in zip(self.values, self.cares, self.outputs):
            low, high = (r.pin_value(index, extest=extest) for r in self.registers)
            care = extest and low == high
            value_column.append(str(low) if care else "0")
            care_column.append("1" if care else "0")

    def columns(self) -> tuple[PinColumn, ...]:
        inputs = tuple(
            PinColumn(c.port_name, c.bit, "input", "".join(column))
            for k, (c, column) in enumerate(zip(self.inputs, self.driven))
            if k not in self.pads
        )
        pads = tuple(
            PinColumn(
                self.inputs[k].port_name,
                self.inputs[k].bit,
                "inout",
                "".join(self.driven[k]),
                "".join(self.pad_care[k]),
                "".join(self.pad_drive[k]),
            )
            for k in sorted(self.pads)
        )
        outputs = tuple(
            PinColumn(
                self.plan.cells[index].port_name,
                self.plan.cells[index].bit,
                "output",
                "".join(values),
                "".join(cares),
            )
            for index, values, cares in zip(self.outputs, self.values, self.cares)
        )
        return inputs + outputs + pads


def _expected_cycles(
    tests: Sequence[IntegrityTest],
    tap: TapConfig,
    low: PhysicalGraph,
    high: PhysicalGraph,
    boundary: Optional[BsrPlan] = None,
    resets: Optional[Mapping[str, int]] = None,
    chains: Optional[Mapping[str, Sequence[Any]]] = None,
    wir_reset: bool = False,
) -> tuple[list[TckCycle], tuple[PinColumn, ...]]:
    """Step two lockstep models (live instruments capturing all 0s / all 1s, the design
    driving its boundary outputs 0 / 1, and a 1500 wrapper chain's boundary cells taking 0 /
    1) through every test, one TCK cycle at a time. Also checks each PDL read expectation
    against them."""
    pairs = []
    registers: list[TwoStateBoundaryRegister] = []
    for graph, core in ((low, 0), (high, 1)):
        model = tap.model()
        arms = None
        if chains:
            from warptap.wsp_tap import WspChainArm

            arms = {
                name: WspChainArm(wrappers, cfi=core, wir_reset=wir_reset)
                for name, wrappers in chains.items()
            }
        network = SibNetworkRegister(graph, arms)
        model.register_data_register(model.network_instruction, network)
        if graph.chain and tap.ijtag_access_opcode is None:
            model.register_data_register(Instruction.SAMPLE_PRELOAD, _NetworkTail(network))
        if boundary is not None:
            register = TwoStateBoundaryRegister(boundary, core=core)
            model.register_data_register(Instruction.EXTEST, register.view(extest=True))
            model.register_data_register(
                Instruction.SAMPLE_PRELOAD, register.view(extest=False)
            )
            registers.append(register)
        pairs.append((model, network))

    pins = None if boundary is None else _Pins(boundary, registers, resets or {})
    models = [model for model, _network in pairs]
    cycles: list[TckCycle] = []
    for test in tests:
        for position, (tms, tdi, trst_n) in enumerate(test.lead_in):
            if not trst_n:
                for model, network in pairs:
                    model.reset()
                    network.reset()
                for register in registers:
                    register.reset()
            if pins is not None:
                pins.cycle(test.pins[position] if test.pins else (), models, trst_n)
            if not trst_n:
                cycles.append(TckCycle(tms, tdi, 0, False, 0, False, test.name))
            else:
                cycles.append(_tick(pairs, tms, tdi, test.name))
        if pairs[0][0].state is not TapState.RUN_TEST_IDLE:
            raise TapIntegrityError(f"test {test.name!r} does not start in Run-Test/Idle")
        first = len(cycles)
        for tms, tdi in to_cycles(list(test.ops)):
            if pins is not None:
                pins.cycle((), models)
            cycles.append(_tick(pairs, tms, tdi, test.name))
        _check_reads(test, cycles[first:])
    return cycles, () if pins is None else pins.columns()


def _tick(pairs: list, tms: int, tdi: int, test: str) -> TckCycle:
    shift = pairs[0][0].state in (TapState.SHIFT_IR, TapState.SHIFT_DR)
    tdos = []
    for model, network in pairs:
        tdos.append(model.tick(tms, tdi))
        network.end_tck()
    low_tdo, high_tdo = tdos
    # A 1500 wrapper chain's register may be unknown (None): no care.
    care = shift and low_tdo == high_tdo and low_tdo is not None
    return TckCycle(tms, tdi, 1, shift, int(low_tdo or 0) if shift else 0, care, test)


def _check_reads(test: IntegrityTest, cycles: Sequence[TckCycle]) -> None:
    """A PDL iRead's expected value (an op's tdo/mask) must be what the models shift out:
    the program's own consistency check, not a check of any hardware."""
    shift_ops = [op for op in test.ops if isinstance(op, (ShiftIR, ShiftDR))]
    for op, (start, bits) in zip(shift_ops, shift_op_ranges(list(test.ops))):
        if op.mask is None or op.tdo is None:
            continue
        window = cycles[start : start + bits]
        if not all(c.care for k, c in enumerate(window) if (op.mask >> k) & 1):
            raise TapIntegrityError(f"test {test.name!r} reads a live bit")
        seen = sum(c.tdo << k for k, c in enumerate(window))
        if (seen ^ op.tdo) & op.mask:
            raise TapIntegrityError(
                f"test {test.name!r}: the network model shifts out {seen:#x} where the PDL "
                f"read expects {op.tdo:#x} (mask {op.mask:#x})"
            )
