"""
Builds a real ONNX representation of dscnn_fan_int8.tflite, using the
ACTUAL extracted weights/biases/quantization params (via
dscnn_reference.py's existing tensor_data/tensor_shape/tensor_quant
functions -- the same real-model extraction test_dscnn_chain.py's
hand-written pipeline uses), not placeholder/zero data.

Hand-authored rather than run through tf2onnx (Part 1c's plan explicitly
allows either path, documented either way -- this project prefers not
adding a heavy tensorflow dependency chain just to convert one model,
and hand-authoring with real weights gives an exact, controllable
QLinearConv-format graph to prove the porter's graph-driven path against).

Uses QLinearConv (Conv-family) and QLinearMatMul (FC) -- the standard
ONNX quantized-op format, already fully resolved by onnx_ir.py's
opportunistic QOperator scale/zero-point extraction (see that module's
docstring). Weight layout is transposed from TFLite's raw layout to
ONNX's [Cout, Cin/group, KH, KW] convention where they differ (depthwise:
TFLite's [1,KH,KW,C] channel-minor -> ONNX's [C,1,KH,KW]; FC: TFLite's
[Cout,Cin] -> QLinearMatMul's required [Cin,Cout]). Bias is passed RAW
(not zero-point-folded) -- QLinearConv's real semantics already handle
the zero-point subtraction internally, matching TFLite; the zero-point
fold into bias is this porter's OWN derivation step (quant_layout.py's
bias_fold), applied later when deriving kernel launch parameters, not
baked into the ONNX representation itself.
"""

import numpy as np
import onnx
from onnx import TensorProto, helper, numpy_helper

import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from dscnn_reference import (
    load_model, tensor_shape, tensor_quant, tensor_data,
    _LAYER_TABLE, _MAXPOOL, _FC, _SOFTMAX,
)

try:
    from .quant_layout import taps_channel_minor
except ImportError:
    from quant_layout import taps_channel_minor


def _scale_zp_inits(prefix, scale, zp):
    """scale/zp: lists (length 1 = per-tensor, length C = per-channel).
    QLinearConv/QLinearMatMul accept 1-D per-channel scale/zp on weights."""
    scale_arr = np.array(scale, dtype=np.float32)
    zp_arr = np.array(zp, dtype=np.int8)
    if len(scale) == 1:
        scale_arr = scale_arr.reshape(())
        zp_arr = zp_arr.reshape(())
    return (
        numpy_helper.from_array(scale_arr, name=f"{prefix}_scale"),
        numpy_helper.from_array(zp_arr, name=f"{prefix}_zp"),
    )


def _conv_weight_array(model, sg, entry, w_shape, kind):
    weight_flat = tensor_data(model, sg, entry["w"])
    if kind == "depthwise":
        _, KH, KW, C = w_shape
        taps_per_channel = taps_channel_minor(weight_flat, C, KH * KW)
        arr = np.array(taps_per_channel, dtype=np.int8).reshape(C, 1, KH, KW)
    else:
        # oc-major TFLite layouts ([Cout,KH,KW,1] stem, [Cout,1,1,Cin] pointwise)
        # are already flat-ordering-identical to ONNX's [Cout,Cin/g,KH,KW] here
        # (Cin=1 for stem, KH=KW=1 for pointwise -- neither reorders the flat
        # data), so a plain reshape is exact, not an approximation.
        Cout = w_shape[0]
        Cin_or_1 = w_shape[3] if kind == "pointwise" else 1
        KH = w_shape[1] if kind != "pointwise" else 1
        KW = w_shape[2] if kind != "pointwise" else 1
        if kind == "pointwise":
            arr = np.array(weight_flat, dtype=np.int8).reshape(Cout, Cin_or_1, 1, 1)
        else:
            arr = np.array(weight_flat, dtype=np.int8).reshape(Cout, 1, KH, KW)
    return arr


def _add_qlinearconv(nodes, inits, value_infos, model, sg, entry, kind, name, x_name):
    in_scale, in_zp = tensor_quant(sg, entry["in"])
    out_scale, out_zp = tensor_quant(sg, entry["out"])
    w_scale, w_zp = tensor_quant(sg, entry["w"])
    w_shape = tensor_shape(sg, entry["w"])
    bias = tensor_data(model, sg, entry["b"])

    w_arr = _conv_weight_array(model, sg, entry, w_shape, kind)
    Cout = w_arr.shape[0]
    group = Cout if kind == "depthwise" else 1

    x_scale_t, x_zp_t = _scale_zp_inits(f"{name}_x", in_scale, in_zp)
    w_scale_t, w_zp_t = _scale_zp_inits(f"{name}_w", w_scale if len(w_scale) > 1 else w_scale * Cout,
                                         w_zp if len(w_zp) > 1 else w_zp * Cout)
    y_scale_t, y_zp_t = _scale_zp_inits(f"{name}_y", out_scale, out_zp)
    w_t = numpy_helper.from_array(w_arr, name=f"{name}_w")
    b_t = numpy_helper.from_array(np.array(bias, dtype=np.int32), name=f"{name}_b")

    inits += [x_scale_t, x_zp_t, w_t, w_scale_t, w_zp_t, y_scale_t, y_zp_t, b_t]
    out_name = f"{name}_out"
    nodes.append(helper.make_node(
        "QLinearConv",
        [x_name, x_scale_t.name, x_zp_t.name, w_t.name, w_scale_t.name, w_zp_t.name,
         y_scale_t.name, y_zp_t.name, b_t.name],
        [out_name],
        kernel_shape=[w_arr.shape[2], w_arr.shape[3]],
        group=group,
        strides=[entry["stride"], entry["stride"]],
        name=name,
    ))

    # Real per-layer spatial shape (NHWC from TFLite -> NCHW), so the
    # porter's graph-driven derivation can read H_out/W_out back from the
    # graph itself instead of needing a side-channel -- matches what a
    # real, complete ONNX export normally carries as value_info.
    n_, h_, w_, c_ = tensor_shape(sg, entry["out"])
    value_infos.append(helper.make_tensor_value_info(out_name, TensorProto.INT8, [n_, c_, h_, w_]))

    return out_name


