"""Always-on instruments in the inserted netlist. A bare InstrumentNode in a chain becomes its
instrument's bit cells alone, ``warptap_aon_<name>_inst_<k>``, with no sib_cell, spliced into
the scan chain where it sits. Most tests here read the netlist insert_sib_network writes,
before synthesis: cell names and types, the si/so threading through the always-on cells,
which net gates each always-on WRITE cell's update latch (warptap_ijtag_select at the top
level, the enclosing SIB's nested_select, the enclosing arm's arm_select[k]), that SIBs and
muxes beside them keep nested_active/arm_active[k] as their select, and the attributes. The
last one checks, as test_sib_insert_structural.py does for SIB-gated instruments, that every
always-on bit cell survives Yosys's default synthesis recipe as a distinct instance.
"""

from __future__ import annotations

import pytest

from warptap.icl_model import (
    InstrumentDirection,
    InstrumentNode,
    PhysicalGraph,
    ScanArm,
    ScanMuxNode,
    SibNode,
    SignalBinding,
    validate_physical_graph,
)
from warptap.netlist import Netlist
from warptap.sib_insert import SibInsertError, insert_sib_network
from warptap.yosys_io import ingest, synthesize

_TOP = "wide_signal"  # ctrl_in[2:0] and ctrl2_in[1:0] for WRITE bits, status_out[2:0] to read


def _read(name: str, width: int, capture_value: int = 0, **fields) -> InstrumentNode:
    return InstrumentNode(name=name, width=width, capture_value=capture_value, **fields)


def _write(name: str, port: str, bits: list[int], **fields) -> InstrumentNode:
    return InstrumentNode(
        name=name, width=len(bits), capture_value=0,
        direction=InstrumentDirection.WRITE,
        signal_bits=tuple(SignalBinding(port, bit) for bit in bits),
        **fields,
    )


def _inserted_netlist(fixtures_dir, yosys_command, chain, **options) -> Netlist:
    graph = PhysicalGraph(chain=tuple(chain))
    validate_physical_graph(graph)
    raw = ingest([fixtures_dir / f"{_TOP}.v"], _TOP, yosys_command=yosys_command)
    netlist = Netlist.from_json(raw)
    insert_sib_network(netlist, _TOP, graph, yosys_command=yosys_command, **options)
    return netlist


def _inserted(fixtures_dir, yosys_command, chain, **options) -> dict:
    """The top module's JSON after insertion."""
    netlist = _inserted_netlist(fixtures_dir, yosys_command, chain, **options)
    return netlist.to_json()["modules"][_TOP]


def _bits(top: dict, cell: str, port: str) -> list:
    return top["cells"][cell]["connections"][port]


def _net(top: dict, name: str) -> list:
    return top["netnames"][name]["bits"]


def _tdi(top: dict) -> list:
    return top["ports"]["tdi"]["bits"]


def _network_tail(top: dict) -> list:
    return _bits(top, "warptap_tap_core", "external_dr_tdo")


def _aon(name: str, width: int) -> list[str]:
    """An always-on instrument's bit cells, bit 0 (nearest TDI) first."""
    return [f"warptap_aon_{name}_inst_{k}" for k in range(width)]


def _assert_threaded(top: dict, entry: list, cells: list[str], exit_bits: list) -> None:
    """``cells`` form one stretch of scan path, in order: the first one's si is ``entry``,
    each one's so is the next one's si, and the last one's so is ``exit_bits``."""
    previous = entry
    for cell in cells:
        assert _bits(top, cell, "si") == previous, cell
        previous = _bits(top, cell, "so")
    assert previous == exit_bits


def _assert_no_select(top: dict, cells: list[str]) -> None:
    for cell in cells:
        assert "select" not in top["cells"][cell]["connections"], cell
        assert "select" not in top["cells"][cell]["port_directions"], cell


def _types(top: dict, cells: list[str]) -> set[str]:
    return {top["cells"][cell]["type"] for cell in cells}


