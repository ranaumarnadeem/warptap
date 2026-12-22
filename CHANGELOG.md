# Changelog

Format loosely follows [Keep a Changelog](https://keepachangelog.com/), one entry per
implementation stage.

## [Unreleased]

## [0.0.12] - 2026-12-22

### Added

- **The IEEE 1500 integrity test through the TAP** (`warptap.wsp_tap_integrity`).
  `build_integrity_program(..., wsp_chains={segment: wrappers})` models a wrapper chain behind
  the TAP as it is (`WspChainArm`, stepped every TCK as `rtl/wsp_link.v` drives it), and runs
  the chain's 1500 test through the TAP before `tms_reset`: `wsp_<segment>_reset`,
  `_wir_length`, `_<wrapper>_code_<bits>` for every WIR code, the serial ones included (their
  boundary register on the path, scanned three times), and `_close`. So the program now sees
  the WIR decode, the serial paths and a boundary cell that captures where it should hold.
  A cell that holds where it should capture can't show: its functional input is unknown.
  `wsp_wir_reset=True` for wrappers whose WRSTN clears the WIR's shift stage too.
  `SibNetworkRegister(graph, chains=...)` and `SibNetworkRegister.end_tck()` back it; without
  `wsp_chains` programs are unchanged. Mode programs still refuse a serial instruction.

## [0.0.11] - 2026-12-21

### Added

- **IEEE 1500 wrappers behind the TAP** (`warptap.wsp_tap`), the IEEE 1687 way. A chain of
  wrappers' WSPs (WSI to WSO through each, the other signals shared) becomes a segment of the
  IJTAG network behind a SIB: `wsp_segment(name, wrappers, link)` gives the SIB and the
  instance tree, and PDL sets each wrapper's instruction, `iTarget u_a.WIR; iWrite <code>;
  iApply`. The segment is a ScanMux with a `link` (`Wsp1500Link`, the host's WSP port names
  and which reach the wrappers inverted): its select register drives SelectWIR, value 1 puts
  the WIRs on the path and 0 the WBYs. Both are external registers (`InstrumentNode.external`,
  no cells inserted); a WIR keeps its shift stage at Capture-DR (`captures=False`). The new
  `rtl/wsp_link.v` drives WSI, ShiftWR, CaptureWR and UpdateWR from the TAP while the segment
  is live (UpdateWR only while it stays on the WIRs), WRCK from TCK and WRSTN from the
  network's reset. The integrity program tests each WIR and WBY like any register; the ICL
  writes them as plain registers. Only the wrappers' parallel instructions and WS_BYPASS keep
  the length fixed: `check_parallel` refuses a serial one. Reading such ICL back gives plain
  registers, not the link.
- `ModuleInstance.instrument`: the instrument a node addresses when it isn't its name, so
  `u_a.WIR` addresses the instrument `u_a_WIR`.

## [0.0.10] - 2026-12-18

### Added

- **The JTAG integrity program tests each WRITE register's commit gate and capture**
  (`write_gate_<instrument>`, on by default; `write_gate=False` leaves them out). A register
  bit that commits when it shouldn't, or doesn't capture, reads back right in every write,
  because its two flops then hold the same value: on a register longer than the scans that
  open it, the program missed it. Each register behind a SIB or a ScanMux arm is now closed
  while it is fed the complement of what it holds, opened again and read, at all 1s and all
  0s. Programs get longer: nine more scans and two register widths of fed bits per register,
  more for one behind nested SIBs.

### Fixed

- **One `iApply` applies everything queued.** Up to 0.0.9 it applied only what was queued for the
  current `iTarget`'s instrument, with no error: a write queued for another instrument was not
  shifted (a later `iApply` that happened to target that instrument then shifted it), and a read
  of another instrument was never compared, so a check could pass without being made. PDL that
  groups commands for several instruments under one `iApply`, read with `import_pdl`, was
  affected too. Now every queued instrument is reached, in one scan unless two sit on different
  arms of a ScanMux. Programs that apply each instrument on its own come out bit for bit the
  same. **If yours groups them, regenerate its patterns.**
- **Several `iRead`s of one register's fields are all checked.** Before, only the last one queued
  before an `iApply` was.
- An `iApply` with something queued for an instance that holds no instrument raises
  `SibRetargetError` instead of dropping it.

## [0.0.9] - 2026-12-14

### Added

- **Plain JTAG data registers, for chips short of area** (`insert_tdr_access`, `TdrSpec`): each
  register gets an instruction of its own that puts its instrument cells between TDI and TDO,
  with no SIB and no IJTAG network. Up to 12 registers (`0011` to `1110`; a register without an
  `opcode` gets the lowest free one). EXTEST and SAMPLE/PRELOAD select BYPASS. The TAP is
  `rtl/tap_core_tdr.v`. The returned `TdrAccess` gives the `tap_ir` ops (`select`, `write`,
  `read`), the bit order (`layout`, `dr_value`) and a model; `to_bsdl(..., tdr=access)` declares
  each instruction and its register (`MBIST1[4] (MBIST1)`). No ICL or PDL for this TAP.
- **`has_idcode=False`** on `insert_tdr_access`, `insert_test_access`, `insert_sib_network` and
  `to_bsdl`: no IDCODE register, the TAP resets to BYPASS, and the BSDL has no IDCODE instruction
  or `IDCODE_REGISTER`. The TAP goes from 352 to 162 Yosys generic cells. See the new guide page,
  [Plain JTAG for small chips](guide/plain-jtag.md), for the area of each mode.

### Changed

- `tests/bsdl_reader.py` reads a file without `IDCODE_REGISTER`, which IEEE 1149.1 makes
  optional.

## [0.0.8] - 2026-12-10

### Behavior changes

- **The inserted ScanMux keeps its select register on the scan path while an arm is
  selected.** `rtl/scan_mux_cell.v`'s `so` is now bit 0 of the select register in every
  state; while an arm was selected it was the arm's own scan-out, which left the register off
  the path. A scan through a selected mux now shifts out the select register's bits first (bit
  0 first), then the arm's content, as the emitted ICL (`SELREG` fed from the mux, `SO` from
  `SELREG[0]`) and `sib_layout` always described it; before, the content came first.
  `SibNetworkRegister` and `PDLInterpreter` follow the RTL, so for a network with a ScanMux
  the TDO that PDL reads and integrity programs expect changes: patterns and programs built by
  0.0.7 that scan through a selected mux don't match a design inserted by this version, and
  the other way round. With EXTEST selecting the network, SAMPLE/PRELOAD shows a selected mux
  at the network's tail as bit 0 of its select register, held for the whole scan, where it
  showed the arm's scan-out. The emitted ICL is unchanged. The private
  `pdl_interpreter._mux_arm_read_chronological_bits` is gone, and `_target_layout` returns
  `(offset, width)`.
- **Instrument names must be unique across the whole network.** `validate_physical_graph` raises
  `ICLModelError` for a repeated one; PDL looks instruments up by name alone.
- **`icl_import.REGISTER_OUTSIDE_SLOT` and `REGISTERS_IN_SERIES` are gone,** from
  `REJECTION_REASONS` too: those networks import now (see Added).
- **`insert_sib_network` refuses a network in which two cells would get the same name** (a SIB
  named `mux_a` and a mux `a`, for instance) with `SibInsertError`, before it changes the
  netlist. It used to raise `ValueError` halfway through.

### Fixed

- **Anything on the TDO side of a selected ScanMux got the wrong bits.** With the select
  register off the path, every slot after a selected mux toward TDO (a SIB or mux after it in
  the same chain, the SIB or outer mux it sits in, and whatever follows those) received each
  bit `select_width` cycles earlier than `sib_layout` and the ICL place it, and could not be
  set independently of the select register. `SibNetworkRegister` mirrored the RTL, so the two
  agreed, but every scan `PDLInterpreter` or `build_overshift_ops` composed through a selected
  mux fed those slots the wrong values: a PDL program that selected an arm and then targeted a
  SIB after the mux left that SIB closed and failed its read, and an over-shift probe's
  sentinel came back `select_width` cycles early. Every other test that simulated a mux put it
  at the end of the chain, where nothing follows it, except
  `tests/test_scan_mux_deep_integration.py`, a mux inside a SIB, whose read passed by
  coincidence: the SIB closed on the first `iApply`, the mux never switched, and the one bit
  the read compared happened to match. That test now checks the state the read left, and
  `tests/test_scan_mux_downstream_cross_sim.py` covers a SIB after a selected mux on RTL.
- **PDL, over-shift probes and integrity programs work with a ScanMux arm on select value 0.** A
  mux resets to 0, so the hardware has that arm selected from the start, but the scan layout
  counted a mux nobody had opened as bypassed: scans were too short and shifted the wrong bits.
  `layout_bit_length`, `compose_bits` and `stage_open_sequence` now take a mux that isn't named to
  be at 0. Such an arm also needs no opening round. Nothing changes for other networks.
- **`to_pdl` and the faultflow retargeting functions find instruments at any depth.** They
  searched only top-level SIBs: a nested instrument wasn't found, and a top-level ScanMux raised
  `AttributeError`.

### Added

- **Always-on registers: instruments with no SIB, on the scan path whenever their chain is.**
  `InstrumentSpec(..., always_on=True)`, or an `InstrumentNode` placed directly in a chain, at the
  top level, in a SIB's segment (beside SIBs, or several in series) or in a ScanMux arm's nested
  chain. Insertion, the Python model, PDL, ICL, over-shift probes and integrity programs all
  handle them.
  - A WRITE one commits on every scan that keeps its chain on the path, so `PDLInterpreter` shifts
    its last written value back in on each (`sib_layout.compose_bits`'s new `held`). After a chip
    reset those values are stale until the next write.
  - The inserted cells are `warptap_aon_<name>_inst_<k>`, with the attribute
    `warptap_always_on_instrument` and no `warptap_sib_name`.
  - In the ICL `AccessLink`, a top-level one is listed by its bare instance name.
  - With `ijtag_access_opcode=None`, SAMPLE/PRELOAD shifts the ones at the network's TDO end, and
    the integrity program's `sample_preload` test is longer by their width.
  - Checked on RTL against the model on every TCK cycle, in every position. PDL and integrity
    programs for networks without them don't change because of this.
- **`import_icl` reads always-on registers, so 11 of the 25 ITC'16 benchmark networks import, up
  from 2.** The largest, `NE1200P430`, has 381 SIBs, 430 ScanMuxes and 1629 instruments. Each
  round-trips through `to_icl`.
- **`to_bsdl(..., network=graph)` gives IJTAG_ACCESS a register in `REGISTER_ACCESS`,**
  `IJTAG_NETWORK[<n>]`, where `n` is the network's length after a reset, with every SIB closed.
  Without a register UrJTAG 2021.03 drops the instruction; with it, `bsdl dump` lists
  `IJTAG_ACCESS 1100 IJTAG_NETWORK`. The `DESIGN_WARNING` says that the register grows as SIBs
  open. Output without `network` is unchanged. A file that declares no IJTAG_ACCESS refuses it:
  `ijtag_access_opcode=None`, or a boundary-scan design without `ijtag_network=True`. For autoMBIST: moving to this version
  changes nothing by itself. Once `describe_test_access_tap` passes `network=graph` for the
  IJTAG_ACCESS TAP, its BSDL has the register and UrJTAG lists the instruction.

The boundary-scan additions are opt-in: insertions that don't ask for them build the same netlists,
BSDL and integrity programs as before them (`tests/test_existing_insertions_unchanged.py`).

- **Two-state boundary outputs** (`build_bsr_plan(..., output_style="two_state")`): one `BC_2`
  cell per output bit (`BsrFunction.OUTPUT2`), no control cell and no tri-state buffer. Each
  output's mode mux is a cell of its own (`warptap_bsr_<n>_mode`, module `bsr_mode_mux`) on the
  functional path, the instruction decode and gated strobes are in one module
  (`warptap_bsr_decode`, `bsr_decode`), and the output cell (`bc2_output2`) captures the pin
  side of its mux. An inout gets a control cell and a bidirectional one (see below).
- **Inout pads in a two-state plan**: each bit gets a `BC_1` control cell (`CONTROL`) and a `BC_7`
  bidirectional cell (`BIDIR`), both `bc2_output2` cells with a mode mux each. The design's own
  tri-state driver (`assign io = oe ? v : 1'bz;`) is kept: its enable and data come through the
  two mode muxes (`warptap_bsr_<n>_drive`, a `$mux` with a `z` operand), and the pad -- the net
  the design reads -- is not moved. The bidir cell captures the pad whoever drives it; under
  EXTEST the register drives the pad while its control cell holds 1 and releases it at 0.
  `TwoStateBoundaryRegister` models them (`set_pad`, `drives`). The integrity program has an
  `inout` pin per pad bit (`value`, `drive`, `care`: the tester drives a released pad, the
  program checks a driven one) and one more EXTEST scan with the pads released; a design without
  an inout builds the program it always did.
- **A boundary register and an IJTAG network on one TAP**: `insert_bsr(..., graph=,
  ijtag_access_opcode=, chip_reset=, chip_reset_active_low=)` with a two-state plan. The TAP is
  `tap_core_access`: IJTAG_ACCESS selects the network alone, EXTEST, SAMPLE and PRELOAD keep the
  boundary register. A WRITE instrument on a port the register serves is refused.
- `TapModel(has_boundary=)` and `decode_instruction(has_boundary=)` for that TAP;
  `warptap.bsr_model.TwoStateBoundaryRegister`.
- **BSDL**: `output2` cells for a two-state plan, and `to_bsdl(..., ijtag_network=True)` for the
  shared TAP (the boundary register for EXTEST/SAMPLE/PRELOAD, IJTAG_ACCESS beside it). Read back
  by `tests/bsdl_grammar.py`, a reader written from the BSDL grammar that shares no code with the
  emitter, and driven into the inserted RTL with nothing but the file.
- **Integrity program version 2** for a boundary design (`build_integrity_program(...,
  boundary=plan)`, `TapConfig(has_boundary=True)`): input pins to drive and output pins to check,
  per TCK period, and the `boundary_*` tests; `check_integrity(..., observed_pins)`. Version 1
  programs are unchanged.
- **Observe-only cells on clock pins** (`build_bsr_plan(..., observe_clocks=True)`, two-state):
  a `BC_4` cell per clock bit (`BsrFunction.CLOCK`), declared `clock` in the BSDL.
- **Chip reset pins in the boundary program** (`build_integrity_program(..., reset_pins={name:
  asserting_level})`): asserted during every TRST and released otherwise, and with them or clock
  cells a last test, `boundary_clock_reset`, that samples the resets at both levels and the
  clocks at 0 and 1 with the resets asserted while any clock moves.

## [0.0.7] - 2026-11-22

### Behavior changes

- **The inserted TAP selects the IJTAG network with IJTAG_ACCESS by default, not EXTEST.** IEEE
  1149.1 reserves EXTEST for the boundary-scan register, and the published IEEE 1687 examples
  reach their networks through an instruction of their own. `insert_sib_network` and
  `insert_test_access` now default to `ijtag_access_opcode=OPCODE_IJTAG_ACCESS` (`1100`), the
  option 0.0.4 added: that opcode alone selects the network, and EXTEST, SAMPLE and PRELOAD
  select the 1-bit BYPASS register, so a board-level EXTEST leaves the network and every signal
  a WRITE instrument drives untouched. Everything that describes the TAP follows: `to_bsdl`
  declares IJTAG_ACCESS (with `boundary=` the default is still EXTEST selecting the boundary
  register, and an opcode passed with it still raises), `to_icl` names IJTAG_ACCESS in the
  AccessLink (`ijtag_access=True`), `TapConfig`, and so `build_integrity_program`, targets that
  TAP (the network under IJTAG_ACCESS, EXTEST and SAMPLE/PRELOAD tested as BYPASS), and
  `sib_overshift.expected_probe_tdo` takes an `ijtag_access_opcode` of its own, defaulting to
  the same. `TapModel`'s default is unchanged: it models `rtl/tap_core.v` at its own parameters.
  A pattern for the default TAP loads `select_instruction(OPCODE_IJTAG_ACCESS)` before its PDL
  program; under EXTEST the network now holds still. For the old behavior, pass
  `ijtag_access_opcode=None` to `insert_sib_network`/`insert_test_access`, `to_bsdl`, `TapConfig`
  and `expected_probe_tdo`, and `ijtag_access=False` to `to_icl`: each then gives what its
  default gave before. A program file without an `ijtag_access_opcode` still reads back as an
  EXTEST one. A `TapConfig` with an `ir_width` below 4 needs an `ijtag_access_opcode` that fits,
  or `None`: the default doesn't fit, and the error says so. faultflow and autoMBIST need
  updating when they move to this version. faultflow's tests that expect EXTEST from warptap's
  defaults (`test_jtag_access.py` builds its EXTEST program that way) will fail, and its
  `program_from_warptap` leaves `TapConfig`'s default in place for a network behind EXTEST
  instead of passing `ijtag_access_opcode=None`. autoMBIST's `extest` access choice leaves out
  `ijtag_access_opcode` and `ijtag_access`, so it would get IJTAG_ACCESS while its manifest says
  EXTEST.
- **The inserted TAP tri-states TDO outside Shift-IR and Shift-DR, as IEEE 1149.1 requires.**
  `insert_sib_network`, `insert_bsr` and `insert_test_access` put a `$tribuf` on the `tdo` pin,
  enabled by `rtl/tap_core.v`'s new `tdo_oe`. A testbench that samples `tdo` outside the shift
  states now reads `z` there, not 0. `tdo_drive="low"` keeps the 0.0.6 pin.
- **`to_bsdl`'s `DESIGN_WARNING` no longer says the TAP is not fully IEEE 1149.1
  conformant**, unless given `tdo_drive="low"`. The IDCODE placeholder note is now a sentence
  of its own.
- **`rtl/tap_core.v` has a new output port, `tdo_oe`, after `tdo`.** An instance connected
  by position needs updating.
- **`insert_bsr`'s boundary register changes only under EXTEST and SAMPLE/PRELOAD.** Its cells
  took `tap_core`'s capture/shift/update strobes, which fire in every DR scan, so a scan under
  IDCODE or BYPASS overwrote what PRELOAD had set: on `tests/fixtures/trivial.v`, an IDCODE
  scan between PRELOAD and EXTEST turned `y` from the preloaded 0 to 1. IEEE 1149.1 requires a
  register the instruction doesn't select to keep its outputs.
- **Every BSDL's `DESIGN_WARNING` says when updates land.** The instruction register and every
  update stage latch on the rising edge of TCK that leaves Update-IR or Update-DR, half a TCK
  period after IEEE 1149.1's falling edge in those states, so a tester that stops TCK in one of
  them sees the change only at the next rising edge. Found by ebyst, which stops there; patterns
  that keep TCK running, warptap's own included, see no difference. The timing itself is
  unchanged.
- **`import_icl` accepts SIB and ScanMux networks whatever their names**, where it accepted
  only warptap's own module names. Its messages are new: every rejection starts with an entry of
  `icl_import.REJECTION_REASONS`, so match on that. A `ValueError` from the parser (an
  unresolved name, for one) is now an `IclImportError` too.
- **`import_pdl`'s messages changed**: an unsupported statement is reported as "<keyword> isn't
  supported", and a syntax error against the whole text rather than one line.
- **`to_icl`'s `AccessLink` lists every top-level slot, and the top module around it has no TAP
  ports.** Each top-level SIB or ScanMux is listed by its `client` interface, TDI side first,
  with its `SI` unbound, as in the standard's Annex E.30 example (as transcribed in the IJTAG
  benchmark set) and the P1687-era examples in Zadegan et al. 0.0.6 listed only the slot
  driving `tdo`, next to an explicit `tdi`-to-`tdo` chain: no published example has that shape.
  Instance paths, and so PDL, don't change, and `include_access_link=False` output is the same
  as before. No tool available elaborates an AccessLink, so the new shape is checked against
  the ICL grammar and the published examples only. faultflow's tests that match the old
  AccessLink text need updating when it moves to this version.
