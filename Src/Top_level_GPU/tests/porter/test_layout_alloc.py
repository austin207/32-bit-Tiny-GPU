"""
RTL-free unit tests for layout_alloc.py (Part 1c, Phase 1, step 6).
Runnable both ways:
    pytest test_layout_alloc.py
    python3 test_layout_alloc.py
"""

import os
import tempfile

import numpy as np
import onnx
from onnx import TensorProto, helper, numpy_helper

try:
    from .onnx_ir import load_graph
    from .layout_alloc import AddrAlloc, check_no_overlaps, plan_graph_layout, write_array, read_plane
except ImportError:
    from onnx_ir import load_graph
    from layout_alloc import AddrAlloc, check_no_overlaps, plan_graph_layout, write_array, read_plane


def _const(name, arr):
    return numpy_helper.from_array(np.asarray(arr), name=name)


def _save_and_load(model):
    with tempfile.NamedTemporaryFile(suffix=".onnx", delete=False) as f:
        path = f.name
    try:
        onnx.save(model, path)
        return load_graph(path)
    finally:
        os.unlink(path)


def _make_synthetic_graph():
    """A small but shape-realistic graph: one pointwise conv (Cin=8,
    Cout=8) followed by one dense layer (Cin=8, Cout=4) -- exercises two
    distinct sizing rules (dot4-packed conv_pointwise_1x1 vs
    dense_single_row) with hand-checkable word counts."""
    x = helper.make_tensor_value_info("x", TensorProto.FLOAT, [1, 8, 2, 2])
    y = helper.make_tensor_value_info("y", TensorProto.FLOAT, [1, 4])

    pw_w = _const("pw_w", np.zeros((8, 8, 1, 1), dtype=np.float32))
    pw_b = _const("pw_b", np.zeros((8,), dtype=np.float32))
    fc_w = _const("fc_w", np.zeros((4, 8), dtype=np.float32))
    fc_b = _const("fc_b", np.zeros((4,), dtype=np.float32))
    flat_shape = _const("flat_shape", np.array([1, 8], dtype=np.int64))

    n_pw = helper.make_node("Conv", ["x", "pw_w", "pw_b"], ["pw_out"], kernel_shape=[1, 1], group=1, name="pw0")
    n_flat = helper.make_node("Reshape", ["pw_out", "flat_shape"], ["pw_flat"], name="flatten")
    # fc_w is [Cout,Cin]=[4,8] -- the common PyTorch-nn.Linear-export shape,
    # which requires transB=1 (B'=transpose(B) must be [K,N]=[8,4]).
    n_fc = helper.make_node("Gemm", ["pw_flat", "fc_w", "fc_b"], ["y"], transB=1, name="fc")

    graph = helper.make_graph(
        [n_pw, n_flat, n_fc], "synthetic", [x], [y],
        initializer=[pw_w, pw_b, fc_w, fc_b, flat_shape],
    )
    return helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)])


def test_addr_alloc_bump_allocator_basic():
    alloc = AddrAlloc(start=100)
    a = alloc.alloc(10)
    b = alloc.alloc(5)
    assert a == 100 and b == 110 and alloc.cursor == 115


def test_write_read_roundtrip_including_negative():
    dm = {}
    write_array(dm, 0, [1, -1, 127, -128])
    assert read_plane(dm, 0, 4) == [1, -1, 127, -128]


def test_plan_graph_layout_correct_sizes():
    ir = _save_and_load(_make_synthetic_graph())
    alloc, layouts = plan_graph_layout(ir)

    by_node = {l.node_name: l for l in layouts}
    assert set(by_node.keys()) == {"pw0", "fc"}

    pw = by_node["pw0"]
    # Cin=8,Cout=8,1x1 -> taps=8, dot4-packed -> 8*(8/4)=16 words.
    pw_w = next(b for b in pw.buffers if b.name == "w")
    assert pw_w.words == 16
    assert next(b for b in pw.buffers if b.name == "bias").words == 8
    assert next(b for b in pw.buffers if b.name == "mult").words == 8
    assert next(b for b in pw.buffers if b.name == "shift").words == 8

    fc = by_node["fc"]
    # Cin=8,Cout=4 -> dot4-packed -> 4*(8/4)=8 words.
    fc_w = next(b for b in fc.buffers if b.name == "w")
    assert fc_w.words == 8
    assert next(b for b in fc.buffers if b.name == "bias").words == 4


def test_plan_graph_layout_no_overlaps():
    ir = _save_and_load(_make_synthetic_graph())
    _, layouts = plan_graph_layout(ir)
    check_no_overlaps(layouts)  # raises AssertionError on failure


def test_plan_graph_layout_skips_reshape_silently_not_wrongly():
    """Reshape has no sizing rule (no kernel_catalog match at all) -- must
    not appear in the layout plan, and must not raise."""
    ir = _save_and_load(_make_synthetic_graph())
    _, layouts = plan_graph_layout(ir)
    assert "flatten" not in {l.node_name for l in layouts}


def test_addresses_start_past_accel_ctrl_window():
    ir = _save_and_load(_make_synthetic_graph())
    _, layouts = plan_graph_layout(ir)
    for layout in layouts:
        for name, addr in layout.addresses.items():
            assert addr >= 0x200, f"{layout.node_name}.{name} at {addr:#x} overlaps accel ctrl window"


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"  {t.__name__} OK")
    print(f"\nAll {len(tests)} layout_alloc tests PASSED")
