# Plain JTAG for small chips

The IJTAG network reaches every instrument through one instruction and a chain of SIBs. On a
chip short of area, such as a Wafer.space or Tiny Tapeout design, plain IEEE 1149.1 is often
enough: each test block gets an instruction of its own, and that instruction puts the block's
data register (a TDR) straight between TDI and TDO. `insert_tdr_access` inserts that TAP.

```python
from warptap import InstrumentDirection, InstrumentSpec, SignalBinding, TdrSpec, insert_tdr_access

go = InstrumentSpec(
    "go", 2, 0, InstrumentDirection.WRITE,
    signal_bits=(SignalBinding("bist_start", 0), SignalBinding("bist_start", 1)),
)
done = InstrumentSpec(
    "done", 2, 0, signal_bits=(SignalBinding("bist_done", 0), SignalBinding("bist_fail", 0)),
)

verilog, access = insert_tdr_access(
    sources, "chip", [TdrSpec("mbist1", (go, done))], has_idcode=False,
)
```

Each `TdrSpec` is one register: its instruments, in TDI-to-TDO order, with the cells the IJTAG
insertion uses for them (a WRITE bit's update latch commits only while the register's
instruction is selected; a READ bit captures on Capture-DR, and `capture_sync` works as usual).
`idcode_value`, `chip_reset`, `chip_reset_active_low`, `tdo_drive`, `use_sv`, `yosys_command`
and `port_renames` are `insert_test_access`'s.

## Opcodes

The instruction register has 4 bits. EXTEST (`0000`), SAMPLE/PRELOAD (`0010`), IDCODE (`0001`)
and BYPASS (`1111`) keep theirs, which leaves 12, `0011` to `1110`. `IDCODE`'s opcode stays
taken without IDCODE, because it is the pattern every IR scan captures. A register without an
`opcode` gets the lowest free one, in the order the registers are given. A clash, or a 13th
register, raises `TdrAccessError` naming it. EXTEST and SAMPLE/PRELOAD select BYPASS: there is
no boundary register.

## Driving it

`access` returns the `tap_ir` ops every pattern writer takes (`to_stil`, `to_svf`, `to_stapl`):

```python
ops = access.select("mbist1")                      # ShiftIR: the register's instruction
ops += access.write("mbist1", {"go": 0b01})        # ShiftDR
ops += access.read("mbist1", {"done": 0b01})       # ShiftDR with tdo and mask
```

`select` loads the instruction, and `write` and `read` scan the selected register. **Every scan
of a register commits all its WRITE bits**, reads included, so both shift each WRITE bit's last
value back in. A chip reset clears the WRITE bits without the access seeing it: write them again
after one.

**Bit order.** A register's cells run from TDI in the order its instruments are listed, each
instrument's bit 0 nearest TDI. Bit `i` of a DR scan (bit `i` of `ShiftDR.tdi`: the `i`-th bit
shifted in, and the `i`-th bit out on TDO) is the cell `i` places from TDO.
`access.layout(register)` lists `(instrument, bit)` in that order, and
`access.dr_value(register, values)` builds a DR value; use them rather than working it out.

`access.tap_model()` gives a model of the TAP and registers to simulate the ops against.

## BSDL

```python
bsdl = to_bsdl("chip", tck_max_freq_hz=10e6, has_idcode=False, tdr=access)
```

Each register's instruction is declared at its opcode, upper-cased (`MBIST1 (0011)`), and
`REGISTER_ACCESS` gives it its register with its length (`MBIST1[4] (MBIST1)`), and EXTEST,
SAMPLE and PRELOAD the BYPASS register. UrJTAG 2021.03 passes the file and lists each
instruction on its register.

No ICL or PDL is written for this TAP: the PDL interpreter reaches instruments through one
network instruction, not an instruction per register.

## IDCODE

`has_idcode=False` leaves out the 32-bit IDCODE register: the TAP resets to BYPASS, and the BSDL
declares no IDCODE instruction and no `IDCODE_REGISTER`. `insert_test_access` and
`insert_sib_network` take it too. On its own the TAP goes from 352 to 162 Yosys generic cells
(46 flip-flops to 13).

## Area

Yosys generic cells added to `tests/fixtures/control_bus.v` (after `proc; flatten; opt;
techmap; opt -fast`), as `tests/test_tdr_area.py` measures them. One block is 2 WRITE and 2
READ bits as two instruments; two blocks are twice that, as two TDRs or as a `HierarchySpec`
per block (3 SIBs each).

| | One block | Two blocks |
| --- | --- | --- |
| IJTAG, with IDCODE | 390 | 441 |
| IJTAG, without IDCODE | 200 | 251 |
| TDR, with IDCODE | 378 | 410 |
| TDR, without IDCODE | 201 | 233 |

Most of the saving is IDCODE, about 180 cells either way. A TDR saves the SIBs, about 10 cells
each, and costs a little decode per instruction, so it pays as the SIBs add up: for one block
the two are even.

An IJTAG network can save SIBs too. `InstrumentSpec(..., always_on=True)` puts an instrument in
its `HierarchySpec`'s chain without a SIB of its own, so a block costs one SIB (see [Always-on
registers](nested-sib-networks.md#always-on-registers)). Its WRITE bits then commit on every
scan through the block, which `PDLInterpreter` handles by shifting their values back in.

::: warptap.tdr_access
    options:
      members: [TdrSpec, insert_tdr_access, plan_tdr_access, TdrAccess, TdrRegister, TdrAccessError, insert_tdr_network]
