"""
Auto-derived launch plan (Part 1c, Phase 1 step 7 + Phase 2 step 9).
`iter_dscnn_launch_plan` mechanizes exactly the same address-allocation
and parameter-ordering sequence test_dscnn_chain.py hand-writes (same
ADDR_START, same per-stage alloc order, same inter-stage padding calls)
-- generalizing the DS-CNN chain-test pattern into a reusable function
instead of one-off procedural code. test_dscnn_chain.py itself is left
untouched (it stays the independent, hand-written oracle Phase 2's
capstone compares against).

IMPORTANT, learned the hard way during Phase 2 bring-up: this MUST be a
generator, not a function that builds the whole plan upfront. DS-CNN's
depthwise stages need to host-pad their input by READING BACK the
previous stage's real RTL output (write_padded_channel_plane reads
data_memory at the previous stage's out_base) -- if the whole plan is
built as one synchronous batch before any kernel actually launches,
those reads see zeros (nothing has executed yet), not real activations.
test_dscnn_chain.py's original hand-written code avoids this by
interleaving: launch stem, `await` its real completion, THEN build dw0's
padded input from the now-real stem output, launch dw0, await, etc. An
earlier version of this function built everything upfront and passed
Phase-1's pure-parameter-value tests (which never happened to exercise a
read-back path with real intervening writes) but produced silently wrong
RTL results end-to-end -- see docs/debug_log.md's entry on this. Fixed
by making this a generator: it yields one LaunchStep at a time and the
caller is responsible for actually executing each step (awaiting
launch_kernel against real RTL) before asking for the next one, so every
read-back sees genuine data. `data_memory` and `alloc` are caller-
supplied (not returned) precisely so the caller's own RTL-driving loop
and this generator's future reads share the exact same mutable dict.
"""

from dataclasses import dataclass, field

try:
    from .layout_alloc import AddrAlloc, write_array, read_plane, DEFAULT_START
    from .quant_layout import (
        write_padded_channel_plane, taps_oc_major, bias_fold, acc_max_bound,
        derive_channel_params, broadcast_scale, pack_taps_flat, pack4_taps,
        same_padding,
    )
    from .kernel_catalog import classify, _role_input
except ImportError:
    from layout_alloc import AddrAlloc, write_array, read_plane, DEFAULT_START
    from quant_layout import (
        write_padded_channel_plane, taps_oc_major, bias_fold, acc_max_bound,
        derive_channel_params, broadcast_scale, pack_taps_flat, pack4_taps,
        same_padding,
    )
    from kernel_catalog import classify, _role_input


@dataclass
class LaunchStep:
    kernel_name: str  # axelc_name, e.g. "dscnn_stem_conv" -- matches axelcc/examples/<name>.axelc
    params: list  # ordered list of param VALUES, matching the kernel's real declared param order
    num_blocks: int
    blockDim: int
    label: str = ""  # human name for this stage, e.g. "dw0" -- for logging/debugging only


