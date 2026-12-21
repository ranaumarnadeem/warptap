"""SIB network insertion: the impure surgery phase (implementation_plan.md §7 Stage 4).
Given a :class:`~warptap.icl_model.PhysicalGraph` (from ``sib_plan.build_sib_plan``), imports
``tap_core.v``, ``sib_cell.v``, ``bc1_shift_only.v``, and ``instrument_write.v`` as
hierarchical submodules (the same "hand-author once, capture as JSON" mechanism
``bsr_insert.py`` established), instantiates one SIB per :class:`~warptap.icl_model.SibNode`
plus one chained instrument-bit cell per instrument bit, and wires the whole network into
``tap_core``'s ``external_dr_tdo`` input, exactly as ``insert_bsr()`` does for the
boundary-scan chain. Each instrument is either READ (a ``bc1_shift_only`` cell, ``pi`` tied to
a fixed-value stub or fanned out from a real host port) or WRITE (an ``instrument_write`` cell,
``pin_out`` wired onto a real host port in place of that port's prior drivers) --
implementation_plan.md §7 Stage 9's real (non-stub) functional-instrument extension.

Deliberately fully independent of ``bsr_insert.py``/``tap_core.v`` (implementation_plan.md
§7 Stage 4's own scoping decision): reuses ``external_dr_tdo`` directly, and edits no Stage 1-3
file: the network's own instruction is ``tap_core``'s EXTEST and SAMPLE/PRELOAD decode, given
another opcode (see below). ``_import_template`` is duplicated rather than shared (exactly two
occurrences -- the textbook "rule of three" case for not extracting yet).

The network is selected by one instruction only. By default that is IJTAG_ACCESS, a dedicated
instruction at :func:`insert_sib_network`'s ``ijtag_access_opcode``
(:data:`warptap.tap_model.OPCODE_IJTAG_ACCESS`, ``1100``), so a board-level EXTEST can't reach
the network. ``tap_core`` is imported with that opcode in both ``OPCODE_EXTEST`` and
``OPCODE_SAMPLE_PRELOAD`` (:func:`_import_tap_core`): it is then the only opcode routed to
``external_dr_tdo``, and EXTEST's and SAMPLE/PRELOAD's own opcodes match nothing at Update-IR
and load BYPASS. With ``ijtag_access_opcode=None`` (the EXTEST mode, the default up to warptap
0.0.6), ``tap_core`` keeps its own opcodes and EXTEST selects the network; SAMPLE_PRELOAD, which
``tap_core`` also routes to ``external_dr_tdo``, then has no working data register (its model
has none either).

``tap_core``'s ``capture_dr``/``shift_dr``/``update_dr`` are per-state strobes that fire on
every instruction's DR scan, so, like ``bsr_insert.py``'s ``extest_mode``, one ``$eq`` decode
cell (``warptap_ijtag_access_decode``, or ``warptap_ijtag_extest_decode`` in the EXTEST mode)
compares the TAP's current instruction with the network's and drives ``warptap_ijtag_select``:
the ``select`` of every top-level SIB and mux, and the commit gate of every top-level
always-on WRITE instrument (below). Nested slots and every other WRITE commit are gated
through it (a SIB's ``nested_active``/``nested_select`` and a mux's ``arm_active``/
``arm_select`` all AND in its own ``select``). Without it, a DR scan under ``IDCODE`` (loaded
by every reset) or ``BYPASS`` (a board chain passing through) shifted, opened and committed
the network: two all-ones scans raised every WRITE instrument.
``bc1_shift_only``/``instrument_write`` shift registers still move on any DR scan, which is
harmless: a commit needs the decode, and ``tap_core`` passes ``external_dr_tdo`` to ``tdo``
only under the network's instruction. In the EXTEST mode SAMPLE/PRELOAD passes it too; the
SIBs and muxes hold still then, so only the top-level always-on instruments after the last of
them shift through to ``tdo``.

A :class:`~warptap.icl_model.ScanMuxNode` slot instantiates ``rtl/scan_mux_cell.v`` instead,
one FRESHLY-IMPORTED, uniquely-named module PER mux instance -- NOT the shared-import-once
pattern every other template here uses (:func:`_import_template`), and not a per-instance
``add_cell(parameters={...})`` override either, even though Yosys JSON's own cell-parameters
mechanism (a fixed-width MSB-first binary string) looks like it should support this. Confirmed
empirically, not assumed: a module imported via plain ``ingest()`` (the ``hierarchy``/``proc``
pipeline every other template already goes through once) permanently loses its own
overridability -- instantiating it with ANY parameter override afterward fails to compile
(``iverilog`` reports "parameter ... not found"), regardless of whether that parameter affects
a port width or not. ``scan_mux_cell`` is the first template here that genuinely needs
different parameter values per instance (every other one is either unparameterized or, like
``tap_core``, instantiated with its own defaults), so this gap was never exposed before.
``tap_core`` gets the same ``chparam`` treatment when :func:`insert_sib_network` is given a
non-default ``idcode_value`` (:func:`_import_tap_core`). :func:`_import_scan_mux_template` instead calls
:func:`~warptap.yosys_io.ingest_with_params` per mux node, baking ``ARMS``/``SEL_WIDTH``/
``ARM_VALUES`` in via Yosys's own ``chparam`` (a plain-decimal value syntax, a different
layer/format from JSON cell parameters) *before* ``hierarchy`` runs, under a module name
derived from the mux's own globally-unique ``mux_name`` (``warptap_scan_mux_<mux_name>``,
matching the prefix ``icl_import.py``'s own future detection logic looks for) -- one Yosys
module per distinct mux instance, instantiated with zero further overrides.

Each mux's own instance is tagged ``warptap_mux_name`` (not ``warptap_sib_name``, so every
existing SIB-only structural test stays unaffected); each arm's own leaf-instrument wiring is
:func:`_insert_leaf_instrument_bits`, a deliberate duplicate of the SibNode leaf case below
(two occurrences; keeps this new code path from touching the already real-RTL-cross-sim-proven
SibNode one at all).

An always-on instrument, a bare :class:`~warptap.icl_model.InstrumentNode` in a chain, has no
SIB and no select bit. :func:`_insert_chain` splices its bit cells into the chain where it
sits, also through :func:`_insert_leaf_instrument_bits`: ``warptap_aon_<name>_inst_<k>``,
tagged ``warptap_always_on_instrument`` and ``warptap_instrument_bit`` (no
``warptap_sib_name``). They are the same ``bc1_shift_only``/``instrument_write`` cells (and
their ``_sync``/``_clr`` variants) as any other instrument's. A WRITE one's update latch is
gated by the commit gate of the chain it sits in: ``warptap_ijtag_select`` at the top level,
the enclosing SIB's ``nested_select``, or the enclosing arm's ``arm_select[k]`` (inside a SIB
or an arm, the gate that SIB's or arm's own leaf WRITE instrument would get). A READ one
captures ungated, like every READ cell.
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, Iterator

from warptap.errors import WarptapError
from warptap.icl_model import (
    ChainSlot,
    InstrumentDirection,
    InstrumentNode,
    PhysicalGraph,
    ScanMuxNode,
    SibNode,
    iter_instruments,
)
from warptap.netlist import Bit, Module, Netlist
from warptap.tap_model import (
    DEFAULT_TDO_DRIVE,
    IDCODE_VALUE,
    OPCODE_IJTAG_ACCESS,
    check_tdo_drive,
    idcode_value_error,
    ijtag_access_opcode_error,
    tap_core_parameters_error,
)
from warptap.tap_ports import TCK, TDI, TMS, TRST_N, add_tdo_pin
from warptap.yosys_io import ingest, ingest_with_params

_RTL_DIR = Path(__file__).resolve().parent / "rtl"

_TAP_CORE = "tap_core"
_BC1_SHIFT_ONLY = "bc1_shift_only"
_BC1_SHIFT_ONLY_SYNC = "bc1_shift_only_sync"  # imported only when a READ asks for capture_sync
_SIB_CELL = "sib_cell"
_INSTRUMENT_WRITE = "instrument_write"
# Imported only with insert_sib_network's chip_reset.
_INSTRUMENT_WRITE_CLR = "instrument_write_clr"
_TCK_RESET_SYNC = "tck_reset_sync"
_SCAN_MUX_CELL = "scan_mux_cell"
_WSP_LINK = "wsp_link"

# Must match rtl/tap_core.v's own parameter defaults: its IR width and opcodes are never
# overridden on the hierarchical instance (same reasoning as bsr_insert.py's
# DEFAULT_IR_WIDTH), so these are the actual values in effect. Only IDCODE_VALUE
# (insert_sib_network's idcode_value) and, for IJTAG_ACCESS, the EXTEST and SAMPLE_PRELOAD
# opcodes (its ijtag_access_opcode) are ever overridden, by importing a specialized copy.
DEFAULT_IR_WIDTH = 4
DEFAULT_OPCODE_EXTEST = 0b0000

# Cells insert_sib_network adds outside the chain, under fixed names.
_TAP_CORE_CELL = "warptap_tap_core"
_CHIP_RESET_INVERT_CELL = "warptap_chip_reset_invert"
_CHIP_RESET_SYNC_CELL = "warptap_chip_reset_sync"


class SibInsertError(WarptapError):
    """Raised when a :class:`~warptap.icl_model.PhysicalGraph` asks for something this
    insertion pass doesn't support -- a SIB with neither an instrument nor a nested
    sub-network, a zero-width instrument, a WRITE instrument with no ``signal_bits`` (nothing
    for it to drive), a ``signal_bits`` length that doesn't match the instrument's
    ``width``, or two parts of the network whose cells would get the same name -- rather than
    silently emitting something structurally broken."""


def _cell_name(slot: ChainSlot) -> str:
    """The cell name a SIB or a mux gets; for an always-on instrument, the stem of its bit
    cells' names (:func:`_bit_cell_name`)."""
    if isinstance(slot, InstrumentNode):
        return f"warptap_aon_{slot.name}"
    if isinstance(slot, ScanMuxNode):
        return f"warptap_mux_{slot.mux_name}"
    return f"warptap_{slot.sib_name}"