- **`insert_sib_network` and `insert_bsr` refuse an `ir_width` other than 4 and an
  `opcode_extest` other than `0b0000`**, with `SibInsertError`/`BsrInsertError`, before
  touching the netlist. Neither was ever passed to `rtl/tap_core.v`, so another value built a
  design whose decode didn't match its TAP: `tap_core`'s Update-IR turns an opcode it doesn't
  know into BYPASS, so the network or boundary register could never be selected. `TapModel`
  and `TapConfig` still model other widths.

### Added

- **`to_bsdl(..., boundary=plan)`: a chip-level BSDL for a boundary-scan design.** Given the
  plan `insert_bsr` was called with, the file declares every port with its declared range
  (`bit_vector(3 downto 0)`, `bit_vector(0 to 1)`), the boundary register cell by cell, numbered
  from TDO as BSDL requires, with each output's control cell and the value that disables it,
  and `REGISTER_ACCESS` giving EXTEST, SAMPLE and PRELOAD the boundary register. Ports left off
  the register are named in the `DESIGN_WARNING`. Checked against the inserted RTL with every
  bit taken from the file, and by ebyst, an open-source boundary-scan tool that builds its own
  model of the device from the file, validates the chain (IR length, IDCODE) and drives and
  reads every pin of the simulated design.
