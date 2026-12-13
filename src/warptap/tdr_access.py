"""Plain IEEE 1149.1 data registers, for chips too small for an IJTAG network: each register
(a TDR) has an instruction of its own, and that instruction puts the register's instrument
cells straight between TDI and TDO. No SIB, no network.

:func:`insert_tdr_access` inserts it: a TAP (``rtl/tap_core_tdr.v``) and, for each
:class:`TdrSpec`, the cells the IJTAG insertion uses for the same instruments
(``instrument_write`` or ``instrument_write_clr`` for a WRITE bit, ``bc1_shift_only`` or
``bc1_shift_only_sync`` for a READ bit). It returns the Verilog and a :class:`TdrAccess`, which
says what was built and gives the ``tap_ir`` ops that use it (``select``, ``write``, ``read``),
for :func:`~warptap.tap_ir_stil.to_stil` and the other pattern writers. ``to_bsdl(...,
tdr=access)`` describes the TAP.

**Opcodes.** The IR is 4 bits. EXTEST (``0000``), SAMPLE/PRELOAD (``0010``), IDCODE (``0001``,
also the Capture-IR pattern, so it stays taken without IDCODE) and BYPASS (``1111``) are
reserved, which leaves 12, ``0011`` to ``1110``. A register without an opcode gets the lowest
one free, in the order given. EXTEST and SAMPLE/PRELOAD select BYPASS: there is no boundary
register. ``has_idcode=False`` leaves out the 32-bit IDCODE register, and the TAP resets to
BYPASS.

**Bit order.** A register's cells run from TDI in the order its instruments are listed, each
instrument's bit 0 nearest TDI, as a SIB's instrument does. A DR scan's bit ``i`` (bit ``i`` of
``ShiftDR.tdi``: the ``i``-th bit shifted in, and the ``i``-th bit out on TDO) is the cell
``i`` places from TDO. :meth:`TdrAccess.layout` lists the register in that order and
:meth:`TdrAccess.dr_value` builds a DR value from instrument values; use them rather than
working the order out.

**Every scan of a register commits all its WRITE bits** (their update latch takes the
register's instruction as its gate), reads included. :meth:`TdrAccess.write` and
:meth:`TdrAccess.read` therefore shift each WRITE bit's last value back in. They know only the
writes made through them since the access was planned, which matches the hardware after a TRST:
a chip reset (``chip_reset``) clears the WRITE bits without the model seeing it, so write them
again after one.

**What a scan does to the other registers.** Their cells shift (capture and shift aren't
gated, as in the IJTAG insertion), but nothing commits there and the next scan of the register
captures first, so none of it shows.

No ICL or PDL is written for this TAP: :class:`~warptap.pdl_interpreter.PDLInterpreter` reaches
instruments through one network instruction, not an instruction per register.
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple, Union

from warptap.errors import WarptapError
from warptap.icl_model import InstrumentDirection, InstrumentNode
from warptap.netlist import Bit, Netlist
from warptap.sib_insert import (
    _BC1_SHIFT_ONLY,
    _BC1_SHIFT_ONLY_SYNC,
    _CHIP_RESET_INVERT_CELL,
    _CHIP_RESET_SYNC_CELL,
    _INSTRUMENT_WRITE,
    _INSTRUMENT_WRITE_CLR,
    _RTL_DIR,
    _TAP_CORE_CELL,
    _TCK_RESET_SYNC,
    SibInsertError,
    _bit_cell_name,
    _check_cell_names,
    _import_template,
    _insert_leaf_instrument_bits,
)
from warptap.sib_plan import InstrumentSpec
from warptap.tap_fsm import TapState
from warptap.tap_ir import GotoState, ShiftDR, ShiftIR
from warptap.tap_model import (
    CAPTURE_IR_PATTERN,
    DEFAULT_IR_WIDTH,
    DEFAULT_TDO_DRIVE,
    IDCODE_VALUE,
    OPCODE_EXTEST,
    OPCODE_IDCODE,
    OPCODE_SAMPLE_PRELOAD,
    Instruction,
    TapModel,
    bypass_opcode,
    check_tdo_drive,
    idcode_value_error,
)
from warptap.tap_ports import TCK, TDI, TMS, TRST_N, add_tdo_pin
from warptap.yosys_io import ingest, ingest_with_params, write_verilog_from_json

_TAP_CORE_TDR = "tap_core_tdr"
_IR_WIDTH = DEFAULT_IR_WIDTH

# Opcodes no register may take, with what holds each.
_RESERVED = {
    OPCODE_EXTEST: "EXTEST",
    OPCODE_SAMPLE_PRELOAD: "SAMPLE/PRELOAD",
    OPCODE_IDCODE: "IDCODE, and the Capture-IR pattern",
    bypass_opcode(_IR_WIDTH): "BYPASS",
}
_FREE_OPCODES = [op for op in range(1 << _IR_WIDTH) if op not in _RESERVED]

# Names a register may not have: the BSDL's own registers and instructions.
_TAKEN_NAMES = frozenset({
    "BYPASS", "BOUNDARY", "DEVICE_ID", "EXTEST", "SAMPLE", "PRELOAD", "IDCODE", "USERCODE",
    "IJTAG_ACCESS", "IJTAG_NETWORK", "INTEST", "RUNBIST", "CLAMP", "HIGHZ",
})


class TdrAccessError(WarptapError):
    """A register set, or a value, that :mod:`warptap.tdr_access` can't build or shift."""


