"""
RTL-free unit tests for onnx_ir.py (Part 1c, Phase 0, step 2). Pure
Python, no cocotb, no torch/tensorflow -- graphs are hand-authored via
onnx.helper directly, sidestepping any real-framework dependency.

Runnable both ways, matching this project's existing host-tooling
convention (see dscnn_reference.py's __main__ self-test):
    pytest test_onnx_ir.py
    python3 test_onnx_ir.py
"""

import os
import tempfile

import numpy as np
import onnx
from onnx import TensorProto, helper, numpy_helper

try:
    from .onnx_ir import load_graph, _topo_sort
except ImportError:
    from onnx_ir import load_graph, _topo_sort


def _save_and_load(model):
    with tempfile.NamedTemporaryFile(suffix=".onnx", delete=False) as f:
        path = f.name
    try:
        onnx.save(model, path)
        return load_graph(path)
    finally:
        os.unlink(path)


def _make_cnn_classifier_model():
    """Conv -> Relu -> GlobalAveragePool -> Reshape -> Gemm -> Softmax,
    a plain float graph shaped like a tiny image classifier -- exercises
    a representative op mix without needing torch/tf/a real model file."""
    x = helper.make_tensor_value_info("x", TensorProto.FLOAT, [1, 1, 8, 8])
    y = helper.make_tensor_value_info("y", TensorProto.FLOAT, [1, 4])

    w_conv = numpy_helper.from_array(np.zeros((2, 1, 3, 3), dtype=np.float32), name="w_conv")
    b_conv = numpy_helper.from_array(np.zeros((2,), dtype=np.float32), name="b_conv")
    w_gemm = numpy_helper.from_array(np.zeros((2, 4), dtype=np.float32), name="w_gemm")
    b_gemm = numpy_helper.from_array(np.zeros((4,), dtype=np.float32), name="b_gemm")
    reshape_shape = numpy_helper.from_array(np.array([1, 2], dtype=np.int64), name="reshape_shape")

    n_conv = helper.make_node("Conv", ["x", "w_conv", "b_conv"], ["conv_out"], pads=[1, 1, 1, 1])
    n_relu = helper.make_node("Relu", ["conv_out"], ["relu_out"])
    n_pool = helper.make_node("GlobalAveragePool", ["relu_out"], ["pool_out"])
    n_reshape = helper.make_node("Reshape", ["pool_out", "reshape_shape"], ["flat_out"])
    n_gemm = helper.make_node("Gemm", ["flat_out", "w_gemm", "b_gemm"], ["gemm_out"])
    n_softmax = helper.make_node("Softmax", ["gemm_out"], ["y"])

    graph = helper.make_graph(
        [n_conv, n_relu, n_pool, n_reshape, n_gemm, n_softmax],
        "tiny_cnn",
        [x],
        [y],
        initializer=[w_conv, b_conv, w_gemm, b_gemm, reshape_shape],
    )
    return helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)])


def _make_qlinearconv_model():
    """Minimal QLinearConv node -- exercises the QOperator scale/zero-point
    resolution path (opportunistic, per onnx_ir.py's module docstring)."""
    x = helper.make_tensor_value_info("x", TensorProto.INT8, [1, 1, 4, 4])
    y = helper.make_tensor_value_info("y", TensorProto.INT8, [1, 1, 4, 4])

    inits = [
        numpy_helper.from_array(np.float32(0.5), name="x_scale"),
        numpy_helper.from_array(np.int8(0), name="x_zp"),
        numpy_helper.from_array(np.zeros((1, 1, 1, 1), dtype=np.int8), name="w"),
        numpy_helper.from_array(np.float32(0.25), name="w_scale"),
        numpy_helper.from_array(np.int8(0), name="w_zp"),
        numpy_helper.from_array(np.float32(1.0), name="y_scale"),
        numpy_helper.from_array(np.int8(5), name="y_zp"),
    ]
    n = helper.make_node(
        "QLinearConv",
        ["x", "x_scale", "x_zp", "w", "w_scale", "w_zp", "y_scale", "y_zp"],
        ["y"],
        name="qconv0",
    )
    graph = helper.make_graph([n], "tiny_qconv", [x], [y], initializer=inits)
    return helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)])


def test_topo_order_and_op_types():
    ir = _save_and_load(_make_cnn_classifier_model())
    op_types = [n.op_type for n in ir.nodes]
    assert op_types == ["Conv", "Relu", "GlobalAveragePool", "Reshape", "Gemm", "Softmax"], op_types


def test_initializer_shapes_captured():
    ir = _save_and_load(_make_cnn_classifier_model())
    assert ir.tensors["w_conv"].shape == (2, 1, 3, 3)
    assert ir.tensors["w_conv"].is_initializer is True
    assert ir.tensors["b_gemm"].shape == (4,)


def test_graph_io_identified():
    ir = _save_and_load(_make_cnn_classifier_model())
    assert ir.graph_inputs == ["x"]
    assert ir.graph_outputs == ["y"]
    assert ir.tensors["x"].shape == (1, 1, 8, 8)


def test_node_attrs_decoded():
    ir = _save_and_load(_make_cnn_classifier_model())
    conv = ir.nodes[0]
    assert conv.op_type == "Conv"
    assert conv.attrs["pads"] == [1, 1, 1, 1]


def test_intermediate_tensor_recorded_even_without_value_info():
    ir = _save_and_load(_make_cnn_classifier_model())
    assert "conv_out" in ir.tensors
    assert "relu_out" in ir.tensors


def test_qlinearconv_scale_zero_point_resolved():
    ir = _save_and_load(_make_qlinearconv_model())
    node = ir.nodes[0]
    assert node.op_type == "QLinearConv"
    x_t = ir.tensors["x"]
    y_t = ir.tensors["y"]
    assert x_t.scale == [0.5] and x_t.zero_point == [0]
    assert y_t.scale == [1.0] and y_t.zero_point == [5]


def test_topo_sort_handles_out_of_order_nodes():
    """`_topo_sort` is defensive belt-and-suspenders: onnx.checker actually
    rejects a saved/loaded graph whose nodes aren't already in dependency
    order (confirmed -- ValidationError, "Nodes in a graph must be
    topologically sorted"), so load_graph's real-world input is always
    pre-sorted. Test the Kahn's-algorithm helper directly with hand-built
    NodeProtos instead of round-tripping through save/load/checker."""
    n_b = helper.make_node("Relu", ["a_out"], ["y"])  # depends on n_a, listed first
    n_a = helper.make_node("Relu", ["x"], ["a_out"])
    ordered = _topo_sort([n_b, n_a])
    assert [n.output[0] for n in ordered] == ["a_out", "y"]


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"  {t.__name__} OK")
    print(f"\nAll {len(tests)} onnx_ir tests PASSED")