def _link_cell_name(mux: ScanMuxNode) -> str:
    """The ``wsp_link`` cell of a mux that reaches a 1500 wrapper chain."""
    return f"warptap_link_{mux.mux_name}"


def _arm_stem(mux_cell: str, k: int) -> str:
    """The stem of the bit cells' names of arm ``k``'s instrument."""
    return f"{mux_cell}_arm{k}"


def _bit_cell_name(stem: str, k: int) -> str:
    return f"{stem}_inst_{k}"


def _bit_cells(stem: str, instrument, owner: str) -> Iterator[tuple[str, str]]:
    for k in range(instrument.width):
        yield _bit_cell_name(stem, k), f"bit {k} of {owner}"


def _chain_cells(chain: tuple[ChainSlot, ...]) -> Iterator[tuple[str, str]]:
    """Each cell :func:`_insert_chain` adds for ``chain``, nested chains included, in the
    order it adds them, with what the cell is for."""
    for slot in chain:
        cell = _cell_name(slot)
        if isinstance(slot, InstrumentNode):
            yield from _bit_cells(cell, slot, f"always-on instrument {slot.name!r}")
        elif isinstance(slot, ScanMuxNode):
            if slot.link is not None:  # the wrappers' registers are the host's
                yield _link_cell_name(slot), f"1500 link of ScanMux {slot.mux_name!r}"
                yield cell, f"ScanMux {slot.mux_name!r}"
                continue
            for k, arm in enumerate(slot.arms):
                if arm.nested:
                    yield from _chain_cells(arm.nested)
                elif arm.instrument is not None:
                    arm_desc = f"ScanMux {slot.mux_name!r} arm {k}"
                    owner = f"instrument {arm.instrument.name!r} ({arm_desc})"
                    yield from _bit_cells(_arm_stem(cell, k), arm.instrument, owner)
            yield cell, f"ScanMux {slot.mux_name!r}"
        else:
            if slot.nested:
                yield from _chain_cells(slot.nested)
            elif slot.instrument is not None:
                owner = f"instrument {slot.instrument.name!r} (SIB {slot.sib_name!r})"
                yield from _bit_cells(cell, slot.instrument, owner)
            yield cell, f"SIB {slot.sib_name!r}"


def _check_cell_names(cells: Iterable[tuple[str, str]]) -> None:
    """Raise :class:`SibInsertError` when two of ``cells`` (a name, and what the cell is for)
    share a name. Names are built from SIB, mux and instrument names, so different ones can
    meet: a SIB named ``aon_x`` gating an instrument and an always-on instrument ``x`` both
    give ``warptap_aon_x_inst_0``. ``Module.add_cell`` would refuse the second cell, but only
    with the netlist half changed, and by then ``Module.new_wire``, which never refuses a
    name, may have given the first cell's wire names to the second's wires."""
    owners: dict[str, str] = {}
    for cell, owner in cells:
        if cell in owners:
            raise SibInsertError(
                f"cell name {cell!r} would be used twice, for {owners[cell]} and for {owner}: "
                "rename one of them"
            )
        owners[cell] = owner


def _import_template(netlist: Netlist, module_name: str, *, yosys_command: str | None) -> Module:
    rtl_path = _RTL_DIR / f"{module_name}.v"
    raw = ingest([rtl_path], module_name, yosys_command=yosys_command)
    mod = netlist.add_module(module_name, raw["modules"][module_name])
    # Each template is ingested standalone, so Yosys marks it `(* top = 1 *)` in its own
    # JSON -- only the actual target design's top module should carry that marker once
    # everything is merged into one netlist (bsr_insert.py's identical fix).
    mod.data.get("attributes", {}).pop("top", None)
    mod.set_module_attribute("keep_hierarchy", 1)
    mod.set_module_attribute("keep", 1)
    return mod


def _import_scan_mux_template(
    netlist: Netlist,
    slot: ScanMuxNode,
    *,
    n_arms: int,
    packed_values: int,
    yosys_command: str | None,
) -> str:
    """Imports a freshly ``ARMS``/``SEL_WIDTH``/``ARM_VALUES``-specialized copy of
    ``rtl/scan_mux_cell.v`` for THIS mux instance alone, registered into ``netlist`` under a
    new module name derived from the mux's own globally-unique ``mux_name`` -- see this
    module's own docstring for why a shared, imported-once template (:func:`_import_template`,
    every other RTL template's own convention here) can't work for a module needing different
    parameter values per instance. Returns that new module type name, to instantiate."""
    module_type = f"warptap_scan_mux_{slot.mux_name}"
    raw = ingest_with_params(
        [_RTL_DIR / f"{_SCAN_MUX_CELL}.v"],
        _SCAN_MUX_CELL,
        {"ARMS": n_arms, "SEL_WIDTH": slot.select_width, "ARM_VALUES": packed_values},
        yosys_command=yosys_command,
    )
    mod = netlist.add_module(module_type, raw["modules"][_SCAN_MUX_CELL])
    mod.data.get("attributes", {}).pop("top", None)
    mod.set_module_attribute("keep_hierarchy", 1)
    mod.set_module_attribute("keep", 1)
    return module_type