class TdrSpec(NamedTuple):
    """One plain JTAG data register: ``instruments`` in TDI-to-TDO order, selected by its own
    instruction, ``opcode`` (``None``: the lowest one free). ``name`` names the instruction and
    the register in the BSDL, upper-cased."""

    name: str
    instruments: Tuple[InstrumentSpec, ...]
    opcode: Optional[int] = None


class TdrRegister(NamedTuple):
    """A planned register: its opcode settled and its instruments as the model's nodes."""

    name: str
    opcode: int
    instruments: Tuple[InstrumentNode, ...]

    @property
    def length(self) -> int:
        return sum(i.width for i in self.instruments)


def _bsdl_identifier(name: object) -> bool:
    from warptap.bsdl_emit import _IDENTIFIER, _VHDL_RESERVED

    return isinstance(name, str) and bool(_IDENTIFIER.match(name)) and name.lower() not in _VHDL_RESERVED


def _node(spec: InstrumentSpec, register: str) -> InstrumentNode:
    where = f"instrument {spec.name!r} of register {register!r}"
    if spec.always_on:
        raise TdrAccessError(f"{where}: always_on is for IJTAG networks; every TDR is always on")
    if not isinstance(spec.width, int) or isinstance(spec.width, bool) or spec.width < 1:
        raise TdrAccessError(f"{where} has width {spec.width!r}: it needs at least 1 bit")
    if spec.signal_bits and len(spec.signal_bits) != spec.width:
        raise TdrAccessError(f"{where} has {len(spec.signal_bits)} signal_bits but width {spec.width}")
    if spec.direction is InstrumentDirection.WRITE and not spec.signal_bits:
        raise TdrAccessError(f"{where} is a WRITE instrument with no signal_bits: nothing to drive")
    if spec.capture_sync and spec.direction is InstrumentDirection.WRITE:
        raise TdrAccessError(f"{where} is a WRITE instrument with capture_sync")
    return InstrumentNode(
        name=spec.name, width=spec.width, capture_value=spec.capture_value,
        direction=spec.direction, signal_bits=tuple(spec.signal_bits),
        aliases=tuple(spec.aliases), capture_sync=spec.capture_sync,
    )