def test_top_level_always_on_cells_sit_where_they_are_listed(fixtures_dir, yosys_command):
    """At the head, between two SIBs and at the tail of the top-level chain: each always-on
    register's cells are in the scan path at its place, bit 0 first, and the tail one's last
    so is the network's tail."""
    top = _inserted(fixtures_dir, yosys_command, [
        _write("head", "ctrl_in", [0, 1]),
        SibNode("sib_a", _read("a", 1)),
        _read("middle", 2, capture_value=0b10),
        SibNode("sib_b", _read("b", 1)),
        _write("tail", "ctrl2_in", [0]),
    ])
    _assert_threaded(
        top, _tdi(top),
        [*_aon("head", 2), "warptap_sib_a", *_aon("middle", 2), "warptap_sib_b", *_aon("tail", 1)],
        _network_tail(top),
    )
    assert _types(top, _aon("head", 2) + _aon("tail", 1)) == {"instrument_write"}
    assert _types(top, _aon("middle", 2)) == {"bc1_shift_only"}
    sibs = sorted(cell for cell, data in top["cells"].items() if data["type"] == "sib_cell")
    assert sibs == ["warptap_sib_a", "warptap_sib_b"]

    select = _net(top, "warptap_ijtag_select")
    assert _bits(top, "warptap_ijtag_access_decode", "Y") == select
    for cell in _aon("head", 2) + _aon("tail", 1) + ["warptap_sib_a", "warptap_sib_b"]:
        assert _bits(top, cell, "select") == select, cell
    _assert_no_select(top, _aon("middle", 2))


@pytest.mark.parametrize(
    ("options", "decode"),
    [
        ({}, "warptap_ijtag_access_decode"),
        ({"ijtag_access_opcode": None}, "warptap_ijtag_extest_decode"),
    ],
)
def test_a_top_level_always_on_write_commits_on_the_network_decode(
    fixtures_dir, yosys_command, options, decode
):
    chain = [SibNode("sib_a", _read("a", 1)), _write("w", "ctrl_in", [2])]
    top = _inserted(fixtures_dir, yosys_command, chain, **options)
    assert _bits(top, "warptap_aon_w_inst_0", "select") == _bits(top, decode, "Y")


def test_a_chain_of_only_always_on_instruments(fixtures_dir, yosys_command):
    top = _inserted(fixtures_dir, yosys_command, [
        _read("first", 1, capture_value=1),
        _write("second", "ctrl_in", [0, 1, 2]),
        _read("third", 2),
    ])
    _assert_threaded(
        top, _tdi(top), [*_aon("first", 1), *_aon("second", 3), *_aon("third", 2)],
        _network_tail(top),
    )
    assert not [cell for cell in top["cells"].values() if cell["type"] == "sib_cell"]
    for cell in _aon("second", 3):
        assert _bits(top, cell, "select") == _net(top, "warptap_ijtag_select")
    _assert_no_select(top, _aon("first", 1) + _aon("third", 2))


def test_always_on_instruments_in_series_behind_one_sib(fixtures_dir, yosys_command):
    """Several registers in series behind one SIB (an IEEE 1500 wrapper's shape): they fill
    the SIB's segment, and its WRITE cells commit on the SIB's nested_select, not on
    nested_active and not on the network decode."""
    sib = "warptap_sib_bank"
    top = _inserted(fixtures_dir, yosys_command, [
        SibNode("sib_bank", None, nested=(
            _write("w_first", "ctrl_in", [0, 1]),
            _read("r_mid", 1, capture_value=1),
            _write("w_last", "ctrl2_in", [1]),
        )),
    ])
    _assert_threaded(top, _tdi(top), [sib], _network_tail(top))
    _assert_threaded(
        top, _bits(top, sib, "nested_si"),
        [*_aon("w_first", 2), *_aon("r_mid", 1), *_aon("w_last", 1)],
        _bits(top, sib, "nested_so"),
    )
    nested_select = _bits(top, sib, "nested_select")
    assert nested_select == _net(top, "warptap_sib_bank_nested_select")
    assert nested_select != _bits(top, sib, "nested_active")
    assert nested_select != _net(top, "warptap_ijtag_select")
    for cell in _aon("w_first", 2) + _aon("w_last", 1):
        assert _bits(top, cell, "select") == nested_select, cell
    _assert_no_select(top, _aon("r_mid", 1))
    assert _bits(top, sib, "select") == _net(top, "warptap_ijtag_select")
    assert "warptap_instrument_name" not in top["cells"][sib]["attributes"]


