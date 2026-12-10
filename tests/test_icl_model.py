"""Pure-Python tests for the ICL data model (implementation_plan.md §7 Stage 4, §3.2).
No Yosys involved -- synthetic ModuleInstance trees only, mirroring test_bsr_plan.py's style.
"""

from __future__ import annotations

import pytest

from warptap.icl_model import (
    ICLAddressError,
    ICLModelError,
    InstrumentNode,
    ModuleInstance,
    OneHotDataGroup,
    OneHotDataGroupError,
    OneHotDataRegister,
    PhysicalGraph,
    ScanArm,
    ScanMuxNode,
    SibNode,
    SignalBinding,
    iter_instruments,
    resolve_dotted_address,
    slot_name,
    validate_one_hot_data_group,
    validate_physical_graph,
)


def _instrument(name: str) -> InstrumentNode:
    return InstrumentNode(name=name, width=1, capture_value=0)


def _leaf_arm(value: int, instrument_name: str) -> ScanArm:
    return ScanArm(values=(value,), instrument=_instrument(instrument_name))


def test_resolve_single_segment_child():
    root = ModuleInstance("top", children=(ModuleInstance("sensor_a"),))
    resolved = resolve_dotted_address(root, "sensor_a")
    assert resolved.name == "sensor_a"


def test_resolve_multi_segment_path():
    leaf = ModuleInstance("temp_probe")
    wrapper = ModuleInstance("wrapper", children=(leaf,))
    root = ModuleInstance("top", children=(wrapper,))
    resolved = resolve_dotted_address(root, "wrapper.temp_probe")
    assert resolved is leaf


def test_resolve_picks_the_matching_sibling_not_the_first():
    a = ModuleInstance("sensor_a")
    b = ModuleInstance("sensor_b")
    root = ModuleInstance("top", children=(a, b))
    assert resolve_dotted_address(root, "sensor_b") is b


def test_unresolvable_segment_raises_named_error():
    root = ModuleInstance("top", children=(ModuleInstance("sensor_a"),))
    with pytest.raises(ICLAddressError, match="sensor_z"):
        resolve_dotted_address(root, "sensor_z")


def test_unresolvable_mid_path_segment_raises_named_error():
    wrapper = ModuleInstance("wrapper", children=(ModuleInstance("temp_probe"),))
    root = ModuleInstance("top", children=(wrapper,))
    with pytest.raises(ICLAddressError, match="missing_child"):
        resolve_dotted_address(root, "wrapper.missing_child")


def test_validate_physical_graph_accepts_a_flat_network():
    graph = PhysicalGraph(chain=(SibNode("sib_a", _instrument("a")),))
    validate_physical_graph(graph)  # must not raise


def test_validate_physical_graph_accepts_a_nested_network():
    inner = SibNode("sib_inner", _instrument("deep"))
    outer = SibNode("sib_outer", instrument=None, nested=(inner,))
    validate_physical_graph(PhysicalGraph(chain=(outer,)))  # must not raise


def test_validate_physical_graph_rejects_both_instrument_and_nested():
    both = SibNode("sib_both", instrument=_instrument("a"), nested=(SibNode("sib_x", None),))
    with pytest.raises(ICLModelError, match="sib_both"):
        validate_physical_graph(PhysicalGraph(chain=(both,)))


def test_validate_physical_graph_rejects_neither_instrument_nor_nested():
    empty = SibNode("sib_empty", instrument=None)
    with pytest.raises(ICLModelError, match="sib_empty"):
        validate_physical_graph(PhysicalGraph(chain=(empty,)))


def test_validate_physical_graph_rejects_a_duplicate_name_at_the_top_level():
    graph = PhysicalGraph(chain=(SibNode("sib_dup", _instrument("a")), SibNode("sib_dup", _instrument("b"))))
    with pytest.raises(ICLModelError, match="sib_dup"):
        validate_physical_graph(graph)