def plan_tdr_access(
    registers: Sequence[TdrSpec], *, has_idcode: bool = True, idcode_value: int = IDCODE_VALUE
) -> TdrAccess:
    """Check ``registers`` and settle their opcodes, without a netlist: what
    :func:`insert_tdr_access` builds, and its ops. Raises :class:`TdrAccessError` naming the
    problem: no register, a register without instruments, a name that isn't a BSDL identifier
    or is a standard one, a repeated register or instrument name, an opcode that doesn't fit
    the 4-bit IR or is a standard instruction's, two registers on one opcode, more registers
    than the 12 free opcodes, or an instrument insertion can't build."""
    if not registers:
        raise TdrAccessError("give at least one register")
    if has_idcode and (problem := idcode_value_error(idcode_value)):
        raise TdrAccessError(problem)
    names: Dict[str, str] = {}
    instrument_names: Dict[str, str] = {}
    given: Dict[int, str] = {}
    for spec in registers:
        if not _bsdl_identifier(spec.name):
            raise TdrAccessError(
                f"register name {spec.name!r} is not a BSDL identifier (a letter, then letters, "
                "digits and single underscores; not a VHDL reserved word)"
            )
        upper = spec.name.upper()
        if upper in _TAKEN_NAMES:
            raise TdrAccessError(f"register name {spec.name!r} is {upper}, a standard BSDL name")
        if upper in names:
            raise TdrAccessError(f"register name {spec.name!r} is used twice ({names[upper]!r})")
        names[upper] = spec.name
        if not spec.instruments:
            raise TdrAccessError(f"register {spec.name!r} has no instrument")
        for instrument in spec.instruments:
            if instrument.name in instrument_names:
                raise TdrAccessError(
                    f"instrument name {instrument.name!r} is in registers "
                    f"{instrument_names[instrument.name]!r} and {spec.name!r}"
                )
            instrument_names[instrument.name] = spec.name
        if spec.opcode is None:
            continue
        op = spec.opcode
        if not isinstance(op, int) or isinstance(op, bool) or not 0 <= op < (1 << _IR_WIDTH):
            raise TdrAccessError(
                f"opcode {op!r} of register {spec.name!r} doesn't fit the {_IR_WIDTH}-bit "
                "instruction register"
            )
        if op in _RESERVED:
            raise TdrAccessError(
                f"opcode {op:0{_IR_WIDTH}b} of register {spec.name!r} is {_RESERVED[op]}'s"
            )
        if op in given:
            raise TdrAccessError(
                f"registers {given[op]!r} and {spec.name!r} both have opcode {op:0{_IR_WIDTH}b}"
            )
        given[op] = spec.name
    if len(registers) > len(_FREE_OPCODES):
        raise TdrAccessError(
            f"{len(registers)} registers, and the {_IR_WIDTH}-bit instruction register has "
            f"{len(_FREE_OPCODES)} opcodes for them"
        )
    free = iter(op for op in _FREE_OPCODES if op not in given)
    planned = tuple(
        TdrRegister(
            spec.name,
            spec.opcode if spec.opcode is not None else next(free),
            tuple(_node(i, spec.name) for i in spec.instruments),
        )
        for spec in registers
    )
    return TdrAccess(tuple(registers), planned, has_idcode=has_idcode, idcode_value=idcode_value)


