"""ICL (Instrument Connectivity Language) text emitter (implementation_plan.md §7 Stage 10).
Extends the "stateless pretty-printer over one model" family SVF/STAPL already established
(:mod:`warptap.tap_ir_svf`, :mod:`warptap.tap_ir_stapl`) up one abstraction level: those two
render a *scan-pattern* (:mod:`warptap.tap_ir` ops); this one renders *network topology*
(:class:`~warptap.icl_model.PhysicalGraph`/:class:`~warptap.icl_model.ModuleInstance`) --
a genuinely different input shape, hence its own error-class family (``IclEmitError``, not
``TapIr*Error``).

**Grammar, confirmed this session against three independently-authored real implementations**
(an ANTLR4 grammar, a Ruby/Treetop grammar, and a C++ tool's real fixture files, all agreeing):
``Module <name> { ... }`` is brace-delimited with **no ``endmodule`` keyword** -- unlike every
Verilog-family text this project has emitted so far, an easy wrong-instinct default to avoid.
Port declarations (``ScanInPort``/``ScanOutPort``/``SelectPort``/``CaptureEnPort``/etc.) are
grouped into named ``ScanInterface { Port ...; }`` blocks. ``ScanMux <name> SelectedBy <expr>
{ <value> : <signal>; ... }`` selects among named scan sources.

**A SIB has no dedicated ICL keyword at all -- it's a design pattern**, confirmed real (IEEE
1687-2014 Appendix E example code, found reproduced near-verbatim in four independent
open-source repos this session): a ``ScanRegister`` whose ``ScanInSource`` is a ``ScanMux``
gated by the register's own committed value:

    ScanRegister SR { ScanInSource SIBmux; CaptureSource SR; ResetValue 1'b0; }
    ScanMux SIBmux SelectedBy SR { 1'b0 : SI; 1'b1 : fromSO; }

This maps directly onto ``rtl/sib_cell.v``'s own ``shift_ff``/``po``/``select`` shape: ``SR``
is ``po``, the ``ScanMux`` is exactly ``shift_ff <= po ? nested_so : si``. **One real,
deliberate divergence from the textbook pattern**: the real ``SIB_mux_pre`` example also
relays ``CaptureEn``/``ShiftEn``/``UpdateEn``/``Reset``/``TCK`` through per-instance
``To<X>Port`` ports, supporting arbitrary nesting depth. warptap's actual RTL doesn't do this
at all -- ``sib_cell.v`` has no such relay ports, and ``sib_insert.py`` wires
``capture_dr``/``shift_dr``/``update_dr``/``tck``/``trst_n`` identically to *every* cell in
the network directly from ``tap_core``, with no per-SIB relay. This emitter renders that
honestly: one shared top-level ``ScanInterface`` binds those five control signals to every SIB
and instrument module instance directly, rather than fabricating relay ports v1's flat network
(implementation_plan.md §7 Stage 4's own scoping decision) has no use for and warptap's own
RTL doesn't build.

**Another real, deliberate scope boundary, stated loudly rather than papered over**: ICL
describes scan-chain *topology* -- which module's ``SI`` binds to which module's ``SO``, and
which value of a ``ScanMux``'s select source chooses which arm -- not RTL-level clock-edge
timing hazards. ``rtl/sib_cell.v``'s real ``nested_select`` output is ``po & shift_ff &
select`` (implementation_plan.md §7 Stage 9's own hard-won fix: gates a WRITE instrument's
update-latch commit so it only ever fires on an edge that leaves its SIB open both before
*and* after, never one that opens or closes it -- see :mod:`warptap.sib_insert`'s module
docstring for the full story). ICL has no vocabulary for "before and after this specific
clock edge" -- only for a register's settled value. This emitter therefore renders the
textbook, ICL-idiomatic ``SR & SEL`` form (matching the real ``SIB_mux_pre`` example's own
``LogicSignal toSel_SR_SEL { SR[0] & SEL; }`` exactly) for describing *which* segment a SIB's
host-side select signal reaches -- correct at the topology level ICL operates on -- and does
NOT attempt to re-encode the RTL-level timing refinement in ICL text. That refinement is
proven correct by this project's own RTL cross-simulation (:mod:`warptap.sib_model`), a
separate, lower-level concern than what a network-topology description language is for.

**Real ``Instrument`` module shape, confirmed real** (same Appendix E source): ``DataInPort``/
``DataOutPort { Source ...; }``, and a ``ScanRegister`` with ``WriteDataSource``/
``WriteEnSource`` for a real write-target register. Maps directly onto
``rtl/instrument_write.v``'s real (non-stub) update latch.

**Chain wiring has no dedicated topology syntax** -- confirmed real: plain module
``Instance <name> Of <ModuleType> { InputPort SI = <prevInstance>.SO; ... }`` statements, each
SIB's ``SI`` explicitly bound to the previous slot's ``SO`` (or the top module's own ``TDI``
for the first slot) -- mirrors :mod:`warptap.sib_insert`'s own ``prev_so`` threading exactly.
An always-on instrument (an :class:`~warptap.icl_model.InstrumentNode` placed directly in a
chain, with no SIB) is a slot in the same threading: one ``Instance warptap_instr_<name> Of
warptap_instr_<name> { InputPort SI = <prev>; }`` where it sits, ``SI`` bound to the previous
slot's ``SO``, the enclosing SIB's or ScanMux's ``toSI``, or ``TDI``, and its ``SO`` taken by
the next slot's ``SI``, the enclosing ``fromSO``/``fromArmK``, or ``TDO``. Its module has no
select port and the chain gives it no select bit, so the register is on the scan path whenever
its segment is. Inside a SIB's or a ScanMux's segment that threading always holds. At the top
level it holds only without an AccessLink; with one, the AccessLink's list connects the
top-level slots instead (below).

**``AccessLink ... Of STD_1149_1_2001`` binds the SIB chain to the real TAP.** Its shape is
``AccessLink <name> Of STD_1149_1_2001 { BSDLEntity <entity>; <INSTRUCTION> { ScanInterface {
<instance>[.<scanIf>]; ... } } }``, where ``<INSTRUCTION>`` is a bare identifier naming an
instruction in the BSDL file for ``<entity>``. Sources that confirmed it (read directly, not
recalled): the vendored grammar (``third_party/icl_parser/src/icl_parser/icl.g4``, rules
``accessLink1149_def``/``bsdl_instr_ref``/``bsdl_instr_name``); the IJTAG benchmark set's
``ICL/Standard/E30.icl`` (whose header says it holds snippets from IEEE Std 1687 Annex E example
E.30) and ``MultiCoreAccessLink.icl``; the MAST project's ICL grammar (its rules are labelled
1687 section 6.4.16) and test files; and ASSET InterTech's IJTAG article, whose ``USER1`` block
names the FPGA BSDL's own ``USER1`` instruction. **Not confirmed:** the normative IEEE 1687-2014
clause text, which is paywalled and was not read.

With ``ijtag_access=False`` this emitter names ``EXTEST`` --
:data:`warptap.bsdl_emit.NETWORK_ACCESS_BSDL_INSTRUCTION`, the instruction :mod:`warptap.bsdl_emit`
declares in the BSDL it writes for a TAP inserted with ``ijtag_access_opcode=None``.
``rtl/tap_core.v`` presents
``external_dr_tdo`` (where the SIB chain plugs in) at ``tdo`` for any instruction that decodes to
neither ``IDCODE`` nor ``BYPASS``, but there :mod:`warptap.sib_insert` decodes ``EXTEST`` from the
current instruction into every top-level SIB's ``select``, so the chain captures, shifts and
updates only under ``EXTEST``; under ``SAMPLE``/``PRELOAD`` it reaches ``tdo`` but holds
still. (An earlier version emitted the instruction name ``wdr_select`` and its
docstrings claimed it named ``EXTEST``: ``wdr_select`` is the instruction name in the benchmark
file whose shape this emitter copied, not part of ICL's syntax, and no TAP warptap inserts has
an instruction of that name.) By default (``ijtag_access=True``), for a TAP inserted with an
``ijtag_access_opcode`` as warptap inserts it by default, ``to_icl`` names ``IJTAG_ACCESS``
instead (:data:`warptap.bsdl_emit.IJTAG_ACCESS_BSDL_INSTRUCTION`), the instruction the BSDL
written with the same opcode declares; there, EXTEST and SAMPLE/PRELOAD select BYPASS.

**The ``ScanInterface`` list names every top-level slot, TDI side first (a SIB or ScanMux by
its ``client`` interface, an always-on instrument by its bare instance name), and the top module
then has no TAP ports and no top-level ``SI`` bindings: the AccessLink stands for the TAP and
makes those connections.** Every published example that lists more than one element has this
shape: the standard's Annex E.30 as transcribed in the IJTAG benchmark set
(``ICL/Standard/E30.icl``: two core instances in one instruction's list, their scan inputs
unconnected, in a top module with no scan ports), and the P1687-era listings in Zadegan et al.,
"Reusing and Retargeting On-Chip Instrument Access Procedures in IEEE P1687" (2012), which list
two top-level SIBs with the first one's ``si`` unbound and whose SVF values put the first-listed
element nearest TDI. A second-hand summary of the standard, the notes in
``0BananaBig0/icl_toolsets`` (a repository that describes itself as AI-created, not checked
against the text), gives the same order for clause 6.4.17, and reports that Tessent 2026.2
rejects an explicit binding of a listed interface's scan input, and a TAP scan-out port with a
``Source``. Each SIB or ScanMux entry names its interface because a SIB or ScanMux module
declares two (``client`` and ``host``). An always-on instrument's module declares one
``ScanInPort``/``ScanOutPort`` pair and no ``ScanInterface``, so a top-level one is listed by
its bare instance name (``warptap_instr_<name>;``): there is no interface name to give. The
vendored grammar allows an entry without one (``accessLink1149_ScanInterface_name :
instance_name('.' scanInterface_name)?``), and the ``wdr_select`` list in the same ``E30.icl``
names its two core instances bare, with a comment that listing the interface is optional for a
module with one scan port. With its ``SI`` left to the AccessLink, such an instance has nothing
to bind and is written with an empty body, ``Instance warptap_instr_<name> Of
warptap_instr_<name> { }``, which the grammar's ``instance_def`` accepts. Up to 0.0.6 the list
held only the slot whose ``SO`` drives ``tdo`` (up to 0.0.5, the first slot's bare instance
name), next to an explicit ``tdi``-to-``tdo`` chain in the top module; no published example
has that shape. The other published shape, one wrapper instance holding the whole chain (a
Tessent 2014.4 run used it), would add a level to every instance path in the ICL and PDL.
**Not confirmed by any tool**: the vendored parser doesn't elaborate an AccessLink, Origen's o2
parses one and drops it, and MAST (``kouamojulesquentin/MAST-AnalogTest``) takes one interface
per instruction and models no SIB below an AccessLink. The top-level SIBs' and ScanMuxes'
``SEL`` ports stay unbound in the ``Instance`` statements (an always-on instrument has none).

**The vendored raw ICL parser checks the AccessLink's grammar only**: up to 0.0.6 it could not
parse any ordinarily formatted AccessLink, because a *lexer* rule, ``AccessLinkGeneric_def``,
took the ``AccessLink X Of STD_1149_1_2001`` header as one token (so earlier claims here that the
block was "grammatically valid" had never been checked). The fork removed that rule, and
``tests/test_icl_emit_access_link_syntax.py`` parses the emitted block as written. Its ``Ijtag``
still doesn't elaborate an AccessLink (it raises "Not supported"), so the validation paragraph
below covers ``include_access_link=False`` output only.

**No confirmed real ICL mechanism exists for a READ instrument's fixed ``capture_value``
stub** (a warptap-internal testing artifact with no real hardware counterpart) -- this
emitter does not fabricate a plausible-looking ``CaptureSource`` for one; it emits an
explanatory comment instead, matching this project's "document limitations loudly rather than
invent something that looks plausible" discipline (e.g. Stage 4's closed-instrument
free-running limitation, Stage 7's STAPL ``COMPARE`` scope note before it was resolved).

**Live validation status against the vendored ``Honza255/icl_parser`` (this session's
findings, not assumed)**: this emitter's output was iteratively corrected against several
real, previously-unknown requirements of that tool's real grammar/checker -- every
``ScanInterface`` must contain a classifiable port (a ``TMSPort``/``ToTMSPort``,
``ShiftEnPort``/``SelectPort``, or ``ToShiftEnPort``/``ToSelectPort``, confirmed by a real,
named error the tool raises otherwise); a bare TAP-level reset must be a ``TRSTPort``, not a
generic ``ResetPort``; ``WriteDataSource``/``WriteEnSource`` belong to ``DataRegister``, never
``ScanRegister`` (this project's own first attempt got this wrong, corrected against the
tool's real grammar file, not by re-reading research notes); and a leaf instrument module's
scan ports need no ``ScanInterface`` wrapper at all. With those fixed, **every module this
emitter produces parses and passes the tool's own structural/semantic checks cleanly** --
proving grammar and structural correctness independently of this project's own code, the same
role OpenOCD/the Jam STAPL Player already play for SVF/STAPL (implementation_plan.md §7 Stage
7). The tool's own deeper retargeting-vector computation (``IclRegisterModel``, used for
``iWrite``/``iRead``/``iApply``-vector generation) used to hit a real internal
``AssertionError`` against any width>1 instrument's ``DataRegister``+``ScanRegister`` pairing --
three separate bit-serial-scan-port assumptions in the vendored tool itself, root-caused and
fixed directly in ``third_party/icl_parser`` (see :mod:`warptap.icl_import`'s module docstring
for the full diagnosis). Stage 10 ships with both grammar/structural AND retargeting-graph live
validation now passing for every network shape this emitter produces, width>1 included.
"""