def test_validate_physical_graph_rejects_a_duplicate_name_across_nesting_depths():
    """A name repeating between a top-level SIB and one nested arbitrarily deep inside a
    DIFFERENT top-level SIB -- global uniqueness, not just per-level or per-branch."""
    inner = SibNode("sib_shared", _instrument("deep"))
    outer = SibNode("sib_outer", instrument=None, nested=(inner,))
    sibling = SibNode("sib_shared", _instrument("shallow"))
    graph = PhysicalGraph(chain=(outer, sibling))
    with pytest.raises(ICLModelError, match="sib_shared"):
        validate_physical_graph(graph)


def test_validate_physical_graph_accepts_a_minimal_scan_mux():
    mux = ScanMuxNode("mux_a", select_width=1, arms=(_leaf_arm(0, "a"), _leaf_arm(1, "b")))
    validate_physical_graph(PhysicalGraph(chain=(mux,)))  # must not raise


def test_validate_physical_graph_accepts_a_scan_mux_with_a_nested_arm():
    inner = SibNode("sib_inner", _instrument("deep"))
    mux = ScanMuxNode(
        "mux_a", select_width=1,
        arms=(ScanArm(values=(0,), nested=(inner,)), _leaf_arm(1, "b")),
    )
    validate_physical_graph(PhysicalGraph(chain=(mux,)))  # must not raise


def test_validate_physical_graph_accepts_a_sib_nesting_a_scan_mux():
    """The widened ChainSlot typing lets a SibNode's own ``nested`` hold a ScanMuxNode, not
    just another SibNode -- mixed nesting works in both directions."""
    mux = ScanMuxNode("mux_inner", select_width=1, arms=(_leaf_arm(0, "a"), _leaf_arm(1, "b")))
    outer = SibNode("sib_outer", instrument=None, nested=(mux,))
    validate_physical_graph(PhysicalGraph(chain=(outer,)))  # must not raise


def test_validate_physical_graph_rejects_a_scan_mux_with_one_arm():
    mux = ScanMuxNode("mux_a", select_width=1, arms=(_leaf_arm(0, "a"),))
    with pytest.raises(ICLModelError, match="mux_a"):
        validate_physical_graph(PhysicalGraph(chain=(mux,)))


def test_validate_physical_graph_rejects_a_scan_mux_with_zero_select_width():
    mux = ScanMuxNode("mux_a", select_width=0, arms=(_leaf_arm(0, "a"), _leaf_arm(1, "b")))
    with pytest.raises(ICLModelError, match="mux_a"):
        validate_physical_graph(PhysicalGraph(chain=(mux,)))


def test_validate_physical_graph_rejects_an_out_of_range_arm_value():
    mux = ScanMuxNode("mux_a", select_width=1, arms=(_leaf_arm(0, "a"), _leaf_arm(2, "b")))
    with pytest.raises(ICLModelError, match="mux_a"):
        validate_physical_graph(PhysicalGraph(chain=(mux,)))


def test_validate_physical_graph_rejects_two_arms_sharing_a_value():
    mux = ScanMuxNode("mux_a", select_width=1, arms=(_leaf_arm(1, "a"), _leaf_arm(1, "b")))
    with pytest.raises(ICLModelError, match="mux_a"):
        validate_physical_graph(PhysicalGraph(chain=(mux,)))


def test_validate_physical_graph_rejects_an_arm_with_no_values():
    mux = ScanMuxNode(
        "mux_a", select_width=1,
        arms=(ScanArm(values=(), instrument=_instrument("a")), _leaf_arm(1, "b")),
    )
    with pytest.raises(ICLModelError, match="mux_a"):
        validate_physical_graph(PhysicalGraph(chain=(mux,)))


def test_validate_physical_graph_rejects_an_arm_with_more_than_one_value():
    """v1 scope: ScanArm.values is forward-compatible with a real multi-value catch-all arm,
    but nothing consumes that shape yet -- validate_physical_graph pins it closed for now."""
    mux = ScanMuxNode(
        "mux_a", select_width=2,
        arms=(ScanArm(values=(1, 2), instrument=_instrument("a")), _leaf_arm(3, "b")),
    )
    with pytest.raises(ICLModelError, match="mux_a"):
        validate_physical_graph(PhysicalGraph(chain=(mux,)))