def iter_dscnn_launch_plan(layers, features_int8, data_memory, alloc):
    """Generator: yields one LaunchStep at a time, same allocation/param
    sequence test_dscnn_chain.py hand-writes. `layers` is
    dscnn_reference._build_all_layers()'s real output (or
    derive_layers_from_graph()'s graph-driven equivalent -- both produce
    the identical shape). `features_int8` is a flat int8 list matching
    `layers["stem"]`'s H_in*W_in. `data_memory` and `alloc` are supplied
    by the caller (empty dict / fresh AddrAlloc is typical) and mutated
    in place -- see module docstring for why this must be a generator the
    caller drives one real RTL launch at a time, not a batch-built plan.

    Caller pattern:
        data_memory, alloc = {}, AddrAlloc()
        for step in iter_dscnn_launch_plan(layers, features_int8, data_memory, alloc):
            set_params(data_memory, *step.params)
            await launch_kernel(..., num_blocks=step.num_blocks, blockDim=step.blockDim)
        # data_memory now holds every stage's real RTL output; fc_out_base
        # is the last yielded step's params[1].
    """
    # ── Stem ─────────────────────────────────────────────────────────────
    stem = layers["stem"]
    stem_in_base = alloc.alloc(stem["H_padded"] * stem["W_padded"])
    write_padded_channel_plane(
        data_memory, stem_in_base, stem["H_padded"], stem["W_padded"],
        stem["pad_top"], stem["pad_left"], stem["H_in"], stem["W_in"],
        features_int8, stem["in_zp"],
    )
    stem_w_base = alloc.alloc(len(stem["weights_packed"]))
    write_array(data_memory, stem_w_base, stem["weights_packed"])
    stem_bias_base = alloc.alloc(stem["Cout"])
    write_array(data_memory, stem_bias_base, stem["bias_eff"])
    stem_mult_base = alloc.alloc(stem["Cout"])
    write_array(data_memory, stem_mult_base, stem["mult"])
    stem_shift_base = alloc.alloc(stem["Cout"])
    write_array(data_memory, stem_shift_base, stem["shift"])
    stem_out_base = alloc.alloc(stem["Cout"] * stem["H_out"] * stem["W_out"])

    yield LaunchStep(
        kernel_name="dscnn_stem_conv",
        params=[
            stem_in_base, stem_out_base, stem_w_base, stem_bias_base,
            stem["H_out"], stem["W_out"], stem["W_padded"],
            stem["stride"], stem_mult_base, stem_shift_base, stem["out_zp"],
        ],
        num_blocks=4, blockDim=4, label="stem",
    )

    prev_out_base = stem_out_base
    prev_C, prev_H, prev_W = stem["Cout"], stem["H_out"], stem["W_out"]

    # ── 4x [depthwise, pointwise] blocks ────────────────────────────────
    for dw_name, pw_name in (("dw0", "pw0"), ("dw1", "pw1"), ("dw2", "pw2"), ("dw3", "pw3")):
        dw = layers[dw_name]
        pw = layers[pw_name]

        assert prev_C == dw["Cout"], f"{dw_name}: channel mismatch {prev_C} != {dw['Cout']}"
        assert (prev_H, prev_W) == (dw["H_in"], dw["W_in"]), (
            f"{dw_name}: spatial mismatch {(prev_H, prev_W)} != {(dw['H_in'], dw['W_in'])}"
        )

        dw_in_base = alloc.alloc(dw["Cout"] * dw["H_padded"] * dw["W_padded"])
        for c in range(dw["Cout"]):
            plane = read_plane(data_memory, prev_out_base + c * prev_H * prev_W, prev_H * prev_W)
            write_padded_channel_plane(
                data_memory, dw_in_base + c * dw["H_padded"] * dw["W_padded"],
                dw["H_padded"], dw["W_padded"], dw["pad_top"], dw["pad_left"],
                prev_H, prev_W, plane, dw["in_zp"],
            )

        dw_w_base = alloc.alloc(len(dw["weights_packed"]))
        write_array(data_memory, dw_w_base, dw["weights_packed"])
        dw_bias_base = alloc.alloc(dw["Cout"])
        write_array(data_memory, dw_bias_base, dw["bias_eff"])
        dw_mult_base = alloc.alloc(dw["Cout"])
        write_array(data_memory, dw_mult_base, dw["mult"])
        dw_shift_base = alloc.alloc(dw["Cout"])
        write_array(data_memory, dw_shift_base, dw["shift"])
        dw_out_base = alloc.alloc(dw["Cout"] * dw["H_out"] * dw["W_out"])

        yield LaunchStep(
            kernel_name="dscnn_dwconv",
            params=[
                dw_in_base, dw_out_base, dw_w_base, dw_bias_base,
                dw["H_out"], dw["W_out"], dw["H_padded"], dw["W_padded"],
                dw["stride"], dw_mult_base, dw_shift_base, dw["out_zp"],
            ],
            num_blocks=dw["Cout"] // 4, blockDim=4, label=dw_name,
        )

        prev_out_base = dw_out_base
        prev_C, prev_H, prev_W = dw["Cout"], dw["H_out"], dw["W_out"]

        assert prev_C == pw["Cin"], f"{pw_name}: channel mismatch {prev_C} != {pw['Cin']}"
        assert prev_H * prev_W == pw["HW"], f"{pw_name}: HW mismatch {prev_H * prev_W} != {pw['HW']}"

        pw_w_base = alloc.alloc(len(pw["weights_packed"]))
        write_array(data_memory, pw_w_base, pw["weights_packed"])
        pw_bias_base = alloc.alloc(pw["Cout"])
        write_array(data_memory, pw_bias_base, pw["bias_eff"])
        pw_mult_base = alloc.alloc(pw["Cout"])
        write_array(data_memory, pw_mult_base, pw["mult"])
        pw_shift_base = alloc.alloc(pw["Cout"])
        write_array(data_memory, pw_shift_base, pw["shift"])
        pw_out_base = alloc.alloc(pw["Cout"] * pw["HW"])

        yield LaunchStep(
            kernel_name="dscnn_pwconv",
            params=[
                prev_out_base, pw_out_base, pw_w_base, pw_bias_base,
                pw["Cin4"], pw["HW"], pw_mult_base, pw_shift_base, pw["out_zp"],
            ],
            num_blocks=pw["Cout"] // 4, blockDim=4, label=pw_name,
        )

        prev_out_base = pw_out_base
        prev_C = pw["Cout"]

    # ── Global max pool ──────────────────────────────────────────────────
    maxpool_HW = prev_H * prev_W
    maxpool_out_base = alloc.alloc(prev_C)
    yield LaunchStep(
        kernel_name="dscnn_maxpool",
        params=[prev_out_base, maxpool_out_base, maxpool_HW],
        num_blocks=prev_C // 4, blockDim=4, label="maxpool",
    )

    # ── Fully connected ──────────────────────────────────────────────────
    fc = layers["fc"]
    assert prev_C == fc["Cin"], f"fc: channel mismatch {prev_C} != {fc['Cin']}"

    fc_w_base = alloc.alloc(len(fc["weights_packed"]))
    write_array(data_memory, fc_w_base, fc["weights_packed"])
    fc_bias_base = alloc.alloc(fc["Cout"])
    write_array(data_memory, fc_bias_base, fc["bias_eff"])
    fc_mult_base = alloc.alloc(fc["Cout"])
    write_array(data_memory, fc_mult_base, fc["mult"])
    fc_shift_base = alloc.alloc(fc["Cout"])
    write_array(data_memory, fc_shift_base, fc["shift"])
    fc_out_base = alloc.alloc(fc["Cout"])

    yield LaunchStep(
        kernel_name="dscnn_fc",
        params=[
            maxpool_out_base, fc_out_base, fc_w_base, fc_bias_base,
            fc["Cin4"], fc_mult_base, fc_shift_base, fc["out_zp"],
        ],
        num_blocks=fc["Cout"], blockDim=1, label="fc",
    )


