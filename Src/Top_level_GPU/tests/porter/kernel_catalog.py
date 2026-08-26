"""
Central kernel catalog (Part 1c, Phase 0, step 3): codifies every proven
kernel template that already exists in this codebase as data -- op_type +
shape-matching predicate -> {axelc name, parameter signature, parallelism
strategy}. This is v0: the 10 kernels DS-CNN and attention already proved
by hand. No new kernels are added here (that's Phase 3); this module is
the single source of truth op_inventory.py checks a parsed graph against,
and the future launch_plan.py dispatches through.

Every param list and parallelism description below was read directly out
of the real `.axelc` source (axelcc/examples/*.axelc), not inferred --
see each entry's `axelc_name` to cross-reference the source of truth.
"""

from dataclasses import dataclass, field


@dataclass
class KernelSpec:
    key: str  # unique catalog key
    op_types: tuple  # ONNX op_type strings this can match
    axelc_name: str  # axelcc/examples/<axelc_name>.axelc, also the built .hex name
    params: list  # kernel parameter names, in declaration order (the real ABI)
    parallelism: str  # human description of the blockIdx/threadIdx mapping
    matches: object  # callable(node, graph) -> bool, tried only if op_type already matches
    notes: str = ""


# Real quantized-graph exports (this project's own QLinearConv/QLinearMatMul
# authoring included) put weight/bias at different input positions than the
# plain float op -- see the ONNX quantized-op spec. Centralized here so every
# shape-extraction helper below stays op_type-agnostic rather than each
# hardcoding index 1.
#
# NOTE: "b" always means BIAS here (matching Conv's real "B" bias input
# name), never the second matmul operand -- Gemm/MatMul/QLinearMatMul's
# second operand is named "w" (the learnable weight tensor), same role
# name Conv-family uses for its own weight, so a bias-lookup helper can
# use role "b" uniformly across every op_type without a name collision.
_INPUT_ROLE_INDEX = {
    "Conv":           {"x": 0, "w": 1, "b": 2},
    "QLinearConv":     {"x": 0, "w": 3, "b": 8},  # bias optional (index 8 if present)
    "Gemm":           {"a": 0, "w": 1, "b": 2},
    "MatMul":         {"a": 0, "w": 1},
    "QLinearMatMul":   {"a": 0, "w": 3},
}


def _attr(node, name, default=None):
    return node.attrs.get(name, default)


def _tensor_shape(graph, name):
    t = graph.tensors.get(name)
    return t.shape if t is not None else None


def _role_input(node, role):
    roles = _INPUT_ROLE_INDEX.get(node.op_type)
    if roles is None or role not in roles:
        return None
    idx = roles[role]
    return node.inputs[idx] if idx < len(node.inputs) else None


def _conv_weight_shape(node, graph):
    """Conv-family only (Conv/QLinearConv) -- weight tensor shape [Cout,
    Cin/group, KH, KW]."""
    name = _role_input(node, "w")
    return _tensor_shape(graph, name) if name else None


def _conv_x_shape(node, graph):
    name = _role_input(node, "x")
    return _tensor_shape(graph, name) if name else _tensor_shape(graph, node.inputs[0])


def _is_depthwise(node, graph):
    group = _attr(node, "group", 1)
    if group <= 1:
        return False
    w_shape = _conv_weight_shape(node, graph)  # ONNX conv weight: [Cout, Cin/group, KH, KW]
    x_shape = _conv_x_shape(node, graph)
    if w_shape is None or x_shape is None or len(x_shape) < 2:
        return group > 1  # can't confirm Cout==Cin==group without shapes, assume depthwise
    Cin = x_shape[1]
    return group == Cin


def _kernel_shape(node, graph):
    ks = _attr(node, "kernel_shape")
    if ks is not None:
        return tuple(ks)
    w_shape = _conv_weight_shape(node, graph)
    if w_shape is not None and len(w_shape) == 4:
        return (w_shape[2], w_shape[3])
    return None


def _cin(node, graph):
    x_shape = _conv_x_shape(node, graph)
    return x_shape[1] if x_shape is not None and len(x_shape) >= 2 else None