def test_validate_physical_graph_rejects_an_arm_with_both_instrument_and_nested():
    both = ScanArm(values=(0,), instrument=_instrument("a"), nested=(SibNode("sib_x", None),))
    mux = ScanMuxNode("mux_a", select_width=1, arms=(both, _leaf_arm(1, "b")))
    with pytest.raises(ICLModelError, match="mux_a"):
        validate_physical_graph(PhysicalGraph(chain=(mux,)))


def test_validate_physical_graph_rejects_an_arm_with_neither_instrument_nor_nested():
    empty = ScanArm(values=(0,))
    mux = ScanMuxNode("mux_a", select_width=1, arms=(empty, _leaf_arm(1, "b")))
    with pytest.raises(ICLModelError, match="mux_a"):
        validate_physical_graph(PhysicalGraph(chain=(mux,)))


def test_validate_physical_graph_rejects_a_scan_mux_name_colliding_with_a_sib_name():
    """Global name uniqueness spans both node kinds -- a ScanMuxNode and a SibNode sharing one
    name is exactly as invalid as two SibNodes sharing one, since every name-keyed lookup
    throughout retargeting/layout is flat and kind-agnostic."""
    mux = ScanMuxNode("shared_name", select_width=1, arms=(_leaf_arm(0, "a"), _leaf_arm(1, "b")))
    sib = SibNode("shared_name", _instrument("c"))
    with pytest.raises(ICLModelError, match="shared_name"):
        validate_physical_graph(PhysicalGraph(chain=(mux, sib)))


def test_validate_physical_graph_rejects_one_instrument_name_under_two_sibs():
    graph = PhysicalGraph(chain=(SibNode("sib_a", _instrument("dup")), SibNode("sib_b", _instrument("dup"))))
    with pytest.raises(ICLModelError, match="instrument name 'dup'"):
        validate_physical_graph(graph)


def test_validate_physical_graph_rejects_a_repeated_instrument_name_at_any_depth_or_kind():
    """Across nesting depths, between mux arms, and between an always-on slot and a SIB's own
    instrument: one flat instrument namespace for the whole tree."""
    deep = SibNode("sib_outer", None, nested=(SibNode("sib_inner", _instrument("x")),))
    arms = ScanMuxNode("mux_a", select_width=1, arms=(_leaf_arm(0, "x"), _leaf_arm(1, "y")))
    for graph in (
        PhysicalGraph(chain=(deep, SibNode("sib_top", _instrument("x")))),
        PhysicalGraph(chain=(ScanMuxNode("mux_b", select_width=1, arms=(_leaf_arm(0, "x"), _leaf_arm(1, "x"))),)),
        PhysicalGraph(chain=(arms, SibNode("sib_h", None, nested=(_instrument("x"), _instrument("z"))))),
        PhysicalGraph(chain=(_instrument("x"), _instrument("x"))),
    ):
        with pytest.raises(ICLModelError, match="instrument name 'x'"):
            validate_physical_graph(graph)


def test_validate_physical_graph_lets_an_instrument_share_a_slots_name():
    """Slot names and instrument names are separate namespaces (open maps hold slot names,
    PDL targets and held values hold instrument names). ICL import can give a SIB and its
    instrument one name: instances warptap_a and warptap_instr_a both import as "a"."""
    graph = PhysicalGraph(chain=(
        SibNode("a", _instrument("a")),
        ScanMuxNode("m", select_width=1, arms=(_leaf_arm(0, "m"), _leaf_arm(1, "n"))),
    ))
    validate_physical_graph(graph)  # must not raise


def test_slot_name_reads_the_right_field_for_each_kind():
    mux = ScanMuxNode("mux_a", select_width=1, arms=(_leaf_arm(0, "a"), _leaf_arm(1, "b")))
    sib = SibNode("sib_a", _instrument("a"))
    assert slot_name(mux) == "mux_a"
    assert slot_name(sib) == "sib_a"


def test_slot_name_refuses_an_always_on_instrument():
    """Open maps are keyed by slot names; an always-on slot has no select state to key."""
    with pytest.raises(TypeError, match="aon"):
        slot_name(_instrument("aon"))


# --- always-on instruments: a bare InstrumentNode as a chain slot ----------------------------