def build_dscnn_onnx_model():
    model, sg = load_model()

    # Real input tensor shape from TFLite is NHWC ([1,81,32,1] -- batch,H,W,C).
    # ONNX Conv/QLinearConv is always NCHW; the weight arrays this module
    # builds already assume that convention ([Cout,Cin/g,KH,KW]), so the
    # graph's declared input shape must match it too, or shape-dependent
    # classification (kernel_catalog._cin) reads the wrong axis as channels.
    n_, h_, w_, c_ = tensor_shape(sg, 0)
    x_shape = [n_, c_, h_, w_]
    x = helper.make_tensor_value_info("x", TensorProto.INT8, x_shape)

    nodes, inits, value_infos = [], [], []

    prev = "x"
    for entry in _LAYER_TABLE:
        kind = "depthwise" if entry["kind"] == "depthwise" else (
            "pointwise" if tensor_shape(sg, entry["w"])[1] * tensor_shape(sg, entry["w"])[2] == 1 else "stem"
        )
        prev = _add_qlinearconv(nodes, inits, value_infos, model, sg, entry, kind, entry["name"], prev)

    # ── Global max pool (no rescale in TFLite int8 MAX_POOL_2D, matches
    # plain GlobalMaxPool structurally -- see dscnn_reference.py's
    # run_maxpool_host note) ──
    nodes.append(helper.make_node("GlobalMaxPool", [prev], ["pool_out"], name="maxpool"))
    last_C = tensor_shape(sg, _LAYER_TABLE[-1]["out"])[-1]
    value_infos.append(helper.make_tensor_value_info("pool_out", TensorProto.INT8, [1, last_C, 1, 1]))
    flat_shape_t = numpy_helper.from_array(
        np.array([1, last_C], dtype=np.int64), name="flat_shape",
    )
    inits.append(flat_shape_t)
    nodes.append(helper.make_node("Reshape", ["pool_out", "flat_shape"], ["pool_flat"], name="flatten"))
    value_infos.append(helper.make_tensor_value_info("pool_flat", TensorProto.INT8, [1, last_C]))

    # ── FC (QLinearMatMul) ──
    in_scale, in_zp = tensor_quant(sg, _FC["in"])
    out_scale, out_zp = tensor_quant(sg, _FC["out"])
    w_scale, w_zp = tensor_quant(sg, _FC["w"])
    w_shape = tensor_shape(sg, _FC["w"])  # [Cout, Cin], TFLite oc-major
    Cout, Cin = w_shape
    w_flat = tensor_data(model, sg, _FC["w"])
    w_arr = np.array(w_flat, dtype=np.int8).reshape(Cout, Cin).T.copy()  # -> [Cin,Cout] for QLinearMatMul's B
    bias = tensor_data(model, sg, _FC["b"])

    x_scale_t, x_zp_t = _scale_zp_inits("fc_x", in_scale, in_zp)
    w_scale_t, w_zp_t = _scale_zp_inits("fc_w", w_scale if len(w_scale) > 1 else w_scale * Cout,
                                         w_zp if len(w_zp) > 1 else w_zp * Cout)
    y_scale_t, y_zp_t = _scale_zp_inits("fc_y", out_scale, out_zp)
    w_t = numpy_helper.from_array(w_arr, name="fc_w")
    inits += [x_scale_t, x_zp_t, w_t, w_scale_t, w_zp_t, y_scale_t, y_zp_t]

    nodes.append(helper.make_node(
        "QLinearMatMul",
        ["pool_flat", x_scale_t.name, x_zp_t.name, w_t.name, w_scale_t.name, w_zp_t.name,
         y_scale_t.name, y_zp_t.name],
        ["fc_out"],
        name="fc",
    ))
    # QLinearMatMul has no bias input at all (a real, standard ONNX operator
    # gap -- unlike QLinearConv, which does). Real converters hit this same
    # wall (some use com.microsoft's QGemm instead, which does support
    # bias). This graph keeps the raw int32 bias available as a plain
    # initializer named "<node_name>_bias" -- a deliberate, documented
    # side-channel convention the porter's own dense-layer extraction looks
    # up by name (kernel_catalog.py has no "bias" input role for
    # QLinearMatMul precisely because the op has none), not a fabricated
    # graph edge that would misrepresent QLinearMatMul's real semantics.
    fc_bias_t = numpy_helper.from_array(np.array(bias, dtype=np.int32), name="fc_bias")
    inits.append(fc_bias_t)

    # ── Softmax ──
    y_shape = [1, Cout]
    y = helper.make_tensor_value_info("y", TensorProto.INT8, y_shape)
    nodes.append(helper.make_node("Softmax", ["fc_out"], ["y"], name="softmax"))

    graph = helper.make_graph(nodes, "dscnn_fan_int8", [x], [y], initializer=inits, value_info=value_infos)
    onnx_model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)])
    return onnx_model, model, sg
