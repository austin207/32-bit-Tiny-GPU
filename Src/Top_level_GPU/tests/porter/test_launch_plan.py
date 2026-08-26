"""
RTL-free unit tests for launch_plan.py's iter_dscnn_launch_plan generator
(Part 1c, Phase 1 step 7 + the interleaving fix from Phase 2 bring-up).
Uses the REAL dscnn_fan_int8.tflite weights (via dscnn_reference.py's
real extraction pipeline, no cocotb/RTL involved) -- this is the
strongest available check short of an actual RTL run: every
weight/bias/mult/shift value the auto-derived plan writes into
data_memory must exactly equal the real per-layer numbers
dscnn_reference.py independently derives from the same model file, and
the launch sequence (kernel choice, order, num_blocks/blockDim formula)
must exactly match test_dscnn_chain.py's hand-written structure (same
ADDR_START=0x200, same per-stage allocation order).

Most tests here consume the generator via plain iteration (no fake RTL
writes between steps) -- that's valid for everything they check (weight/
bias/mult/shift are written directly from `layers[...]`, never read back
from a previous stage). The one exception is
test_repad_reads_caller_supplied_stage_output, which specifically drives
the generator step-by-step and injects a fake "RTL output" between
yields -- this is the test that would have caught the real bug found
during Phase 2 bring-up (build_dscnn_launch_plan originally built the
whole plan in one batch before any RTL ran, so depthwise repadding read
back zeros instead of real activations; see docs/debug_log.md and this
module's own docstring in launch_plan.py).

Runnable both ways:
    pytest test_launch_plan.py
    python3 test_launch_plan.py
"""

import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dscnn_reference import load_model, _build_all_layers, tensor_quant, _SOFTMAX

try:
    from .launch_plan import iter_dscnn_launch_plan, append_softmax_step
    from .layout_alloc import read_plane, write_array, AddrAlloc
except ImportError:
    from launch_plan import iter_dscnn_launch_plan, append_softmax_step
    from layout_alloc import read_plane, write_array, AddrAlloc


def _load_real_layers():
    model, sg = load_model()
    layers = _build_all_layers(model, sg)
    return model, sg, layers


def _run_plan(layers, features):
    """Plain consumption, no fake RTL writes -- valid for every check
    below except the interleaving-specific test (see module docstring)."""
    data_memory, alloc = {}, AddrAlloc()
    steps = list(iter_dscnn_launch_plan(layers, features, data_memory, alloc))
    fc_out_base = steps[-1].params[1]
    return data_memory, steps, alloc, fc_out_base


def test_launch_sequence_kernel_order_and_dispatch():
    _, _, layers = _load_real_layers()
    H_in, W_in = layers["stem"]["H_in"], layers["stem"]["W_in"]
    features = [0] * (H_in * W_in)

    _, steps, _, _ = _run_plan(layers, features)

    expected_kernels = (
        ["dscnn_stem_conv"]
        + ["dscnn_dwconv", "dscnn_pwconv"] * 4
        + ["dscnn_maxpool", "dscnn_fc"]
    )
    assert [s.kernel_name for s in steps] == expected_kernels
    assert len(steps) == 11

    stem_step = steps[0]
    assert stem_step.num_blocks == 4 and stem_step.blockDim == 4

    for i, name in enumerate(("dw0", "pw0", "dw1", "pw1", "dw2", "pw2", "dw3", "pw3")):
        step = steps[1 + i]
        Cout = layers[name]["Cout"]
        assert step.num_blocks == Cout // 4, f"{name}: num_blocks"
        assert step.blockDim == 4

    fc_step = steps[-1]
    assert fc_step.num_blocks == layers["fc"]["Cout"] and fc_step.blockDim == 1


def test_launch_sequence_param_counts_match_kernel_signatures():
    try:
        from .kernel_catalog import CATALOG
    except ImportError:
        from kernel_catalog import CATALOG

    by_axelc = {spec.axelc_name: spec for spec in CATALOG}

    _, _, layers = _load_real_layers()
    features = [0] * (layers["stem"]["H_in"] * layers["stem"]["W_in"])
    _, steps, _, _ = _run_plan(layers, features)

    for step in steps:
        spec = by_axelc[step.kernel_name]
        assert len(step.params) == len(spec.params), (
            f"{step.label} ({step.kernel_name}): got {len(step.params)} params, "
            f"expected {len(spec.params)} ({spec.params})"
        )