from __future__ import annotations

import re
from typing import List

from warptap.bsdl_emit import IJTAG_ACCESS_BSDL_INSTRUCTION, NETWORK_ACCESS_BSDL_INSTRUCTION
from warptap.errors import WarptapError
from warptap.icl_model import (
    ChainSlot,
    InstrumentDirection,
    InstrumentNode,
    ModuleInstance,
    OneHotDataGroup,
    PhysicalGraph,
    ScanMuxNode,
    iter_instruments,
    validate_one_hot_data_group,
)
from warptap.tap_ports import TCK, TDI, TDO, TMS, TRST_N

_ICL_IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")

SIB_MODULE_TYPE = "warptap_sib"
"""The one fixed ICL module-type name every SIB instance is ``Instance ... Of`` -- exported
(not module-private) because :mod:`warptap.icl_import` (Stage 12) needs the exact same string
to recognize a SIB instance when walking a parsed network back in, the other direction."""

INSTRUMENT_MODULE_PREFIX = "warptap_instr_"
"""Prefix every instrument module type/instance name carries (``warptap_instr_<name>``) --
exported for the same reason as :data:`SIB_MODULE_TYPE`: :mod:`warptap.icl_import` strips it
back off an instrument instance's own name to recover the original instrument name."""

SIB_INSTANCE_PREFIX = "warptap_"
"""Prefix every SIB *instance* name carries (``warptap_<sib_name>``, via
:func:`_sib_instance_name`) -- distinct from :data:`SIB_MODULE_TYPE` (the shared *module type*
every SIB instance is ``Of``, not a per-instance name). Exported so
:mod:`warptap.icl_import` strips the exact same prefix back off, rather than re-deriving a
second literal that could silently drift out of sync with this one."""

SCAN_MUX_MODULE_PREFIX = "warptap_scan_mux_"
"""Prefix every :class:`~warptap.icl_model.ScanMuxNode`'s own module type/instance name
carries (``warptap_scan_mux_<mux_name>``) -- unlike :data:`SIB_MODULE_TYPE` (one module type
shared by every SIB instance), each mux gets its OWN distinct module (arm count/select width/
values all vary per instance, mirroring :func:`render_instrument_module`'s own one-per-
distinct-instrument shape, and :mod:`warptap.sib_insert`'s own per-instance-imported-RTL-
module design for the identical reason -- see that module's own docstring). Exported for the
same reason as :data:`SIB_MODULE_TYPE`/:data:`INSTRUMENT_MODULE_PREFIX`: :mod:`warptap.
icl_import` recognizes this exact prefix walking a parsed network back in."""