- **`insert_bsr(..., idcode_value=)`**, as for `insert_sib_network`: it took none, so its TAP
  always reported the placeholder IDCODE.
- `warptap.bsr_plan.BsrPort`, `BsrCell.bit` and `BsrPlan.ports`; `warptap.netlist.PortInfo`'s
  `offset` and `upto`, the declared range Yosys records.
- **`tdo_drive`** on `insert_sib_network`, `insert_bsr`, `insert_test_access` and `to_bsdl`:
  `"tristate"` (the default), `"low"`, or `"enable_port"`, which keeps `tdo` driven and adds a
  `tdo_oe` output for a pad cell (`to_bsdl` then says the pad does the tri-state). Any other
  value raises `ValueError`.
- **`tap_core`'s `tdo_oe`**: high while the TAP is in Shift-IR or Shift-DR, registered with
  `tdo` on the falling edge of TCK, cleared by TRST.
- `warptap.tap_model.TDO_DRIVES`, `DEFAULT_TDO_DRIVE`, `check_tdo_drive` and `drives_tdo`;
  `warptap.tap_ports.TDO_OE` and `add_tdo_pin`.
- **`import_icl`, `import_one_hot_data_group` and `import_pdl` work after
  `pip install "warptap[import]"`.** They needed a clone of the icl_parser fork on `sys.path`.
  warptap now ships a copy of that parser (MIT) in `warptap/_vendor`, taken from the fork its
  `third_party/icl_parser` submodule pins, and the importers parse with it when given no parser
  classes. The `import` extra installs the one thing the copy needs, ANTLR's 4.13 runtime;
  without it, or with another minor version, the importers raise `ImportError` naming the
  extra. Passing `icl_parser_module=`, or both `pdl_lexer_class=` and `pdl_parser_class=`,
  still selects another build. `scripts/vendor_icl_parser.py` refreshes the copy, and a test
  fails while it differs from the submodule.
- **Python 3.13.** CI runs the suite on 3.10, 3.11, 3.12 and 3.13.
- **Gate-level evidence on IHP SG13G2** (tests only; nothing in the library changes).
  `tests/gate_level.py` maps an inserted design's netlist to SG13G2 standard cells with Yosys,
  keeping warptap's `keep_hierarchy` modules as blocks and every tri-state driver as an
  `sg13g2_ebufn_2`, and simulates the result with the library's own cell models in their
  power-aware mode. `tests/test_gate_level_sg13g2.py` reruns the TDO, boundary-register, BC_7,
  `uart_tx` and `mem_subsystem_mbist` cross-simulations on the mapped netlists, unchanged, and
  requires their traces to match the RTL runs. `tests/test_sta_sg13g2.py` times the mapped
  designs with OpenSTA at TCK 50 MHz and requires every setup, hold, recovery, removal,
  pulse-width and period check to pass at the slow and fast corners (worst setup slack about
  6.5 ns; the fastest passing TCK is about 145 MHz); it skips without OpenSTA. CI fetches the
  five library files at a pinned IHP-Open-PDK commit, checked by git blob SHA, and checks out
  alexforencich/verilog-uart, so the `uart_tx` cross-simulations run there too.
- **`import_icl` recognizes SIBs and ScanMuxes by their structure, not by warptap's names.** It
  follows the scan path from the top module's scan-out back to its scan-in through ports, so
  wrapper instances and sub-network modules are only wires to it. A SIB is a 1-bit scan
  register fed by a 2-way ScanMux it selects (the SIB_mux_pre form, under any names); a ScanMux
  slot is any other ScanMux whose output goes straight into its own select register, which may
  sit in an instance of its own. Names are instance paths joined with `__`, with warptap's own
  prefixes stripped at the top level, so warptap's own ICL imports exactly as before. A register
  declared `[MSB:0]` is read from its scan-in end. What the model can't hold is rejected by
  name: a scan register outside any SIB or ScanMux, registers in series in one segment, the
  SIB_mux_post form, a select register that isn't right after its ScanMux, and the constructs
  the parser doesn't elaborate (an `AccessLink` or `ClockMux` in the network, an addressed
  instance, a `ToClockPort` with a `Source`).
- **`icl_import.REJECTION_REASONS`**: every reason `import_icl` rejects a network for, each the
  start of its message, which names the element by instance path.
- **The ITC'16 IJTAG benchmark set is a test** (`tests/test_icl_import_itc16.py`), all 25
  networks at a pinned commit of the parser author's `Fixes` branch. 2 import (`q12710`,
  `t512505`), match a separate structural count and the parser's own inventory of scan
  registers, and round-trip through `to_icl`. Of the other 23, 9 have scan registers outside
  any SIB or ScanMux or in series behind one, 4 a ScanMux whose select register isn't right
  after it, 1 a SIB_mux_post SIB, 3 a construct the parser doesn't elaborate, and 6 are invalid
  ICL. The set has no license, so it is not vendored: the test skips without a checkout
  (`WARPTAP_ITC16_DIR`), CI clones it on Python 3.12, and the 4 largest networks are marked
  `slow`.
- **`import_pdl` reads several statements per line, `iNote` (ignored), and `iProc`/`iCall`**,
  with arguments bound in order, defaults, `$name` substitution, and calls nested up to
  `pdl_import.MAX_CALL_DEPTH`.

### Changed

- **The vendored parser is regenerated with ANTLR 4.13.2**, and the `dev` extra pins
  `antlr4-python3-runtime==4.13.2` instead of 4.7.2. The 4.7.2 code imported `typing.io`, which
  Python 3.13 removed. The parser now imports its z3/sympy/networkx retargeting model only when
  it builds one, which warptap's importers never do.
- **ICL parsing is faster**: each file is parsed with ANTLR's SLL prediction first, and with full
  LL prediction only if that fails, which gives the same tree whenever SLL succeeds. ITC'16's
  `N132D4` went from 54 s to 15 s, and `FlexScan` from more than 30 minutes to about 5.
- The vendored parser's errors for a `Parameter`, `LocalParameter` or `Instance` defined twice
  name it and its module.

### Fixed

- **The vendored parser's retargeting result depended on what ran earlier in the same
  process.** Every `Ijtag` built its solvers in Z3's shared default context, and when several
  models were equally cheap, the one Z3 returned depended on what earlier `Ijtag` objects had
  left there: after two IEEE 1500 networks, the walk through a 3-bit instrument saw only the
  SIB bit, although the problem handed to Z3 was byte-identical. Each retargeter now has its
  own Z3 context (fixed in the fork), and the scan-order tests run in the suite's process
  instead of in subprocesses. warptap's importers never build the retargeter, so their results
  were not affected.
- **`import_icl` printed the parser's debug output and configured the application's root
  logger.** The parser prints every item it checks, called `logging.basicConfig(level=INFO)`
  when imported, and logged through module-level `logging` calls, which configure the root
  logger themselves on first use; an application calling `logging.basicConfig` after its first
  import then got no effect. The fork now leaves logging to its own `main.py` and logs through
  its module logger, and the importers discard what the parser prints.
- **`insert_bsr` failed on multi-bit ports.** `build_bsr_plan` gave each port one cell whatever
  its width. `insert_bsr` then raised `BsrInsertError` for a multi-bit inout (its driver search
  expected a 1-bit `$mux`), wired a multi-bit output's whole port to one 1-bit `$tribuf`, which
  Yosys refused to write, and wired a multi-bit input's whole port to one cell's 1-bit input.
  Every bit now has its own cells, each output or inout bit its own control cell, and each port
  is detached from the design's driver once.
- **The vendored ICL parser stopped silently at the first construct it couldn't match** and
  dropped the rest of the file, and only printed syntax errors. It now reads each file to its
  end and raises on a syntax error, which `import_icl` reports as invalid ICL.
- **No `AccessLink` parsed with the vendored ICL grammar**: a lexer rule took the header of every
  one, `AccessLink X Of STD_1149_1_2001` included, as a single token. The rule is gone, the
  1149.1 form parses, and an `AccessLink` in a module the network doesn't use no longer stops
  `import_icl`. `tests/test_icl_emit_access_link_syntax.py` now parses warptap's emitted block
  as written.
- **The vendored PDL grammar rejected a number that is a single `0` or `1`**, so
  `iRunLoop 1 -tck;`, which `to_pdl` writes for a one-cycle run, was a syntax error.

## [0.0.6] - 2026-11-19

### Behavior changes

- **The inserted TAP changes TDO on the falling edge of TCK, as IEEE 1149.1 requires.**
  `rtl/tap_core.v` drove TDO straight from its output mux, so it changed just after the rising
  edge, and whatever sampled it on that edge (a tester, or the next device's TDI in a board
  chain) had only clock-to-output delay as hold time. A falling-edge flop, reset by `trst_n`,
  now launches the same bit half a period earlier, so it is stable from the falling edge before
  the rising edge that samples it to the falling edge after. The bit each cycle shows is
  unchanged, so `TapModel`, the patterns and the PDL are unchanged; a testbench that samples
  TDO just before the rising edge, as warptap's own do, sees the same values. One that samples
  just after the rising edge, or drives the network's tail combinationally within a cycle, sees
  the bit a cycle later. The BSDL `DESIGN_WARNING` no longer says TDO changes on the rising
  edge; TDO is still driven low, not tri-stated, outside the shift states. The STIL timing
  (TDO compared at T/4) is correct for both kinds of TAP; the 0.0.3 timing, wrong for the old
  TAP, happens to be right for the new one.

### Fixed

- **The ICL of a multi-bit instrument described a 1-bit scan path.** warptap's per-bit cells
  take SI into bit 0 and shift out of bit `width - 1`, but `to_icl` declared the register
  `ScanRegister SR[width-1:0]` (`DR[...]` for a READ instrument) with `SO` taken from bit
  `width - 1`. In ICL a `ScanRegister`'s `ScanInSource` feeds its leftmost declared bit, so
  scan-in and the `SO` tap were the same bit, and a tool reading the file the standard way saw
  one bit of the register and lost the rest: the vendored `icl_parser` walked a 2-bit chain
  through a 3-bit instrument and its SIB, where the RTL has 4. The register is now declared
  `[0:width-1]`. A 1-bit register (`[0:0]`) is unchanged, and so is every ScanMux `SELREG`,
  whose RTL shifts the other way. The RTL, the PDL, `PDLInterpreter` and every warptap
  pattern were right all along; only the ICL text changes, which includes the
  `<top>_mbist.icl` faultflow writes. `tests/test_icl_emit_scan_order.py` checks the parser
  walks every bit in the RTL's order, and that the old declaration hid all but one. The
  golden ICL files are regenerated; they differ only in those declarations.