def append_softmax_step(data_memory, alloc, fc_out_base, sm_in_scale, sm_out_zp, N):
    """Separate from build_dscnn_launch_plan because the softmax stage
    needs exp_shift derived from a tensor index (_SOFTMAX) that lives in
    dscnn_reference.py's model-specific layer table, not the generic
    `layers` dict -- kept as a distinct call rather than baked into the
    main function, mirroring test_dscnn_chain.py's own structure exactly
    (softmax is handled after the main layer loop there too)."""
    try:
        from .quant_layout import derive_softmax_exp_shift
    except ImportError:
        from quant_layout import derive_softmax_exp_shift

    exp_shift = derive_softmax_exp_shift(sm_in_scale)
    softmax_out_base = alloc.alloc(N)
    return LaunchStep(
        kernel_name="dscnn_softmax",
        params=[fc_out_base, softmax_out_base, N, exp_shift, sm_out_zp],
        num_blocks=1, blockDim=1, label="softmax",
    ), softmax_out_base


# ── Graph-driven layer derivation (Phase 2, step 9: "execute mode") ─────────
#
# derive_layers_from_graph() is the real proof of the porter's architecture:
# produces the SAME shape of `layers` dict dscnn_reference._build_all_layers()
# hand-derives from the hardcoded _LAYER_TABLE, but walks a parsed IRGraph
# and kernel_catalog classifications instead -- nothing here is DS-CNN-
# specific beyond the node-name convention build_dscnn_onnx.py happens to
# use (stem/dw0/pw0/.../fc), which is just this particular graph's node
# names, not a hardcoded table.

def _weight_taps_per_channel(graph, node, spec):
    """Returns (taps_per_channel, Cout) in the SAME channel-major,
    tap-contiguous convention quant_layout.bias_fold/acc_max_bound/
    pack_taps_flat/pack4_taps all assume. Conv-family weights in this
    graph are already stored [Cout_or_C, Cin/g, KH, KW] (channel-major by
    construction -- see build_dscnn_onnx.py), so taps_oc_major applies
    directly with no further transpose. Dense (QLinearMatMul) B is
    [K,N]=[Cin,Cout] (required by the op's real semantics, no transpose
    flexibility like Gemm has) -- transposed back to oc-major here before
    the same taps_oc_major call, so this function is the one place that
    difference is handled, not spread across callers."""
    if spec.key == "dense_single_row":
        w_name = _role_input(node, "w")  # the matmul's second operand (role "w", see kernel_catalog note)
        w_tensor = graph.tensors[w_name]
        K, N = w_tensor.shape  # [Cin, Cout]
        flat = w_tensor.data
        # [K,N] row-major -> oc-major [N,K]: taps_per_channel[oc][k] = flat[k*N+oc]
        taps_per_channel = [[flat[k * N + oc] for k in range(K)] for oc in range(N)]
        return taps_per_channel, N

    w_name = _role_input(node, "w")
    w_tensor = graph.tensors[w_name]
    Cout_or_C = w_tensor.shape[0]
    taps = w_tensor.shape[1] * w_tensor.shape[2] * w_tensor.shape[3]
    return taps_oc_major(w_tensor.data, Cout_or_C, taps), Cout_or_C


