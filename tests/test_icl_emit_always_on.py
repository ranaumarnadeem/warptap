"""Always-on scan registers in the ICL ``to_icl`` writes.

An always-on instrument is an :class:`~warptap.icl_model.InstrumentNode` placed directly in a
chain, with no SIB: it is on the scan path whenever its enclosing segment is. ``to_icl`` writes it
as one ``Instance warptap_instr_<name> Of warptap_instr_<name>`` in its chain where it sits, its
``SI`` bound to the previous slot's ``SO`` (or the enclosing SIB's or mux's ``toSI``, or ``tdi``)
and its ``SO`` taken by the next slot's ``SI``, the enclosing ``fromSO``/``fromArmK``, or ``tdo``.
Under an AccessLink a top-level one is listed by its bare instance name, and its instance, with
nothing left to bind, has an empty body.
"""

from __future__ import annotations

import pytest

from warptap.icl_emit import (
    INSTRUMENT_MODULE_PREFIX,
    SCAN_MUX_MODULE_PREFIX,
    IclEmitError,
    render_instrument_module,
    to_icl,
)
from warptap.icl_model import (
    InstrumentDirection,
    InstrumentNode,
    ModuleInstance,
    PhysicalGraph,
    ScanArm,
    ScanMuxNode,
    SibNode,
    SignalBinding,
    iter_instruments,
    validate_physical_graph,
)
from warptap.sib_plan import HierarchySpec, InstrumentSpec, build_sib_plan
from warptap.tap_ports import TDO


def _read(name, width=1):
    return InstrumentNode(name=name, width=width, capture_value=0)


def _write(name, width=1):
    return InstrumentNode(
        name=name,
        width=width,
        capture_value=0,
        direction=InstrumentDirection.WRITE,
        signal_bits=tuple(SignalBinding(f"{name}_out", k) for k in range(width)),
    )


def _gated(instrument):
    return SibNode(sib_name=f"sib_{instrument.name}", instrument=instrument)


_CHAINS = {
    # At the top level: first, between two SIBs, last, and a chain of nothing else.
    "top_head": (_read("head", 2), _gated(_write("x"))),
    "top_middle": (_gated(_read("first")), _write("middle", 2), _gated(_read("last"))),
    "top_tail": (_gated(_read("first")), _write("tail", 3)),
    "top_all": (_read("a"), _write("b", 2), _read("c", 3)),
    # Three in series behind one SIB, with a top-level SIB after that SIB.
    "sib_series": (
        SibNode("sib_gate", None, (_read("s0", 2), _write("s1"), _read("s2"))),
        _gated(_read("after")),
    ),
    # Beside a SIB in a SIB's segment, before and after it.
    "sib_beside": (
        SibNode("sib_outer", None, (_write("pre"), _gated(_read("inner", 2)), _read("post"))),
    ),
    # In a mux arm's nested chain, beside a SIB; one more at the top level after the mux.
    "mux_arm": (
        ScanMuxNode(
            "mux_m",
            2,
            (
                ScanArm((1,), nested=(_read("arm_a", 2), _gated(_read("q")), _write("arm_b"))),
                ScanArm((2,), instrument=_read("other")),
            ),
        ),
        _write("after"),
    ),
}


def _case(chain):
    def build():
        graph = PhysicalGraph(chain=chain)
        validate_physical_graph(graph)
        children = tuple(ModuleInstance(name=i.name) for i in iter_instruments(chain))
        return graph, ModuleInstance(name="chip", children=children)

    return build


CASES = {name: _case(chain) for name, chain in _CHAINS.items()}
"""Shapes with always-on registers, each ``() -> (graph, root)`` like
``test_icl_emit_golden.CASES``. The AccessLink syntax and shape tests use them too."""