def _import_tap_core(
    netlist: Netlist,
    *,
    idcode_value: int,
    ijtag_access_opcode: int | None,
    yosys_command: str | None,
    has_idcode: bool = True,
) -> None:
    """Import ``rtl/tap_core.v`` with ``idcode_value`` baked into its ``IDCODE_VALUE`` and, if
    given, ``ijtag_access_opcode`` into both ``OPCODE_EXTEST`` and ``OPCODE_SAMPLE_PRELOAD``,
    the two instructions whose data register is ``external_dr_tdo``: that one opcode then
    reaches the network, and EXTEST's and SAMPLE/PRELOAD's own opcodes fall through Update-IR's
    decode to BYPASS. With the default IDCODE and no ``ijtag_access_opcode`` (a boundary-scan
    design, or the EXTEST mode) it keeps the plain :func:`_import_template` path: re-importing
    through ``chparam`` changes Yosys's output (an added ``hdlname`` attribute, renumbered
    internal cells) even when the value is unchanged, and those designs come out byte for byte
    as before. The module keeps the name ``tap_core``; a design has exactly one. With
    ``has_idcode=False`` it has no IDCODE register and resets to BYPASS (``HAS_IDCODE=0``)."""
    chparams: dict[str, int] = {}
    if not has_idcode:
        chparams["HAS_IDCODE"] = 0
    elif idcode_value != IDCODE_VALUE:
        chparams["IDCODE_VALUE"] = idcode_value
    if ijtag_access_opcode is not None:
        chparams["OPCODE_EXTEST"] = ijtag_access_opcode
        chparams["OPCODE_SAMPLE_PRELOAD"] = ijtag_access_opcode
    if not chparams:
        _import_template(netlist, _TAP_CORE, yosys_command=yosys_command)
        return
    raw = ingest_with_params(
        [_RTL_DIR / f"{_TAP_CORE}.v"],
        _TAP_CORE,
        chparams,
        yosys_command=yosys_command,
    )
    mod = netlist.add_module(_TAP_CORE, raw["modules"][_TAP_CORE])
    mod.data.get("attributes", {}).pop("top", None)
    mod.set_module_attribute("keep_hierarchy", 1)
    mod.set_module_attribute("keep", 1)


def _check_capture_sync(instrument, gate_desc: str) -> None:
    if instrument.capture_sync and instrument.direction is InstrumentDirection.WRITE:
        raise SibInsertError(
            f"instrument {instrument.name!r} ({gate_desc}) is a WRITE instrument "
            "with capture_sync -- only a READ instrument captures from a signal"
        )


def _read_cell(instrument) -> str:
    """The cell type a READ instrument's bits are: synchronized or not."""
    return _BC1_SHIFT_ONLY_SYNC if instrument.capture_sync else _BC1_SHIFT_ONLY


def _write_cell(clr_n_bits: list[Bit] | None) -> tuple[str, dict[str, str], dict[str, list]]:
    """A WRITE instrument bit's cell type, plus the extra port direction and connection the
    chip-reset clear adds (none without one)."""
    if clr_n_bits is None:
        return _INSTRUMENT_WRITE, {}, {}
    return _INSTRUMENT_WRITE_CLR, {"clr_n": "input"}, {"clr_n": clr_n_bits}


def _insert_leaf_instrument_bits(
    top_mod: Module,
    instrument,
    *,
    gate_desc: str,
    instance_prefix: str,
    entry_bits: list[Bit],
    select_bits: list,
    base_attributes: dict,
    tck_bits: list[Bit],
    trst_n_bits: list[Bit],
    capture_dr_bits: list[Bit],
    shift_dr_bits: list[Bit],
    update_dr_bits: list[Bit],
    port_bits_by_name: dict[str, list[Bit]],
    detached_bits_by_port: dict[str, list[Bit]],
    clr_n_bits: list[Bit] | None = None,
) -> list[Bit]:
    """One instrument's bit cells, ``<instance_prefix>_inst_<k>`` for bit ``k``, chained from
    ``entry_bits`` with bit 0 nearest TDI; returns the last cell's ``so``. A WRITE bit is an
    ``instrument_write`` cell (``instrument_write_clr`` with ``clr_n_bits``) whose ``select``,
    the gate on its update latch, is ``select_bits``. A READ bit is a ``bc1_shift_only`` cell
    (``bc1_shift_only_sync`` with ``capture_sync``) and has no select: it captures on every
    Capture-DR. Each cell carries ``base_attributes`` plus ``warptap_instrument_bit``.
    ``gate_desc`` says how the instrument is gated, for the error messages.

    Used for a mux arm's instrument and for an always-on slot. A SIB's own instrument keeps
    its copy of this wiring in :func:`_insert_chain`, where the last bit's ``so`` is the wire
    named ``warptap_<sib_name>_nested_so`` rather than ``<instance_prefix>_inst_<k>_so``."""
    width = instrument.width
    if width < 1:
        raise SibInsertError(
            f"instrument {instrument.name!r} ({gate_desc}) has width {width} -- "
            "an instrument needs at least 1 bit"
        )
    direction = instrument.direction
    capture_value = instrument.capture_value
    signal_bits = instrument.signal_bits
    if signal_bits and len(signal_bits) != width:
        raise SibInsertError(
            f"instrument {instrument.name!r} ({gate_desc}) has "
            f"{len(signal_bits)} signal_bits but width {width}"
        )
    if direction is InstrumentDirection.WRITE and not signal_bits:
        raise SibInsertError(
            f"instrument {instrument.name!r} ({gate_desc}) is a WRITE instrument "
            "with no signal_bits -- nothing for it to drive"
        )
    _check_capture_sync(instrument, gate_desc)

    prev_inst_so: list[Bit] = entry_bits
    for k in range(width):
        inst_instance = _bit_cell_name(instance_prefix, k)
        inst_so_bits = top_mod.new_wire(1, name=f"{inst_instance}_so")
        common_connections = {
            "si": prev_inst_so, "so": inst_so_bits,
            "capture_dr": capture_dr_bits, "shift_dr": shift_dr_bits,
            "tck": tck_bits, "trst_n": trst_n_bits,
        }
        attributes = {**base_attributes, "warptap_instrument_bit": k}
        if direction is InstrumentDirection.WRITE:
            binding = signal_bits[k]
            if binding.port_name not in detached_bits_by_port:
                detached_bits_by_port[binding.port_name] = top_mod.detach_port(binding.port_name)
            old_bits = detached_bits_by_port[binding.port_name]
            cell_type, clr_direction, clr_connection = _write_cell(clr_n_bits)
            top_mod.add_cell(
                inst_instance,
                cell_type,
                port_directions={
                    "si": "input", "so": "output", "pin_out": "output", "select": "input",
                    "capture_dr": "input", "shift_dr": "input", "update_dr": "input",
                    "tck": "input", "trst_n": "input",
                    **clr_direction,
                },
                connections={
                    **common_connections,
                    "pin_out": [old_bits[binding.bit]],
                    "select": select_bits,
                    "update_dr": update_dr_bits,
                    **clr_connection,
                },
                attributes=attributes,
            )
        else:
            if signal_bits:
                binding = signal_bits[k]
                pi_bits: list[Bit] = [port_bits_by_name[binding.port_name][binding.bit]]
            else:
                pi_bits = [str((capture_value >> k) & 1)]
            top_mod.add_cell(
                inst_instance,
                _read_cell(instrument),
                port_directions={
                    "pi": "input", "si": "input", "so": "output",
                    "capture_dr": "input", "shift_dr": "input",
                    "tck": "input", "trst_n": "input",
                },
                connections={**common_connections, "pi": pi_bits},
                attributes=attributes,
            )
        top_mod.set_keep(cell_name=inst_instance)
        prev_inst_so = inst_so_bits
    return prev_inst_so