ONE_HOT_GROUP_MODULE_PREFIX = "warptap_one_hot_group_"
"""Prefix every :class:`~warptap.icl_model.OneHotDataGroup`'s own module type/instance name
carries (``warptap_one_hot_group_<group_name>``) -- mirrors :data:`SCAN_MUX_MODULE_PREFIX`'s
exact convention (each group gets its own distinct module, since its own register count/
address width/data width all vary per instance). Genuinely unrelated to the SIB/ScanMux scan
topology every other prefix here describes -- a :class:`~warptap.icl_model.OneHotDataGroup` is
a parallel, non-scan, address-decoded register-file bus, rendered as its own wholly standalone
``Module`` block by :func:`render_one_hot_data_group_module`, never touched by :func:`to_icl`.
Exported for the same reason as every other prefix here: :mod:`warptap.icl_import` recognizes
this exact prefix walking a parsed network back in."""


class IclEmitError(WarptapError):
    """Raised when a :class:`~warptap.icl_model.PhysicalGraph` asks for something this ICL
    emitter can't represent -- a slot with neither an instrument nor a nested network (or
    both at once; this re-validates the same invariant
    :class:`~warptap.icl_model.validate_physical_graph`/
    :class:`~warptap.sib_insert.SibInsertError` enforce elsewhere, since a
    ``PhysicalGraph`` can be built directly, e.g. in tests, without ever calling
    ``insert_sib_network``), a zero-width instrument, or a WRITE instrument with no
    ``signal_bits`` -- rather than silently emitting something that looks plausible but
    describes nothing real."""


def _sib_instance_name(sib_name: str) -> str:
    return f"{SIB_INSTANCE_PREFIX}{sib_name}"


def _slot_instance_name(slot: ChainSlot) -> str:
    """The ``Instance`` name a chain slot is referred to by, regardless of kind -- a SIB uses
    :func:`_sib_instance_name`; a :class:`~warptap.icl_model.ScanMuxNode` reuses its own module
    type name (see :func:`_render_scan_mux_instance`'s docstring for why that's correct: each
    mux module type is only ever instantiated once). An always-on instrument (a bare
    :class:`~warptap.icl_model.InstrumentNode` slot) is the one instance of its instrument
    module, ``warptap_instr_<name>``, the name a gated instrument's instance has too."""
    if isinstance(slot, InstrumentNode):
        return f"{INSTRUMENT_MODULE_PREFIX}{slot.name}"
    if isinstance(slot, ScanMuxNode):
        return _scan_mux_module_type(slot.mux_name)
    return _sib_instance_name(slot.sib_name)


def render_sib_module_type() -> str:
    """The one canonical ``Module`` block for warptap's SIB primitive -- a single hand-authored
    definition, instantiated once per SIB via ``Instance ... Of`` (below), mirroring
    :mod:`warptap.sib_insert`'s own "hand-author once, clone per instance" RTL precedent
    reapplied here in ICL text. See this module's own docstring for the exact real-source
    grounding and the one deliberate divergence (no per-instance CaptureEn/ShiftEn/UpdateEn/
    Reset/TCK relay ports -- v1's flat network has no use for them).

    ``SelectPort SEL``/``ToSelectPort toSEL`` ARE kept (unlike the omitted CE/SE/UE/RST/TCK
    relay ports) -- not merely for RTL fidelity but because they're structurally required:
    validated directly against the vendored ``Honza255/icl_parser`` (Stage 10's own live
    oracle), which raises a real, named error ("cannot determine type... interface must
    contain a TMSPort/ToTMSPort, ShiftEnPort/SelectPort, or ToShiftEnPort/ToSelectPort") for
    any ``ScanInterface`` lacking one -- confirmed empirically this session, not assumed from
    the grammar alone."""
    return (
        f"Module {SIB_MODULE_TYPE} {{\n"
        "    ScanInPort SI;\n"
        "    SelectPort SEL;\n"
        "    ScanOutPort SO { Source SR; }\n"
        "    ScanInterface client { Port SI; Port SEL; Port SO; }\n"
        "\n"
        "    ScanInPort fromSO;\n"
        "    ScanOutPort toSI { Source SI; }\n"
        "    // Structural (topology-level) select signal only -- see module docstring's\n"
        "    // \"real, deliberate scope boundary\" note: does not re-encode\n"
        "    // rtl/sib_cell.v's real po & shift_ff & select update-latch-commit timing.\n"
        "    LogicSignal toSelSignal { SR & SEL; }\n"
        "    ToSelectPort toSEL { Source toSelSignal; }\n"
        "    ScanInterface host { Port fromSO; Port toSI; Port toSEL; }\n"
        "\n"
        "    ScanRegister SR { ScanInSource SIBmux; CaptureSource SR; ResetValue 1'b0; }\n"
        "    ScanMux SIBmux SelectedBy SR { 1'b0 : SI; 1'b1 : fromSO; }\n"
        "}"
    )


def _scan_mux_module_type(mux_name: str) -> str:
    return f"{SCAN_MUX_MODULE_PREFIX}{mux_name}"


def render_scan_mux_module(node: ScanMuxNode) -> str:
    """One ``Module`` block per distinct :class:`~warptap.icl_model.ScanMuxNode` -- unlike
    :func:`render_sib_module_type`'s single shared definition, a mux's own arm count/select
    width/values genuinely vary per instance, so this is synthesized fresh per node, mirroring
    :func:`render_instrument_module`'s own one-per-distinct-instrument shape (and
    :mod:`warptap.sib_insert`'s own per-instance-imported-RTL-module design, forced by the
    exact same underlying fact -- see that module's own docstring for the Yosys-side version
    of this same story).

    Directly generalizes :func:`render_sib_module_type`'s own real, confirmed shape (``SR``
    becomes the ``SELREG[W-1:0]`` register; the binary ``ScanMux SIBmux SelectedBy SR
    {1'b0:SI; 1'b1:fromSO;}`` becomes N value:fromArmK pairs) rather than inventing a new
    pattern. **A real, deliberate limitation shared with the SIB case**: no explicit "bypass"
    entry is listed for a select value matching no declared arm -- real ICL's own grammar has
    no wildcard/else clause, and the real vendored ``mux_3`` fixture examined while planning
    this feature leaves the exact same kind of value gaps unlisted (its own 4-bit select field
    only explicitly covers a subset of the 16 possible values) -- so this isn't a gap unique to
    warptap's own emitter, it's an inherent property of the real language. v1 also requires
    exactly one value per arm (:class:`~warptap.icl_model.ScanArm`'s own forward-compatible
    ``values`` field notwithstanding) -- re-validated here (belt-and-suspenders, not a new
    rule invented here; :class:`~warptap.icl_model.validate_physical_graph` already enforces
    it at construction time).

    Same topology-level scope boundary as the SIB case (see module docstring): ``toSELk``'s
    own ``LogicSignal`` (``(SELREG == value) & SEL``) does not attempt to re-encode
    ``rtl/scan_mux_cell.v``'s own ``arm_active``-vs-``arm_select`` before/after-this-edge
    distinction -- ICL has no vocabulary for that, matching exactly how the SIB module's own
    ``toSEL`` already elides ``nested_active`` vs ``nested_select``.

    **A real structural constraint, found only by live-validating against the vendored
    ``Honza255/icl_parser`` (not derivable from the grammar file alone)**: a ``host``
    ``ScanInterface`` may contain *at most one* ``ScanInPort`` and *exactly one*
    ``ScanOutPort`` (its own real "rule f1") -- it models exactly one scan-in/scan-out pair,
    never an N-way fan-in bundle. A single shared ``host`` interface listing all N
    ``fromArmK`` ports at once (this function's first-draft shape) fails that check as soon
    as N > 1. Fixed by declaring **N separate host interfaces** (``host0``..``hostN-1``), one
    per arm, each pairing exactly one ``fromArmK`` with the one shared ``toSI`` -- this isn't
    a workaround but the actually-correct idiom: the real spec's own rule (6.4.16-m, unchecked
    by this vendored tool but stated in its comments) already describes a module's interfaces
    as "uniquely selectable, with all others disabled," which is exactly a mux's own real
    semantics (only one arm is ever live at a time)."""
    module_name = _scan_mux_module_type(node.mux_name)
    width = node.select_width
    width_suffix = f"[{width - 1}:0]" if width > 1 else ""

    from_arm_lines: list[str] = []
    to_sel_port_lines: list[str] = []
    to_sel_logic_lines: list[str] = []
    mux_arm_clauses: list[str] = []
    host_interface_lines: list[str] = []
    for k, arm in enumerate(node.arms):
        if len(arm.values) != 1:
            raise IclEmitError(
                f"ScanMux {node.mux_name!r} arm {k} claims {len(arm.values)} values -- "
                "v1 requires exactly one value per arm"
            )
        value = arm.values[0]
        from_arm_lines.append(f"    ScanInPort fromArm{k};")
        to_sel_port_lines.append(f"    ToSelectPort toSEL{k} {{ Source toSelSignal{k}; }}")
        to_sel_logic_lines.append(
            f"    LogicSignal toSelSignal{k} {{ (SELREG == {width}'d{value}) & SEL; }}"
        )
        mux_arm_clauses.append(f"{width}'d{value} : fromArm{k}")
        host_interface_lines.append(
            f"    ScanInterface host{k} {{ Port fromArm{k}; Port toSI; Port toSEL{k}; }}"
        )

    # SO's own single-bit source: rtl/scan_mux_cell.v's own `assign so = shift_ff[0];` uses
    # bit 0, NOT the MSB (see _scan_port_bit_ref's own docstring: this is a different real RTL
    # structure from an instrument's own chained per-bit cells, and genuinely uses a different
    # bit).
    so_source = _scan_port_bit_ref("SELREG", width, 0)
    return (
        f"Module {module_name} {{\n"
        "    ScanInPort SI;\n"
        "    SelectPort SEL;\n"
        f"    ScanOutPort SO {{ Source {so_source}; }}\n"
        "    ScanInterface client { Port SI; Port SEL; Port SO; }\n"
        "\n"
        + "\n".join(from_arm_lines) + "\n"
        "    ScanOutPort toSI { Source SI; }\n"
        + "\n".join(to_sel_port_lines) + "\n"
        + "\n".join(host_interface_lines) + "\n"
        "\n"
        + "\n".join(to_sel_logic_lines) + "\n"
        "\n"
        f"    ScanRegister SELREG{width_suffix} {{\n"
        "        ScanInSource MUX;\n"
        f"        CaptureSource SELREG{width_suffix};\n"
        f"        ResetValue {width}'b0;\n"
        "    }\n"
        f"    ScanMux MUX SelectedBy SELREG{width_suffix} {{ " + "; ".join(mux_arm_clauses) + "; }\n"
        "}"
    )