def _find_bias(graph, node, spec):
    b_name = _role_input(node, "b")
    if b_name is not None:
        return graph.tensors[b_name].data
    # QLinearMatMul has no bias input at all (see build_dscnn_onnx.py's
    # module docstring) -- this graph's own documented side-channel
    # convention for that one real ONNX-spec gap.
    side = graph.tensors.get(f"{node.name}_bias")
    if side is not None:
        return side.data
    raise KeyError(f"{node.name}: no bias found (neither an input role nor a "
                    f"'{node.name}_bias' side-channel initializer)")


def derive_layers_from_graph(graph):
    """Walks graph.nodes; for every node classify() matches unambiguously
    to a conv-family or dense kernel, derives the full layer dict
    (weights_packed, bias_eff, mult, shift, padding info where applicable)
    using only quant_layout.py's generic math plus data already resolved
    onto the IRGraph by onnx_ir.py (scale/zero_point/data). Returns a dict
    keyed by node.name, same shape as dscnn_reference._build_all_layers()'s
    per-layer dicts."""
    layers = {}

    for node in graph.nodes:
        matches = classify(node, graph)
        if len(matches) != 1 or matches[0].key not in (
            "conv_full_cin1_5x3", "conv_depthwise_3x3", "conv_pointwise_1x1", "dense_single_row",
        ):
            continue
        spec = matches[0]

        x_name = _role_input(node, "x") or _role_input(node, "a")
        x_tensor = graph.tensors[x_name]
        out_tensor = graph.tensors[node.outputs[0]]
        in_scale, in_zp = x_tensor.scale, x_tensor.zero_point
        out_scale, out_zp = out_tensor.scale, out_tensor.zero_point

        taps_per_channel, Cout = _weight_taps_per_channel(graph, node, spec)
        bias = _find_bias(graph, node, spec)
        bias_eff = bias_fold(bias, taps_per_channel, in_zp[0])
        acc_max = acc_max_bound(taps_per_channel)

        w_name = _role_input(node, "w")  # role "w" now covers both Conv-family weight and matmul's B operand
        w_scale_raw = graph.tensors[w_name].scale
        w_scale = broadcast_scale(w_scale_raw, Cout)
        mult, shift = derive_channel_params(in_scale[0], w_scale, out_scale[0], acc_max)

        layer = {
            "name": node.name, "Cout": Cout,
            "in_scale": in_scale[0], "in_zp": in_zp[0],
            "out_scale": out_scale[0], "out_zp": out_zp[0],
            "bias_eff": bias_eff, "mult": mult, "shift": shift,
        }

        if spec.key == "dense_single_row":
            layer["Cin"] = len(taps_per_channel[0])
            layer["Cin4"] = layer["Cin"] // 4
            layer["weights_packed"] = pack4_taps(taps_per_channel)

        elif spec.key == "conv_pointwise_1x1":
            _, Cin, H, W = x_tensor.shape
            layer["Cin"] = Cin
            layer["Cin4"] = Cin // 4
            layer["HW"] = H * W
            layer["weights_packed"] = pack4_taps(taps_per_channel)

        else:  # conv_full_cin1_5x3 or conv_depthwise_3x3 -- spatial, padded
            _, Cin, H_in, W_in = x_tensor.shape
            _, _, H_out, W_out = out_tensor.shape
            KH, KW = graph.tensors[w_name].shape[2], graph.tensors[w_name].shape[3]
            stride = (node.attrs.get("strides") or [1, 1])[0]
            pad_top, pad_bot = same_padding(H_in, H_out, KH, stride)
            pad_left, pad_right = same_padding(W_in, W_out, KW, stride)
            layer.update({
                "H_in": H_in, "W_in": W_in, "H_out": H_out, "W_out": W_out,
                "stride": stride, "KH": KH, "KW": KW,
                "H_padded": H_in + pad_top + pad_bot, "W_padded": W_in + pad_left + pad_right,
                "pad_top": pad_top, "pad_left": pad_left,
                "weights_packed": pack_taps_flat(taps_per_channel),
            })

        layers[node.name] = layer

    return layers
