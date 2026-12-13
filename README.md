# warptap

[![PyPI](https://img.shields.io/pypi/v/warptap)](https://pypi.org/project/warptap/)
[![Docs](https://img.shields.io/badge/docs-github%20pages-2ea44f)](https://ranaumarnadeem.github.io/warptap/)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

**warptap is an open-source Python library that inserts IEEE 1149.1 (JTAG/TAP) and IEEE 1687 (IJTAG) test-access networks into RTL before synthesis, emits ICL and PDL, and generates SVF, STAPL and STIL patterns to drive them.**

Design-for-test (DFT) instruments such as MBIST controllers, scan compression and on-chip monitors need a standard access path from the chip pins. Commercial flows (Tessent IJTAG, Modus) do this; warptap does it in open source. You describe which control and status signals need access, warptap inserts a TAP controller, Segment Insertion Bits (SIBs) and Test Data Registers, returns synthesizable Verilog, and gives you an Instrument Connectivity Language (ICL) model plus a Procedural Description Language (PDL) interpreter to read and write those signals.

- Documentation: https://ranaumarnadeem.github.io/warptap/
- PyPI: `pip install warptap`
- Status: alpha (0.0.x). APIs may change between releases.

## Features

- TAP controller and instruction register insertion (IEEE 1149.1), with a configurable IDCODE
  and a dedicated instruction, IJTAG_ACCESS (`1100`), that selects the IJTAG network
  (`ijtag_access_opcode`; `None` selects it with EXTEST instead); TDO is tri-stated outside the
  shift states, or brought out with a `tdo_oe` enable for a pad cell (`tdo_drive`)
- IJTAG network insertion with SIBs and TDRs (IEEE 1687), including nested SIBs, multi-arm ScanMux and named sub-field addressing
- Boundary-scan register insertion, as an alternative to the IJTAG network (a design gets one or the other)
- ICL emission, and import of SIB and ScanMux networks, recognized by structure rather than by name
- BSDL emission: TAP-only for an IJTAG network, matching the instruction the ICL `AccessLink`
  names, or chip-level with the boundary register for a boundary-scan design
- PDL emission, import and an in-Python PDL interpreter
- Pattern output: SVF, STAPL (with CRC16) and STIL
- TAP and IJTAG network-integrity test programs, with the TDO they expect
- Retargeting of faultflow scan patterns, including compressed and compacted scan
- Pre-synthesis RTL insertion, so the result goes through your normal synthesis flow

## Install

```bash
pip install warptap
```

Needs a real `yosys` on `PATH` (shelled out to, never bundled). Reading ICL and PDL back in
(`import_icl`, `import_pdl`) also needs ANTLR's Python runtime, for the parser warptap ships:
`pip install "warptap[import]"`.

warptap is a Python library. A `warptap` CLI entry point exists but is not stable yet: today
it only prints its version and help, with no subcommands.

## Part of an open-source DFT toolchain

| Tool | What it does |
|---|---|
| [faultflow](https://github.com/ranaumarnadeem/faultflow) | ATPG and fault simulation for Yosys gate-level netlists |
| [OpenTestability](https://github.com/ranaumarnadeem/OpenTestability) | SCOAP/COP testability analysis and test point insertion |
| [autoMBIST](https://github.com/ranaumarnadeem/autoMBIST) | MBIST, BIRA and BISR generation for OpenRAM memories |
| **warptap** | JTAG/IJTAG test-access insertion, ICL and PDL |

warptap is the access layer: autoMBIST's MBIST controllers become instruments on a
warptap-inserted IJTAG network, and faultflow's scan patterns, compressed and compacted ones
included, are retargeted through it.

## FAQ

**Is there an open-source alternative to Tessent IJTAG?**
warptap covers IJTAG network insertion, ICL and PDL generation, and PDL execution for open flows,
for the networks it inserts itself. It is not a general IEEE 1687 tool: ICL import reads networks
of SIBs, ScanMuxes and always-on registers whatever their names and module structure, but nothing
warptap's model can't hold, such as a ScanMux whose select is decoded elsewhere (11 of the 25
ITC'16 benchmark networks import), and it does not retarget PDL across arbitrary third-party ICL
hierarchies.

**Can I use warptap with Yosys and OpenROAD / LibreLane?**
warptap runs Yosys itself and returns plain Verilog, which you synthesize like any other source,
so it fits a Yosys-based flow. The test suite synthesizes the inserted Verilog with Yosys; it
does not run OpenROAD or LibreLane.

**Does it fit a chip with little area?**
Yes: `insert_tdr_access` inserts plain JTAG data registers, one instruction each, with no SIB network, and `has_idcode=False` leaves out the 32-bit IDCODE register, which is about half the TAP. The plain-JTAG guide page measures both.

**Which pattern formats can it produce for a tester?**
SVF, STAPL and STIL. It also writes a BSDL file describing the TAP it inserts, and the boundary
register too for a boundary-scan design.

**Does it work on gate-level netlists?**
Yes, if Yosys can read the netlist: give it interface-only (`(* blackbox *)`) declarations for the
library cells. The test suite inserts a network into a sky130 gate-level netlist this way. The
TAP, SIBs and instrument registers warptap adds are generic logic, not mapped to your cell
library, so the result still needs synthesis or technology mapping.

## Development

Requires a real `yosys` on `PATH` (this project shells out to it, the same way faultflow does
for its own Yosys usage; it is never bundled). On Windows, run everything through WSL; system `pip`
there is externally-managed (PEP 668), so install into a local venv:

```bash
git clone --recurse-submodules https://github.com/ranaumarnadeem/warptap.git
cd warptap
python3 -m venv .venv && ./.venv/bin/pip install -e '.[dev]'
./.venv/bin/python -m pytest
```

`third_party/icl_parser` is a git submodule (an ICL/PDL parser the grammar and import tests run
against, and the source of the copy warptap ships in `src/warptap/_vendor`). In an existing
clone, and in every `git worktree`, run `git submodule update --init third_party/icl_parser`
first. The `dev` extra installs its Python dependencies (`antlr4-python3-runtime==4.13.2`,
`z3-solver`, `sympy`, `networkx`). Without the submodule or those packages the parser tests fail
with that instruction; `WARPTAP_ALLOW_MISSING_ICL_PARSER=1` makes them skip instead. After moving
the submodule, refresh the shipped copy with `python scripts/vendor_icl_parser.py`; a test fails
until the two match.

If a real `yosys` isn't available at all, `WARPTAP_YOSYS_CMD` can point at any
Yosys-compatible executable, and `tests/conftest.py` falls back to a pip-installed
`yowasp-yosys` (WASM build, see the `dev` extra) if nothing is found on `PATH`.

Some tests also cross-simulate hand-authored RTL against its Python behavioral-model
counterpart using Icarus Verilog (`iverilog`/`vvp`, already present in the documented WSL
environment). There's no WASM fallback for these: if neither is on `PATH` nor pointed at via
`WARPTAP_IVERILOG_CMD`/`WARPTAP_VVP_CMD`, those tests skip cleanly rather than failing.
