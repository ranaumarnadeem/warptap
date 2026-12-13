"""The area of plain JTAG data registers against the IJTAG network, for the same bits on
``tests/fixtures/control_bus.v``: Yosys generic cells (``area_count``) added to the design
without test access. ``docs/guide/plain-jtag.md`` gives the numbers ``measure`` prints; the test
pins what the guide says about them.

Two cases. *One block*: 2 WRITE and 2 READ bits, as two instruments; one TDR, or the IJTAG
network's 2 SIBs. *Two blocks*: twice that; two TDRs, or a ``HierarchySpec`` per block (3 SIBs
each, 6 in all), the shape autoMBIST builds."""

from __future__ import annotations

import pytest
from area_count import cell_count

from warptap.icl_model import InstrumentDirection, SignalBinding
from warptap.pipeline import insert_test_access
from warptap.sib_plan import HierarchySpec, InstrumentSpec
from warptap.tdr_access import TdrSpec, insert_tdr_access
from warptap.yosys_io import ingest, write_verilog_from_json

_TOP = "control_bus"


def _block(k: int) -> tuple:
    w = (2 * k, 2 * k + 1)
    return (
        InstrumentSpec(
            f"go{k}", 2, 0, InstrumentDirection.WRITE,
            signal_bits=tuple(SignalBinding("ctrl_in", b) for b in w),
        ),
        InstrumentSpec(f"done{k}", 2, 0, signal_bits=tuple(SignalBinding("status_out", b) for b in w)),
    )


def measure(fixtures_dir, yosys_command, blocks: int) -> dict[str, int]:
    """Cells each way of reaching ``blocks`` blocks adds, with and without IDCODE."""
    source = [fixtures_dir / f"{_TOP}.v"]
    plain = ingest(source, _TOP, yosys_command=yosys_command)
    base = cell_count(write_verilog_from_json(plain, yosys_command=yosys_command), _TOP, yosys_command)
    if blocks == 1:
        ijtag_specs = list(_block(0))
    else:
        ijtag_specs = [HierarchySpec(f"blk{k}", _block(k)) for k in range(blocks)]
    added = {}
    for has_idcode in (True, False):
        tag = "with IDCODE" if has_idcode else "without IDCODE"
        verilog, _access = insert_tdr_access(
            source, _TOP, [TdrSpec(f"blk{k}", _block(k)) for k in range(blocks)],
            has_idcode=has_idcode, yosys_command=yosys_command,
        )
        added[f"TDR, {tag}"] = cell_count(verilog, _TOP, yosys_command) - base
        verilog, _graph, _root = insert_test_access(
            source, _TOP, ijtag_specs, has_idcode=has_idcode, yosys_command=yosys_command
        )
        added[f"IJTAG, {tag}"] = cell_count(verilog, _TOP, yosys_command) - base
    return added


@pytest.mark.parametrize("blocks", [1, 2])
def test_idcode_is_most_of_the_tap_and_tdrs_save_the_sibs(blocks, fixtures_dir, yosys_command):
    added = measure(fixtures_dir, yosys_command, blocks)
    print(blocks, added)
    for style in ("TDR", "IJTAG"):
        # Leaving IDCODE out takes away its 32-bit register and the logic around it.
        assert added[f"{style}, with IDCODE"] - added[f"{style}, without IDCODE"] > 150, added
    if blocks == 2:
        # Six SIBs cost more than a second instruction does.
        assert added["TDR, without IDCODE"] < added["IJTAG, without IDCODE"], added
        assert added["TDR, with IDCODE"] < added["IJTAG, with IDCODE"], added