def _scan_port_bit_ref(register_name: str, width: int, bit: int) -> str:
    """The single-bit reference a scalar ``ScanOutPort``/``ScanInSource`` must use when
    connecting to an N-bit register's own physical shift-chain entry/exit point.

    **A real, confirmed convention this project got wrong for its entire history until now**:
    every ``ScanRegister``-sourced ``ScanOutPort``/``ScanInSource`` in the vendored
    ``icl_parser``'s own real fixture corpus indexes exactly one bit, regardless of the
    register's own declared width (e.g. a real fixture's own 32-bit ``ScanRegister
    IDCODE[31:0]`` fed by a bare, 1-bit ``ScanInSource tdi_i;``) -- a ``ScanOutPort``/
    ``ScanInPort`` represents one physical, bit-serial wire, always 1 bit, no matter how wide
    the register behind it is; the register's own internal shift chain is what moves other
    bits into position. This was found via a real upstream maintainer's own review of a
    generated example (``Honza255/icl_parser`` PR #1), not derived from the grammar file --
    this emitter used to widen ``SO``/``SI``/``ScanInSource`` to match the register's own
    width instead, which happens to satisfy the vendored tool's own (too-permissive)
    ``port_size == source_size`` check but isn't standard ICL. ``CaptureSource``/
    ``WriteDataSource``/``DataOutPort`` are unaffected by this -- confirmed separately against
    the same corpus (e.g. ``CaptureSource CONF_A;``, a bare whole-register reference with no
    bit index at all) -- those describe parallel, functional-level connections, not the
    bit-serial scan path, and correctly stay whole-width.

    ``bit`` is never assumed -- it must be confirmed against this specific register's own real
    RTL wiring, not guessed by convention (a real, second mistake this function's own history
    already made once): an instrument's own last chained per-bit cell (``sib_insert.
    _insert_leaf_instrument_bits``'s own ``return prev_inst_so`` after its ``k == width - 1``
    iteration) is bit ``width - 1`` (the MSB), but ``rtl/scan_mux_cell.v``'s own ``assign so =
    shift_ff[0];`` uses bit ``0`` instead: two different real RTL structures, two different
    answers; callers pass their own confirmed bit index rather than this function assuming
    one.

    Bare (no index at all) when ``width == 1``, matching :func:`render_sib_module_type`'s own
    always-1-bit ``SR`` reference -- indexing a definitely-1-bit register would be redundant,
    not wrong, but every existing 1-bit reference in this file is already bare."""
    return register_name if width == 1 else f"{register_name}[{bit}]"


def _scan_register_range(width: int) -> str:
    """An instrument's ``ScanRegister`` range, scan-in end first: ``[0:width-1]``.

    In ICL a ``ScanRegister``'s ``ScanInSource`` feeds its leftmost declared bit and the
    rightmost shifts out, as published ICL writes it (``SR[7:0]`` shifting out of ``SR[0]``).
    warptap's per-bit cells take SI into bit 0 and shift out of bit ``width - 1``
    (:func:`warptap.sib_insert._insert_leaf_instrument_bits`), so bit 0 must be leftmost. Up to
    0.0.5 this was declared ``[width-1:0]``: read the standard way, scan-in and the ``SO``
    tap were then the same bit, and the vendored ``icl_parser`` saw a 1-bit path through any
    multi-bit instrument. ``tests/test_icl_emit_scan_order.py`` checks the parser now sees
    every bit, in the RTL's order. A ``DataRegister`` (no scan path) keeps ``[width-1:0]``,
    and every other reference names its bits explicitly (``WriteDataSource SR[width-1:0]``,
    ``CaptureSource SR[0:width-1]``), so bit ``k`` of one is still bit ``k`` of the other.
    ``rtl/scan_mux_cell.v`` shifts the other way (SI into its MSB, out of bit 0), so a
    ScanMux's ``SELREG`` keeps ``[width-1:0]``."""
    return f"[0:{width - 1}]"


def _render_aliases(aliases, register_name: str) -> list:
    """One ``Alias <name>[hi:0] = <register_name>[abs_hi:abs_lo];`` per declared alias --
    real ICL rebases the alias's OWN declared range to start at 0 regardless of the source's
    absolute bit positions (confirmed real: a real fixture's own ``Alias mode[3:0] =
    DI[6:5],DI[3:2];`` declares a 0-based ``[3:0]`` LHS over non-0-based RHS source bits), and
    uses a bare name/index with no range at all for a 1-bit alias (that same real fixture's
    own ``Alias okay = DO[0];``)."""
    lines = []
    for alias in aliases:
        width = alias.high_bit - alias.low_bit + 1
        if width == 1:
            lines.append(f"    Alias {alias.name} = {register_name}[{alias.low_bit}];")
        else:
            lines.append(
                f"    Alias {alias.name}[{width - 1}:0] = "
                f"{register_name}[{alias.high_bit}:{alias.low_bit}];"
            )
    return lines