def test_always_on_instruments_beside_sibs_and_a_mux_in_a_sib_segment(
    fixtures_dir, yosys_command
):
    """In SIB S's segment, the SIBs and the mux keep S's nested_active as their select, the
    always-on WRITE cells get S's nested_select, and the SIB- and arm-gated instruments keep
    their own SIB's nested_select and their arm's arm_select."""
    outer, mux = "warptap_sib_outer", "warptap_mux_mux_in"
    top = _inserted(fixtures_dir, yosys_command, [
        SibNode("sib_outer", None, nested=(
            SibNode("sib_first", _read("first", 1)),
            _write("between", "ctrl_in", [0]),
            ScanMuxNode("mux_in", 2, arms=(
                ScanArm((1,), instrument=_read("arm_r", 1)),
                ScanArm((2,), instrument=_write("arm_w", "ctrl_in", [1])),
            )),
            _read("after_mux", 2, capture_value=0b01),
            SibNode("sib_last", _write("last", "ctrl_in", [2])),
            _write("seg_tail", "ctrl2_in", [0]),
        )),
    ])
    _assert_threaded(
        top, _bits(top, outer, "nested_si"),
        [
            "warptap_sib_first", *_aon("between", 1), mux, *_aon("after_mux", 2),
            "warptap_sib_last", *_aon("seg_tail", 1),
        ],
        _bits(top, outer, "nested_so"),
    )
    for cell in ("warptap_sib_first", mux, "warptap_sib_last"):
        assert _bits(top, cell, "select") == _bits(top, outer, "nested_active"), cell
    for cell in _aon("between", 1) + _aon("seg_tail", 1):
        assert _bits(top, cell, "select") == _bits(top, outer, "nested_select"), cell
    _assert_no_select(top, _aon("after_mux", 2))
    assert _bits(top, "warptap_sib_last_inst_0", "select") == _bits(
        top, "warptap_sib_last", "nested_select"
    )
    assert _bits(top, f"{mux}_arm1_inst_0", "select") == _bits(top, mux, "arm_select")[1:2]


def test_always_on_instruments_in_a_mux_arms_nested_chain(fixtures_dir, yosys_command):
    """In arm k's nested chain, an always-on WRITE cell commits on arm_select[k] and a SIB
    beside it takes arm_active[k]; each arm's chain runs from the mux's nested_si to its own
    arm_so bit."""
    mux = "warptap_mux_mux_top"
    top = _inserted(fixtures_dir, yosys_command, [
        ScanMuxNode("mux_top", 2, arms=(
            ScanArm((1,), instrument=_write("arm_leaf", "ctrl_in", [0])),
            ScanArm((2,), nested=(
                _write("arm_w", "ctrl_in", [1, 2]),
                SibNode("sib_in_arm", _read("in_arm", 1)),
                _read("arm_r", 1, capture_value=1),
            )),
            ScanArm((3,), nested=(_read("only_r", 1), _write("only_w", "ctrl2_in", [0]))),
        )),
    ])
    _assert_threaded(top, _tdi(top), [mux], _network_tail(top))
    nested_si, arm_so = _bits(top, mux, "nested_si"), _bits(top, mux, "arm_so")
    _assert_threaded(top, nested_si, [f"{mux}_arm0_inst_0"], arm_so[0:1])
    _assert_threaded(
        top, nested_si, [*_aon("arm_w", 2), "warptap_sib_in_arm", *_aon("arm_r", 1)], arm_so[1:2]
    )
    _assert_threaded(top, nested_si, [*_aon("only_r", 1), *_aon("only_w", 1)], arm_so[2:3])

    arm_select, arm_active = _bits(top, mux, "arm_select"), _bits(top, mux, "arm_active")
    for cell in _aon("arm_w", 2):
        assert _bits(top, cell, "select") == arm_select[1:2], cell
    assert _bits(top, "warptap_aon_only_w_inst_0", "select") == arm_select[2:3]
    assert _bits(top, "warptap_sib_in_arm", "select") == arm_active[1:2]
    assert _bits(top, f"{mux}_arm0_inst_0", "select") == arm_select[0:1]
    _assert_no_select(top, _aon("arm_r", 1) + _aon("only_r", 1))


@pytest.mark.parametrize("chip_reset", [None, "rst_n"])
def test_always_on_cells_take_the_sync_and_clear_variants(
    fixtures_dir, yosys_command, chip_reset
):
    """capture_sync gives an always-on READ register bc1_shift_only_sync cells; chip_reset
    gives every always-on WRITE register, top level or nested, instrument_write_clr cells
    cleared by the chip reset synchronizer."""
    options = {} if chip_reset is None else {"chip_reset": chip_reset}
    top = _inserted(fixtures_dir, yosys_command, [
        _read(
            "synced", 2,
            signal_bits=(SignalBinding("status_out", 0), SignalBinding("status_out", 1)),
            capture_sync=True,
        ),
        SibNode("sib_holder", None, nested=(_write("held_w", "ctrl_in", [0]), _read("plain", 1))),
        _write("top_w", "ctrl_in", [1, 2]),
    ], **options)
    writes = _aon("held_w", 1) + _aon("top_w", 2)
    assert _types(top, _aon("synced", 2)) == {"bc1_shift_only_sync"}
    assert _types(top, _aon("plain", 1)) == {"bc1_shift_only"}
    if chip_reset is None:
        assert _types(top, writes) == {"instrument_write"}
        assert all("clr_n" not in top["cells"][cell]["connections"] for cell in writes)
    else:
        assert _types(top, writes) == {"instrument_write_clr"}
        clear = _bits(top, "warptap_chip_reset_sync", "clr_n")
        assert clear == _net(top, "warptap_chip_reset_clr_n")
        for cell in writes:
            assert _bits(top, cell, "clr_n") == clear, cell
    status_out = top["ports"]["status_out"]["bits"]
    synced_pi = [_bits(top, cell, "pi") for cell in _aon("synced", 2)]
    assert synced_pi == [status_out[0:1], status_out[1:2]]