# rtl/wsp_link.v's INVERT bits, in icl_emit_1500.ROLES order.
_LINK_ROLES = ("wsi", "wso", "shiftwr", "capturewr", "updatewr", "selectwir", "wrck", "wrstn")


def _insert_wsp_link(
    netlist: Netlist,
    top_mod: Module,
    slot: ScanMuxNode,
    *,
    nested_si_bits: list[Bit],
    select_bits: list,
    arm_active_bits: list[Bit],
    arm_select_bits: list[Bit],
    tck_bits: list[Bit],
    trst_n_bits: list[Bit],
    clr_n_bits: list[Bit] | None,
    capture_dr_bits: list[Bit],
    shift_dr_bits: list[Bit],
    update_dr_bits: list[Bit],
    port_bits_by_name: dict[str, list[Bit]],
    detached_bits_by_port: dict[str, list[Bit]],
    yosys_command: str | None,
) -> list[Bit]:
    """The ``wsp_link`` cell between ``slot`` (a mux with a link) and the host's 1500 wrapper
    chain: it drives the host's WSI, SelectWIR, ShiftWR, CaptureWR, UpdateWR, WRCK and WRSTN
    ports in place of their old drivers (as a WRITE cell drives its bound port) and reads WSO.
    Returns the mux's ``arm_so``: WSO for every arm."""
    link = slot.link
    assert link is not None
    unknown = set(link.inverted) - set(_LINK_ROLES)
    if unknown:
        raise SibInsertError(
            f"ScanMux {slot.mux_name!r}: no 1500 role {sorted(unknown)} to invert"
        )
    wir = next(k for k, arm in enumerate(slot.arms) if arm.values[0] == 1)
    invert = sum(1 << k for k, role in enumerate(_LINK_ROLES) if role in link.inverted)
    cell = _link_cell_name(slot)
    module_type = f"warptap_wsp_link_{slot.mux_name}"
    raw = ingest_with_params(
        [_RTL_DIR / f"{_WSP_LINK}.v"], _WSP_LINK, {"INVERT": invert},
        yosys_command=yosys_command,
    )
    mod = netlist.add_module(module_type, raw["modules"][_WSP_LINK])
    mod.data.get("attributes", {}).pop("top", None)
    mod.set_module_attribute("keep_hierarchy", 1)
    mod.set_module_attribute("keep", 1)

    if link.wso not in port_bits_by_name or len(port_bits_by_name[link.wso]) != 1:
        raise SibInsertError(
            f"ScanMux {slot.mux_name!r}: the host has no 1-bit port {link.wso!r} (WSO)"
        )
    driven: dict[str, list[Bit]] = {}
    for role in _LINK_ROLES:
        if role == "wso":
            continue
        port = link.port(role)
        if port not in port_bits_by_name or len(port_bits_by_name[port]) != 1:
            raise SibInsertError(
                f"ScanMux {slot.mux_name!r}: the host has no 1-bit port {port!r} ({role})"
            )
        if port in detached_bits_by_port:
            raise SibInsertError(
                f"ScanMux {slot.mux_name!r}: port {port!r} ({role}) is driven twice"
            )
        detached_bits_by_port[port] = top_mod.detach_port(port)
        driven[role] = [detached_bits_by_port[port][0]]
    arm_so = top_mod.new_wire(1, name=f"{cell}_arm_so")
    top_mod.add_cell(
        cell,
        module_type,
        port_directions={
            "select": "input", "wir_active": "input", "wir_select": "input",
            "capture_dr": "input", "shift_dr": "input", "update_dr": "input",
            "tck": "input", "trst_n": "input", "clr_n": "input",
            "nested_si": "input", "arm_so": "output", "wso": "input",
            **{role: "output" for role in driven},
        },
        connections={
            "select": select_bits,
            "wir_active": arm_active_bits[wir : wir + 1],
            "wir_select": arm_select_bits[wir : wir + 1],
            "capture_dr": capture_dr_bits, "shift_dr": shift_dr_bits,
            "update_dr": update_dr_bits,
            "tck": tck_bits, "trst_n": trst_n_bits,
            "clr_n": clr_n_bits if clr_n_bits is not None else ["1"],
            "nested_si": nested_si_bits, "arm_so": arm_so,
            "wso": [port_bits_by_name[link.wso][0]],
            **driven,
        },
        attributes={"warptap_mux_name": slot.mux_name, "warptap_wsp_link": 1},
    )
    top_mod.set_keep(cell_name=cell)
    return arm_so * len(slot.arms)