def _render_external_wir(instrument: InstrumentNode) -> str:
    """An IEEE 1500 wrapper's WIR, the host's own cells, reached through the 1500 link
    (``rtl/wsp_link.v``): a shift stage that keeps its value at Capture-DR (a self
    ``CaptureSource``) and an update stage, the instruction in force, which drives the wrapper
    and no host port of the network's (so no ``DataOutPort``)."""
    module_name = f"{INSTRUMENT_MODULE_PREFIX}{instrument.name}"
    width = instrument.width
    bits = f"[{width - 1}:0]"
    scan_bits = _scan_register_range(width)
    so_source = _scan_port_bit_ref("SR", width, width - 1)
    return (
        f"Module {module_name} {{\n"
        "    // An IEEE 1500 wrapper's WIR, the host's own cells, reached through the 1500\n"
        "    // link (rtl/wsp_link.v): SelectWIR from the ScanMux's select, WRCK from TCK.\n"
        "    ScanInPort SI;\n"
        f"    ScanOutPort SO {{ Source {so_source}; }}\n"
        "\n"
        f"    ScanRegister SR{scan_bits} {{\n"
        "        ScanInSource SI;\n"
        f"        CaptureSource SR{scan_bits};  // the WIR keeps its shift stage at capture\n"
        f"        ResetValue {width}'b0;\n"
        "    }\n"
        f"    DataRegister DR{bits} {{\n"
        f"        WriteDataSource SR{bits};\n"
        "        WriteEnSource 1'b1;\n"
        f"        ResetValue {width}'b0;  // WS_BYPASS\n"
        "    }\n"
        "}"
    )


def render_instrument_module(instrument: InstrumentNode) -> str:
    """One ``Module`` block per distinct instrument, instantiated once (v1: exactly one
    instance per instrument, wherever it sits: behind its SIB, as a mux arm's instrument, or,
    for an always-on instrument, directly in its chain; the module is the same block in each
    case). READ (``rtl/bc1_shift_only.v`` shape, no update latch): a plain
    ``ScanRegister{ScanInSource SI;}`` -- ``CaptureSource`` bound to the real host net when
    ``signal_bits`` is given, or replaced by an explanatory comment for a fixed-value stub
    (see module docstring). WRITE (``rtl/instrument_write.v`` shape, a real update latch): the
    real ``Instrument``+``DataOutPort`` pattern -- two separate registers, matching the real
    IEEE 1687-2014 Appendix E example's own split (confirmed directly against the vendored
    ``Honza255/icl_parser``'s real grammar this session: ``WriteDataSource``/``WriteEnSource``
    belong to ``DataRegister``, NOT ``ScanRegister``, which has no such attributes at all --
    an assumption this emitter got wrong on the first pass and corrected against the real
    tool, not by re-reading the grammar file alone): a ``ScanRegister`` (``SR``) is the actual
    shift-chain element (``ScanInSource``/self-``CaptureSource``, mirroring
    ``instrument_write.v``'s own ``shift_ff``); a ``DataRegister`` (``DR``) holds the
    committed functional value, its ``WriteDataSource`` bound directly to ``SR`` (the real
    Appendix E example instead routes this through an explicit ``DataInPort``, but nothing in
    the confirmed grammar requires that indirection for a same-module signal, and the direct
    form validated cleanly against the real tool) and drives ``DataOutPort DO``.

    Raises :class:`IclEmitError` for a WRITE instrument with no ``signal_bits`` -- nothing
    real for it to drive, the same precondition :mod:`warptap.sib_insert` itself enforces.

    Any declared ``instrument.aliases`` (Stage 15) render as real ``Alias`` declarations
    (:func:`_render_aliases`), referencing ``SR`` for a WRITE instrument -- the scan-composed
    register ``PDLInterpreter.iWrite``'s pending value actually lands in, per
    ``pdl_interpreter.py``'s own field-addressing design -- or ``DR`` for a READ instrument,
    matching each direction's existing register-naming exactly."""
    name = instrument.name
    module_name = f"{INSTRUMENT_MODULE_PREFIX}{name}"
    width = instrument.width

    if instrument.direction is InstrumentDirection.WRITE:
        if instrument.external:
            return _render_external_wir(instrument)
        if not instrument.signal_bits:
            raise IclEmitError(
                f"instrument {name!r} is a WRITE instrument with no signal_bits -- nothing "
                "real for it to drive, so there is nothing honest to emit as its DataOutPort"
            )
        bits = f"[{width - 1}:0]"
        scan_bits = _scan_register_range(width)
        reset_value = f"{width}'b0"
        drive_comment = (
            "    // DataOutPort DO drives real host port bit(s): "
            + ", ".join(f"{b.port_name}[{b.bit}]" for b in instrument.signal_bits)
            + "\n"
        )
        alias_lines = _render_aliases(instrument.aliases, "SR")
        alias_block = ("\n" + "\n".join(alias_lines) + "\n") if alias_lines else ""
        # SO's own single-bit source: sib_insert._insert_leaf_instrument_bits's own per-bit
        # chain returns its LAST iteration's so (k == width - 1) as the module's own external
        # SO -- that cell handles value bit width-1, the MSB. See _scan_port_bit_ref's own
        # docstring for why this bit index is confirmed per-construct, never assumed. SI
        # enters bit 0, so SR is declared [0:width-1] (see _scan_register_range).
        so_source = _scan_port_bit_ref("SR", width, width - 1)
        return (
            f"Module {module_name} {{\n"
            f"{drive_comment}"
            f"    DataOutPort DO{bits} {{ Source DR{bits}; }}\n"
            "    ScanInPort SI;\n"
            f"    ScanOutPort SO {{ Source {so_source}; }}\n"
            "\n"
            f"    ScanRegister SR{scan_bits} {{\n"
            "        ScanInSource SI;\n"
            f"        CaptureSource SR{scan_bits};  // self-capture: mirrors instrument_write.v's\n"
            "                                   // own shift_ff <= po read-back-what-was-\n"
            "                                   // last-committed behavior\n"
            f"        ResetValue {reset_value};\n"
            "    }\n"
            f"    DataRegister DR{bits} {{\n"
            f"        WriteDataSource SR{bits};\n"
            "        WriteEnSource 1'b1;  // rtl/instrument_write.v commits unconditionally\n"
            "                              // once selected -- see rtl/instrument_write.v's\n"
            "                              // own module docstring for the real select gate.\n"
            f"        ResetValue {reset_value};\n"
            "    }\n"
            f"{alias_block}"
            "}"
        )

    # READ (rtl/bc1_shift_only.v shape): capture + shift only, no update latch.
    scan_bits = _scan_register_range(width)
    if instrument.signal_bits:
        capture_source = f"DR{scan_bits}"
        binding_comment = (
            f"    // CaptureSource fans out from real host port bit(s): "
            + ", ".join(f"{b.port_name}[{b.bit}]" for b in instrument.signal_bits)
            + "\n"
        )
    elif instrument.external:
        capture_source = None
        binding_comment = (
            "    // An IEEE 1500 wrapper's WBY, the host's own cell, reached through the 1500\n"
            "    // link (rtl/wsp_link.v): it captures 0.\n"
        )
    else:
        capture_source = None
        binding_comment = (
            f"    // warptap: fixed stub capture_value={instrument.capture_value:#x} -- no\n"
            "    // real CaptureSource; ICL has no confirmed mechanism for a constant capture\n"
            "    // source, so none is fabricated here (see module docstring).\n"
        )

    # SO's own single-bit source: same real RTL fact as the WRITE case above (bc1_shift_only's
    # own per-bit chain, via the same _insert_leaf_instrument_bits, puts value bit width-1 --
    # the MSB -- in the last chained cell, whose so becomes this module's own external SO).
    so_source = _scan_port_bit_ref("DR", width, width - 1)
    lines = [
        f"Module {module_name} {{",
        "    ScanInPort SI;",
        f"    ScanOutPort SO {{ Source {so_source}; }}",
        "",
        binding_comment.rstrip("\n"),
        f"    ScanRegister DR{scan_bits} {{",
        "        ScanInSource SI;",
    ]
    if capture_source is not None:
        lines.append(f"        CaptureSource {capture_source};")
    lines.append(f"        ResetValue {width}'b0;")
    lines.append("    }")
    lines.extend(_render_aliases(instrument.aliases, "DR"))
    lines.append("}")
    return "\n".join(lines)


def _scan_in_binding(prev_so: str | None) -> str:
    """A slot's ``InputPort SI = <prev_so>; `` binding, or nothing when ``prev_so`` is ``None``
    (a top-level slot under an AccessLink, which makes that connection itself)."""
    return "" if prev_so is None else f"InputPort SI = {prev_so}; "