ENTRIES = {
    "top_head": ["warptap_instr_head", "warptap_sib_x.client"],
    "top_middle": ["warptap_sib_first.client", "warptap_instr_middle", "warptap_sib_last.client"],
    "top_tail": ["warptap_sib_first.client", "warptap_instr_tail"],
    "top_all": ["warptap_instr_a", "warptap_instr_b", "warptap_instr_c"],
    "sib_series": ["warptap_sib_gate.client", "warptap_sib_after.client"],
    "sib_beside": ["warptap_sib_outer.client"],
    "mux_arm": ["warptap_scan_mux_mux_m.client", "warptap_instr_after"],
}
"""Case -> the AccessLink's ``ScanInterface`` list, TDI side first: a SIB or a mux by its
``client`` interface, an always-on instrument by its bare instance name."""

# Case -> (tdo's Source, the top module's Instance statements) in the explicit-chain form.
_EXPLICIT = {
    "top_head": ("warptap_sib_x.SO", [
        "Instance warptap_instr_head Of warptap_instr_head { InputPort SI = tdi; }",
        "Instance warptap_sib_x Of warptap_sib { InputPort SI = warptap_instr_head.SO; InputPort fromSO = warptap_instr_x.SO; }",
        "Instance warptap_instr_x Of warptap_instr_x { InputPort SI = warptap_sib_x.toSI; }",
    ]),
    "top_middle": ("warptap_sib_last.SO", [
        "Instance warptap_sib_first Of warptap_sib { InputPort SI = tdi; InputPort fromSO = warptap_instr_first.SO; }",
        "Instance warptap_instr_first Of warptap_instr_first { InputPort SI = warptap_sib_first.toSI; }",
        "Instance warptap_instr_middle Of warptap_instr_middle { InputPort SI = warptap_sib_first.SO; }",
        "Instance warptap_sib_last Of warptap_sib { InputPort SI = warptap_instr_middle.SO; InputPort fromSO = warptap_instr_last.SO; }",
        "Instance warptap_instr_last Of warptap_instr_last { InputPort SI = warptap_sib_last.toSI; }",
    ]),
    "top_tail": ("warptap_instr_tail.SO", [
        "Instance warptap_sib_first Of warptap_sib { InputPort SI = tdi; InputPort fromSO = warptap_instr_first.SO; }",
        "Instance warptap_instr_first Of warptap_instr_first { InputPort SI = warptap_sib_first.toSI; }",
        "Instance warptap_instr_tail Of warptap_instr_tail { InputPort SI = warptap_sib_first.SO; }",
    ]),
    "top_all": ("warptap_instr_c.SO", [
        "Instance warptap_instr_a Of warptap_instr_a { InputPort SI = tdi; }",
        "Instance warptap_instr_b Of warptap_instr_b { InputPort SI = warptap_instr_a.SO; }",
        "Instance warptap_instr_c Of warptap_instr_c { InputPort SI = warptap_instr_b.SO; }",
    ]),
    "sib_series": ("warptap_sib_after.SO", [
        "Instance warptap_sib_gate Of warptap_sib { InputPort SI = tdi; InputPort fromSO = warptap_instr_s2.SO; }",
        "Instance warptap_instr_s0 Of warptap_instr_s0 { InputPort SI = warptap_sib_gate.toSI; }",
        "Instance warptap_instr_s1 Of warptap_instr_s1 { InputPort SI = warptap_instr_s0.SO; }",
        "Instance warptap_instr_s2 Of warptap_instr_s2 { InputPort SI = warptap_instr_s1.SO; }",
        "Instance warptap_sib_after Of warptap_sib { InputPort SI = warptap_sib_gate.SO; InputPort fromSO = warptap_instr_after.SO; }",
        "Instance warptap_instr_after Of warptap_instr_after { InputPort SI = warptap_sib_after.toSI; }",
    ]),
    "sib_beside": ("warptap_sib_outer.SO", [
        "Instance warptap_sib_outer Of warptap_sib { InputPort SI = tdi; InputPort fromSO = warptap_instr_post.SO; }",
        "Instance warptap_instr_pre Of warptap_instr_pre { InputPort SI = warptap_sib_outer.toSI; }",
        "Instance warptap_sib_inner Of warptap_sib { InputPort SI = warptap_instr_pre.SO; InputPort fromSO = warptap_instr_inner.SO; }",
        "Instance warptap_instr_inner Of warptap_instr_inner { InputPort SI = warptap_sib_inner.toSI; }",
        "Instance warptap_instr_post Of warptap_instr_post { InputPort SI = warptap_sib_inner.SO; }",
    ]),
    "mux_arm": ("warptap_instr_after.SO", [
        "Instance warptap_scan_mux_mux_m Of warptap_scan_mux_mux_m { InputPort SI = tdi; InputPort fromArm0 = warptap_instr_arm_b.SO; InputPort fromArm1 = warptap_instr_other.SO; }",
        "Instance warptap_instr_arm_a Of warptap_instr_arm_a { InputPort SI = warptap_scan_mux_mux_m.toSI; }",
        "Instance warptap_sib_q Of warptap_sib { InputPort SI = warptap_instr_arm_a.SO; InputPort fromSO = warptap_instr_q.SO; }",
        "Instance warptap_instr_q Of warptap_instr_q { InputPort SI = warptap_sib_q.toSI; }",
        "Instance warptap_instr_arm_b Of warptap_instr_arm_b { InputPort SI = warptap_sib_q.SO; }",
        "Instance warptap_instr_other Of warptap_instr_other { InputPort SI = warptap_scan_mux_mux_m.toSI; }",
        "Instance warptap_instr_after Of warptap_instr_after { InputPort SI = warptap_scan_mux_mux_m.SO; }",
    ]),
}