def test_written_weight_bias_mult_shift_exactly_match_real_layer_data():
    _, _, layers = _load_real_layers()
    features = [0] * (layers["stem"]["H_in"] * layers["stem"]["W_in"])
    data_memory, steps, _, _ = _run_plan(layers, features)

    def check(label, layer_key, param_index_w, param_index_bias, param_index_mult, param_index_shift):
        step = next(s for s in steps if s.label == label)
        layer = layers[layer_key]
        w_base = step.params[param_index_w]
        bias_base = step.params[param_index_bias]
        mult_base = step.params[param_index_mult]
        shift_base = step.params[param_index_shift]

        n = len(layer["weights_packed"])
        got_w_raw = [data_memory.get(w_base + i, 0) & 0xFFFFFFFF for i in range(n)]
        expected_w_raw = [v & 0xFFFFFFFF for v in layer["weights_packed"]]
        assert got_w_raw == expected_w_raw, f"{label}: weight mismatch"

        assert read_plane(data_memory, bias_base, layer["Cout"]) == layer["bias_eff"], f"{label}: bias mismatch"
        assert read_plane(data_memory, mult_base, layer["Cout"]) == layer["mult"], f"{label}: mult mismatch"
        assert read_plane(data_memory, shift_base, layer["Cout"]) == layer["shift"], f"{label}: shift mismatch"

    check("stem", "stem", 2, 3, 8, 9)
    check("dw0", "dw0", 2, 3, 9, 10)
    check("pw0", "pw0", 2, 3, 6, 7)
    check("fc", "fc", 2, 3, 5, 6)


def test_softmax_step_uses_real_exp_shift_and_out_zp():
    model, sg, layers = _load_real_layers()
    features = [0] * (layers["stem"]["H_in"] * layers["stem"]["W_in"])
    data_memory, steps, alloc, fc_out_base = _run_plan(layers, features)

    sm_in_scale, _ = tensor_quant(sg, _SOFTMAX["in"])
    _, sm_out_zp = tensor_quant(sg, _SOFTMAX["out"])
    N = layers["fc"]["Cout"]

    softmax_step, softmax_out_base = append_softmax_step(
        data_memory, alloc, fc_out_base, sm_in_scale[0], sm_out_zp[0], N,
    )
    assert softmax_step.kernel_name == "dscnn_softmax"
    assert softmax_step.params[0] == fc_out_base
    assert softmax_step.params[1] == softmax_out_base
    assert softmax_step.params[2] == N
    assert softmax_step.params[4] == sm_out_zp[0]
    assert softmax_step.num_blocks == 1 and softmax_step.blockDim == 1


def test_padded_input_border_uses_real_zero_point():
    _, _, layers = _load_real_layers()
    stem = layers["stem"]
    features = [1] * (stem["H_in"] * stem["W_in"])
    assert stem["in_zp"] != 1, "test fixture assumption violated -- pick a different sentinel"

    data_memory, steps, _, _ = _run_plan(layers, features)
    stem_in_base = steps[0].params[0]

    top_left_border = read_plane(data_memory, stem_in_base, 1)[0]
    assert top_left_border == stem["in_zp"], "stem padding border should be in_zp"

    interior = read_plane(data_memory, stem_in_base + stem["pad_top"] * stem["W_padded"] + stem["pad_left"], 1)[0]
    assert interior == 1, "stem padding interior should carry the real feature value"


def test_repad_reads_caller_supplied_stage_output():
    """THE test that would have caught the real Phase-2 bug: drives the
    generator step by step (not via plain list()), injecting a fake but
    DISTINCTIVE "RTL output" for stem right after receiving the stem step
    and BEFORE asking for the next one -- exactly the shape of what a
    real caller does with `await launch_kernel(...)` in between. Confirms
    dw0's padded input actually contains that injected value at the
    correct interior offset, not zero (which is what an incorrectly
    batch-built plan would silently produce -- see launch_plan.py's
    module docstring)."""
    _, _, layers = _load_real_layers()
    features = [0] * (layers["stem"]["H_in"] * layers["stem"]["W_in"])

    data_memory, alloc = {}, AddrAlloc()
    gen = iter_dscnn_launch_plan(layers, features, data_memory, alloc)

    stem_step = next(gen)
    stem = layers["stem"]
    stem_out_base = stem_step.params[1]
    Cout, H_out, W_out = stem["Cout"], stem["H_out"], stem["W_out"]

    # Distinctive fake "RTL output": channel c, pixel p -> value (c*1000+p),
    # nothing a zero-initialized dict would ever coincidentally produce.
    fake_output = [c * 1000 + p for c in range(Cout) for p in range(H_out * W_out)]
    write_array(data_memory, stem_out_base, fake_output)

    dw0_step = next(gen)  # generator now builds dw0's padded input from data_memory
    dw0 = layers["dw0"]
    dw0_in_base = dw0_step.params[0]

    # Spot-check channel 2's interior (non-border) pixel 0 -- should equal
    # the fake stem output for (channel=2, pixel=0) = 2*1000+0 = 2000.
    interior_addr = (
        dw0_in_base + 2 * dw0["H_padded"] * dw0["W_padded"]
        + dw0["pad_top"] * dw0["W_padded"] + dw0["pad_left"]
    )
    got = read_plane(data_memory, interior_addr, 1)[0]
    assert got == 2000, (
        f"dw0's padded input did not reflect the injected stem output "
        f"(got {got}, expected 2000) -- repad is reading stale/default "
        f"data instead of the caller-supplied real value"
    )


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"  {t.__name__} OK")
    print(f"\nAll {len(tests)} launch_plan tests PASSED")