def test_validate_physical_graph_accepts_always_on_slots_at_the_top_level():
    graph = PhysicalGraph(chain=(_instrument("head"), SibNode("sib_a", _instrument("a")), _instrument("tail")))
    validate_physical_graph(graph)  # must not raise
    validate_physical_graph(PhysicalGraph(chain=(_instrument("only"),)))  # must not raise


def test_validate_physical_graph_accepts_always_on_slots_in_a_sibs_nested_chain():
    in_series = SibNode("sib_s", None, nested=(_instrument("s1"), _instrument("s2"), _instrument("s3")))
    beside = SibNode("sib_b", None, nested=(SibNode("sib_x", _instrument("x")), _instrument("b1")))
    validate_physical_graph(PhysicalGraph(chain=(in_series, beside)))  # must not raise


def test_validate_physical_graph_accepts_always_on_slots_in_a_mux_arm():
    mux = ScanMuxNode("mux_a", select_width=2, arms=(
        ScanArm(values=(1,), nested=(_instrument("p1"), _instrument("p2"))),
        ScanArm(values=(2,), nested=(_instrument("q1"), SibNode("sib_q", _instrument("q2")))),
    ))
    validate_physical_graph(PhysicalGraph(chain=(mux,)))  # must not raise


def test_validate_physical_graph_still_checks_slots_beside_always_on_ones():
    graph = PhysicalGraph(chain=(_instrument("aon"), SibNode("sib_empty", instrument=None)))
    with pytest.raises(ICLModelError, match="sib_empty"):
        validate_physical_graph(graph)


def test_validate_physical_graph_rejects_a_sib_whose_nested_chain_is_one_always_on_instrument():
    """The same network as SibNode("sib_w", instrument=...): only that canonical form is
    accepted, so every consumer sees one shape for it."""
    graph = PhysicalGraph(chain=(SibNode("sib_w", None, nested=(_instrument("reg"),)),))
    with pytest.raises(ICLModelError, match=r"sib_w.*'reg'.*instrument="):
        validate_physical_graph(graph)


def test_validate_physical_graph_rejects_an_arm_whose_nested_chain_is_one_always_on_instrument():
    mux = ScanMuxNode("mux_a", select_width=2, arms=(
        ScanArm(values=(1,), nested=(_instrument("reg"),)),
        _leaf_arm(2, "b"),
    ))
    with pytest.raises(ICLModelError, match=r"mux_a.*arm 0.*instrument="):
        validate_physical_graph(PhysicalGraph(chain=(mux,)))


def test_iter_instruments_walks_tdi_side_first_and_depth_first():
    """Per slot in chain order; a hierarchy SIB's nested chain before the next slot; a mux's
    arms in declaration order, each arm's nested chain before the next arm."""
    graph = PhysicalGraph(chain=(
        SibNode("sib_a", _instrument("a")),
        SibNode("sib_h", None, nested=(
            SibNode("sib_b", _instrument("b")),
            SibNode("sib_h2", None, nested=(SibNode("sib_c", _instrument("c")),)),
            SibNode("sib_d", _instrument("d")),
        )),
        ScanMuxNode("mux_m", select_width=2, arms=(
            ScanArm(values=(2,), nested=(SibNode("sib_e", _instrument("e")),)),
            _leaf_arm(1, "f"),
        )),
        SibNode("sib_g", _instrument("g")),
    ))
    assert [ins.name for ins in iter_instruments(graph.chain)] == list("abcdefg")


def test_iter_instruments_yields_always_on_slots_where_they_sit():
    chain = (
        _instrument("top_aon"),
        SibNode("sib_h", None, nested=(
            _instrument("series_1"),
            _instrument("series_2"),
            SibNode("sib_x", _instrument("x")),
        )),
        ScanMuxNode("mux_m", select_width=2, arms=(
            ScanArm(values=(1,), nested=(_instrument("arm_aon"), SibNode("sib_y", _instrument("y")))),
            _leaf_arm(2, "z"),
        )),
        _instrument("tail_aon"),
    )
    assert [ins.name for ins in iter_instruments(chain)] == [
        "top_aon", "series_1", "series_2", "x", "arm_aon", "y", "z", "tail_aon",
    ]