def _insert_chain(
    netlist: Netlist,
    top_mod: Module,
    chain: tuple[ChainSlot, ...],
    *,
    entry_bits: list[Bit],
    select_bits: list,
    commit_bits: list,
    tck_bits: list[Bit],
    trst_n_bits: list[Bit],
    capture_dr_bits: list[Bit],
    shift_dr_bits: list[Bit],
    update_dr_bits: list[Bit],
    port_bits_by_name: dict[str, list[Bit]],
    detached_bits_by_port: dict[str, list[Bit]],
    yosys_command: str | None,
    clr_n_bits: list[Bit] | None = None,
) -> list[Bit]:
    """One level of a chain, TDI side first, from ``entry_bits``. Returns the chain's last
    ``so``, which the caller threads on: the next slot's ``entry_bits``, a SIB's
    ``nested_so``, an arm's ``arm_so`` bit, or ``tap_core``'s ``external_dr_tdo``.

    Two gates come with the chain. ``select_bits`` is the ``select`` of every SIB and mux in
    it. That input enables their whole always-block, so it must hold for as long as the chain
    is in the scan path: the TAP's decode of the network's instruction
    (``warptap_ijtag_select``) for the top-level chain, the SIB's ``nested_active`` for a
    SIB's nested chain, ``arm_active[k]`` for arm k's (the comments at the two recursive calls
    say why not ``nested_select``/``arm_select[k]``; real RTL agrees,
    ``tests/test_sib_cell_nested_cross_sim.py``). ``commit_bits`` is the ``select`` of every
    always-on WRITE cell in it, which gates only that cell's update latch: the decode again
    for the top-level chain, the SIB's ``nested_select`` for its nested chain,
    ``arm_select[k]`` for arm k's. The last two are true only across an Update-DR that leaves
    the chain in the scan path, so the edge that opens or closes the SIB, or selects or leaves
    the arm, commits nothing. That is the gate a leaf WRITE instrument of the same SIB or arm
    gets.

    Each slot becomes:

    - a SIB: one ``sib_cell``, ``warptap_<sib_name>``, whose ``select`` is ``select_bits``. A
      leaf SIB's instrument bits, ``warptap_<sib_name>_inst_<k>``, sit between its
      ``nested_si`` and ``nested_so``, WRITE bits gated by its ``nested_select``. A hierarchy
      SIB recurses with its ``nested_si``, ``nested_active`` and ``nested_select`` as the
      nested chain's ``entry_bits``, ``select_bits`` and ``commit_bits``, and the returned
      ``so`` as its ``nested_so``.
    - a mux: one specialized ``scan_mux_cell``, ``warptap_mux_<mux_name>``, whose ``select``
      is ``select_bits``. Arm k is wired the same way through ``nested_si``,
      ``arm_active[k]``, ``arm_select[k]`` and ``arm_so[k]``; a leaf arm's instrument bits
      are ``warptap_mux_<mux_name>_arm<k>_inst_<j>``.
    - an always-on instrument (a bare InstrumentNode): its bit cells alone, spliced into the
      chain where it sits, ``warptap_aon_<name>_inst_<k>``, tagged
      ``warptap_always_on_instrument``. There is no ``sib_cell`` and no select bit; its WRITE
      bits are gated by ``commit_bits``.

    READ bits have no select wherever they sit: they capture on every Capture-DR."""
    prev_so = entry_bits
    for slot in chain:
        if isinstance(slot, InstrumentNode):
            # Always on: the bit cells sit in this chain itself, with no sib_cell and so no
            # select bit. A WRITE cell's update latch commits on this chain's commit gate.
            prev_so = _insert_leaf_instrument_bits(
                top_mod, slot,
                gate_desc="always on",
                instance_prefix=_cell_name(slot),
                entry_bits=prev_so, select_bits=commit_bits,
                base_attributes={"warptap_always_on_instrument": slot.name},
                tck_bits=tck_bits, trst_n_bits=trst_n_bits,
                capture_dr_bits=capture_dr_bits, shift_dr_bits=shift_dr_bits,
                update_dr_bits=update_dr_bits,
                port_bits_by_name=port_bits_by_name,
                detached_bits_by_port=detached_bits_by_port,
                clr_n_bits=clr_n_bits,
            )
            continue

        if isinstance(slot, ScanMuxNode):
            mux_instance = _cell_name(slot)
            n_arms = len(slot.arms)

            # Pass 1: validate every arm and compute the packed ARM_VALUES this specific mux
            # needs -- BEFORE importing its own specialized module (chparam needs the real
            # value up front) and before wiring anything.
            packed_values = 0
            for k, arm in enumerate(slot.arms):
                arm_owner_desc = f"ScanMux {slot.mux_name!r} arm {k}"
                if len(arm.values) != 1:
                    raise SibInsertError(
                        f"{arm_owner_desc} claims {len(arm.values)} values -- "
                        "insert_sib_network requires exactly one value per arm"
                    )
                packed_values |= arm.values[0] << (k * slot.select_width)
                if arm.instrument is None and not arm.nested:
                    raise SibInsertError(
                        f"{arm_owner_desc} has neither an instrument nor a nested network -- "
                        "insert_sib_network requires every arm to gate one of the two"
                    )
                if arm.instrument is not None and arm.nested:
                    raise SibInsertError(
                        f"{arm_owner_desc} has both an instrument and a nested network -- "
                        "exactly one of the two is allowed, never both"
                    )

            mux_module_type = _import_scan_mux_template(
                netlist, slot, n_arms=n_arms, packed_values=packed_values,
                yosys_command=yosys_command,
            )

            mux_so_bits = top_mod.new_wire(1, name=f"{mux_instance}_so")
            nested_si_bits = top_mod.new_wire(1, name=f"{mux_instance}_nested_si")
            arm_select_bits = top_mod.new_wire(n_arms, name=f"{mux_instance}_arm_select")
            arm_active_bits = top_mod.new_wire(n_arms, name=f"{mux_instance}_arm_active")

            # Pass 2: the actual per-arm wiring, now that the mux's own module is imported.
            arm_so_bits: list[Bit] = []
            if slot.link is not None:
                # A 1500 wrapper chain: both arms are the host's WSI..WSO path, no cells here.
                arm_so_bits = _insert_wsp_link(
                    netlist, top_mod, slot,
                    nested_si_bits=nested_si_bits, select_bits=select_bits,
                    arm_active_bits=arm_active_bits, arm_select_bits=arm_select_bits,
                    tck_bits=tck_bits, trst_n_bits=trst_n_bits, clr_n_bits=clr_n_bits,
                    capture_dr_bits=capture_dr_bits, shift_dr_bits=shift_dr_bits,
                    update_dr_bits=update_dr_bits,
                    port_bits_by_name=port_bits_by_name,
                    detached_bits_by_port=detached_bits_by_port,
                    yosys_command=yosys_command,
                )
            for k, arm in enumerate(() if slot.link is not None else slot.arms):
                arm_owner_desc = f"ScanMux {slot.mux_name!r} arm {k}"
                if arm.nested:
                    # Mirrors the hierarchy-SibNode case just below: a nested chain's own
                    # select must be arm_active (matched before this edge, stable for the
                    # arm's whole open window), not arm_select (matched before AND after --
                    # would flicker off mid-shift, freezing the nested chain the moment
                    # shift_ff happens to stop matching this arm's value).
                    arm_final_so = _insert_chain(
                        netlist, top_mod, arm.nested,
                        entry_bits=nested_si_bits, select_bits=arm_active_bits[k : k + 1],
                        commit_bits=arm_select_bits[k : k + 1],
                        tck_bits=tck_bits, trst_n_bits=trst_n_bits,
                        capture_dr_bits=capture_dr_bits, shift_dr_bits=shift_dr_bits,
                        update_dr_bits=update_dr_bits,
                        port_bits_by_name=port_bits_by_name,
                        detached_bits_by_port=detached_bits_by_port,
                        yosys_command=yosys_command,
                        clr_n_bits=clr_n_bits,
                    )
                else:
                    # A leaf arm's own WRITE commit is gated by arm_select (matched both
                    # before AND after this edge) -- mirrors instrument_write.v's own select
                    # needing nested_select, not nested_active, for the identical reason
                    # documented on sib_cell.v's own nested_select output.
                    arm_final_so = _insert_leaf_instrument_bits(
                        top_mod, arm.instrument,
                        gate_desc=f"gated by {arm_owner_desc}",
                        instance_prefix=_arm_stem(mux_instance, k),
                        entry_bits=nested_si_bits, select_bits=arm_select_bits[k : k + 1],
                        base_attributes={"warptap_mux_name": slot.mux_name, "warptap_arm_index": k},
                        tck_bits=tck_bits, trst_n_bits=trst_n_bits,
                        capture_dr_bits=capture_dr_bits, shift_dr_bits=shift_dr_bits,
                        update_dr_bits=update_dr_bits,
                        port_bits_by_name=port_bits_by_name,
                        detached_bits_by_port=detached_bits_by_port,
                        clr_n_bits=clr_n_bits,
                    )
                arm_so_bits.extend(arm_final_so)

            top_mod.add_cell(
                mux_instance,
                mux_module_type,
                port_directions={
                    "si": "input", "so": "output",
                    "arm_so": "input", "nested_si": "output",
                    "arm_select": "output", "arm_active": "output",
                    "select": "input",
                    "capture_dr": "input", "shift_dr": "input", "update_dr": "input",
                    "tck": "input", "trst_n": "input",
                },
                connections={
                    "si": prev_so, "so": mux_so_bits,
                    "arm_so": arm_so_bits, "nested_si": nested_si_bits,
                    "arm_select": arm_select_bits, "arm_active": arm_active_bits,
                    "select": select_bits,
                    "capture_dr": capture_dr_bits, "shift_dr": shift_dr_bits,
                    "update_dr": update_dr_bits,
                    "tck": tck_bits, "trst_n": trst_n_bits,
                },
                # No `parameters=` override here -- mux_module_type is already a freshly
                # imported, fully specialized copy of scan_mux_cell.v for this exact
                # (n_arms, select_width, packed_values) combination (see
                # _import_scan_mux_template's own docstring for why a shared-module-plus-
                # override doesn't work for this particular template).
                attributes={"warptap_mux_name": slot.mux_name},
            )
            top_mod.set_keep(cell_name=mux_instance)
            prev_so = mux_so_bits
            continue

        if slot.instrument is None and not slot.nested:
            raise SibInsertError(
                f"SIB {slot.sib_name!r} has neither an instrument nor a nested network -- "
                "insert_sib_network requires every slot to gate one of the two"
            )
        if slot.instrument is not None and slot.nested:
            raise SibInsertError(
                f"SIB {slot.sib_name!r} has both an instrument and a nested network -- "
                "exactly one of the two is allowed, never both"
            )

        sib_instance = _cell_name(slot)
        sib_so_bits = top_mod.new_wire(1, name=f"{sib_instance}_so")
        nested_si_bits = top_mod.new_wire(1, name=f"{sib_instance}_nested_si")
        nested_select_bits = top_mod.new_wire(1, name=f"{sib_instance}_nested_select")
        nested_active_bits = top_mod.new_wire(1, name=f"{sib_instance}_nested_active")

        if slot.nested:
            # A nested sib_cell's own `select` must come from nested_active (po & select),
            # not nested_select (po & shift_ff & select): unlike instrument_write.v's select
            # (which only gates its update-latch commit), a sib_cell's select gates its WHOLE
            # always-block, so it must stay asserted for this SIB's entire open window, not
            # flicker with whatever shift_ff happens to be mirroring mid-shift. Verified
            # against real RTL -- see tests/test_sib_insert_nested_cross_sim.py.
            nested_so_bits = _insert_chain(
                netlist, top_mod, slot.nested,
                entry_bits=nested_si_bits, select_bits=nested_active_bits,
                commit_bits=nested_select_bits,
                tck_bits=tck_bits, trst_n_bits=trst_n_bits,
                capture_dr_bits=capture_dr_bits, shift_dr_bits=shift_dr_bits,
                update_dr_bits=update_dr_bits,
                port_bits_by_name=port_bits_by_name, detached_bits_by_port=detached_bits_by_port,
                yosys_command=yosys_command,
                clr_n_bits=clr_n_bits,
            )
        else:
            if slot.instrument.width < 1:
                raise SibInsertError(
                    f"instrument {slot.instrument.name!r} (gated by {slot.sib_name!r}) has "
                    f"width {slot.instrument.width} -- an instrument needs at least 1 bit"
                )
            width = slot.instrument.width
            direction = slot.instrument.direction
            capture_value = slot.instrument.capture_value
            signal_bits = slot.instrument.signal_bits
            if signal_bits and len(signal_bits) != width:
                raise SibInsertError(
                    f"instrument {slot.instrument.name!r} (gated by {slot.sib_name!r}) has "
                    f"{len(signal_bits)} signal_bits but width {width}"
                )
            if direction is InstrumentDirection.WRITE and not signal_bits:
                raise SibInsertError(
                    f"instrument {slot.instrument.name!r} (gated by {slot.sib_name!r}) is a "
                    "WRITE instrument with no signal_bits -- nothing for it to drive"
                )
            _check_capture_sync(slot.instrument, f"gated by {slot.sib_name!r}")

            nested_so_bits = top_mod.new_wire(1, name=f"{sib_instance}_nested_so")
            prev_inst_so: list[Bit] = nested_si_bits
            for k in range(width):
                inst_instance = _bit_cell_name(sib_instance, k)
                is_last = k == width - 1
                inst_so_bits = (
                    nested_so_bits if is_last else top_mod.new_wire(1, name=f"{inst_instance}_so")
                )
                common_connections = {
                    "si": prev_inst_so, "so": inst_so_bits,
                    "capture_dr": capture_dr_bits, "shift_dr": shift_dr_bits,
                    "tck": tck_bits, "trst_n": trst_n_bits,
                }
                attributes = {
                    "warptap_sib_name": slot.sib_name,
                    "warptap_instrument_bit": k,
                }
                if direction is InstrumentDirection.WRITE:
                    binding = signal_bits[k]
                    if binding.port_name not in detached_bits_by_port:
                        detached_bits_by_port[binding.port_name] = top_mod.detach_port(
                            binding.port_name
                        )
                    old_bits = detached_bits_by_port[binding.port_name]
                    cell_type, clr_direction, clr_connection = _write_cell(clr_n_bits)
                    top_mod.add_cell(
                        inst_instance,
                        cell_type,
                        port_directions={
                            "si": "input", "so": "output", "pin_out": "output", "select": "input",
                            "capture_dr": "input", "shift_dr": "input", "update_dr": "input",
                            "tck": "input", "trst_n": "input",
                            **clr_direction,
                        },
                        connections={
                            **common_connections,
                            "pin_out": [old_bits[binding.bit]],
                            "select": nested_select_bits,
                            "update_dr": update_dr_bits,
                            **clr_connection,
                        },
                        attributes=attributes,
                    )
                else:
                    if signal_bits:
                        binding = signal_bits[k]
                        pi_bits: list[Bit] = [port_bits_by_name[binding.port_name][binding.bit]]
                    else:
                        pi_bits = [str((capture_value >> k) & 1)]
                    top_mod.add_cell(
                        inst_instance,
                        _read_cell(slot.instrument),
                        port_directions={
                            "pi": "input", "si": "input", "so": "output",
                            "capture_dr": "input", "shift_dr": "input",
                            "tck": "input", "trst_n": "input",
                        },
                        connections={**common_connections, "pi": pi_bits},
                        attributes=attributes,
                    )
                top_mod.set_keep(cell_name=inst_instance)
                prev_inst_so = inst_so_bits

        top_mod.add_cell(
            sib_instance,
            _SIB_CELL,
            port_directions={
                "si": "input", "so": "output",
                "nested_so": "input", "nested_si": "output",
                "nested_select": "output", "nested_active": "output",
                "select": "input",
                "capture_dr": "input", "shift_dr": "input", "update_dr": "input",
                "tck": "input", "trst_n": "input",
            },
            connections={
                "si": prev_so, "so": sib_so_bits,
                "nested_so": nested_so_bits, "nested_si": nested_si_bits,
                "nested_select": nested_select_bits, "nested_active": nested_active_bits,
                "select": select_bits,
                "capture_dr": capture_dr_bits, "shift_dr": shift_dr_bits,
                "update_dr": update_dr_bits,
                "tck": tck_bits, "trst_n": trst_n_bits,
            },
            attributes={
                "warptap_sib_name": slot.sib_name,
                **(
                    {"warptap_instrument_name": slot.instrument.name}
                    if slot.instrument is not None
                    else {}
                ),
            },
        )
        top_mod.set_keep(cell_name=sib_instance)
        prev_so = sib_so_bits

    return prev_so