def _matmul_shape(node, graph):
    """Returns (M, K, N) for a Gemm/MatMul/QLinearMatMul node's A'[M,K] @
    B'[K,N] (after Gemm's optional transA/transB are applied -- MatMul/
    QLinearMatMul have no such attrs and are always the plain, untransposed
    convention). Best-effort from static shapes (None entries if unknown)."""
    a_name = _role_input(node, "a")
    b_name = _role_input(node, "w")  # the matmul's second operand -- role "w", not "b" (see _INPUT_ROLE_INDEX note)
    a_shape = _tensor_shape(graph, a_name) if a_name else None
    b_shape = _tensor_shape(graph, b_name) if b_name else None

    trans_a = bool(_attr(node, "transA", 0)) if node.op_type == "Gemm" else False
    trans_b = bool(_attr(node, "transB", 0)) if node.op_type == "Gemm" else False

    if a_shape and len(a_shape) >= 2:
        M, K = (a_shape[-1], a_shape[-2]) if trans_a else (a_shape[-2], a_shape[-1])
    else:
        M, K = (a_shape[0] if a_shape else None), None

    if b_shape and len(b_shape) >= 2:
        N = b_shape[-2] if trans_b else b_shape[-1]
        K_from_b = b_shape[-1] if trans_b else b_shape[-2]
    else:
        N, K_from_b = None, None

    # A's static shape is the primary source for K (matches its own M), but
    # fall back to B's shape when A's is unknown (e.g. A is the output of an
    # unshaped Reshape -- this IR does no shape inference, see onnx_ir.py's
    # module docstring) -- still exact, not a guess, whenever B's shape is known.
    if K is None:
        K = K_from_b

    return M, K, N