def _reg(name: str, address: int, width: int = 8) -> OneHotDataRegister:
    return OneHotDataRegister(name=name, address=address, width=width)


def _group(*registers, address_width=2, data_width=8, writable=True, readable=True) -> OneHotDataGroup:
    return OneHotDataGroup(
        "REGFILE", address_width=address_width, data_width=data_width,
        registers=registers, writable=writable, readable=readable,
    )


def test_validate_one_hot_data_group_accepts_a_minimal_group():
    validate_one_hot_data_group(_group(_reg("REG0", 0)))  # must not raise


def test_validate_one_hot_data_group_accepts_mixed_register_widths():
    """Deliberately NOT rejected -- confirmed real: the vendored checker accepts a register
    narrower than the shared bus (multi-arm ScanMux plan's own OneHotDataGroup Phase 0,
    sub-step 5)."""
    group = _group(_reg("REG0", 0, width=8), _reg("REG1", 1, width=4))
    validate_one_hot_data_group(group)  # must not raise


def test_validate_one_hot_data_group_accepts_write_only_and_read_only_groups():
    """Group-level writable/readable, independent of each other -- confirmed real (Phase 0
    sub-step 6: a write-only module makes every register writable and none readable, and
    vice versa)."""
    validate_one_hot_data_group(_group(_reg("REG0", 0), writable=True, readable=False))
    validate_one_hot_data_group(_group(_reg("REG0", 0), writable=False, readable=True))


def test_validate_one_hot_data_group_rejects_zero_registers():
    with pytest.raises(OneHotDataGroupError, match="no registers"):
        validate_one_hot_data_group(_group())


def test_validate_one_hot_data_group_rejects_a_duplicate_register_name():
    group = _group(_reg("REG0", 0), _reg("REG0", 1))
    with pytest.raises(OneHotDataGroupError, match="REG0"):
        validate_one_hot_data_group(group)


def test_validate_one_hot_data_group_rejects_two_registers_sharing_an_address():
    """A real safety net this project adds on top of the vendored checker, not redundant --
    confirmed the real checker has no cross-register address-uniqueness check at all (Phase 0
    sub-step 7)."""
    group = _group(_reg("REG0", 0), _reg("REG1", 0))
    with pytest.raises(OneHotDataGroupError, match="address 0"):
        validate_one_hot_data_group(group)


def test_validate_one_hot_data_group_rejects_an_out_of_range_address():
    group = _group(_reg("REG0", 2), address_width=1)
    with pytest.raises(OneHotDataGroupError, match="outside the range"):
        validate_one_hot_data_group(group)


def test_validate_one_hot_data_group_rejects_a_register_wider_than_the_group():
    group = _group(_reg("REG0", 0, width=8), data_width=4)
    with pytest.raises(OneHotDataGroupError, match="wider than"):
        validate_one_hot_data_group(group)


def test_validate_one_hot_data_group_rejects_a_group_that_is_neither_writable_nor_readable():
    group = _group(_reg("REG0", 0), writable=False, readable=False)
    with pytest.raises(OneHotDataGroupError, match="neither writable nor readable"):
        validate_one_hot_data_group(group)


def test_validate_one_hot_data_group_rejects_write_signal_bits_on_a_read_only_group():
    """A real, confirmed correction to this project's own first-draft design: writable/
    readable are group-level, not per-register (see OneHotDataRegister's own docstring) -- a
    register carrying write_signal_bits in a group that isn't writable is inconsistent data,
    since no real WriteEnPort/DataInPort would exist for it to bind to."""
    reg = OneHotDataRegister("REG0", address=0, width=8, write_signal_bits=(SignalBinding("x"),) * 8)
    group = _group(reg, writable=False, readable=True)
    with pytest.raises(OneHotDataGroupError, match="write_signal_bits"):
        validate_one_hot_data_group(group)


def test_validate_one_hot_data_group_rejects_read_signal_bits_on_a_write_only_group():
    reg = OneHotDataRegister("REG0", address=0, width=8, read_signal_bits=(SignalBinding("y"),) * 8)
    group = _group(reg, writable=True, readable=False)
    with pytest.raises(OneHotDataGroupError, match="read_signal_bits"):
        validate_one_hot_data_group(group)