def _check_value(instrument: InstrumentNode, value: object, register: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value < (1 << instrument.width):
        raise TdrAccessError(
            f"{value!r} for instrument {instrument.name!r} of register {register!r} doesn't "
            f"fit its {instrument.width} bits"
        )
    return value


class TdrAccess:
    """What :func:`insert_tdr_access` built, and the ops that use it (see the module docstring
    for the bit order and what a scan commits). Every op list starts and ends in
    Run-Test/Idle; :meth:`select` first, :meth:`write` and :meth:`read` then scan the selected
    register (an IR scan stays in force until the next one)."""

    def __init__(
        self,
        specs: Tuple[TdrSpec, ...],
        registers: Tuple[TdrRegister, ...],
        *,
        has_idcode: bool,
        idcode_value: int,
    ) -> None:
        self.specs = specs
        self.registers = registers
        self.has_idcode = has_idcode
        self.idcode_value = idcode_value
        self.ir_width = _IR_WIDTH
        self._by_name = {r.name: r for r in registers}
        self._committed: Dict[str, int] = {}

    def register(self, name: str) -> TdrRegister:
        try:
            return self._by_name[name]
        except KeyError:
            raise TdrAccessError(f"no register {name!r}") from None

    def layout(self, register: str) -> List[Tuple[str, int]]:
        """``(instrument, bit)`` of each DR bit of ``register``: entry ``i`` is the cell ``i``
        places from TDO, DR bit ``i``."""
        cells = [(i.name, k) for i in self.register(register).instruments for k in range(i.width)]
        return cells[::-1]

    def dr_value(self, register: str, values: Mapping[str, int]) -> int:
        """The DR value with each named instrument's value in its cells, 0 elsewhere."""
        reg = self.register(register)
        by_name = {i.name: i for i in reg.instruments}
        for name, value in values.items():
            if name not in by_name:
                raise TdrAccessError(f"instrument {name!r} is not in register {register!r}")
            _check_value(by_name[name], value, register)
        return sum(
            ((values.get(name, 0) >> bit) & 1) << i
            for i, (name, bit) in enumerate(self.layout(register))
        )

    def committed(self, register: str) -> Dict[str, int]:
        """Each WRITE instrument of ``register`` and the value it holds, as far as this access
        knows (0 until written)."""
        return {
            i.name: self._committed.get(i.name, 0)
            for i in self.register(register).instruments
            if i.direction is InstrumentDirection.WRITE
        }

    def select(self, register: str) -> list:
        """Load ``register``'s instruction."""
        return [
            GotoState(TapState.SHIFT_IR),
            ShiftIR(self.ir_width, tdi=self.register(register).opcode),
            GotoState(TapState.RUN_TEST_IDLE),
        ]

    def _scan(self, register: str, tdo: Optional[int] = None, mask: Optional[int] = None) -> list:
        reg = self.register(register)
        return [
            GotoState(TapState.SHIFT_DR),
            ShiftDR(reg.length, tdi=self.dr_value(register, self.committed(register)), tdo=tdo, mask=mask),
            GotoState(TapState.RUN_TEST_IDLE),
        ]

    def write(self, register: str, values: Mapping[str, int]) -> list:
        """One DR scan of the selected ``register`` that commits ``values`` (WRITE
        instruments only) and every other WRITE instrument's last value."""
        reg = self.register(register)
        by_name = {i.name: i for i in reg.instruments}
        for name, value in values.items():
            if name not in by_name:
                raise TdrAccessError(f"instrument {name!r} is not in register {register!r}")
            if by_name[name].direction is not InstrumentDirection.WRITE:
                raise TdrAccessError(f"instrument {name!r} is a READ instrument: it can't be written")
            _check_value(by_name[name], value, register)
        self._committed.update(values)
        return self._scan(register)

    def read(self, register: str, expected: Mapping[str, int]) -> list:
        """One DR scan of the selected ``register`` that expects ``expected`` from the named
        instruments (``tdo``/``mask`` on the ``ShiftDR``; the others are don't-care) and
        commits every WRITE instrument's last value. What a WRITE instrument reads back is its
        value before this scan."""
        tdo = self.dr_value(register, expected)
        mask = sum(1 << i for i, (name, _bit) in enumerate(self.layout(register)) if name in expected)
        return self._scan(register, tdo=tdo, mask=mask)

    def tap_model(self) -> Tuple[TapModel, TdrModel]:
        """A fresh TAP model of what was inserted, reset and in Run-Test/Idle as after a
        TRST and one TCK with TMS=0, and the registers' model, which follows the RTL's
        commits (not this access's own record)."""
        tap = _TdrTapModel(self)
        registers = TdrModel(self.registers)
        for reg in self.registers:
            tap.register_data_register(reg.name, registers.data_register(reg.name))
        tap.reset()
        tap.tick(0, 0)
        return tap, registers


class _TdrTapModel(TapModel):
    """``TapModel`` for ``rtl/tap_core_tdr.v``: a register's opcode latches as the register's
    name; EXTEST, SAMPLE/PRELOAD and every other opcode as BYPASS."""

    def __init__(self, access: TdrAccess) -> None:
        super().__init__(has_idcode=access.has_idcode, idcode_value=access.idcode_value)
        self._opcodes = {r.opcode: r.name for r in access.registers}
        self._names = {r.name: r.opcode for r in access.registers}

    def _decode(self, opcode: int):
        if opcode in self._opcodes:
            return self._opcodes[opcode]
        if self.has_idcode and opcode == OPCODE_IDCODE:
            return Instruction.IDCODE
        return Instruction.BYPASS

    def instruction_opcode(self) -> int:
        if isinstance(self.instruction, str):
            return self._names[self.instruction]
        if self.instruction is Instruction.IDCODE:
            return OPCODE_IDCODE
        return bypass_opcode(self.ir_width)


class _Cells:
    """One register's cells, TDI side first: each a (instrument, bit) with a shift and a
    committed bit."""

    def __init__(self, register: TdrRegister) -> None:
        self.instruments = register.instruments
        self.cells = [(i, k) for i in register.instruments for k in range(i.width)]
        self.shift_ff = [0] * len(self.cells)
        self.po = [0] * len(self.cells)

    def capture(self) -> None:
        for n, (instrument, bit) in enumerate(self.cells):
            if instrument.direction is InstrumentDirection.WRITE:
                self.shift_ff[n] = self.po[n]
            else:
                self.shift_ff[n] = (instrument.capture_value >> bit) & 1

    def shift(self, tdi: int) -> int:
        tdo = self.shift_ff[-1]
        self.shift_ff = [tdi & 1] + self.shift_ff[:-1]
        return tdo

    def update(self) -> None:
        for n, (instrument, _bit) in enumerate(self.cells):
            if instrument.direction is InstrumentDirection.WRITE:
                self.po[n] = self.shift_ff[n]


class TdrModel:
    """The registers' model: one data register per TDR, for ``TapModel.register_data_register``,
    and the value each WRITE instrument commits. A READ instrument captures its
    ``capture_value``."""

    def __init__(self, registers: Sequence[TdrRegister]) -> None:
        self._registers = {r.name: _Cells(r) for r in registers}

    def data_register(self, name: str) -> _Cells:
        return self._registers[name]

    def committed(self, instrument: str) -> int:
        for cells in self._registers.values():
            values = [b for (i, _k), b in zip(cells.cells, cells.po) if i.name == instrument]
            if values:
                return sum(b << k for k, b in enumerate(values))
        raise TdrAccessError(f"no instrument {instrument!r}")


def _cell_prefix(register: TdrRegister, instrument: InstrumentNode) -> str:
    return f"warptap_tdr_{register.name}_{instrument.name}"


def insert_tdr_network(
    netlist: Netlist,
    top: str,
    access: TdrAccess,
    *,
    tdo_drive: str = DEFAULT_TDO_DRIVE,
    chip_reset: str | None = None,
    chip_reset_active_low: bool = True,
    yosys_command: str | None = None,
) -> None:
    """Insert ``access``'s TAP and registers into ``top`` of ``netlist`` (in place): the five
    JTAG pins, ``tap_core_tdr`` (cell ``warptap_tap_core``) and, per register, its instruments'
    cells ``warptap_tdr_<register>_<instrument>_inst_<k>``. A WRITE cell's update gate is its
    register's ``tdr_select``; ``chip_reset`` and ``tdo_drive`` are as in
    :func:`~warptap.sib_insert.insert_sib_network`."""
    check_tdo_drive(tdo_drive)
    top_mod = netlist.module(top)
    if chip_reset is not None:
        port = next((p for p in top_mod.ports() if p.name == chip_reset), None)
        if port is None or port.direction != "input" or len(port.bits) != 1:
            raise TdrAccessError(f"chip_reset {chip_reset!r} is not a single-bit input of {top!r}")
    cells: list = [(_TAP_CORE_CELL, "the TAP controller")]
    if chip_reset is not None:
        if not chip_reset_active_low:
            cells.append((_CHIP_RESET_INVERT_CELL, "the chip reset inverter"))
        cells.append((_CHIP_RESET_SYNC_CELL, "the chip reset synchronizer"))
    for reg in access.registers:
        for instrument in reg.instruments:
            owner = f"bit of instrument {instrument.name!r} (register {reg.name!r})"
            cells += [(_bit_cell_name(_cell_prefix(reg, instrument), k), owner) for k in range(instrument.width)]
    try:
        _check_cell_names(cells)
    except SibInsertError as exc:
        raise TdrAccessError(str(exc)) from exc
    ports = {p.name: p.bits for p in top_mod.ports()}
    for reg in access.registers:
        for instrument in reg.instruments:
            for binding in instrument.signal_bits:
                if binding.port_name not in ports or not 0 <= binding.bit < len(ports[binding.port_name]):
                    raise TdrAccessError(
                        f"instrument {instrument.name!r} binds {binding.port_name}[{binding.bit}], "
                        f"which {top!r} doesn't have"
                    )

    chparams = {
        "N_TDR": len(access.registers),
        "TDR_OPCODES": sum(r.opcode << (k * _IR_WIDTH) for k, r in enumerate(access.registers)),
    }
    if not access.has_idcode:
        chparams["HAS_IDCODE"] = 0
    elif access.idcode_value != IDCODE_VALUE:
        chparams["IDCODE_VALUE"] = access.idcode_value
    raw = ingest_with_params(
        [_RTL_DIR / f"{_TAP_CORE_TDR}.v"], _TAP_CORE_TDR, chparams, yosys_command=yosys_command
    )
    mod = netlist.add_module(_TAP_CORE_TDR, raw["modules"][_TAP_CORE_TDR])
    mod.data.get("attributes", {}).pop("top", None)
    mod.set_module_attribute("keep_hierarchy", 1)
    mod.set_module_attribute("keep", 1)
    instruments = [i for r in access.registers for i in r.instruments]
    if any(i.direction is not InstrumentDirection.WRITE for i in instruments):
        _import_template(netlist, _BC1_SHIFT_ONLY, yosys_command=yosys_command)
    if any(i.capture_sync for i in instruments):
        _import_template(netlist, _BC1_SHIFT_ONLY_SYNC, yosys_command=yosys_command)
    if any(i.direction is InstrumentDirection.WRITE for i in instruments):
        _import_template(
            netlist, _INSTRUMENT_WRITE if chip_reset is None else _INSTRUMENT_WRITE_CLR,
            yosys_command=yosys_command,
        )
    if chip_reset is not None:
        _import_template(netlist, _TCK_RESET_SYNC, yosys_command=yosys_command)

    tck_bits = top_mod.add_port(TCK, "input")
    tms_bits = top_mod.add_port(TMS, "input")
    tdi_bits = top_mod.add_port(TDI, "input")
    trst_n_bits = top_mod.add_port(TRST_N, "input")
    tdo_connections = add_tdo_pin(top_mod, tdo_drive)
    tap_state_bits = top_mod.new_wire(4, name="warptap_tap_state")
    current_instruction_bits = top_mod.new_wire(_IR_WIDTH, name="warptap_current_instruction")
    capture_dr_bits = top_mod.new_wire(1, name="warptap_capture_dr")
    shift_dr_bits = top_mod.new_wire(1, name="warptap_shift_dr")
    update_dr_bits = top_mod.new_wire(1, name="warptap_update_dr")
    select_bits = top_mod.new_wire(len(access.registers), name="warptap_tdr_select")

    clr_n_bits: list[Bit] | None = None
    if chip_reset is not None:
        chip_rst_n_bits: list[Bit] = list(ports[chip_reset])
        if not chip_reset_active_low:
            inverted = top_mod.new_wire(1, name="warptap_chip_reset_n")
            top_mod.add_cell(
                _CHIP_RESET_INVERT_CELL, "$not",
                parameters={"A_SIGNED": 0, "A_WIDTH": 1, "Y_WIDTH": 1},
                port_directions={"A": "input", "Y": "output"},
                connections={"A": chip_rst_n_bits, "Y": inverted},
            )
            chip_rst_n_bits = inverted
        clr_n_bits = top_mod.new_wire(1, name="warptap_chip_reset_clr_n")
        top_mod.add_cell(
            _CHIP_RESET_SYNC_CELL, _TCK_RESET_SYNC,
            port_directions={"tck": "input", "trst_n": "input", "chip_rst_n": "input", "clr_n": "output"},
            connections={
                "tck": tck_bits, "trst_n": trst_n_bits, "chip_rst_n": chip_rst_n_bits, "clr_n": clr_n_bits,
            },
        )
        top_mod.set_keep(cell_name=_CHIP_RESET_SYNC_CELL)

    detached: dict[str, list[Bit]] = {}
    tails: list[Bit] = []
    for k, reg in enumerate(access.registers):
        prev = tdi_bits
        for instrument in reg.instruments:
            prev = _insert_leaf_instrument_bits(
                top_mod, instrument,
                gate_desc=f"in register {reg.name!r}",
                instance_prefix=_cell_prefix(reg, instrument),
                entry_bits=prev, select_bits=select_bits[k : k + 1],
                base_attributes={"warptap_tdr_register": reg.name, "warptap_tdr_instrument": instrument.name},
                tck_bits=tck_bits, trst_n_bits=trst_n_bits,
                capture_dr_bits=capture_dr_bits, shift_dr_bits=shift_dr_bits,
                update_dr_bits=update_dr_bits,
                port_bits_by_name=ports, detached_bits_by_port=detached,
                clr_n_bits=clr_n_bits,
            )
        tails.extend(prev)

    top_mod.add_cell(
        _TAP_CORE_CELL, _TAP_CORE_TDR,
        port_directions={
            "tck": "input", "tms": "input", "tdi": "input", "trst_n": "input",
            **dict.fromkeys(tdo_connections, "output"),
            "tap_state": "output", "current_instruction": "output",
            "capture_dr": "output", "shift_dr": "output", "update_dr": "output",
            "tdr_select": "output", "tdr_tdo": "input",
        },
        connections={
            "tck": tck_bits, "tms": tms_bits, "tdi": tdi_bits, "trst_n": trst_n_bits,
            **tdo_connections, "tap_state": tap_state_bits,
            "current_instruction": current_instruction_bits,
            "capture_dr": capture_dr_bits, "shift_dr": shift_dr_bits, "update_dr": update_dr_bits,
            "tdr_select": select_bits, "tdr_tdo": tails,
        },
    )
    top_mod.set_keep(cell_name=_TAP_CORE_CELL)


def insert_tdr_access(
    sources: List[Union[Path, str]],
    top_module: str,
    registers: Sequence[TdrSpec],
    *,
    has_idcode: bool = True,
    idcode_value: int = IDCODE_VALUE,
    chip_reset: str | None = None,
    chip_reset_active_low: bool = True,
    tdo_drive: str = DEFAULT_TDO_DRIVE,
    use_sv: bool = False,
    yosys_command: str | None = None,
    port_renames: dict[str, str] | None = None,
) -> Tuple[str, TdrAccess]:
    """Ingest ``sources``, insert a TAP with a plain data register per :class:`TdrSpec`
    (see the module docstring), and return the inserted Verilog and the :class:`TdrAccess`
    that describes it. The keyword arguments are
    :func:`~warptap.pipeline.insert_test_access`'s; ``has_idcode=False`` leaves out the IDCODE
    register. Raises :class:`TdrAccessError` for registers it can't build (see
    :func:`plan_tdr_access`), and ValueError for an unknown ``tdo_drive``."""
    check_tdo_drive(tdo_drive)
    access = plan_tdr_access(registers, has_idcode=has_idcode, idcode_value=idcode_value)
    netlist = Netlist.from_json(ingest(sources, top_module, yosys_command=yosys_command, use_sv=use_sv))
    if port_renames:
        top_mod = netlist.module(top_module)
        for old_name, new_name in port_renames.items():
            top_mod.rename_port(old_name, new_name)
    insert_tdr_network(
        netlist, top_module, access, tdo_drive=tdo_drive, chip_reset=chip_reset,
        chip_reset_active_low=chip_reset_active_low, yosys_command=yosys_command,
    )
    return write_verilog_from_json(netlist.to_json(), yosys_command=yosys_command), access


__all__ = [
    "TdrAccess",
    "TdrAccessError",
    "TdrModel",
    "TdrRegister",
    "TdrSpec",
    "insert_tdr_access",
    "insert_tdr_network",
    "plan_tdr_access",
]

assert CAPTURE_IR_PATTERN == OPCODE_IDCODE  # why IDCODE's opcode stays reserved
