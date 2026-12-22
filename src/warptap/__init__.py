"""warptap inserts IEEE 1149.1 (JTAG/TAP) and IEEE 1687 (IJTAG/ICL+PDL) test-access
infrastructure into a design.

This module re-exports the real entry points a caller actually needs -- everything else stays
reachable via its own module (``warptap.<module>``), this is a curated surface, not a
flattening of every internal helper. See README.md's own Usage section for an end-to-end
example using these names.
"""

from __future__ import annotations

from warptap.bsdl_emit import BsdlEmitError, to_bsdl
from warptap.bsr_insert import BsrInsertError, insert_bsr
from warptap.errors import WarptapError
from warptap.faultflow_retarget import FaultflowRetargetError, retarget_faultflow_patterns
from warptap.icl_emit import IclEmitError, render_one_hot_data_group_module, to_icl
from warptap.icl_emit_1500 import Icl1500Error, to_icl_1500, to_icl_1500_chain
from warptap.icl_import import IclImportError, import_icl, import_one_hot_data_group
from warptap.icl_import_1500 import Icl1500ImportError, import_icl_1500, import_icl_1500_file
from warptap.icl_model import (
    Alias,
    ICLAddressError,
    InstrumentDirection,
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
    resolve_dotted_address,
    validate_one_hot_data_group,
)
from warptap.netlist import Netlist
from warptap.pdl_emit import PdlEmitError, to_pdl
from warptap.pdl_import import PdlImportError, import_pdl
from warptap.pdl_1500 import Pdl1500Error, Wsp1500Interpreter, import_pdl_1500, to_pdl_1500
from warptap.pdl_interpreter import PDLError, PDLInterpreter
from warptap.pdl_verify import PDLVerifyError, ReadCheckResult, check_reads, correlate_observed
from warptap.pipeline import TestAccessSpec, insert_test_access
from warptap.sib_insert import SibInsertError, insert_sib_network
from warptap.sib_plan import HierarchySpec, InstrumentSpec, build_sib_plan
from warptap.tap_integrity import (
    TMS_RESET_LEAD_IN,
    TRST_LEAD_IN,
    IntegrityFailure,
    IntegrityProgram,
    IntegrityResult,
    IntegrityTest,
    PinColumn,
    TapConfig,
    TapIntegrityError,
    TckCycle,
    build_integrity_program,
    check_integrity,
    select_instruction,
)
from warptap.tap_ir import (
    GotoState,
    PulsePin,
    Runtest,
    SetPins,
    ShiftDR,
    ShiftIR,
    bits_from_int,
    bits_to_int,
)
from warptap.tap_ir_stapl import TapIrStaplError, to_stapl
from warptap.tap_ir_stil import TapIrStilError, to_stil
from warptap.tap_ir_svf import TapIrSvfError, to_svf
from warptap.wsp1500_model import (
    WbrCell,
    Wrapper1500,
    Wsp1500Chain,
    Wsp1500Sim,
    WspChainDesign,
    WspCycle,
)
from warptap.wsp_integrity import (
    WspIntegrityError,
    WspIntegrityProgram,
    build_wsp_integrity_program,
    check_wsp_integrity,
    replay_wsp_program,
)
from warptap.tdr_access import (
    TdrAccess,
    TdrAccessError,
    TdrSpec,
    insert_tdr_access,
    plan_tdr_access,
)
from warptap.wsp_ir import WspReset
from warptap.wsp_play import WspPlayError, WspRow, to_wsp_rows
from warptap.yosys_io import YosysError, ingest, write_verilog_from_json

__version__ = "0.0.12"

__all__ = [
    "TdrAccess",
    "TdrAccessError",
    "TdrSpec",
    "insert_tdr_access",
    "plan_tdr_access",
    "__version__",
    # errors
    "WarptapError",
    "BsrInsertError",
    "FaultflowRetargetError",
    "Icl1500Error",
    "Icl1500ImportError",
    "IclEmitError",
    "IclImportError",
    "ICLAddressError",
    "OneHotDataGroupError",
    "PdlEmitError",
    "PdlImportError",
    "PDLError",
    "PDLVerifyError",
    "Pdl1500Error",
    "SibInsertError",
    "TapIntegrityError",
    "TapIrStaplError",
    "TapIrStilError",
    "TapIrSvfError",
    "WspIntegrityError",
    "WspPlayError",
    "YosysError",
    # netlist / ingest / re-emit
    "Netlist",
    "ingest",
    "write_verilog_from_json",
    # network model
    "Alias",
    "InstrumentDirection",
    "InstrumentNode",
    "ModuleInstance",
    "PhysicalGraph",
    "ScanArm",
    "ScanMuxNode",
    "SibNode",
    "SignalBinding",
    "resolve_dotted_address",
    # insertion
    "HierarchySpec",
    "InstrumentSpec",
    "build_sib_plan",
    "insert_bsr",
    "insert_sib_network",
    "insert_test_access",
    "TestAccessSpec",
    # PDL
    "PDLInterpreter",
    "to_pdl",
    "import_pdl",
    "check_reads",
    "correlate_observed",
    "ReadCheckResult",
    # ICL
    "to_icl",
    "import_icl",
    # BSDL (TAP only)
    "BsdlEmitError",
    "to_bsdl",
    # OneHotDataGroup (ICL emit/import only -- never touches the scan chain)
    "OneHotDataGroup",
    "OneHotDataRegister",
    "validate_one_hot_data_group",
    "render_one_hot_data_group_module",
    "import_one_hot_data_group",
    # tap_ir / pattern export
    "GotoState",
    "PulsePin",
    "Runtest",
    "SetPins",
    "ShiftDR",
    "ShiftIR",
    "bits_from_int",
    "bits_to_int",
    "to_svf",
    "to_stapl",
    "to_stil",
    # TAP / network integrity patterns
    "IntegrityFailure",
    "IntegrityProgram",
    "IntegrityResult",
    "IntegrityTest",
    "PinColumn",
    "TapConfig",
    "TckCycle",
    "TMS_RESET_LEAD_IN",
    "TRST_LEAD_IN",
    "build_integrity_program",
    "check_integrity",
    "select_instruction",
    # IEEE 1500 wrapper and its serial port (ICL, PDL, scan operations, integrity program)
    "WbrCell",
    "Wrapper1500",
    "Wsp1500Chain",
    "Wsp1500Interpreter",
    "Wsp1500Sim",
    "WspChainDesign",
    "WspCycle",
    "WspIntegrityProgram",
    "WspReset",
    "WspRow",
    "build_wsp_integrity_program",
    "check_wsp_integrity",
    "import_icl_1500",
    "import_icl_1500_file",
    "import_pdl_1500",
    "replay_wsp_program",
    "to_icl_1500",
    "to_icl_1500_chain",
    "to_pdl_1500",
    "to_wsp_rows",
    # faultflow
    "retarget_faultflow_patterns",
]