def insert_sib_network(
    netlist: Netlist,
    top: str,
    graph: PhysicalGraph,
    *,
    ir_width: int = DEFAULT_IR_WIDTH,
    opcode_extest: int = DEFAULT_OPCODE_EXTEST,
    idcode_value: int = IDCODE_VALUE,
    yosys_command: str | None = None,
    chip_reset: str | None = None,
    chip_reset_active_low: bool = True,
    ijtag_access_opcode: int | None = OPCODE_IJTAG_ACCESS,
    tdo_drive: str = DEFAULT_TDO_DRIVE,
    has_idcode: bool = True,
) -> None:
    """Insert a TAP + SIB network into ``netlist``'s ``top`` module, matching ``graph``
    (from ``sib_plan.build_sib_plan``). Adds five new top-level JTAG ports (tck/tms/tdi/
    trst_n/tdo, plus tdo_oe with ``tdo_drive="enable_port"``) -- ``top`` must not already have
    a TAP inserted (this function doesn't coexist with ``bsr_insert.insert_bsr`` on the same
    module; implementation_plan.md §7 Stage 4 §1's documented scoping decision).

    ``top`` should be the same string passed as ``sib_plan.build_sib_plan``'s own
    ``top_name`` when that graph's accompanying :class:`~warptap.icl_model.ModuleInstance`
    tree was built (Stage 10's ``icl_emit.to_icl()`` renders that tree's root name as the
    emitted ICL file's real module name) -- nothing here enforces that the two agree.

    Each SIB in ``graph.chain`` (and, recursively, in any nested sub-chain -- see
    :func:`_insert_chain`) becomes one ``sib_cell`` instance plus, for a leaf SIB,
    ``slot.instrument.width`` chained instrument-bit cells wired between the SIB's
    ``nested_si``/``nested_so`` (implementation_plan.md §7 Stage 9). A mux becomes a
    ``scan_mux_cell`` (see this module's docstring), and an always-on instrument (a bare
    :class:`~warptap.icl_model.InstrumentNode` in a chain) only its own bit cells, in the chain
    where it sits. Whatever gates them, a READ instrument gets
    ``bc1_shift_only`` cells, each ``pi`` either tied to one bit of the fixed
    ``capture_value`` stub (no ``signal_bits``) or fanned out from one real host port bit
    (``signal_bits`` given) -- ``bc1_shift_only_sync`` instead, a two-TCK-flop synchronizer
    before capture, when the instrument asks for ``capture_sync`` (a signal from another
    clock domain); a WRITE instrument gets ``instrument_write`` cells, each
    ``pin_out`` wired directly onto one bit of its target host port -- ``detach_port`` once
    per distinct port name, so every existing internal driver/reader of that port's old bits
    is now driven by JTAG instead. A WRITE cell's ``select`` is wired to its own SIB's
    ``nested_select`` output (``sib_cell.v``'s ``po & shift_ff`` -- open both before *and*
    after the current edge) so its update-latch only ever commits on an edge that leaves
    that SIB open, never one that opens or closes it -- without it, an unrelated
    ``iApply``'s phase-1 retargeting shift (which walks every instrument cell's
    ``capture_dr``/``shift_dr``/``update_dr`` unconditionally, matching every other cell)
    would commit garbage into this instrument's real host signal, including while
    retargeting *away* from it. A mux arm's WRITE cells are gated the same way, by the mux's
    ``arm_select[k]``. An always-on WRITE instrument has no SIB of its own: its cells'
    ``select`` is the commit gate of the chain it sits in, the decode of the network's
    instruction at the top level, the enclosing SIB's ``nested_select``, or the enclosing
    arm's ``arm_select[k]``. It therefore commits on every Update-DR that leaves its segment in
    the scan path (at the top level, every Update-DR of a scan under the network's
    instruction), whichever instrument the scan is for: a scan meant for another instrument has
    to shift its value back in (``sib_layout.compose_bits``'s ``held``). Every top-level
    SIB's and mux's ``select`` is the TAP's decode of the network's instruction (IJTAG_ACCESS,
    or EXTEST, see below), so no SIB, mux or update latch changes under any other instruction
    (see this module's docstring). Mutates
    ``netlist`` in place and returns ``None`` -- matching ``insert_bsr()``'s convention; the
    caller already has the :class:`~warptap.icl_model.ModuleInstance` tree from
    ``build_sib_plan`` for dotted-address resolution, since instrument naming (unlike Yosys
    cell instance naming) is decided entirely at planning time, not here.

    Cell names come from the graph's names: ``warptap_<sib_name>`` for a SIB,
    ``warptap_mux_<mux_name>`` for a mux, ``warptap_<sib_name>_inst_<k>`` and
    ``warptap_mux_<mux_name>_arm<k>_inst_<j>`` for the bits of a SIB's and an arm's
    instrument, ``warptap_aon_<name>_inst_<k>`` for an always-on instrument's. When two of them,
    or one of them and a cell with a fixed name such as ``warptap_tap_core``, would be the same
    (a SIB named ``aon_x`` gating an instrument and an always-on instrument ``x``; a SIB named
    ``mux_a`` and a mux ``a``), :class:`SibInsertError` names both before the netlist is
    touched.

    ``ir_width`` and ``opcode_extest`` must be ``rtl/tap_core.v``'s own, 4 and ``0b0000``:
    this function never changes them on the imported TAP, so any other value raises
    :class:`SibInsertError` before the netlist is touched (the network's decode would compare
    with a width or opcode the TAP never loads). ``opcode_extest`` is used only with
    ``ijtag_access_opcode=None``.

    ``idcode_value`` is baked into the inserted ``tap_core``'s ``IDCODE_VALUE`` (default:
    :data:`warptap.tap_model.IDCODE_VALUE`, a placeholder). It must be a 32-bit value with bit 0
    set, as IEEE 1149.1 requires, else :class:`SibInsertError`. Pass the same value to
    :func:`warptap.bsdl_emit.to_bsdl` and to ``TapModel``/``TapConfig`` when modelling this TAP.

    ``chip_reset`` names a single-bit input of ``top``, the chip reset (active low unless
    ``chip_reset_active_low`` is false). Every WRITE instrument then also clears on it, not
    only on ``trst_n``, so the signals it drives come up deasserted after a chip reset even
    if TRST never pulsed: its cells are ``instrument_write_clr``, cleared by ``tck_reset_sync``,
    which asserts with the chip reset and releases two TCK edges after it -- an Update-DR in
    those two edges is lost. Off by default, and then nothing changes.

    ``ijtag_access_opcode`` is the opcode of the network's own instruction, IJTAG_ACCESS
    (default :data:`warptap.tap_model.OPCODE_IJTAG_ACCESS`, ``1100``): it alone selects the
    network, and EXTEST, SAMPLE and PRELOAD select BYPASS (there is no boundary register), so a
    board-level EXTEST leaves the network, and every signal a WRITE instrument drives,
    untouched. It must fit ``ir_width`` and not be EXTEST's, SAMPLE/PRELOAD's, IDCODE's or
    BYPASS's opcode, else :class:`SibInsertError`. :func:`warptap.bsdl_emit.to_bsdl`,
    :func:`warptap.icl_emit.to_icl` and ``TapConfig`` describe this TAP by default (give
    ``to_bsdl`` and ``TapConfig`` any other opcode used here); ``TapModel``, whose default is
    ``None``, models it given the same opcode. ``ijtag_access_opcode=None`` selects the network
    with EXTEST instead, the default up to warptap 0.0.6: ``tap_core`` keeps its own opcodes and
    the decode compares with ``opcode_extest``. Give ``to_bsdl`` and ``TapConfig`` ``None`` too,
    and ``to_icl`` ``ijtag_access=False``.

    ``tdo_drive`` says how the ``tdo`` pin is driven (:data:`warptap.tap_model.TDO_DRIVES`):
    ``"tristate"``, the default, puts a ``$tribuf`` on it, enabled by ``tap_core``'s ``tdo_oe``,
    so TDO is high impedance outside Shift-IR/Shift-DR as IEEE 1149.1 requires; ``"low"`` drives
    it at all times, low outside the shift states, as warptap 0.0.6 did; ``"enable_port"`` drives
    it at all times and adds a ``tdo_oe`` output for a pad cell to do the tri-state with. Give
    :func:`warptap.bsdl_emit.to_bsdl` the same value. Anything else raises ValueError.
    """
    check_tdo_drive(tdo_drive)
    if problem := tap_core_parameters_error(ir_width, opcode_extest):
        raise SibInsertError(problem)
    if has_idcode and (problem := idcode_value_error(idcode_value)):
        raise SibInsertError(problem)
    if ijtag_access_opcode is not None and (
        problem := ijtag_access_opcode_error(ijtag_access_opcode, ir_width)
    ):
        raise SibInsertError(problem)
    top_mod = netlist.module(top)
    if chip_reset is not None:
        reset_port = next((p for p in top_mod.ports() if p.name == chip_reset), None)
        if reset_port is None or reset_port.direction != "input" or len(reset_port.bits) != 1:
            raise SibInsertError(
                f"chip_reset {chip_reset!r} is not a single-bit input of {top!r}"
            )
    if ijtag_access_opcode is None:
        decode_name, network_opcode = "warptap_ijtag_extest_decode", opcode_extest
    else:
        decode_name, network_opcode = "warptap_ijtag_access_decode", ijtag_access_opcode
    # The name of every cell added below, in the order they are added, checked before any is.
    reset_cells: list[tuple[str, str]] = []
    if chip_reset is not None:
        if not chip_reset_active_low:
            reset_cells.append((_CHIP_RESET_INVERT_CELL, "the chip reset inverter"))
        reset_cells.append((_CHIP_RESET_SYNC_CELL, "the chip reset synchronizer"))
    _check_cell_names(
        [
            (decode_name, "the network's instruction decode"),
            *reset_cells,
            *_chain_cells(graph.chain),
            (_TAP_CORE_CELL, "the TAP controller"),
        ]
    )
    # Snapshot before any detach_port() calls below -- mirrors bsr_insert.py's own
    # "read top_mod.ports() before mutating any of them" precaution. A READ instrument
    # bound to a host port taps these bit ids directly (no detach needed, since observing
    # doesn't touch driver wiring); a WRITE instrument detaches its target port instead
    # (see _insert_chain).
    port_bits_by_name: dict[str, list[Bit]] = {p.name: p.bits for p in top_mod.ports()}

    _import_tap_core(
        netlist,
        idcode_value=idcode_value,
        ijtag_access_opcode=ijtag_access_opcode,
        yosys_command=yosys_command,
        has_idcode=has_idcode,
    )
    _import_template(netlist, _BC1_SHIFT_ONLY, yosys_command=yosys_command)
    _import_template(netlist, _SIB_CELL, yosys_command=yosys_command)
    _import_template(netlist, _INSTRUMENT_WRITE, yosys_command=yosys_command)
    # Only on request, so a network without capture_sync comes out exactly as before.
    if any(instrument.capture_sync for instrument in iter_instruments(graph.chain)):
        _import_template(netlist, _BC1_SHIFT_ONLY_SYNC, yosys_command=yosys_command)
    if chip_reset is not None:
        _import_template(netlist, _INSTRUMENT_WRITE_CLR, yosys_command=yosys_command)
        _import_template(netlist, _TCK_RESET_SYNC, yosys_command=yosys_command)
    # scan_mux_cell.v is NOT imported here -- unlike every other template, it's imported once
    # PER ScanMuxNode instance, freshly parameter-specialized, inside _insert_chain itself
    # (see _import_scan_mux_template's own docstring, and this module's own, for why).

    tck_bits = top_mod.add_port(TCK, "input")
    tms_bits = top_mod.add_port(TMS, "input")
    tdi_bits = top_mod.add_port(TDI, "input")
    trst_n_bits = top_mod.add_port(TRST_N, "input")
    tdo_connections = add_tdo_pin(top_mod, tdo_drive)

    tap_state_bits = top_mod.new_wire(4, name="warptap_tap_state")
    current_instruction_bits = top_mod.new_wire(ir_width, name="warptap_current_instruction")
    capture_dr_bits = top_mod.new_wire(1, name="warptap_capture_dr")
    shift_dr_bits = top_mod.new_wire(1, name="warptap_shift_dr")
    update_dr_bits = top_mod.new_wire(1, name="warptap_update_dr")

    # Memoized once per port name (not once per bit): a second detach_port() call on an
    # already-detached port would overwrite the f"{name}_pre_bsr" netname entry the first
    # call created, corrupting it.
    detached_bits_by_port: dict[str, list[Bit]] = {}

    # The network's DR is IJTAG_ACCESS's (EXTEST's with ijtag_access_opcode=None): select it
    # only while that is the current instruction (bsr_insert.py's extest_mode decode, same cell
    # shape).
    ijtag_select_bits = top_mod.new_wire(1, name="warptap_ijtag_select")
    opcode_bits: list[Bit] = [str((network_opcode >> i) & 1) for i in range(ir_width)]
    top_mod.add_cell(
        decode_name,
        "$eq",
        parameters={
            "A_SIGNED": 0, "B_SIGNED": 0,
            "A_WIDTH": ir_width, "B_WIDTH": ir_width, "Y_WIDTH": 1,
        },
        port_directions={"A": "input", "B": "input", "Y": "output"},
        connections={"A": current_instruction_bits, "B": opcode_bits, "Y": ijtag_select_bits},
    )

    clr_n_bits: list[Bit] | None = None
    if chip_reset is not None:
        chip_rst_n_bits: list[Bit] = list(port_bits_by_name[chip_reset])
        if not chip_reset_active_low:
            inverted = top_mod.new_wire(1, name="warptap_chip_reset_n")
            top_mod.add_cell(
                _CHIP_RESET_INVERT_CELL,
                "$not",
                parameters={"A_SIGNED": 0, "A_WIDTH": 1, "Y_WIDTH": 1},
                port_directions={"A": "input", "Y": "output"},
                connections={"A": chip_rst_n_bits, "Y": inverted},
            )
            chip_rst_n_bits = inverted
        clr_n_bits = top_mod.new_wire(1, name="warptap_chip_reset_clr_n")
        top_mod.add_cell(
            _CHIP_RESET_SYNC_CELL,
            _TCK_RESET_SYNC,
            port_directions={
                "tck": "input", "trst_n": "input", "chip_rst_n": "input", "clr_n": "output",
            },
            connections={
                "tck": tck_bits, "trst_n": trst_n_bits,
                "chip_rst_n": chip_rst_n_bits, "clr_n": clr_n_bits,
            },
        )
        top_mod.set_keep(cell_name=_CHIP_RESET_SYNC_CELL)

    prev_so = _insert_chain(
        netlist, top_mod, graph.chain,
        entry_bits=tdi_bits, select_bits=ijtag_select_bits, commit_bits=ijtag_select_bits,
        tck_bits=tck_bits, trst_n_bits=trst_n_bits,
        capture_dr_bits=capture_dr_bits, shift_dr_bits=shift_dr_bits, update_dr_bits=update_dr_bits,
        port_bits_by_name=port_bits_by_name, detached_bits_by_port=detached_bits_by_port,
        yosys_command=yosys_command,
        clr_n_bits=clr_n_bits,
    )

    top_mod.add_cell(
        _TAP_CORE_CELL,
        _TAP_CORE,
        port_directions={
            "tck": "input", "tms": "input", "tdi": "input", "trst_n": "input",
            **dict.fromkeys(tdo_connections, "output"),
            "tap_state": "output", "current_instruction": "output",
            "capture_dr": "output", "shift_dr": "output", "update_dr": "output",
            "external_dr_tdo": "input",
        },
        connections={
            "tck": tck_bits, "tms": tms_bits, "tdi": tdi_bits, "trst_n": trst_n_bits,
            **tdo_connections, "tap_state": tap_state_bits,
            "current_instruction": current_instruction_bits,
            "capture_dr": capture_dr_bits, "shift_dr": shift_dr_bits,
            "update_dr": update_dr_bits,
            "external_dr_tdo": prev_so,
        },
    )
    top_mod.set_keep(cell_name=_TAP_CORE_CELL)