- **The AccessLink named the network by a bare instance name, of the first slot.** It now names
  `<slot>.client`, the client interface of the top-level slot whose `SO` drives `tdo`. A SIB or
  ScanMux module has two scan interfaces, so a bare name doesn't say which, and MAST rejects it
  (`Cannot find ScanInterface "" in instance`). MAST walks back from the named interface's
  scan-out, so the slot at the chain's end covers the whole chain, where the first slot covered
  only itself. Not confirmed by a tool, and MAST cannot confirm it: built and run on warptap's
  ICL, it models no SIB below an AccessLink. Naming a top-level slot crashes it. Moving the
  network into one wrapper instance, the shape MAST's own examples use, works in MAST for a
  daisy chain of plain registers, but with any SIB in it, MAST's own SIB module included, MAST
  stops with an unresolved path-selector error; so warptap keeps its instance paths and does
  not restructure. faultflow's `test_insert_jtag.py` checks the old text, so it needs the new
  one when it re-pins.

### Added

- **A CI workflow** (`.github/workflows/tests.yml`): the full suite on every push and pull
  request, on Python 3.10 and 3.12, with native Yosys and Icarus from YosysHQ's OSS CAD Suite,
  OpenOCD from apt, and faultflow (`dev`) and autoMBIST checked out for the cross-checks; plus
  a strict docs build. Until now only the docs deploy and the PyPI publish ran on GitHub.
  `yowasp-yosys` alone is not enough: faultflow's netlist generation, which two cross-sims
  call, runs `yosys` on absolute paths the WebAssembly build cannot open.
- The `dev` extra installs PyYAML, which the openMBIST design tests import; a fresh
  `pip install -e '.[dev]'` could not collect them.

### Removed

- **Retargeting through faultflow's one-shot decompressor.** faultflow retired it (commit
  `c665de9`) and writes only continuous-decompressor manifests since, so
  `retarget_compressed_faultflow_patterns`, `solve_pattern_seed`, `care_bit_rows` and
  `polynomial_from_manifest` are gone from `warptap.faultflow_compression`, with their tests
  and the one-shot cross-sim (which had skipped against any current faultflow).
  `retarget_decompressed_faultflow_patterns` now refuses a manifest with no `architecture`, or
  `"one_shot"`, naming 0.0.5 as the last release that retargets it. The module keeps what the
  continuous decompressor shares: `LfsrPolynomial`, `PRIMITIVE_POLYNOMIALS`,
  `lookup_polynomial`, `solve_xor_broadcast` and `FaultflowCompressionError`, which faultflow's
  tests import from it.

## [0.0.5] - 2026-10-15

### Behavior changes

- **`polynomial_from_manifest` refuses a manifest whose `architecture` is not `"one_shot"`.**
  faultflow retired its one-shot decompressor (commit `c665de9`): every compressed manifest it
  writes now says `"architecture": "continuous"`. `retarget_compressed_faultflow_patterns`
  models only the one-shot decompressor and never sees the manifest, so given the polynomial
  and phase shifter of a continuous chip it produced wrong ops without an error. Reading the
  polynomial through `polynomial_from_manifest` now raises `FaultflowCompressionError` and
  names `retarget_decompressed_faultflow_patterns`, which picks the retarget from the
  manifest. A manifest with no `architecture` is still the one-shot decompressor.
  `continuous_from_manifest` reads the polynomial itself.

### Not changed

- **The one-shot compression cross-sim needs a faultflow from before `c665de9`.** It builds
  the chip with faultflow's `insert_compression`, which that commit removed, so against a
  current faultflow checkout it skips and says so. The continuous decompressor's cross-sim and
  cross-check run against current faultflow.

### Added

- **faultflow's continuous-flow decompressor** (`faultflow_continuous.py`, beside the one-shot
  port in `faultflow_compression.py`): the ring generator cleared on the scan-enable rise and
  fed `num_channels` channel bits on every shift, so a pattern has channels x shifts free bits.
  `injector_stages` and `continuous_scan_in_rows` port its model; `solve_pattern_channels`
  solves a pattern's whole load at once, strictly (a don't-care is a `load_care` the pattern
  names), for the channel bit of every channel at every shift; `continuous_from_manifest` reads
  the decompressor from `manifest["compression"]` (`architecture`, `polynomial`,
  `phase_shifter_taps`, `warmup`, and `injectors` as a check);
  `retarget_continuous_faultflow_patterns` pulses the clock once with scan enable low, then per
  shift writes that shift's channel word and pulses once with scan enable high, then captures
  and unloads as the one-shot flow does; `retarget_decompressed_faultflow_patterns` picks the
  retarget from the manifest's `architecture` (absent: the one-shot decompressor). Tests: an
  independent numeric model of the ring, a cross-check of every scan-in row against
  faultflow's own model, and an Icarus Verilog run on a real `insert_continuous_compression`
  netlist behind warptap's SIB network. A transition (launch) pattern is not retargeted, as in
  the one-shot flow.
- **IEEE 1500 wrappers and their wrapper serial port (WSP)**, the counterpart of the TAP and
  IJTAG support, for a block wrapped to IEEE 1500 or a SoC that chains such blocks. A wrapper's
  access logic -- the WIR, WBY and their decode -- is a test instrument: tested with an ICL
  description and a PDL-retargeted program, not with scan ATPG. The pieces:
  - `wsp1500_model`: `Wrapper1500` (boundary cells in wrapper chains, the WIR's width and
    instructions, port names), `Wsp1500Sim` / `Wsp1500Chain` (the registers cycle by cycle: WIR
    shift stage on the rising edge of WRCK and update stage on the falling edge, WRSTN, WBY, the
    boundary register, the safe / hold / functional cell modes, an unused code acting as
    WS_BYPASS, wrappers chained WSI to WSO), and `WspChainDesign` for a SoC top.
  - `to_icl_1500` / `to_icl_1500_chain`: the ICL of a wrapper and of wrappers chained on a SoC,
    in the standard shape the vendored `icl_parser` accepts (the ICL value of an instruction is
    its code with the bits reversed, since a `ScanRegister` enters its MSB); `import_icl_1500`
    rebuilds the model from the `warptap_*` attributes and requires the regenerated ICL to equal
    the text byte for byte.
  - `WspReset` and `to_wsp_rows`: the `ShiftIR` / `ShiftDR` / `Runtest` operations of a TAP played
    on the WSP (a WIR scan, a data scan with a CaptureWR cycle and an UpdateWR cycle, idle cycles).
  - `Wsp1500Interpreter` (`iReset`, `iTarget`, `iWrite`, `iRead`, `iRunLoop`, `iApply`) with
    `to_pdl_1500` / `import_pdl_1500`: one `iApply` is one WIR scan through every wrapper of the
    chain, far wrapper's bits first, then one data scan through whatever each wrapper's
    instruction selects.
  - `build_wsp_integrity_program`: reset, WIR length, every WIR code (a boundary register scan
    three times, each starting with a capture from the driven ports and leaving a tail of 0, 1,
    0, so a cell that follows its port instead of holding shows; WBY; an unused code), WBY held
    across a WIR scan, a held update that shifts in the complement of the code in force, and a
    CaptureWR with the WIR selected, each cycle carrying what the model expects at WSO, at each
    wrapped output and at each wrapper chain's scan output; what the core decides is no care,
    and so is an input cell on a port the tester doesn't drive (`drive=`, `()` on a SoC). The program is a
    `warptap-wsp-program` (version 1) JSON a tool without warptap can play; `check_wsp_integrity`
    compares measured values with it and `replay_wsp_program` plays it on a model.

## [0.0.4] - 2026-10-04

### Fixed

