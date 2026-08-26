"""
RTL-free unit tests for op_inventory.py (Part 1c, Phase 0, step 4 -- the
smallest useful slice of the whole porter). Runnable both ways:
    pytest test_op_inventory.py
    python3 test_op_inventory.py
"""

import os
import tempfile

import numpy as np
import onnx
from onnx import TensorProto, helper, numpy_helper

try:
    from .onnx_ir import load_graph
    from .op_inventory import inventory, summarize
except ImportError:
    from onnx_ir import load_graph
    from op_inventory import inventory, summarize


def _save_and_load(model):
    with tempfile.NamedTemporaryFile(suffix=".onnx", delete=False) as f:
        path = f.name
    try:
        onnx.save(model, path)
        return load_graph(path)
    finally:
        os.unlink(path)


def _const(name, arr):
    return numpy_helper.from_array(np.asarray(arr), name=name)


def _make_dscnn_shaped_model():
    """Mirrors the real DS-CNN op sequence structurally: stem Conv
    (Cin=1, 5x3) -> 4x[depthwise 3x3, pointwise 1x1] -> GlobalMaxPool ->
    Gemm (single-row dense) -> Softmax. Every op/attr chosen to match
    kernel_catalog.py's real matching predicates, not just op_type names."""
    C = 16  # channel count used throughout, multiple of 4 per every
             # conv_depthwise_3x3/conv_pointwise_1x1/dense_single_row's
             # real requirement

    x = helper.make_tensor_value_info("x", TensorProto.FLOAT, [1, 1, 16, 16])
    y = helper.make_tensor_value_info("y", TensorProto.FLOAT, [1, C])

    inits = []
    nodes = []

    # Stem: Conv, Cin=1, kernel_shape=[5,3], group=1.
    inits.append(_const("stem_w", np.zeros((C, 1, 5, 3), dtype=np.float32)))
    inits.append(_const("stem_b", np.zeros((C,), dtype=np.float32)))
    nodes.append(helper.make_node(
        "Conv", ["x", "stem_w", "stem_b"], ["stem_out"],
        kernel_shape=[5, 3], group=1, strides=[2, 2], name="stem",
    ))

    prev = "stem_out"
    for i in range(4):
        dw_w_name = f"dw{i}_w"
        dw_out = f"dw{i}_out"
        pw_w_name = f"pw{i}_w"
        pw_b_name = f"pw{i}_b"
        pw_out = f"pw{i}_out"

        # Depthwise: Conv, group == Cin == C, kernel_shape=[3,3].
        inits.append(_const(dw_w_name, np.zeros((C, 1, 3, 3), dtype=np.float32)))
        nodes.append(helper.make_node(
            "Conv", [prev, dw_w_name], [dw_out],
            kernel_shape=[3, 3], group=C, strides=[1, 1], name=f"dw{i}",
        ))

        # Pointwise: Conv, kernel_shape=[1,1], group=1, Cin%4==0.
        inits.append(_const(pw_w_name, np.zeros((C, C, 1, 1), dtype=np.float32)))
        inits.append(_const(pw_b_name, np.zeros((C,), dtype=np.float32)))
        nodes.append(helper.make_node(
            "Conv", [dw_out, pw_w_name, pw_b_name], [pw_out],
            kernel_shape=[1, 1], group=1, strides=[1, 1], name=f"pw{i}",
        ))
        prev = pw_out

    nodes.append(helper.make_node("GlobalMaxPool", [prev], ["pool_out"], name="pool"))

    # Gemm: single output row (M=1), Cin%4==0.
    inits.append(_const("fc_w", np.zeros((C, C), dtype=np.float32)))
    inits.append(_const("fc_b", np.zeros((C,), dtype=np.float32)))
    inits.append(_const("pool_flat_shape", np.array([1, C], dtype=np.int64)))
    nodes.append(helper.make_node("Reshape", ["pool_out", "pool_flat_shape"], ["pool_flat"], name="flatten"))
    nodes.append(helper.make_node("Gemm", ["pool_flat", "fc_w", "fc_b"], ["fc_out"], name="fc"))

    nodes.append(helper.make_node("Softmax", ["fc_out"], ["y"], name="softmax"))

    graph = helper.make_graph(nodes, "dscnn_shaped", [x], [y], initializer=inits)
    return helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)])


def test_dscnn_shaped_graph_all_compute_ops_supported():
    """Every real COMPUTE op in a DS-CNN-shaped graph has a matching
    kernel template. The one expected exception is the Reshape that
    flattens GlobalMaxPool's [1,C,1,1] output for Gemm -- by design not a
    kernel-catalog entry (Part 1c's plan: free relabeling is a layout-plan-
    time decision, not a compute kernel launch); covered separately by
    test_reshape_is_unsupported_but_reported_clearly below, not silently
    ignored here."""
    ir = _save_and_load(_make_dscnn_shaped_model())
    reports = inventory(ir)
    unsupported = [r for r in reports if not r.supported and r.op_type != "Reshape"]
    assert unsupported == [], f"unexpected unsupported nodes: {unsupported}"
    summary = summarize(reports)
    assert summary["total"] == 1 + 4 * 2 + 1 + 1 + 1 + 1  # stem + 4*(dw+pw) + pool + reshape + fc + softmax
    assert summary["unsupported"] == 1  # exactly the one expected Reshape


def test_stem_and_depthwise_and_pointwise_classified_distinctly():
    ir = _save_and_load(_make_dscnn_shaped_model())
    reports = {r.node_name: r for r in inventory(ir)}
    assert reports["stem"].matched_keys == ["conv_full_cin1_5x3"]
    assert reports["dw0"].matched_keys == ["conv_depthwise_3x3"]
    assert reports["pw0"].matched_keys == ["conv_pointwise_1x1"]
    assert reports["fc"].matched_keys == ["dense_single_row"]
    assert reports["softmax"].matched_keys == ["softmax_general_n"]


def test_reshape_is_unsupported_but_reported_clearly():
    """Reshape has no kernel template at all in the v0 catalog (the porter
    plan treats free relabeling as a launch-plan-time optimization, not a
    kernel -- Phase 1's layout_alloc.py's job, not kernel_catalog.py's).
    Confirms the "no template exists for this op_type at all" message path,
    distinct from the "shape doesn't match" message path."""
    ir = _save_and_load(_make_dscnn_shaped_model())
    reports = {r.node_name: r for r in inventory(ir)}
    assert reports["flatten"].supported is False
    assert "no kernel template exists for op_type='Reshape'" in reports["flatten"].reason


def _make_lstm_model():
    x = helper.make_tensor_value_info("x", TensorProto.FLOAT, [1, 1, 4])
    y = helper.make_tensor_value_info("y", TensorProto.FLOAT, [1, 1, 4])
    w = _const("w", np.zeros((1, 16, 4), dtype=np.float32))
    r = _const("r", np.zeros((1, 16, 4), dtype=np.float32))
    node = helper.make_node("LSTM", ["x", "w", "r"], ["y"], hidden_size=4, name="lstm0")
    graph = helper.make_graph([node], "lstm_test", [x], [y], initializer=[w, r])
    return helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)])


def test_lstm_reported_as_unsupported_with_hard_wall_reason():
    ir = _save_and_load(_make_lstm_model())
    reports = inventory(ir)
    assert len(reports) == 1
    assert reports[0].supported is False
    assert "DIV" in reports[0].reason  # the real, non-hand-wavy caveat, not a generic "unsupported"


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"  {t.__name__} OK")
    print(f"\nAll {len(tests)} op_inventory tests PASSED")