def _render_scan_mux_instance(node: ScanMuxNode, prev_so: str | None) -> tuple:
    """One :class:`~warptap.icl_model.ScanMuxNode`'s own ``Instance ... Of
    warptap_scan_mux_<name>`` binds ``SI`` to ``prev_so`` (unless it's ``None``, see
    :func:`_scan_in_binding`) and each ``fromArmK`` to that arm's
    own gated content -- a leaf instrument's own ``SO``, or (recursively) a nested sub-chain's
    own final ``SO`` -- directly generalizing :func:`_render_chain_instances`'s own SibNode
    ``fromSO`` binding to N arms instead of one. Like :func:`render_instrument_module`'s own
    module-type/instance-name reuse (each distinct instrument module is only ever instantiated
    once), the instance name here is the same string as the module type -- each mux gets its
    own distinct, uniquely-named module (:data:`SCAN_MUX_MODULE_PREFIX`), so there's exactly
    one instance of it. Returns ``(lines, final_so)``, the same shape
    :func:`_render_chain_instances` returns, so callers don't need to special-case a mux
    slot's own return value."""
    mux_instance = _scan_mux_module_type(node.mux_name)
    arm_bindings: List[str] = []
    arm_lines: List[str] = []
    for k, arm in enumerate(node.arms):
        if arm.instrument is None and not arm.nested:
            raise IclEmitError(
                f"ScanMux {node.mux_name!r} arm {k} has neither an instrument nor a "
                "nested network"
            )
        if arm.instrument is not None and arm.nested:
            raise IclEmitError(
                f"ScanMux {node.mux_name!r} arm {k} has both an instrument and a nested "
                "network -- exactly one of the two is allowed, never both"
            )
        if arm.nested:
            nested_lines, nested_final_so = _render_chain_instances(
                arm.nested, prev_so=f"{mux_instance}.toSI"
            )
            arm_bindings.append(f"InputPort fromArm{k} = {nested_final_so};")
            arm_lines.extend(nested_lines)
        else:
            if arm.instrument.width < 1:
                raise IclEmitError(
                    f"instrument {arm.instrument.name!r} (arm {k} of ScanMux "
                    f"{node.mux_name!r}) has width {arm.instrument.width} -- an "
                    "instrument needs at least 1 bit"
                )
            instr_instance = f"{INSTRUMENT_MODULE_PREFIX}{arm.instrument.name}"
            arm_bindings.append(f"InputPort fromArm{k} = {instr_instance}.SO;")
            arm_lines.append(
                f"Instance {instr_instance} Of {instr_instance} "
                f"{{ InputPort SI = {mux_instance}.toSI; }}"
            )
    lines = [
        f"Instance {mux_instance} Of {mux_instance} {{ {_scan_in_binding(prev_so)}"
        + " ".join(arm_bindings)
        + " }"
    ]
    lines.extend(arm_lines)
    return lines, f"{mux_instance}.SO"


def _render_always_on_instance(instrument: InstrumentNode, prev_so: str | None) -> str:
    """An always-on instrument's one ``Instance warptap_instr_<name> Of warptap_instr_<name>``,
    placed in its chain where it sits, its ``SI`` bound to ``prev_so`` (unless it's ``None``,
    see :func:`_scan_in_binding`). That binding is all there is: the instrument module has no
    select port, and the register is on the scan path whenever its chain is. Unbound, the body
    is empty, ``{ }``, which ``instance_def`` in the vendored grammar accepts (zero
    ``instance_item``)."""
    if instrument.width < 1:
        raise IclEmitError(
            f"always-on instrument {instrument.name!r} has width {instrument.width}: an "
            "instrument needs at least 1 bit"
        )
    instance = _slot_instance_name(instrument)
    return f"Instance {instance} Of {instance} {{ {_scan_in_binding(prev_so)}}}"


def _render_chain_instances(chain, prev_so: str | None) -> tuple:
    """One level of a chain: each slot's own ``Instance <sib> Of warptap_sib`` binds ``SI``
    to ``prev_so`` (the previous slot's ``SO``, or the caller's own entry point; ``None``
    leaves every slot of this level unbound, see :func:`_scan_in_binding`) and
    ``fromSO`` to whatever it gates -- a leaf instrument's own ``SO``, or (recursively) a
    nested sub-chain's own final ``SO``, mirroring exactly how :func:`~warptap.sib_insert.
    _insert_chain` threads ``prev_so``/wires a hierarchy slot's ``nested_so``. A
    :class:`~warptap.icl_model.ScanMuxNode` slot delegates to :func:`_render_scan_mux_instance`
    instead -- an N-arm generalization of the same ``fromSO`` idea, not a different shape. An
    always-on instrument (a bare :class:`~warptap.icl_model.InstrumentNode` slot) is one
    instance of its instrument module with only its ``SI`` bound, the same way
    (:func:`_render_always_on_instance`); its ``SO`` is what the next slot's ``SI`` takes.
    Returns ``(lines, final_so)`` -- ``final_so`` is this chain's own last slot's ``SO``
    reference, for the caller to thread as its own ``prev_so`` (top level) or bind into an
    enclosing SIB's own ``fromSO`` or a mux's ``fromArmK`` (nested)."""
    lines: List[str] = []
    bound = prev_so is not None
    for node in chain:
        scan_in = prev_so if bound else None
        if isinstance(node, InstrumentNode):
            lines.append(_render_always_on_instance(node, scan_in))
            prev_so = f"{_slot_instance_name(node)}.SO"
            continue
        if isinstance(node, ScanMuxNode):
            mux_lines, prev_so = _render_scan_mux_instance(node, scan_in)
            lines.extend(mux_lines)
            continue

        if node.instrument is None and not node.nested:
            raise IclEmitError(
                f"SIB {node.sib_name!r} has neither an instrument nor a nested network"
            )
        if node.instrument is not None and node.nested:
            raise IclEmitError(
                f"SIB {node.sib_name!r} has both an instrument and a nested network -- "
                "exactly one of the two is allowed, never both"
            )

        sib_instance = _sib_instance_name(node.sib_name)
        if node.nested:
            nested_lines, nested_final_so = _render_chain_instances(
                node.nested, prev_so=f"{sib_instance}.toSI"
            )
            lines.append(
                f"Instance {sib_instance} Of {SIB_MODULE_TYPE} {{ {_scan_in_binding(scan_in)}"
                f"InputPort fromSO = {nested_final_so}; }}"
            )
            lines.extend(nested_lines)
        else:
            if node.instrument.width < 1:
                raise IclEmitError(
                    f"instrument {node.instrument.name!r} (gated by {node.sib_name!r}) has "
                    f"width {node.instrument.width} -- an instrument needs at least 1 bit"
                )
            instr_instance = f"{INSTRUMENT_MODULE_PREFIX}{node.instrument.name}"
            lines.append(
                f"Instance {sib_instance} Of {SIB_MODULE_TYPE} {{ {_scan_in_binding(scan_in)}"
                f"InputPort fromSO = {instr_instance}.SO; }}"
            )
            lines.append(
                f"Instance {instr_instance} Of {instr_instance} "
                f"{{ InputPort SI = {sib_instance}.toSI; }}"
            )
        prev_so = f"{sib_instance}.SO"
    return lines, prev_so


def render_sib_instances(
    graph: PhysicalGraph, *, bind_top_level_scan_ins: bool = True
) -> List[str]:
    """One ``Instance <sib> Of warptap_sib { InputPort SI = <prev>.SO; }`` per slot in
    ``graph.chain`` (and, recursively, in any nested sub-chain -- see
    :func:`_render_chain_instances`), TDI-side-first -- ``SI`` bound to the previous slot's
    ``SO``, or to the top module's own ``TDI`` for the first slot, mirroring
    :mod:`warptap.sib_insert`'s own ``prev_so`` threading exactly. Each leaf instrument gets
    its own ``Instance <instr> Of warptap_instr_<name> { InputPort SI = <sib>.toSI; }``,
    nested behind its gating SIB's own host-side scan-out. An always-on instrument is a slot of
    its own: ``Instance <instr> Of warptap_instr_<name> { InputPort SI = <prev>; }`` in its
    chain where it sits, threaded like any other slot, with nothing else to bind.

    ``bind_top_level_scan_ins=False`` leaves the top-level slots' ``SI`` unbound, for an
    AccessLink listing them to connect (:func:`to_icl`); nested slots stay bound either way. A
    top-level always-on instance then has an empty body, ``{ }``."""
    entry = TDI if bind_top_level_scan_ins else None
    lines, _final_so = _render_chain_instances(graph.chain, prev_so=entry)
    return lines