def _top(text: str, top: str = "chip") -> str:
    return text[text.index(f"Module {top} {{"):]


def _instance_lines(text: str, top: str = "chip") -> list[str]:
    lines = (line.strip() for line in _top(text, top).splitlines())
    return [line for line in lines if line.startswith("Instance ")]


def _access_link_list(entries) -> str:
    return (
        "IJTAG_ACCESS { ScanInterface {\n"
        + "".join(f"            {entry};\n" for entry in entries)
        + "        } }"
    )


@pytest.mark.parametrize("case", sorted(CASES))
def test_the_explicit_form_threads_each_always_on_instance_where_it_sits(case):
    graph, root = CASES[case]()
    text = to_icl(graph, root, include_access_link=False)
    tdo_source, instances = _EXPLICIT[case]
    assert _instance_lines(text) == instances
    assert f"    ScanOutPort {TDO} {{ Source {tdo_source}; }}\n" in _top(text)


@pytest.mark.parametrize("case", sorted(CASES))
def test_the_access_link_lists_a_top_level_always_on_instance_by_its_bare_name(case):
    graph, root = CASES[case]()
    assert _access_link_list(ENTRIES[case]) in to_icl(graph, root)


def test_under_an_access_link_a_top_level_always_on_instance_has_an_empty_body():
    graph, root = CASES["top_all"]()
    assert _instance_lines(to_icl(graph, root)) == [
        "Instance warptap_instr_a Of warptap_instr_a { }",
        "Instance warptap_instr_b Of warptap_instr_b { }",
        "Instance warptap_instr_c Of warptap_instr_c { }",
    ]


def test_under_an_access_link_an_always_on_instance_in_an_arm_keeps_its_scan_in():
    graph, root = CASES["mux_arm"]()
    assert _instance_lines(to_icl(graph, root)) == [
        "Instance warptap_scan_mux_mux_m Of warptap_scan_mux_mux_m { InputPort fromArm0 = warptap_instr_arm_b.SO; InputPort fromArm1 = warptap_instr_other.SO; }",
        "Instance warptap_instr_arm_a Of warptap_instr_arm_a { InputPort SI = warptap_scan_mux_mux_m.toSI; }",
        "Instance warptap_sib_q Of warptap_sib { InputPort SI = warptap_instr_arm_a.SO; InputPort fromSO = warptap_instr_q.SO; }",
        "Instance warptap_instr_q Of warptap_instr_q { InputPort SI = warptap_sib_q.toSI; }",
        "Instance warptap_instr_arm_b Of warptap_instr_arm_b { InputPort SI = warptap_sib_q.SO; }",
        "Instance warptap_instr_other Of warptap_instr_other { InputPort SI = warptap_scan_mux_mux_m.toSI; }",
        "Instance warptap_instr_after Of warptap_instr_after { }",
    ]


