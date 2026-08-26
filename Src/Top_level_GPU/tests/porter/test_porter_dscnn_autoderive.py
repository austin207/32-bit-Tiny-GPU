import glob
import os

import numpy as np
import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge

import sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from common import init_bus, launch_kernel, set_params
from memory_models import program_memory_model, data_memory_model
from dscnn_reference import load_model, _build_all_layers, run_dscnn_host, tensor_quant, _SOFTMAX
from dscnn_features import load_and_extract, quantize_to_int8

try:
    from .build_dscnn_onnx import build_dscnn_onnx_model
    from .onnx_ir import load_graph
    from .op_inventory import inventory
    from .launch_plan import derive_layers_from_graph, iter_dscnn_launch_plan, append_softmax_step
    from .layout_alloc import read_plane, AddrAlloc
except ImportError:
    from build_dscnn_onnx import build_dscnn_onnx_model
    from onnx_ir import load_graph
    from op_inventory import inventory
    from launch_plan import derive_layers_from_graph, iter_dscnn_launch_plan, append_softmax_step
    from layout_alloc import read_plane, AddrAlloc


def load_hex_file(path):
    instructions = {}
    with open(path) as f:
        for i, line in enumerate(f):
            line = line.strip()
            if line:
                instructions[i] = int(line, 16)
    return instructions


BUILD_HEX = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../../assembler/builds/hex"))
RAW_DATA_DIR = (
    "/mnt/c/Users/austi/OneDrive/Desktop/Project/Personal/"
    "voice-fan-controller/training/data/raw"
)
CHAIN_TIMEOUT_CYCLES = 3_000_000


@cocotb.test()
async def test_porter_dscnn_autoderive(dut):
    """
    Part 1c Phase 2 capstone: the porter auto-derives DS-CNN's ENTIRE
    kernel-launch pipeline (parameter derivation, memory layout, launch
    sequence) from a genuine ONNX graph (real QLinearConv/QLinearMatMul
    nodes, real extracted weights -- build_dscnn_onnx.py) instead of
    dscnn_reference.py's hand-written `_LAYER_TABLE` + test_dscnn_chain.py's
    hand-written launch sequence. Runs on real RTL, same real WAV file
    test_dscnn_chain.py uses.

    Two independently-built pipelines must agree bit-for-bit:
      1. This test's porter-derived RTL output.
      2. test_dscnn_chain.py's hand-written RTL output (a separate test,
         can't literally run two DUTs in one cocotb test -- instead both
         are asserted equal to the SAME independent host-golden
         run_dscnn_host() computation on the same input; since
         test_dscnn_chain.py already asserts rtl_out==host_out for its
         own pipeline, this test asserting porter_rtl_out==host_out too
         is transitively "both pipelines agree bit-for-bit").

    op_inventory confirms every real compute op in the graph is supported
    before deriving anything (the one expected non-match, Reshape, is a
    free relabel handled at launch-plan time, not a kernel -- same
    documented exception as test_op_inventory.py).
    """
    onnx_model, model, sg = build_dscnn_onnx_model()

    import onnx
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".onnx", delete=False) as f:
        onnx_path = f.name
    onnx.save(onnx_model, onnx_path)
    graph = load_graph(onnx_path)
    os.unlink(onnx_path)

    reports = inventory(graph)
    unsupported = [r for r in reports if not r.supported and r.op_type != "Reshape"]
    assert unsupported == [], f"porter op_inventory found unsupported compute ops: {unsupported}"

    layers = derive_layers_from_graph(graph)

    in_scale, in_zp = tensor_quant(sg, 0)
    wav_candidates = sorted(glob.glob(os.path.join(RAW_DATA_DIR, "power_on", "*.wav")))
    assert wav_candidates, f"no WAV files found under {RAW_DATA_DIR}/power_on"
    wav_path = wav_candidates[0]

    spec_db = load_and_extract(wav_path)
    features_int8 = quantize_to_int8(spec_db, in_scale[0], in_zp[0]).flatten().tolist()

    # Independent ground truth: dscnn_reference's OWN hand-derived layers
    # (from _LAYER_TABLE, NOT the porter's graph-derived `layers` above) --
    # keeps this comparison meaningful rather than circular.
    ref_model, ref_sg = load_model()
    ref_layers = _build_all_layers(ref_model, ref_sg)
    host_out = run_dscnn_host(ref_model, ref_sg, features_int8, layers=ref_layers)
    host_argmax = host_out.index(max(host_out))

    init_bus(dut)
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    await RisingEdge(dut.clk)

    hex_cache = {}

    def hexfile(name):
        if name not in hex_cache:
            hex_cache[name] = load_hex_file(os.path.join(BUILD_HEX, name + ".hex"))
        return hex_cache[name]

    data_memory, alloc = {}, AddrAlloc()
    instructions_ref = [hexfile("dscnn_stem_conv")]
    cocotb.start_soon(program_memory_model(dut, instructions_ref))
    cocotb.start_soon(data_memory_model(dut, data_memory))

    # IMPORTANT: a plain `for` loop over the generator, NOT
    # list(iter_dscnn_launch_plan(...)) -- each step's real RTL launch
    # must complete (the `await launch_kernel` below) BEFORE the generator
    # resumes to build the NEXT step's host-side repadding, or depthwise
    # stages would read back zeros instead of the previous stage's real
    # output. See launch_plan.py's module docstring for the bug this fixes.
    cycles = {}
    fc_out_base = None
    for step in iter_dscnn_launch_plan(layers, features_int8, data_memory, alloc):
        set_params(data_memory, *step.params)
        cyc = await launch_kernel(
            dut, instructions_ref, hexfile(step.kernel_name),
            num_blocks=step.num_blocks, blockDim=step.blockDim,
            timeout_cycles=CHAIN_TIMEOUT_CYCLES,
        )
        assert cyc is not None, f"TIMEOUT: {step.label} ({step.kernel_name})"
        cycles[step.label] = cyc
        if step.label == "fc":
            fc_out_base = step.params[1]

    sm_in_scale, _ = tensor_quant(sg, _SOFTMAX["in"])
    _, sm_out_zp = tensor_quant(sg, _SOFTMAX["out"])
    N = layers["fc"]["Cout"]
    softmax_step, softmax_out_base = append_softmax_step(
        data_memory, alloc, fc_out_base, sm_in_scale[0], sm_out_zp[0], N,
    )
    set_params(data_memory, *softmax_step.params)
    cyc = await launch_kernel(
        dut, instructions_ref, hexfile(softmax_step.kernel_name),
        num_blocks=softmax_step.num_blocks, blockDim=softmax_step.blockDim,
        timeout_cycles=CHAIN_TIMEOUT_CYCLES,
    )
    assert cyc is not None, "TIMEOUT: softmax"
    cycles["softmax"] = cyc

    rtl_out = read_plane(data_memory, softmax_out_base, N)

    cocotb.log.info(
        f"porter_dscnn_autoderive: wav={os.path.basename(wav_path)} "
        f"rtl_out={rtl_out} host_out={host_out} total_cycles={sum(cycles.values())}"
    )

    assert rtl_out == host_out, (
        f"Porter-derived RTL vs independent host-golden MISMATCH: "
        f"rtl={rtl_out}, host={host_out}"
    )

    cocotb.log.info(
        "porter_dscnn_autoderive PASSED: graph-auto-derived launch plan, "
        "bit-exact vs independent host golden -- same target test_dscnn_chain.py's "
        "hand-written pipeline is independently held to, so both pipelines "
        "agree bit-for-bit"
    )