def _collect_scan_muxes(chain, seen: dict) -> None:
    """Recursively walk a chain (and any nested sub-chains, including inside a
    :class:`~warptap.icl_model.ScanMuxNode`'s own arms) collecting each distinct
    :class:`~warptap.icl_model.ScanMuxNode` by name, first-seen order, in the order
    :func:`~warptap.icl_model.iter_instruments` walks instruments. An always-on instrument slot
    holds no mux and is skipped."""
    for node in chain:
        if isinstance(node, InstrumentNode):
            continue
        if isinstance(node, ScanMuxNode):
            if node.mux_name not in seen:
                seen[node.mux_name] = node
            for arm in node.arms:
                if arm.nested:
                    _collect_scan_muxes(arm.nested, seen)
        elif node.nested:
            _collect_scan_muxes(node.nested, seen)


def _access_link_entry(slot: ChainSlot) -> str:
    """How the AccessLink's ``ScanInterface`` list names a top-level slot. A SIB or a mux
    declares two kinds of interface (``client`` and a host one), so the entry names
    ``<instance>.client``. An always-on instrument's module declares one ``ScanInPort``/
    ``ScanOutPort`` pair and no ``ScanInterface``, so there is no interface name to give: the
    entry is the bare instance name (see the module docstring)."""
    if isinstance(slot, InstrumentNode):
        return _slot_instance_name(slot)
    return f"{_slot_instance_name(slot)}.client"


def to_icl(
    graph: PhysicalGraph,
    root: ModuleInstance,
    *,
    include_access_link: bool = True,
    bsdl_entity_name: str | None = None,
    ijtag_access: bool = True,
) -> str:
    """Render the complete ICL description of ``graph`` (from ``sib_plan.build_sib_plan``,
    ideally called with ``top_name`` set to the real target module's own name -- ``root.name``
    is used directly as this file's top ``Module`` name, no separate ``module_name`` parameter,
    since accepting the real name twice would only reintroduce a keep-two-values-in-sync risk
    ``sib_plan.build_sib_plan``'s own ``top_name`` fix was meant to remove).

    Emits: ``render_sib_module_type()`` once, one ``render_scan_mux_module()`` per distinct
    :class:`~warptap.icl_model.ScanMuxNode` (any depth/branch), one ``render_instrument_
    module()`` per distinct instrument (always-on ones included), then the top module, in one
    of two forms. An always-on instrument is one ``Instance`` of its module in its chain where
    it sits, threaded like any other slot (see :func:`render_sib_instances`).

    With ``include_access_link`` (the default), the top module holds the SIB/mux/instrument
    ``Instance`` statements (``render_sib_instances``) with the top-level slots' ``SI`` unbound,
    then a trailing ``AccessLink warptap_tap Of STD_1149_1_2001`` block: ``BSDLEntity <entity>;``
    then ``<instruction> { ScanInterface { <slot>.client; ... } }``, which lists the ``client``
    interface of every top-level slot from TDI to TDO (a SIB and a mux both declare the same
    ``ScanInterface client { Port SI; Port SEL; Port SO; }``). A top-level always-on
    instrument is listed by its bare instance name, ``warptap_instr_<name>;``, since its module
    declares no ``ScanInterface``; its instance has an empty body. The instruction is the one
    that selects the network, ``IJTAG_ACCESS`` by default
    (:data:`warptap.bsdl_emit.IJTAG_ACCESS_BSDL_INSTRUCTION`, see ``ijtag_access``), named
    exactly as :func:`warptap.bsdl_emit.to_bsdl` declares it, so the ICL and the BSDL agree. The
    top module declares no TAP ports: the AccessLink stands for the TAP. No ``ActiveSignals``
    clause: it names signals the AccessLink itself provides, and warptap's network needs none.
    The module docstring lists the sources for this shape and what is still unconfirmed.

    With ``include_access_link=False``, the top module declares the five JTAG pins and a
    ``ScanInterface tap`` naming them (:mod:`warptap.tap_ports`), and chains the slots itself:
    ``tdi`` into the first top-level slot's ``SI``, each slot's ``SO`` into the next one's, and
    the last one's ``SO`` as ``tdo``'s ``Source``.

    ``bsdl_entity_name`` sets the ``BSDLEntity`` name (default: ``root.name``, the top module's
    name); pass the same string given to :func:`warptap.bsdl_emit.to_bsdl` when the BSDL file's
    entity isn't named after the top module. It must be an ICL identifier. An AccessLink needs
    a scan interface to name, so ``include_access_link=True`` with an empty chain raises
    :class:`IclEmitError` rather than emitting a block ICL's grammar rejects.

    ``ijtag_access`` (default ``True``) names ``IJTAG_ACCESS`` in the AccessLink: the instruction
    of a TAP inserted with an ``ijtag_access_opcode``, as it is by default, whose BSDL
    (``to_bsdl`` given the same opcode, as it is by default) declares it. ``ijtag_access=False``
    names ``EXTEST`` instead, for a TAP inserted with ``ijtag_access_opcode=None``.

    ``include_access_link=False`` output is pinned byte-for-byte by
    ``tests/test_icl_emit_golden.py``. The vendored ``Honza255/icl_parser`` -- Stage 10's own
    live-validation oracle -- raises "Not supported" for any ``AccessLink`` regardless of what's
    inside it (verified directly against the real library, not assumed), so callers validating
    against that tool, and :func:`warptap.icl_import.import_icl`, need
    ``include_access_link=False``; that is a limitation of that one external tool, not of the
    ICL this function emits. Raises :class:`IclEmitError` for anything v1 can't represent."""
    if include_access_link:
        if not graph.chain:
            raise IclEmitError(
                "cannot emit an AccessLink for an empty chain: it must name at least one scan "
                "interface, and there is none (pass include_access_link=False)"
            )
        if bsdl_entity_name is not None and not _ICL_IDENTIFIER.match(bsdl_entity_name):
            raise IclEmitError(
                f"bsdl_entity_name {bsdl_entity_name!r} is not an ICL identifier (a letter, then "
                "letters, digits or underscores)"
            )
    module_type_blocks = [render_sib_module_type()]
    seen_muxes: dict = {}
    _collect_scan_muxes(graph.chain, seen_muxes)
    for mux in seen_muxes.values():
        module_type_blocks.append(render_scan_mux_module(mux))
    seen_instruments: dict = {}
    for instrument in iter_instruments(graph.chain):  # first occurrence of each name
        seen_instruments.setdefault(instrument.name, instrument)
    for instrument in seen_instruments.values():
        module_type_blocks.append(render_instrument_module(instrument))

    if include_access_link:
        # The AccessLink stands for the TAP: no TAP ports here, and the top-level slots' SI are
        # left for its list to connect, first-listed nearest TDI (see the module docstring).
        top_lines = [f"Module {root.name} {{"]
        top_lines.extend(
            f"    {line}" for line in render_sib_instances(graph, bind_top_level_scan_ins=False)
        )
        instruction = (
            IJTAG_ACCESS_BSDL_INSTRUCTION if ijtag_access else NETWORK_ACCESS_BSDL_INSTRUCTION
        )
        top_lines += [
            "",
            "    AccessLink warptap_tap Of STD_1149_1_2001 {",
            f"        BSDLEntity {bsdl_entity_name or root.name};",
            f"        {instruction} {{ ScanInterface {{",
            *(f"            {_access_link_entry(slot)};" for slot in graph.chain),
            "        } }",
            "    }",
        ]
    else:
        last_so = f"{_slot_instance_name(graph.chain[-1])}.SO" if graph.chain else TDI
        # A SibNode's own SO (render_sib_module_type's SR), a ScanMuxNode's own SO
        # (render_scan_mux_module's SO/SELREG pairing, now correctly scalar per
        # _scan_port_bit_ref's own docstring) and an always-on instrument's SO (one bit of its
        # register, render_instrument_module) are always exactly 1 bit -- tdo, the real physical
        # TDO pin, stays scalar unconditionally, matching every other top-level TAP pin here.
        top_lines = [
            f"Module {root.name} {{",
            f"    ScanInPort {TDI};",
            f"    ScanOutPort {TDO} {{ Source {last_so}; }}",
            f"    TCKPort {TCK};",
            f"    TMSPort {TMS};",
            f"    TRSTPort {TRST_N};",
            "    ScanInterface tap { "
            + " ".join(f"Port {p};" for p in (TDI, TDO, TCK, TMS, TRST_N))
            + " }",
            "",
        ]
        top_lines.extend(f"    {line}" for line in render_sib_instances(graph))
    top_lines.append("}")

    return "\n\n".join(module_type_blocks) + "\n\n" + "\n".join(top_lines) + "\n"


