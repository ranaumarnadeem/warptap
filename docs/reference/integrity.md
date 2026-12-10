# Network Integrity

The TCK-level program a production flow plays to test the TAP and the IJTAG network themselves --
IDCODE, the instruction register, BYPASS and every unimplemented opcode, every TAP state
transition with each register held in Pause at 0 and at 1, each SIB and ScanMux arm opened alone,
the network held still under SAMPLE/PRELOAD and through Pause, each WRITE instrument written and
read back, a TMS reset -- with the TDO it expects from warptap's own TAP and network models. See
the module docstring below for the tests in order and for how a READ instrument bound to a design
signal makes its TDO bits don't-care.

```python
from warptap import build_integrity_program, check_integrity

program = build_integrity_program(graph, root)

# Your harness: drive tms/tdi/trst_n for one TCK period, return tdo sampled before TCK rises.
observed = [tck_period(c.tms, c.tdi, c.trst_n) for c in program.cycles]

result = check_integrity(program, observed)
assert result.passed, result.failures  # the first mismatch of each failing test

program_json = program.to_json()  # a warptap-tck-program file, for a tool without warptap
```

`build_integrity_program(..., tap=TapConfig(...))` names the TAP the program is for. The default
`TapConfig()` is the one `insert_test_access` inserts by default: IJTAG_ACCESS at `1100` selects
the network, and the program also checks that EXTEST and SAMPLE/PRELOAD act as BYPASS. For a TAP
inserted with `ijtag_access_opcode=None`, use `TapConfig(ijtag_access_opcode=None)`; there,
SAMPLE/PRELOAD shifts the [always-on registers](../guide/nested-sib-networks.md#always-on-registers)
at the network's TDO end, if it has any, and the rest of the network holds still.

::: warptap.tap_integrity
    options:
      members: [build_integrity_program, check_integrity, select_instruction, TapConfig, IntegrityProgram, IntegrityTest, TckCycle, IntegrityResult, IntegrityFailure, TapIntegrityError, TRST_LEAD_IN, TMS_RESET_LEAD_IN]