def test_always_on_cell_attributes_and_pins(fixtures_dir, yosys_command):
    """Each always-on cell is tagged with its instrument and bit (no warptap_sib_name or
    warptap_mux_name), a WRITE bit drives its host port's old net, and a READ stub bit
    captures its capture_value bit."""
    top = _inserted(fixtures_dir, yosys_command, [
        _write("w", "ctrl_in", [2, 0]),
        SibNode("sib_x", None, nested=(_read("r", 2, capture_value=0b01), _read("r2", 1))),
    ])
    widths = {"w": 2, "r": 2, "r2": 1}
    for name, width in widths.items():
        for k, cell in enumerate(_aon(name, width)):
            assert top["cells"][cell]["attributes"] == {
                "warptap_always_on_instrument": name, "warptap_instrument_bit": k, "keep": 1,
            }
    tagged = {
        cell for cell, data in top["cells"].items()
        if "warptap_always_on_instrument" in data["attributes"]
    }
    assert tagged == {cell for name, width in widths.items() for cell in _aon(name, width)}

    old_ctrl_in = _net(top, "ctrl_in_pre_bsr")
    assert [_bits(top, cell, "pin_out") for cell in _aon("w", 2)] == [
        old_ctrl_in[2:3], old_ctrl_in[0:1],
    ]
    assert [_bits(top, cell, "pi") for cell in _aon("r", 2)] == [["1"], ["0"]]
    assert _bits(top, "warptap_aon_r2_inst_0", "pi") == ["0"]


@pytest.mark.parametrize(
    ("instrument", "message"),
    [
        (_read("empty", 0), r"'empty' \(always on\) has width 0"),
        (
            _read("short", 2, signal_bits=(SignalBinding("status_out", 0),)),
            r"'short' \(always on\) has 1 signal_bits but width 2",
        ),
        (
            _read("w_nothing", 1, direction=InstrumentDirection.WRITE),
            r"'w_nothing' \(always on\) is a WRITE instrument with no signal_bits",
        ),
        (
            _write("w_sync", "ctrl_in", [0], capture_sync=True),
            r"'w_sync' \(always on\) is a WRITE instrument with capture_sync",
        ),
    ],
)
def test_an_always_on_instrument_is_checked_like_any_other(
    fixtures_dir, yosys_command, instrument, message
):
    with pytest.raises(SibInsertError, match=message):
        _inserted(fixtures_dir, yosys_command, [SibNode("sib_a", _read("a", 1)), instrument])


def _decode_int_attr(value) -> int:
    """Yosys gives an integer attribute back as a binary string after synthesis."""
    return value if isinstance(value, int) else int(value, 2)


def test_every_always_on_bit_cell_survives_synth_individually(fixtures_dir, yosys_command):
    """twin_a, twin_b and twin_c are identical registers (same width, same constant capture
    value), the opt_merge case test_sib_insert_structural.py's docstring names, at the top
    level and in a SIB's segment. Each of their bit cells must survive synthesis with flatten
    as its own instance."""
    always_on = {"twin_a": 2, "twin_b": 2, "twin_c": 2, "single": 1, "w": 2}
    netlist = _inserted_netlist(fixtures_dir, yosys_command, [
        _read("twin_a", 2, capture_value=0b11),
        SibNode("sib_s", _read("s", 1, capture_value=1)),
        _read("twin_b", 2, capture_value=0b11),
        SibNode("sib_n", None, nested=(
            _read("twin_c", 2, capture_value=0b11), _read("single", 1, capture_value=1),
        )),
        _write("w", "ctrl_in", [0, 1]),
    ])
    synthesized = synthesize(
        netlist.to_json(), synth_script=f"synth -top {_TOP}", yosys_command=yosys_command
    )
    surviving: dict[tuple[str, int], int] = {}
    for cell in synthesized["modules"][_TOP]["cells"].values():
        attrs = cell.get("attributes", {})
        if "warptap_always_on_instrument" in attrs:
            bit = _decode_int_attr(attrs["warptap_instrument_bit"])
            key = (attrs["warptap_always_on_instrument"], bit)
            surviving[key] = surviving.get(key, 0) + 1
    assert surviving == {(name, k): 1 for name, width in always_on.items() for k in range(width)}