- **`to_stil` compared TDO after the rising TCK edge, so each compare checked the next bit.**
  In 0.0.3 and earlier every JTAG vector drove TCK low at 0 and high at 1ns, and compared TDO
  at 2ns. `rtl/tap_core.v` changes TDO on the rising edge, so by 2ns TDO already showed the
  next bit (on a scan's last cycle, the 0 of Exit1). A STIL file from those releases that
  compares TDO against a warptap TAP fails wherever two consecutive expected bits differ: an
  IDCODE read-back fails 15 of its 32 compares, and a 1-bit read that should see 1 sees 0.
  Files without compares are unaffected. Each period T now drives TMS and TDI at 0, compares
  TDO at T/4, raises TCK at T/2 and lowers it at 3T/4. T/4 is inside the window where TDO
  shows the current bit both on `tap_core` and on a TAP that changes TDO on the falling edge,
  as IEEE 1149.1 requires, and at least T/4 from any TDO change in either. The Semi-ATE-STIL
  syntax and semantic tests could not see where a strobe sits. New replay tests
  (`tests/stil_replay.py`, `tests/test_tap_ir_stil_replay.py`) apply every event of an
  emitted file at its time against `tap_core` and inserted designs in Icarus and count TDO
  mismatches. They fail on the 0.0.3 timing, and pass on it with only the strobe moved before
  the rise.
- **A `PulsePin` drove every pin it did not list to 0.** A pin named only by `PulsePin`s
  (another pulse port, or another pulse's `hold_pins` key) kept its value through JTAG cycles
  but was forced to 0 by any pulse that did not list it, which asserts an active-low reset such
  as `rst_n`. It now holds its value (`P`).

### Behavior changes

Upgrading from 0.0.3 changes the STIL `to_stil` writes, beyond the fix above.

- **Edge times follow the period.** `jtag_period` and each `pulse_periods` value must be a
  positive number with a unit (`'50ns'`, `'0.1us'`); anything else, such as a STIL spec
  variable, raises `TapIrStilError`. Edge times are written in the same unit, e.g. `'12.5ns'`.
  A `PulsePin`'s clock now rises at half its period and falls at three quarters (it rose at 1ns
  and stayed high), so like TCK it idles low, and its `hold_pins` get half a period of setup.
- **A `Runtest` or `PulsePin` of N > 1 cycles is one `V` inside `Loop N`,** not N `V`
  statements. When the run opens the pattern, its first cycle is a plain `V` before the
  `Loop`, which Semi-ATE-STIL's compiler requires. Anything that counted `V` statements sees
  fewer.
- **Signals beyond TCK/TMS/TDI/TDO sort by bit number** (`bus[2]` before `bus[10]`), and a name
  that is not a plain identifier is quoted. 0.0.3 wrote such names unquoted, which is not
  valid STIL.
- **SVF and STAPL write `GotoState(TEST_LOGIC_RESET)` as `STATE RESET;`** instead of dropping
  it; they still drop every other `GotoState`. Before, `navigation_tms` could not reach
  Test-Logic-Reset, so `play()`, `to_cycles()` and `to_stil()` raised for it.

### Added

- **`to_stil(..., inputs=..., outputs=...)` declares every DUT pin.** `inputs` maps each other
  DUT input to the value (0 or 1) it holds in every vector; a `PulsePin` that pulses it or
  lists it in `hold_pins` overrides it for that pulse. `outputs` are declared `Out` and never
  compared. A pin named only by a `PulsePin` and left out of `inputs` behaves as before:
  declared `In`, driven only by the pulses that name it.
- **`SetPins`, for a reset lead-in.** A new `tap_ir` op that changes declared inputs from the
  next vector on: assert `trst_n` (and a chip reset), run `GotoState(TEST_LOGIC_RESET)`,
  release them, run `GotoState(RUN_TEST_IDLE)`. TCK keeps running while TRST is low, so
  `tap_core` and the SIB network reset even when TRST has no falling edge (a tester pin that
  powers up low, or a simulation that starts it at 0); without TRST, a TMS reset leaves the
  SIB network unknown. Only `to_stil` renders `SetPins`; SVF, STAPL, `play()` and
  `to_cycles()` raise for it.
- **`GotoState(TapState.TEST_LOGIC_RESET)`.** `navigation_tms` reaches it with five TMS=1
  cycles from any state, and `GotoState(RUN_TEST_IDLE)` settles from there with one TMS=0.
- **Per-bit pins.** A bus is one signal per bit, such as `func_addr[0]`, quoted in `Signals`,
  `SignalGroups`, every `WaveformTable` (and a per-bit pulse port's table name), `W` and `V`.
  A counter fixture's replay proves each bit reaches its own DUT bit.
- The `dev` extra installs Semi-ATE-STIL (pinned to 0.3.2) and lark, which the STIL tests and
  the replay need. `docs/reference/pattern-export.md` shows a tester-ready `to_stil` call.
- **`capture_sync` on a READ instrument** (`InstrumentSpec(..., capture_sync=True)`): its
  bits capture through a two-TCK-flop synchronizer (`rtl/bc1_shift_only_sync.v`, reset by
  `trst_n`), for a signal from another clock domain. A capture shows the signal as it was two
  TCK edges earlier, never a value caught changing. Each bit has its own synchronizer, so a
  multi-bit value is coherent only if it holds still for those two edges, as a settled status
  does. Off by default: a network without it is inserted byte for byte as before. A WRITE
  instrument can't ask for it.
- **`chip_reset` on `insert_sib_network` / `insert_test_access`**: every WRITE instrument also
  clears on the chip reset input (active low unless `chip_reset_active_low=False`), not only
  on `trst_n`, so the signals it drives come up deasserted after a chip reset even when TRST
  never pulsed. Its cells are `rtl/instrument_write_clr.v`, cleared through
  `rtl/tck_reset_sync.v`, which asserts with the chip reset and releases two TCK edges after
  it: the release is a TCK-domain path, never an asynchronous one near a TCK edge. An
  Update-DR within those two edges is lost, and with TCK stopped the clear holds. The model
  doesn't simulate a chip reset: a program must leave it inactive after its TRST lead-in.
  Off by default, byte for byte as before.
- **A dedicated IJTAG_ACCESS instruction** (`ijtag_access_opcode` on `insert_sib_network` /
  `insert_test_access`; `tap_model.OPCODE_IJTAG_ACCESS`, `1100`, is the suggested opcode, the
  only one two bits from every other instruction). It alone selects the IJTAG network, and
  EXTEST, SAMPLE and PRELOAD select BYPASS, since there is no boundary register: a board-level
  EXTEST and its DR scans leave the network, and every signal a WRITE instrument drives,
  untouched. `rtl/tap_core.v` is unchanged: the inserted copy has the opcode in its
  `OPCODE_EXTEST` and `OPCODE_SAMPLE_PRELOAD` parameters, so it is the only one routed to the
  network, and the select decode compares with it. `TapModel`, `TapConfig` (and so the
  integrity program, which then also tests EXTEST and SAMPLE/PRELOAD as BYPASS), `to_bsdl`
  (an `IJTAG_ACCESS` instruction; `REGISTER_ACCESS` gives EXTEST, SAMPLE and PRELOAD the
  BYPASS register) take the same opcode, and `to_icl(..., ijtag_access=True)` names
  `IJTAG_ACCESS` in the AccessLink. The program JSON's `tap` carries the opcode only when
  set. Off by default, byte for byte as before.

### Not changed

- **`rtl/tap_core.v` still changes TDO on the rising TCK edge and drives it low outside the
  shift states.** IEEE 1149.1 has TDO change on the falling edge and float when not shifting,
  and the BSDL's DESIGN_WARNING already says warptap's TAP doesn't. The new STIL timing passes
  on both kinds of TAP; a falling-edge TDO is a separate RTL change.

## [0.0.3] - 2026-09-29

### Behavior changes

Upgrading from 0.0.2 changes what the inserted TAP does. Check these first.

- **The IJTAG network moves only while EXTEST (`0000`) is loaded.** In 0.0.2 every top-level
  SIB's `select` was tied to 1, so the network captured, shifted, opened and committed on a DR
  scan under any instruction: SAMPLE/PRELOAD, IDCODE (loaded by every reset) and BYPASS
  included. Anything that relied on SAMPLE/PRELOAD, IDCODE or BYPASS moving the network will
  break; load EXTEST first. Under SAMPLE/PRELOAD the network's tail still reaches TDO, but the
  network holds still.
- **A pattern with no instruction load no longer reaches the network.** `PDLInterpreter.program`
  and the faultflow retargeting functions emit DR scans only. Played straight after a reset
  (IDCODE loaded), a write-only program took effect by accident in 0.0.2 and now does nothing:
  prepend `select_instruction(OPCODE_EXTEST)`. No warptap test, fixture or library code path
  relied on the old behavior; `docs/quickstart.md` and the faultflow guide omitted the EXTEST
  load and now include it, and the `PDLInterpreter` docstring says it is required.
- **Entering Test-Logic-Reset through TMS reloads IDCODE.** In 0.0.2 only `trst_n` reset the
  instruction, so a 5xTMS=1 reset left the previous instruction (e.g. EXTEST) loaded. Anything
  that relied on the instruction surviving a TMS reset will break.

### Added

- **Stage 24: faultflow compression/compaction-aware pattern retargeting.** Closes a gap
  `faultflow_retarget.py`'s (Stage 14) naive `chain_to_instrument` model couldn't express: a
  faultflow design with `[compression]` and/or `[compaction]` enabled has its raw `scan_in_N`/
  `scan_out_N` chain ports become internal wires on the composed netlist, with the real
  external pins becoming a K-wide `tdi`/`tdo` channel bus feeding a Galois-form LFSR ring
  generator (load side) or a registerless XOR-tree (unload side). New modules
  `faultflow_compression.py`/`faultflow_compaction.py` add
  `retarget_compressed_faultflow_patterns`/`retarget_compacted_faultflow_patterns`, each
  replacing only the side its own transform actually touches (the other side still goes
  through the existing per-chain `chain_to_instrument` mechanism unchanged). Compression's own
  GF(2) math (`care_bit_rows`, the Gauss-Jordan `solve_xor_broadcast`, the curated LFSR
  polynomial table) is natively ported from real faultflow source, per this project's own
  "port understanding, not code" boundary with that project -- never imported or called.
  `Module.rename_port` (`netlist.py`) plus a new `port_renames` parameter on
  `insert_test_access` (`pipeline.py`) fix a real naming collision: warptap's own hardcoded
  `tdi`/`tdo` TAP pin names would otherwise crash against a compression/compaction composed
  netlist's own channel ports of the same name. Unit-tested (hand-derived GF(2) traces, op
  sequence assertions) plus a skip-if-absent cross-check against faultflow's own real
  polynomial table, PLUS a real cross-sim tier: both retargeting functions driven through real
  Icarus Verilog against a real `insert_compression`/`insert_compaction`-produced, warptap-SIB-
  inserted netlist, sky130 gates and all. Caught two real gaps in the test fixtures themselves
  (not the retargeting code) along the way: the real sky130 behavioral models need `` `define
  FUNCTIONAL`` to bypass their own `specify`/timing-check blocks under a crude bit-banged
  testbench (mirrors `faultflow/verify/gate.py`'s own `-DFUNCTIONAL`), and a scan chain's FF
  needs genuine scan-enable-gated hold behavior (a plain `dfxtp` re-samples the ring
  generator's still-evolving output on the retargeting function's own capture edge and silently
  clobbers the just-loaded value) -- both fixed in the fixtures, zero changes needed to
  `faultflow_compression.py`/`faultflow_compaction.py` themselves. A later faultflow change
  (commit `26e1f96`, branch `compress`) closed the curated-polynomial-table drift risk directly:
  `manifest["compression"]["polynomial"]` now serializes the campaign's real LFSR polynomial, so
  `faultflow_compression.py`'s new `polynomial_from_manifest` reads it straight from the manifest
  instead of guessing via the curated table, which now survives only as a fallback for a
  manifest captured before that field existed; extended
  `test_faultflow_compression_polynomial_table.py` covers the new path with a hand-built
  manifest, independent of whether a faultflow checkout is present. A second later faultflow
  change (commit `9b670df`, branch `compress`) closed this module's other flagged limitation:
  an exported pattern now carries `load_care` (the exact `(chain_id, cycle)` positions ATPG
  proved necessary for detection), so `solve_pattern_seed`'s new optional `load_care` parameter
  solves against only those positions instead of every specified `load_seqs` position, letting a
  genuine don't-care position's arbitrary fill value stop causing false "unsatisfiable" results;
  falls back to the original every-position behavior when a manifest has no `load_care` (older
  faultflow, random-fill patterns, non-compression campaigns).

- **Stage 25: `insert_test_access()` accepts `HierarchySpec`.** Its `specs` parameter was typed
  `List[InstrumentSpec]` since the Library-quality pass (0.0.1), predating this project's own
  nested-SIB/ScanMux work (Stage 4's `SibNode.nested`, and the mux-arm generalization that
  followed) -- purely stale, not a deliberate restriction: the function's own body already
  forwarded `specs` straight to `build_sib_plan()` unchanged, which has accepted a
  `HierarchySpec` in the mix since that same nested-network work landed. Widened to a new public
  `TestAccessSpec = Union[InstrumentSpec, HierarchySpec]` alias (re-exported from
  `warptap/__init__.py` alongside `insert_test_access`), docstring corrected to stop calling the
  built network "flat", and a new test
  (`tests/test_pipeline.py::test_insert_test_access_accepts_a_hierarchy_spec`) proves the
  *pipeline* entry point specifically -- not just `build_sib_plan`/`insert_sib_network` directly,
  which is all the existing nested-SIB test suite had ever exercised -- correctly threads a
  nested `HierarchySpec` end to end (structure, flat sibling addressing, and a working
  `PDLInterpreter.iApply()` against the nested leaf). No RTL or behavioral change: this closes a
  gap in what the convenience wrapper's own type/docs *claimed* it could do, not in what the
  underlying insertion machinery could already do.

- **Stage 26: BSDL emitter for the TAP.** `to_bsdl(entity_name, *, tck_max_freq_hz,
  idcode_value=IDCODE_VALUE)`
  (`bsdl_emit.py`, exported with `BsdlEmitError`) writes a BSDL file for the TAP warptap inserts:
  the entity, the five TAP pins, the `TAP_SCAN_*` attributes, `INSTRUCTION_LENGTH`/`OPCODE`/
  `CAPTURE`, `IDCODE_REGISTER`, `REGISTER_ACCESS` and a `DESIGN_WARNING`. Every value comes from
  `tap_model`/`tap_ports`; none is duplicated. It is TAP-only: it declares no `BOUNDARY_LENGTH` or
  `BOUNDARY_REGISTER`, so it is not a chip-level BSDL and a tool that requires a boundary register
  will reject it (the `DESIGN_WARNING` says so). EXTEST (0000) and SAMPLE/PRELOAD (0010) are
  declared as usual; the warning states that in a SIB design neither selects a boundary register:
  both put the IJTAG network's tail on TDO (`rtl/tap_core.v` routes it for every instruction
  other than IDCODE and BYPASS), and only EXTEST moves the network (see the behavior changes
  above). `tap_model.NETWORK_ACCESS_INSTRUCTION` (EXTEST) names
  the instruction a tester loads to reach the network; `to_icl` and `to_bsdl` both read it from
  there. The emitted text is read back and compared with `tap_model`, and every behavioral claim is
  checked on the real `tap_core.v` under Icarus Verilog: capture pattern, IR length, IDCODE value
  and width, BYPASS depth, EXTEST/SAMPLE/PRELOAD routing, undeclared opcodes acting as BYPASS, and
  the `DESIGN_WARNING` claims (a TMS reset and `trst_n` both select IDCODE, TDO is low outside
  the shift states and changes only on the rising edge of TCK). These tests were
  mutation-checked against wrong BSDL claims and RTL bugs. No independent BSDL parser validates
  the output. Three were installed and run: UrJTAG 0.10 (Ubuntu apt) fails on every input,
  valid or not; `bsdl-parser` can't import on Python 3.10+ (`grako`); `cb_bsdl_parser` raises
  on every input, valid or not (evidence in `tests/test_bsdl_emit.py`).
  `to_icl(..., include_access_link=False)` output is now pinned byte-for-byte by golden files
  (`.gitattributes` marks them `-text` so `core.autocrlf` cannot alter them).

- **A design's own IDCODE: `idcode_value`.** `insert_test_access`, `insert_sib_network` and
  `to_bsdl` take `idcode_value` (default `tap_model.IDCODE_VALUE`, the placeholder). The
  inserted `tap_core` gets the value baked into its `IDCODE_VALUE` parameter, imported through
  Yosys `chparam` as `scan_mux_cell` already is. The default keeps the previous import path,
  because `chparam` changes Yosys's output even at the default value: default output is
  byte-identical to before (the inserted Verilog for `real_signal.v` has the same sha256; the
  BSDL and ICL golden files still match). `tap_model.idcode_value_error` enforces IEEE 1149.1's
  32 bits with bit 0 set, and `TapModel` (`TapModelError`), `TapConfig` (`TapIntegrityError`),
  `to_bsdl` (`BsdlEmitError`) and both insertion functions (`SibInsertError`, before anything
  is ingested) reject anything else; Yosys would otherwise silently truncate a wider value.
  `to_bsdl` calls only the default value a placeholder. Cross-simulated on real inserted RTL:
  a custom value shifted out after TRST equals the BSDL's `IDCODE_REGISTER`, and
  `build_integrity_program(tap=TapConfig(idcode_value=V))` passes on that RTL while a program for
  the default fails at `reset_instruction`; the test fails if the value is ignored.

- **TAP and IJTAG network-integrity patterns** (`warptap.tap_integrity`).
  `build_integrity_program(graph, root)` builds the TCK-level program a production flow
  plays to test the TAP and the network through TCK, with the TDO it expects from
  `TapModel` + `SibNetworkRegister`: IDCODE after TRST, the IR's capture pattern and length,
  BYPASS, every unimplemented opcode (`exhaustive_opcodes`), an explicit IDCODE load, EXTEST
  with every SIB closed and then each SIB and ScanMux arm opened alone (over-shift probes,
  each from an all-closed network), each WRITE instrument written with P, ~P and 0 and read
  back (`write_readback`), and a TMS reset. READ instruments bound to design signals are
  don't-care wherever their captured value reaches TDO (two lockstep models, capturing all 0s
  and all 1s; `live_values` pins them). `check_integrity(program, observed)` names the first
  failing test; `IntegrityProgram.to_json()`/`from_json()` carry the program as a
  self-contained file (`warptap-tck-program` v1). Cross-simulated against real inserted RTL
  (flat with a live instrument, nested, ScanMux), including programs built for the wrong
  network or TAP, which fail in the tests that see the difference; on the RTL from before
  the fixes below, the program fails `network_closed` and `tms_reset`.
- **The integrity program tests the TAP's state machine and the network holding still.**
  `build_integrity_program` gains two test groups, both on by default: `tap_paths` (raw TCK
  sequences taking every one of the 32 TAP state transitions -- Pause-DR/IR, Exit2, Update ->
  Select-DR, Capture -> Exit1 without a shift, Select-IR -> Test-Logic-Reset -- with IDCODE,
  BYPASS and the IR each held in Pause at 0 and at 1 in every bit, and IDCODE and BYPASS
  captured over their complement) and `network_hold` (SAMPLE/PRELOAD, whose TDO is the
  network's tail while the network holds still, then one EXTEST scan through the open network
  paused holding an alternating pattern and its complement, ending with every SIB closed).
  `SibNetworkRegister` gains `tail()` and `capture_unselected()`: every instrument leaf
  captures on every Capture-DR, whatever the instruction, which cross-simulating SAMPLE/PRELOAD
  on a ScanMux network showed (its tail is a leaf's bit). Graded by FaultFlow's fault
  simulator (stuck-at, sky130 gate level) on autoMBIST's JTAG-wrapped designs, the program
  alone now detects 95.6% of the TAP's faults instead of 72.7% (dedicated; 95.7% instead of
  72.5% on self-repair) and 94.6% of the IJTAG TDRs' instead of 86.5% (92.8% instead of 82.0%);
  an 8000-cycle random TCK walk on top of it finds 12 more faults on the dedicated design. What
  stays undetected is almost all out of TCK's reach: a register's behaviour under another
  instruction (every DR read starts with a capture), decodes of opcodes Update-IR never latches,
  TDO outside the shift states, and most of a SIB's capture logic.

### Fixed

- **The IJTAG network moved on every DR scan, not just under EXTEST.** `insert_sib_network`
  tied every top-level SIB's `select` to 1, and `tap_core`'s capture/shift/update strobes fire
  for every instruction's DR scan. So the network shifted, opened and committed under IDCODE
  (the instruction after every reset) and BYPASS (a board chain passing through): two
  all-ones DR scans drove every WRITE instrument (`test_mode`, `bist_start`, ...) to 1. A
  `$eq` decode (`warptap_ijtag_extest_decode`, like `insert_bsr`'s `extest_mode`) now selects
  the network only while EXTEST is loaded, matching the Python model, which already drove it
  only under EXTEST. `insert_sib_network` gains `opcode_extest` (default `0b0000`, which must
  match `tap_core`). Consequence: in a SIB-only design, SAMPLE/PRELOAD still puts the network's
  tail on TDO but no longer moves the network (it has no data register there; the model already
  raised for it). The BSDL `DESIGN_WARNING`, `NETWORK_ACCESS_INSTRUCTION`'s comment and the
  `bsdl_emit`/`icl_emit` docstrings, which said SAMPLE/PRELOAD reaches the network, say so.
- **Test-Logic-Reset didn't reload the instruction.** IEEE 1149.1 requires Test-Logic-Reset to
  load IDCODE (BYPASS without one), so five TMS=1 cycles deselect a test-mode instruction
  without a TRST pin; `tap_core` only did it on `trst_n`. `tap_core.v` and `TapModel` now both
  reload it on every TCK edge taken in Test-Logic-Reset. The BSDL `DESIGN_WARNING` no longer
  lists this deviation, and `test_bsdl_emit_cross_sim`, which pinned it, checks the reload.
- **`tap_core`'s IDCODE/BYPASS shift registers had no reset.** Invisible at TDO (Capture-DR
  always loads them first), but they started unknown and fed the TDO mux, so a gate-level X
  check couldn't clear `tdo`. Both now clear on `trst_n`; `TapModel.reset()` clears its
  built-in BYPASS/IDCODE registers to match (`BypassRegister`/`IdcodeRegister` gain `reset()`).
- **`to_icl`'s `AccessLink` named an instruction the TAP does not have.** The block used the
  instruction name `wdr_select`, copied from the IJTAG benchmark set's example chip, whose
  instruction blocks are named `wir_select`/`wdr_select`/`clk_select`; it is not part of ICL's
  syntax, and the docstrings wrongly said the block named `EXTEST`. It now names `EXTEST`, which
  `to_bsdl` declares, so the ICL and the BSDL agree (checked by `tests/test_icl_bsdl_agreement.py`).
  `to_icl` gains `bsdl_entity_name` (default `root.name`) so `BSDLEntity` can match the BSDL file's
  entity, and `include_access_link=True` with an empty chain now raises `IclEmitError` instead of
  emitting an `AccessLink` with no instruction block, which the grammar rejects.
  `include_access_link=False` output is unchanged. The syntax was confirmed from the vendored
  grammar (`icl.g4`), the IJTAG benchmark set (`E30.icl`, from IEEE 1687 Annex E example E.30),
  MAST's ICL grammar and test files, and ASSET InterTech's IJTAG article; the normative IEEE 1687
  text is paywalled and was not read. The vendored parser cannot parse any ordinarily formatted
  `AccessLink`, published ones included, because `AccessLinkGeneric_def` is a lexer rule in
  `icl.g4`, so the earlier claim that the emitted block was "grammatically valid" had never been
  checked by that tool. `tests/test_icl_emit_access_link_syntax.py` now checks it through the
  tool's raw ANTLR parser with the header's whitespace rewritten around that bug, with positive
  and negative controls.
- **`IDCODE_VALUE`'s comment was wrong.** `tap_model.py` said the placeholder was not a real
  registered JEDEC manufacturer ID; its manufacturer field decodes to JEP106 bank 1, code 0x01,
  which is an assigned code as far as we know (the JEP106 table was not checked). The value is
  unchanged, and `tap_core.v`'s default must move with it if it is ever replaced.
- **Tests backed by the vendored `icl_parser` skipped silently without it.** A checkout without
  the `third_party/icl_parser` submodule (every `git worktree`, until initialized) skipped 77
  grammar, ICL and PDL tests. They now fail with the fix-it command (`git submodule update
  --init third_party/icl_parser`); `WARPTAP_ALLOW_MISSING_ICL_PARSER=1` restores the skip. The
  `dev` extra now installs the parser's packages (`antlr4-python3-runtime==4.7.2`, `z3-solver`,
  `sympy`, `networkx`), the README documents the setup, and the ICL/PDL import guide points at
  the fork the submodule pins (upstream lacks the compiled PDL parser `import_pdl` needs).

### Explicitly out of scope

- A boundary-scan register in the BSDL: designs with one, from `bsr_insert.py`, get no
  `BOUNDARY_REGISTER` description, and `insert_bsr` does not take `idcode_value`.
- A dedicated instruction for the IJTAG network: it still shares opcode 0000 with EXTEST.
- The `AccessLink`'s `ScanInterface` list still names only the chain's first top-level slot, as a
  bare instance name. Reading the MAST project's retargeter source (not running it) indicates it
  needs exactly one entry, the chain's *last* slot as `<instance>.client`, to reach the whole
  chain; that has not been verified by running a retargeter, so the emitter is unchanged.
- Width>1 instrument registers in the emitted ICL source scan-out from the bit scan-in enters
  (`ScanRegister DR[w-1:0]` with `Source DR[w-1]`), which the published ICL convention and the
  vendored parser read as disconnecting the register's other bits. The RTL is unaffected; the
  ICL description of it is suspect. Not yet verified with a retargeter, so unchanged.
- The IEEE 1149.1 deviations in `rtl/tap_core.v` the `DESIGN_WARNING` reports: TDO changes on
  the rising edge of TCK and is driven low, not tri-stated, outside the shift states.

## [0.0.2] - 2026-09-16

### Added

- **Stage 15: Field/alias addressing.** Real PDL/ICL named sub-field addressing (`Alias`)
  inside `iWrite`/`iRead`, letting a caller target a bit-range within an instrument by name
  instead of the whole register; `iRunLoop`'s `-sck` selector for pulsing a real system-clock
  port independent of TCK's own timing domain.
- **Nested/hierarchical SIB networks.** A SIB gating a nested sub-network (not just a leaf
  instrument) at arbitrary depth: layout/retargeting, the Python cross-sim oracle, real RTL
  insertion, PDL retargeting, and ICL emit/import all generalized to recurse; validated end to
  end with a 3-level-deep integration scenario against real RTL and the vendored ICL parser.
- **Multi-arm ScanMux.** Real IEEE 1687 N-arm, multi-bit-select `ScanMux` support (not just the
  binary self-select SIB case): a new RTL primitive, per-instance-parameterized Yosys
  insertion, a genuine direct arm-to-arm switch in PDL retargeting, and ICL emit/import;
  validated end to end including a network mixing SIB-nests-mux and mux-nests-SIB in one
  real-RTL-validated network.
- **PDL grammar validation.** The vendored `icl_parser` submodule bundled a real PDL grammar
  (`pdl_parser/pdl.g4`, a "PDL0 grammar v20130806") that had never been compiled into a working
  parser: fixed 4 real bugs in it (an unterminated rule, an undefined rule reference, two rule
  names colliding with Python builtins, a missing token) and compiled it via ANTLR 4.7.2 (fix
  landed in the vendored fork, upstream PR opened). Immediately caught a real bug in Stage 11's
  own PDL emission: `-sck` was rendered as a bare flag with no port name, which the real
  grammar requires: now renders `-sck <port>`. Proves PDL emission is valid *syntax*, not
  retargeting-*semantics* correctness (confirmed separately that the vendored parser's own
  retargeting engine doesn't support the register kind a WRITE instrument uses, so it can't
  serve as an oracle for that either).
- **Fixed: width>1 instrument/ScanMux emission used a non-standard scan-port convention.**
  `render_instrument_module()` (since Stage 10) and `render_scan_mux_module()` (this session's
  own ScanMux work) both widened their own `ScanInPort`/`ScanOutPort`/`ScanInSource` to match
  their underlying register's width. Confirmed real (checked every `ScanRegister`-sourced
  `ScanOutPort`/`ScanInSource` in the vendored `icl_parser`'s own fixture corpus, 5-for-5 plus
  all 29 `ScanInSource` clauses, zero exceptions, including a 32-bit `IDCODE` register fed by
  a 1-bit source): real ICL keeps these ports scalar always, letting the register's own
  internal shift chain move other bits into position. A real upstream maintainer's own PR
  review caught this, not this project's own live-validation (the vendored checker's own
  `port_size == source_size` assertion is too permissive to catch it). Fixed to source exactly
  one bit each, confirmed against each construct's own real RTL wiring rather than assumed by
  convention (the instrument case sources the MSB, matching `sib_insert.py`'s own last-chained-
  cell; the ScanMux case sources bit 0, matching `scan_mux_cell.v`'s own `shift_ff[0]`: two
  different real answers, not one rule). `CaptureSource`/`WriteDataSource`/`DataOutPort`
  (parallel, functional-level connections, not the bit-serial scan path) were already correct
  and are unaffected. This also resolved the retargeting-graph crash a since-questioned
  upstream PR had been working around: confirmed the crash never happens for genuinely
  standard-shaped ICL, only for the non-standard wide-port shape this fix removes.
- **PDL import.** `to_pdl()`'s own natural companion, the "other direction" `icl_import.py`
  already plays for ICL: but procedural, not declarative: replays real PDL text against a
  live `PDLInterpreter`'s own public `iTarget`/`iWrite`/`iRead`/`iApply`/`iRunLoop` methods, in
  order, rather than reconstructing a new object. `iTarget` is hand-recognized (the compiled
  PDL0 grammar has no such construct at all, see "PDL grammar validation" above); every other
  supported statement is genuinely grammar-parsed, walking the real ANTLR parse tree. v1 scope
  is the 5 statement kinds `to_pdl()` actually emits: everything else the real grammar
  recognizes (`iProc`/`iCall`, `iScan`, `iState`, etc.) is rejected with a specific, named
  `PdlImportError`, matching `icl_import.py`'s own discipline. Round-trips real, multi-
  statement histories (write, settle via both `-tck` and `-sck`, read, write again; alias-
  addressed fields) cleanly on the first pass.
- **`OneHotDataGroup` (address-decoded register-file bus).** Closes the "indirect/paged
  addressing" gap: but with real ICL's own genuinely different shape, not the originally-
  assumed JTAG-window-into-memory pattern (that pattern turns out to need no new ICL vocabulary
  at all). `OneHotDataGroup` is a parallel, non-scan, address-decoded register-file bus: a
  bounded set of individually-addressed `DataRegister`s sharing one `AddressPort`/`WriteEnPort`/
  `ReadEnPort`/`DataInPort`/`DataOutPort` quintet. Scope is ICL emit/import only: never touches
  the scan chain, RTL insertion, or retargeting. No real fixture exists anywhere in the vendored
  `icl_parser`'s own test corpus for this construct, unlike every other ICL feature this project
  has built; it was closed with a permanent, gating live-validation spike before any production code,
  confirming (among other things) that exactly one `OneHotDataGroup` per Module is a hard v1
  constraint, and that `writable`/`readable` are a whole-group property in real ICL, not a
  per-register one (an early design draft got this wrong, caught the same way: a live-rendered
  example checked against the real vendored `Ijtag`, not just reasoned from the grammar). Live-
  validated at both this project's usual tiers (pure-Python shape assertions, and the real
  vendored checker with `build_register_model=False`, required because this construct is
  scan-free by construction and the checker's default crashes unconditionally for that shape),
  plus a full emit→import round trip.
- **Retargeting shift-length optimization.** `sib_retarget.stage_open_sequence` never looked at
  what's already open: every `PDLInterpreter.iApply` call recomputed a full cold-start staged-
  opening sequence sized to the new target's own tree depth, even when a prefix of that path was
  already open from the previous call. Confirmed empirically: two sibling instruments 2 levels
  deep under a shared hierarchy, targeted back to back, used to cost 4+4 total `ShiftDR` rounds:
  now 4+2, since the shared ancestor prefix is reused. Adds a keyword-only `currently_open`
  parameter, defaulting to reproduce every existing caller's exact output; wired into both real
  callers (`PDLInterpreter.iApply` and `sib_overshift.build_overshift_ops`). As a direct, proven
  side effect, also fixes a previously-documented v1 footgun: retargeting to the exact same
  still-open WRITE instrument twice in a row (no intervening different target) used to clobber
  the value via a redundant round's own zero-fill commit: confirmed as a real bug on real RTL
  before this fix, now a permanent passing regression test. An earlier memory entry had
  mischaracterized this gap as needing "Keim's ring-by-ring hierarchical search": that
  technique (real primary source: Dr. Martin Keim, Nordic Test Forum 2017) is for fault
  localization in an *unknown*-structure network, already correctly ruled out as inapplicable by
  this project's own earlier `sib_overshift.py` research; not chased here.
- **Fixed: a `WRITE`-direction instrument gated by a `ScanMuxNode` arm didn't correctly
  round-trip its own value on readback.** Found as a side effect of strengthening a previously-
  weak test assertion (it only ever checked shift-op *count*, never the actual value, despite a
  comment falsely claiming otherwise), and initially mischaracterized (in this file and the
  project's own memory) as a `sib_model.py` bug: direct re-investigation found its own shift/
  capture/update simulation matches real RTL exactly, including a `_read`-time redirect a
  blanket-removal patch confirmed is load-bearing (broke 4 real, previously-passing tests, 2 of
  them real RTL). The real bug: `PDLInterpreter._target_layout`/`iApply`'s pending-read block
  computed the *expected* comparison value by reusing `compose_bits`' position-order-then-
  reversed layout, which assumes a uniform linear cascade through the whole `width +
  select_width` block: wrong for a matched mux arm. Confirmed by reading `rtl/scan_mux_cell.v`
  directly and a dedicated RTL spike (`tests/test_scan_mux_write_arm_readback_cross_sim.py`,
  using a real multi-bit host port so MSB-first vs LSB-first is actually distinguishable, unlike
  every existing 1-bit fixture): while an arm stays matched, `so` is a *combinational
  passthrough* of the matched arm's own `so` for the round's entire duration (`matched_old_c`
  can't change mid-round), so its content surfaces on the round's own first `width`
  chronological cycles, MSB-first: not wherever the reused linear layout would place it. Fixed
  with a dedicated `_mux_arm_read_chronological_bits`, confirmed on real RTL in the two tests
  that had deliberately documented-but-skipped this exact check
  (`test_sib_insert_scan_mux_cross_sim.py`). The plain-`SibNode` case was never affected.
  Superseded after 0.0.7: the passthrough was itself the bug (see [Unreleased]).
  `rtl/scan_mux_cell.v` now keeps the select register on the path, a read sees the arm's
  content after it, where `compose_bits` placed it, and `_mux_arm_read_chronological_bits` is
  gone.
- **Fixed: a read-only `iApply` of an already-open `WRITE` instrument silently zeroed its own
  stored value for any later read.** Broader than the "same instrument twice with no
  intervening target" footgun the retargeting shift-length optimization plan already fixed:
  phase 2 always delivers `payload_value` (defaulting to `0` absent a fresh `iWrite`), and
  `stays_matched`/`stays_open` naturally holds for a round that doesn't change what's selected,
  so that `0` committed via Update-DR regardless of mux involvement or intervening targets. Not
  mux-specific: the plain-`SibNode` case was affected too. A second, closely related bug with
  the same root cause, found while fixing the first: `iWrite`'s own sub-field (`field=`) merge
  had an identical gap: writing one field in a *fresh* apply cycle (no other field of the same
  instrument also queued that batch) silently zeroed every other field instead of preserving
  its own real last-committed value. Fixed with one new piece of state,
  `PDLInterpreter._committed_writes`, tracking each `WRITE`-direction instrument's own
  last-known committed value across `iApply` calls: both `iApply`'s own phase-2 payload
  selection and `iWrite`'s own sub-field merge fall back to it instead of a bare `0`. Confirmed
  as real bugs on real RTL before the fix (both plain-`SibNode` and `ScanMuxNode`-arm cases),
  now permanent passing regression tests.
- **Second real-external-design validation: `alexforencich/verilog-uart`'s `uart_tx.v`.**
  Closes the "only ever proven against one real external design" gap (`openMBIST`'s
  `mem_subsystem_mbist`) with a second, unrelated, MIT-licensed real design (583-star,
  actively maintained), read live from a sibling checkout exactly like openMBIST already is
  (`verilog_uart_dir` fixture, mirroring `openmbist_dir`'s own convention). Unlike every
  `mem_subsystem_mbist` test, `uart_tx.v` needs its own functional clock pulsed a real,
  precise number of times (81 cycles for a full byte at `prescale=1`) with no useful
  relationship to how many TCK cycles JTAG shifting happens to take: the first real use of
  `PDLInterpreter.iRunLoop`'s `sck_port` parameter (Stage 15's own `-sck` selector) end to end,
  rather than the lower-level `retarget_faultflow_patterns` API Stage 14's own cross-sim tests
  used to prove the same underlying `PulsePin` primitive. One `WRITE` instrument drives
  `s_axis_tdata`+`s_axis_tvalid` together (9 bits, one atomic `iWrite`/`iApply`); a second sets
  `prescale`; a `READ` instrument confirms `busy` toggles 0→1→0 across a transmission: and,
  the strong end-to-end proof, a new testbench (`tb_uart_tx.v`) traces `txd` directly every
  functional-clock pulse, never through JTAG, letting the test decode the actual transmitted
  byte in Python and confirm it matches what was written via JTAG. Two real findings surfaced
  independently verifying the RTL before writing any warptap-side code (a standalone spike,
  not trusted from a web summary): the stop-bit bit-time is 9 cycles, one longer than every
  other bit (`bit_cnt==1`'s own branch sets `prescale_reg <= (prescale<<3)` with no `-1`), and
  `busy` never visibly dips between back-to-back transmissions unless `s_axis_tvalid` is
  explicitly deasserted before the frame completes (`tready` pulses for exactly one cycle at
  frame-end with no separate same-cycle check gating a fresh start). Also confirmed, the hard
  way (a same-session `ValueError` on real `x`-valued trace output): `uart_tx.v`'s own
  `reg = <literal>` initial-value declarations do not survive this project's Yosys JSON
  netlist round-trip, and its reset is synchronous-only (unlike every prior fixture's DUT
  reset): so the new testbench's own reset lead-in needed a real pulse row, not just a held
  level, to commit a known state before anything is sampled.
- **Fixed: `iWrite`/`iRead`'s own `field=` (named sub-field / `Alias`) resolution crashed or
  silently misresolved for any instrument not gated by a plain top-level `SibNode`.**
  `_resolve_field` (`pdl_interpreter.py`) resolved `instrument_name` via `_instrument_for`, a
  shallow, top-level-only walk of `graph.chain` that unconditionally accessed `node.instrument`
  on every entry: a real `ScanMuxNode` has no such attribute at all, so a `field=` lookup
  against any graph containing one anywhere raised a bare, unhelpful `AttributeError:
  'ScanMuxNode' object has no attribute 'instrument'`, regardless of whether the mux itself
  gated the target. For a nested (`HierarchySpec`/`SibNode.nested`) instrument, the same
  top-level-only walk instead silently returned `None`, misreporting a real, existing
  instrument as `PDLError("no instrument named ... in this network")`. A real, previously
  documented gap: `_instrument_for`'s own docstring (added alongside the write-instrument-
  payload-defaulting fix) explicitly named both failure modes and deliberately deferred fixing
  them, pre-identifying the fix as routing through the module's own already-correct, properly
  recursive `_find_instrument` instead (added that same session, previously used only by
  `iApply`) rather than conflating two unrelated fixes. Confirmed no existing test combined
  `field=` with either a mux-gated or nested instrument. Fixed exactly as pre-identified:
  `_instrument_for` deleted outright (zero other callers), `_resolve_field` now calls
  `_find_instrument`. New pure-Python regression tests confirm `field=` now resolves correctly
  through both a `ScanMuxNode` arm (`tests/test_pdl_interpreter_scan_mux.py`) and a nested
  `HierarchySpec` instrument (`tests/test_pdl_interpreter.py`).

### Explicitly out of scope

Dynamic `existPr`-conditional PDL reachability, any conformance claim against a specific IEEE
standard edition, and PDL import for anything beyond `to_pdl()`'s own output shape (arbitrary
hand-authored `.pdl` files: multiple statements per line, statements spanning lines, real
`iProc` definitions; see `pdl_import.py`'s own module docstring for the exact boundary). No
independent oracle exists for PDL *retargeting semantics* (as opposed to grammar): confirmed
by a thorough external search (implementation_plan.md's own Stage 23), not just the one
vendored tool: every real, accessible, maintained open IJTAG tool found deliberately excludes
retargeting semantics from its own scope.

## [0.0.1] - 2026-09-07

### Added

- **Stage 1: Ingest/surgery/re-synth pipeline skeleton.** Yosys JSON ingest, a `Netlist`
  model, and re-emission back to Verilog, forming the surgery pipeline every later stage
  builds on.
- **Stage 2: TAP FSM.** A table-driven, shared 16-state IEEE 1149.1 transition function, used
  identically by the RTL codegen and the Python behavioral model.
- **Stage 3: BSR insertion.** Boundary-scan register insertion over pre-synthesis netlists,
  covering plain, full, and bidirectional (BC_7) cell types.
- **Stage 4: ICL model + SIB primitive.** The physical shift-topology graph and
  module-instantiation tree data model, and the SIB (segment insertion bit) primitive.
- **Stage 5: PDL interpreter + static retargeting.** `iWrite`/`iRead`/`iApply` over a flat/
  static SIB network, with correct phase-1/phase-2 bit composition.
- **Stage 6: ICL connectivity check.** The "over-shifting" structural-consistency technique,
  confirming an inserted network matches its own declared topology.
- **Stage 7: TAP-transaction IR + SVF/STAPL emitters.** A shared, format-independent op
  vocabulary (`tap_ir.py`), with SVF and STAPL text emitters live-validated against real
  OpenOCD and a real Jam STAPL Player build.
- **Stage 9: Real functional instruments + PDL functional verification.** A genuine
  (non-stub) write-target TDR with a real update latch, and `pdl_verify.py`'s real-RTL
  `iRead`-expectation checking: proven against a real external design
  (`openMBIST`'s `mem_subsystem_mbist`).
- **Stage 10: ICL emission.** Real ICL network-topology text emission, live-validated against
  a vendored, independent ICL parser (`Honza255/icl_parser`).
- **Stage 11: PDL emission.** Real PDL statement text emission, backed by a new additive
  `PDLInterpreter.history` record; validated self-consistently after confirming no independent
  PDL parser exists anywhere to validate against.
- **Stage 12: ICL import.** Parses real `.icl` files entirely through the same vendored ICL
  parser (never a self-written parser), recognizing warptap's own canonical SIB-network shape;
  round-trips Stage 10's own emission and correctly rejects every fixture in that parser's own
  real test corpus that isn't warptap-shaped.
- **Stage 13: STIL emission.** This project's first new output format since SVF/STAPL. A new
  `PulsePin` op models a functional/system-clock pulse independent of TCK's own timing domain
  (SVF/STAPL cannot express this at all); live-validated against a real, independent,
  pip-installable STIL parser (`Semi-ATE-STIL`).
- **Stage 14: faultflow pattern retargeting.** Consumes a real `faultflow` `--export-patterns`
  JSON export and retargets it through warptap's own SIB/TAP network (never faultflow's own
  SoC chain-offset table), validated at the gold-standard tier: a real Icarus cross-sim proving
  `PulsePin` pulses a genuinely independent clock domain against real simulated hardware.
- **Library-quality pass.** A shared `WarptapError` exception base (every specific error now
  subclasses it, fully backward compatible), a PEP 561 `py.typed` marker, a curated top-level
  `warptap` public API (`warptap/__init__.py`), and `insert_test_access()`: a single
  convenience function for the ingest → build-network → insert → re-emit sequence every
  cross-sim test previously hand-rolled.

### Explicitly out of scope

Nested/hierarchical SIB trees, dynamic `existPr`-conditional PDL reachability, PDL import (no
real parser exists anywhere to import via), any conformance claim against a specific IEEE
standard edition.