CATALOG = [
    KernelSpec(
        key="conv_full_cin1_5x3",
        op_types=("Conv", "QLinearConv"),
        axelc_name="dscnn_stem_conv",
        params=["in_base", "out_base", "w_base", "bias_eff_base",
                "H_out", "W_out", "W_padded", "stride",
                "mult_base", "shift_base", "out_zp"],
        parallelism="oc = blockIdx*4 + threadIdx (output-channel parallel)",
        matches=lambda n, g: (not _is_depthwise(n, g)) and _kernel_shape(n, g) == (5, 3) and _cin(n, g) == 1,
        notes="Structurally fixed at Cin=1 (single input channel, no cin loop "
              "in the kernel -- taps=KH*KW*Cin=15 is hardcoded as 15). Only "
              "matches a 5x3 single-input-channel conv, e.g. a spectrogram-like "
              "stem layer; any other full-conv shape has no template yet.",
    ),
    KernelSpec(
        key="conv_depthwise_3x3",
        op_types=("Conv", "QLinearConv"),
        axelc_name="dscnn_dwconv",
        params=["in_base", "out_base", "w_base", "bias_eff_base",
                "H_out", "W_out", "H_padded", "W_padded", "stride",
                "mult_base", "shift_base", "out_zp"],
        parallelism="channel = blockIdx*4 + threadIdx (per-channel parallel, "
                    "requires C % 4 == 0)",
        matches=lambda n, g: _is_depthwise(n, g) and _kernel_shape(n, g) == (3, 3),
        notes="3x3 only (tap decomposition kh=tap/3,kw=tap%3 hardcodes KW=3). "
              "Any other depthwise kernel size (5x5, etc) has no template yet "
              "-- Phase 3+ gap, build only if a real target model needs it.",
    ),
    KernelSpec(
        key="conv_pointwise_1x1",
        op_types=("Conv", "QLinearConv"),
        axelc_name="dscnn_pwconv",
        params=["in_base", "out_base", "w_base", "bias_eff_base",
                "Cin4", "HW", "mult_base", "shift_base", "out_zp"],
        parallelism="oc = blockIdx*4 + threadIdx (output-channel parallel, "
                    "requires Cout % 4 == 0); Cin must be a multiple of 4 (dot4-packed)",
        matches=lambda n, g: (not _is_depthwise(n, g)) and _kernel_shape(n, g) == (1, 1)
                              and (_cin(n, g) is None or _cin(n, g) % 4 == 0),
        notes="Equivalent to a channel-reduction matmul; dot4-accumulated, "
              "4 input channels per word.",
    ),
    KernelSpec(
        key="dense_single_row",
        op_types=("Gemm", "MatMul", "QLinearMatMul"),
        axelc_name="dscnn_fc",
        params=["in_base", "out_base", "w_base", "bias_eff_base",
                "Cin4", "mult_base", "shift_base", "out_zp"],
        parallelism="oc = blockIdx (blockDim=1, one thread per output row); "
                    "Cin must be a multiple of 4 (dot4-packed)",
        matches=lambda n, g: _matmul_shape(n, g)[0] in (1, None)
                              and (_matmul_shape(n, g)[1] is None or _matmul_shape(n, g)[1] % 4 == 0),
        notes="Single output row only (M=1) -- a batched/multi-row dense "
              "layer (M>1, e.g. transformer Q/K/V projections over a real "
              "sequence) has no template yet (Phase 3 'dense_batched' gap, "
              "highest-priority addition).",
    ),
    KernelSpec(
        key="global_max_pool",
        op_types=("GlobalMaxPool", "ReduceMax"),
        axelc_name="dscnn_maxpool",
        params=["in_base", "out_base", "HW"],
        parallelism="channel = blockIdx*4 + threadIdx (requires C % 4 == 0)",
        matches=lambda n, g: True,
        notes="Global reduction only (pools the entire spatial extent to "
              "1x1); a windowed/strided max pool has no template yet.",
    ),
    KernelSpec(
        key="softmax_general_n",
        op_types=("Softmax",),
        axelc_name="dscnn_softmax",
        params=["in_base", "out_base", "N", "exp_shift", "out_zp"],
        parallelism="single-threaded (blockDim=1, num_blocks=1), 3 sequential "
                    "passes over N elements",
        matches=lambda n, g: True,
        notes="Runtime-parameterized N and exp_shift -- the general-purpose "
              "softmax kernel. Uses the hardware exp8 Q6 LUT, a coarse "
              "approximation of real softmax by design (see "
              "dscnn_reference.py's module docstring caveat 2), not "
              "TFLite-gemmlowp-precision. Preferred over softmax_attn_n4 "
              "below whenever N is not fixed at exactly 4.",
    ),
    KernelSpec(
        key="softmax_attn_n4",
        op_types=("Softmax",),
        axelc_name="attn_softmax",
        params=["scores_base", "weights_base"],
        parallelism="i = threadIdx, one thread per row (fixed N=4 rows x 4 cols)",
        matches=lambda n, g: (_tensor_shape(g, n.inputs[0]) or (None,))[-1] == 4,
        notes="Hardcoded N=4 (fixed head_dim/seq_len), hardcoded exp_shift=2 "
              "-- no runtime params at all beyond the two addresses. Narrower "
              "than softmax_general_n; kept because it's a real, separately "
              "proven kernel (multi-head attention phase), not because it's "
              "preferred -- classify() tries softmax_general_n first.",
    ),
    KernelSpec(
        key="attn_qkt_n4",
        op_types=("MatMul",),
        axelc_name="attn_scores",
        params=["q_base", "k_base", "scores_base"],
        parallelism="i = threadIdx, one thread per query row (fixed 4x4)",
        matches=lambda n, g: _matmul_shape(n, g) == (4, 4, 4),
        notes="Hardcoded 4x4x4 (head_dim=4, seq_len=4) -- no runtime shape "
              "params. Q @ K^T with a fixed >>8 rescale (Q8 convention).",
    ),
    KernelSpec(
        key="attn_weighted_v_n4",
        op_types=("MatMul",),
        axelc_name="attn_weighted_v",
        params=["v_base", "weights_base", "out_base"],
        parallelism="i = threadIdx, one thread per output row (fixed 4x4)",
        matches=lambda n, g: _matmul_shape(n, g) == (4, 4, 4),
        notes="Hardcoded 4x4x4, same shape family as attn_qkt_n4 -- "
              "classify() cannot distinguish 'scores @ V' from 'Q @ K^T' by "
              "shape alone (both are 4x4x4 MatMul); op_inventory.py reports "
              "both as candidates for a 4x4x4 MatMul node rather than "
              "silently guessing which one a given node is.",
    ),
]


def classify(node, graph):
    """Returns the list of every KernelSpec whose op_type+shape predicate
    matches this node (usually 0 or 1; can be >1 for genuinely ambiguous
    shapes like the two fixed-4x4x4 attention MatMuls -- callers should
    not assume a unique match)."""
    return [
        spec for spec in CATALOG
        if node.op_type in spec.op_types and spec.matches(node, graph)
    ]