def render_one_hot_data_group_module(group: OneHotDataGroup) -> str:
    """One standalone ``Module`` block for a :class:`~warptap.icl_model.OneHotDataGroup` --
    real IEEE 1687 ICL's own parallel, non-scan, address-decoded register-file bus. Genuinely
    unrelated to :func:`to_icl`'s own topology (never touches ``TDI``/``TDO``, never called
    from ``to_icl`` -- a caller wanting one ``.icl`` file with both simply concatenates this
    function's own output with ``to_icl()``'s, or passes both as separate files to the same
    ``Ijtag`` construction, already supported with zero new plumbing).

    Shape confirmed empirically against the real vendored ``icl_parser``, not assumed from the
    grammar file alone (multi-arm ScanMux plan's own OneHotDataGroup Phase 0 spike,
    ``tests/test_one_hot_data_group_icl_spike.py``, a permanent live-validation artifact kept
    in the suite specifically so a future change upstream can't silently invalidate this):

    - ``AddressPort``/``WriteEnPort``/``ReadEnPort``/``DataInPort``/``DataOutPort`` are
      declared at *Module* scope, siblings of the ``OneHotDataGroup`` itself, never bound to
      it by name -- confirmed real: the vendored checker resolves them by *type* across the
      whole enclosing module (``get_port_type_sequence``), not by explicit association, and a
      ``Port <signal>;`` binding *inside* the group (the ``ScanInterface``-style idiom every
      other module block in this file uses) is unconditionally rejected by the real ANTLR
      listener with a named error ("Post source not supported").
    - The ``OneHotDataGroup { ... }`` body contains only ``DataRegister { AddressValue ...;
      }`` blocks -- an ``Instance`` item is grammar-legal but, like the ``Port`` case above,
      unconditionally rejected by the real listener ("Instance not supported").
    - Exactly one ``OneHotDataGroup`` per rendered ``Module`` is a hard constraint, not just a
      style choice -- confirmed real: two groups in one module, each wanting their own
      ``WriteEnPort``, would have both concatenated into one combined signal by the
      type-keyed lookup above, producing a real, named error ("Write EN has more than one
      bit") the instant any register tries to use it. This function only ever renders one
      group, so this can't happen by construction.
    - ``WriteEnPort``/``DataInPort`` (resp. ``ReadEnPort``/``DataOutPort``) are declared only
      when ``group.writable`` (resp. ``group.readable``) -- confirmed real: a module with
      only a write-capable port pair makes *every* register in it writable and *none*
      readable, and vice versa, regardless of anything register-specific (this project's own
      first-draft design got this wrong -- see :class:`~warptap.icl_model.OneHotDataRegister`'s
      own docstring for how a live-validated example caught it).

    ``writable``/``readable`` (and the ``WriteEnPort``+``DataInPort`` / ``ReadEnPort``+
    ``DataOutPort`` pairs they control) are :class:`~warptap.icl_model.OneHotDataGroup`-level,
    not per-register -- confirmed real (see that class's own docstring): every register in a
    writable-capable group is automatically writable, with no way to carve out an exception
    per register, so this function only ever declares the port pair a *group* actually needs,
    and requires *every* register to carry the corresponding ``write_signal_bits``/
    ``read_signal_bits`` when the group offers that capability (mirrors
    :func:`render_instrument_module`'s own WRITE-needs-``signal_bits`` precondition: nothing
    real to document driving/observing otherwise -- raises :class:`IclEmitError` naming the
    specific register missing one). Re-validates
    :func:`~warptap.icl_model.validate_one_hot_data_group`'s own invariants belt-and-suspenders
    (a :class:`~warptap.icl_model.OneHotDataGroup` can be constructed directly, without that
    function ever being called, exactly as :class:`~warptap.icl_model.PhysicalGraph` already
    can).

    Like an instrument's ``CaptureSource``/``WriteDataSource``, a register's real host-net
    binding has no ICL grammar mechanism to attach to per-register at all -- the addressable
    ``DataRegister`` shape has only ``AddressValue`` (plus the common ``ResetValue``/
    ``RefEnum``/``Attribute`` items every ``DataRegister`` shares), no ``Source`` clause of
    any kind. ``write_signal_bits``/``read_signal_bits`` therefore render as ``//`` comments
    only, the same permanent, stated-not-hidden limitation as the instrument case.

    ``reset_value``, when given, renders as a real ``ResetValue`` clause -- legal ICL, but a
    confirmed, permanent round-trip casualty of the vendored tool itself (see
    :class:`~warptap.icl_model.OneHotDataRegister`'s own docstring): safe to emit, never
    recoverable on import through this tool."""
    validate_one_hot_data_group(group)
    module_name = f"{ONE_HOT_GROUP_MODULE_PREFIX}{group.name}"
    address_bits = f"[{group.address_width - 1}:0]" if group.address_width > 1 else ""
    data_bits = f"[{group.data_width - 1}:0]" if group.data_width > 1 else ""

    register_lines: list[str] = []
    for reg in group.registers:
        if group.writable and not reg.write_signal_bits:
            raise IclEmitError(
                f"OneHotDataGroup {group.name!r} is writable but register {reg.name!r} has "
                "no write_signal_bits -- nothing real for it to drive, so there is nothing "
                "honest to emit as its own real DataInPort binding"
            )
        if group.readable and not reg.read_signal_bits:
            raise IclEmitError(
                f"OneHotDataGroup {group.name!r} is readable but register {reg.name!r} has "
                "no read_signal_bits -- nothing real for it to observe, so there is nothing "
                "honest to emit as its own real DataOutPort binding"
            )
        reg_bits = f"[{reg.width - 1}:0]" if reg.width > 1 else ""
        comment_lines: list[str] = []
        if reg.write_signal_bits:
            comment_lines.append(
                f"        // DataInPort DI drives real host port bit(s) via WEN: "
                + ", ".join(f"{b.port_name}[{b.bit}]" for b in reg.write_signal_bits)
            )
        if reg.read_signal_bits:
            comment_lines.append(
                f"        // DataOutPort DO fans out to real host port bit(s) via REN: "
                + ", ".join(f"{b.port_name}[{b.bit}]" for b in reg.read_signal_bits)
            )
        reset_line = f"\n            ResetValue {reg.width}'b{reg.reset_value:0{reg.width}b};" if reg.reset_value is not None else ""
        register_lines.append(
            "\n".join(comment_lines) + ("\n" if comment_lines else "")
            + f"        DataRegister {reg.name}{reg_bits} {{\n"
            f"            AddressValue {reg.address};{reset_line}\n"
            "        }"
        )

    bus_port_lines: list[str] = []
    if group.writable:
        bus_port_lines.append("    WriteEnPort WEN;")
        bus_port_lines.append(f"    DataInPort DI{data_bits};")
    if group.readable:
        bus_port_lines.append("    ReadEnPort REN;")
        bus_port_lines.append(f"    DataOutPort DO{data_bits};")

    return (
        f"Module {module_name} {{\n"
        f"    AddressPort ADDR{address_bits};\n"
        + "\n".join(bus_port_lines) + "\n"
        "\n"
        f"    OneHotDataGroup {group.name}{data_bits} {{\n"
        + "\n".join(register_lines) + "\n"
        "    }\n"
        "}"
    )