@pytest.mark.parametrize("include_access_link", [False, True])
@pytest.mark.parametrize("case", sorted(CASES))
def test_each_instrument_module_is_written_once_as_it_is_for_a_gated_one(
    case, include_access_link
):
    graph, root = CASES[case]()
    text = to_icl(graph, root, include_access_link=include_access_link)
    for instrument in iter_instruments(graph.chain):
        assert text.count(f"Module {INSTRUMENT_MODULE_PREFIX}{instrument.name} {{") == 1
        assert render_instrument_module(instrument) in text
    for slot in graph.chain:
        if isinstance(slot, ScanMuxNode):
            assert text.count(f"Module {SCAN_MUX_MODULE_PREFIX}{slot.mux_name} {{") == 1


def _arm_chain(*nested):
    arms = (ScanArm((0,), nested=nested), ScanArm((1,), instrument=_read("other")))
    return (ScanMuxNode("mux_m", 1, arms),)


@pytest.mark.parametrize(
    "chain",
    [
        (_read("empty", 0),),
        (SibNode("sib_gate", None, (_read("ok"), _read("empty", 0))),),
        _arm_chain(_read("ok"), _read("empty", 0)),
    ],
    ids=["top_level", "in_a_sib", "in_an_arm"],
)
def test_a_zero_width_always_on_instrument_raises_a_named_error(chain):
    with pytest.raises(IclEmitError, match="always-on instrument 'empty' has width 0"):
        to_icl(PhysicalGraph(chain=chain), ModuleInstance(name="chip"), include_access_link=False)


def test_an_always_on_write_instrument_with_no_signal_bits_raises_a_named_error():
    bare = InstrumentNode(name="w", width=1, capture_value=0, direction=InstrumentDirection.WRITE)
    with pytest.raises(IclEmitError, match="signal_bits"):
        to_icl(PhysicalGraph(chain=(bare,)), ModuleInstance(name="chip"))


def test_always_on_specs_from_build_sib_plan_sit_where_they_are_listed():
    def write(name, port):
        return InstrumentSpec(
            name, width=1, capture_value=0, direction=InstrumentDirection.WRITE,
            signal_bits=(SignalBinding(port),), always_on=True,
        )

    specs = [
        InstrumentSpec("status", width=2, capture_value=0, always_on=True),
        HierarchySpec(
            "bank", children=(write("cfg", "cfg_en"), InstrumentSpec("deep", width=1, capture_value=1))
        ),
        write("mode", "mode_sel"),
    ]
    graph, root = build_sib_plan(specs, top_name="chip")
    explicit = to_icl(graph, root, include_access_link=False)
    assert _instance_lines(explicit) == [
        "Instance warptap_instr_status Of warptap_instr_status { InputPort SI = tdi; }",
        "Instance warptap_sib_bank Of warptap_sib { InputPort SI = warptap_instr_status.SO; InputPort fromSO = warptap_sib_deep.SO; }",
        "Instance warptap_instr_cfg Of warptap_instr_cfg { InputPort SI = warptap_sib_bank.toSI; }",
        "Instance warptap_sib_deep Of warptap_sib { InputPort SI = warptap_instr_cfg.SO; InputPort fromSO = warptap_instr_deep.SO; }",
        "Instance warptap_instr_deep Of warptap_instr_deep { InputPort SI = warptap_sib_deep.toSI; }",
        "Instance warptap_instr_mode Of warptap_instr_mode { InputPort SI = warptap_sib_bank.SO; }",
    ]
    assert f"    ScanOutPort {TDO} {{ Source warptap_instr_mode.SO; }}\n" in _top(explicit)
    linked = to_icl(graph, root)
    entries = ["warptap_instr_status", "warptap_sib_bank.client", "warptap_instr_mode"]
    assert _access_link_list(entries) in linked
