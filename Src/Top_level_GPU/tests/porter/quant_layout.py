"""
Generic (model-agnostic) quantization/layout math, extracted from
`dscnn_reference.py` as a pure refactor (Part 1c, Phase 1, step 5) --
every function here is unchanged behavior, just moved so it can be reused
by any future graph-driven layer (not just DS-CNN's hardcoded
`_LAYER_TABLE`). `dscnn_reference.py` imports from here now instead of
defining these locally; nothing about its own DS-CNN-specific extraction
code (`_LAYER_TABLE`, `prepare_conv_layer`, `prepare_pointwise_layer`,
the `run_*_host` chain) moved.

Covers: per-output-channel tap-list packing (both weight layouts TFLite
graphs use), zero-point bias folding, the single-stage (mult, shift)
requantization scheme every existing kernel's tail actually implements
(NOT gemmlowp's two-stage scheme -- see dscnn_reference.py's module
docstring caveat 1 for why), TF-SAME padding-plan generation, and the
int8 clamp/rescale primitives the host-only reference chains use to
mirror each kernel's real integer arithmetic.
"""

import math


# ── Weight extraction: per-output-channel tap lists ─────────────────────────
#
# Two natural graph weight layouts show up across conv-family ops:
#   - oc-major, tap-minor: [Cout, taps] flat, taps contiguous per channel.
#     True for a full conv (Cin collapses into "taps") and for
#     pointwise/dense ([Cout,1,1,Cin] / [Cout,Cin]) -- structurally
#     identical extraction despite "taps" meaning spatial positions in one
#     case and input channels in the other.
#   - tap-major, channel-minor: [1,KH,KW,C] for depthwise conv (depth
#     multiplier 1, so Cout==Cin==C) -- needs a transpose to match every
#     conv-family kernel's channel-major addressing (w_base + channel*taps
#     + tap).

def taps_oc_major(weight_flat, n_out, taps):
    return [weight_flat[oc * taps:(oc + 1) * taps] for oc in range(n_out)]


def taps_channel_minor(weight_flat, C, taps):
    return [[weight_flat[t * C + c] for t in range(taps)] for c in range(C)]


def broadcast_scale(scale, n):
    """Per-tensor weight quantization (length 1) broadcasts to n channels;
    per-channel (already length n) passes through unchanged."""
    if len(scale) == 1:
        return list(scale) * n
    assert len(scale) == n, f"scale length {len(scale)} != {n} channels"
    return list(scale)


def bias_fold(bias_int32, taps_per_channel, in_zp):
    """bias_eff[oc] = bias[oc] - in_zp * sum(weight[oc, all taps]).

    Derivation: the real quantized op is sum((in - in_zp) * w) =
    sum(in*w) - in_zp*sum(w); dot4/fma pack raw signed int8 lanes with no
    runtime zero-point subtraction (would overflow the 8-bit lanes), so
    the in_zp term is precomputed here, once per channel, from the real
    weight values.
    """
    return [
        bias_int32[c] - in_zp * sum(taps_per_channel[c])
        for c in range(len(bias_int32))
    ]


def pack_taps_flat(taps_per_channel):
    """1 int8 per word, channel-major -- matches spatial (fma-based)
    kernels' `w_base + channel*taps + tap` addressing directly."""
    flat = []
    for taps in taps_per_channel:
        flat.extend(taps)
    return flat


def pack4_word(vals4):
    """4 signed int8 lanes -> 1 packed 32-bit word, matching dot4's raw
    little-endian lane convention (alu.sv dot_p0..p3) and the exact
    `(v & 255) | ((v & 255) << 8) | ...` pattern dot4-based kernels use to
    pack the INPUT side the same way."""
    b0, b1, b2, b3 = vals4
    return (b0 & 0xFF) | ((b1 & 0xFF) << 8) | ((b2 & 0xFF) << 16) | ((b3 & 0xFF) << 24)


def pack4_taps(taps_per_channel):
    """4 int8 taps per word, matching dot4-based kernels' `w_base +
    oc*Cin4 + chunk` addressing. len(taps) per channel must be a multiple
    of 4."""
    words = []
    for taps in taps_per_channel:
        assert len(taps) % 4 == 0, f"{len(taps)} taps not a multiple of 4"
        for chunk in range(0, len(taps), 4):
            words.append(pack4_word(taps[chunk:chunk + 4]))
    return words


def unpack4_word(word):
    """Inverse of pack4_word: 1 packed 32-bit word -> 4 signed int8 lanes,
    little-endian, matching dot4's raw lane convention."""
    vals = []
    for lane in range(4):
        b = (word >> (8 * lane)) & 0xFF
        vals.append(b - 256 if b >= 128 else b)
    return vals


# ── Requantization: (mult, shift) per output channel ────────────────────────
#
# Matches the single-stage scheme every conv/depthwise/pointwise/FC kernel
# in this codebase actually implements -- NOT gemmlowp's two-stage
# SRDHM+RDPOT scheme (see tflite_fixedpoint.py / dscnn_reference.py's
# module docstring caveat 1 for the real-vs-implemented distinction).

def acc_max_bound(taps_per_channel, in_range=255):
    """Conservative bound on |acc|: sum(|weight|) * 255 (255 = the widest
    possible magnitude of a signed int8 difference, a safe bound
    regardless of the real input's actual range)."""
    return [sum(abs(w) for w in taps) * in_range for taps in taps_per_channel]


def derive_mult_shift(M, acc_max, max_shift=30):
    """Largest shift in (0, max_shift] such that mult = round(M * 2**shift)
    fits int32 and mult*acc_max stays under 2**31 (IMUL is truncating, not
    saturating -- alu.sv:42 -- so this must never be allowed to overflow).
    Larger shift = more precision, so search from the top down."""
    shift = max_shift
    while shift > 0:
        mult = round(M * (1 << shift))
        if abs(mult) < (1 << 31) and abs(mult) * acc_max < (1 << 31):
            return mult, shift
        shift -= 1
    raise OverflowError(
        f"no shift in (0,{max_shift}] keeps mult*acc_max in int32 range "
        f"(M={M}, acc_max={acc_max})"
    )


def derive_channel_params(in_scale, w_scales, out_scale, acc_max_per_channel, max_shift=30):
    """Per-channel (mult[], shift[]) -- M = in_scale*w_scale[oc]/out_scale
    genuinely differs per output channel whenever weights are per-channel
    quantized."""
    mults, shifts = [], []
    for w_scale, acc_max in zip(w_scales, acc_max_per_channel):
        M = in_scale * w_scale / out_scale
        mult, shift = derive_mult_shift(M, acc_max, max_shift)
        mults.append(mult)
        shifts.append(shift)
    return mults, shifts


def derive_softmax_exp_shift(in_scale, beta=1.0):
    """Best available non-negative integer `exp_shift` for an exp8-LUT
    softmax kernel's `(score - max) >> exp_shift` rescale into exp8's Q6
    domain.

    Ideal (real-valued) shift = log2(1 / (64 * beta * in_scale)). When
    that value is negative, the shift-only design can't express a left
    shift, so this clamps to 0 -- undershoots the true dynamic range by
    roughly 2**|ideal| (see dscnn_reference.py's module docstring caveat 2
    for a worked example). Returned as a starting point, not a final
    answer -- worth checking empirically against real logits for any new
    model.
    """
    ideal = math.log2(1.0 / (64.0 * beta * in_scale))
    return max(0, round(ideal))


# ── SAME padding ─────────────────────────────────────────────────────────────

def same_padding(in_size, out_size, kernel, stride):
    """TF SAME padding: total padding split with any odd remainder on the
    'after' side."""
    total = max((out_size - 1) * stride + kernel - in_size, 0)
    before = total // 2
    return before, total - before


def write_padded_channel_plane(data_memory, base, H_padded, W_padded, pad_top, pad_left, H, W, plane, in_zp):
    """Fills one channel's full H_padded x W_padded plane into a
    data_memory dict (real data where it overlaps, in_zp everywhere else)
    in one pass -- the host-side border-prefill every spatial kernel's
    header comment describes, done directly rather than as a separate
    border-only step, since every cell needs exactly one of these two
    values anyway."""
    for r in range(H_padded):
        row_in = r - pad_top
        for c in range(W_padded):
            col_in = c - pad_left
            if 0 <= row_in < H and 0 <= col_in < W:
                v = plane[row_in * W + col_in]
            else:
                v = in_zp
            data_memory[base + r * W_padded + c] = v & 0xFFFFFFFF


def pad_plane(plane, H, W, H_padded, W_padded, pad_top, pad_left, zp):
    """Same border-prefill convention as write_padded_channel_plane, kept
    as plain signed ints (not wrapped into a data_memory dict with 32-bit
    masking) -- for host-only reference chains that feed direct Python
    integer math, not a memory model."""
    out = [0] * (H_padded * W_padded)
    for r in range(H_padded):
        row_in = r - pad_top
        for c in range(W_padded):
            col_in = c - pad_left
            out[r * W_padded + c] = (
                plane[row_in * W + col_in] if 0 <= row_in < H and 0 <= col_in < W else zp
            )
    return out


# ── Host-only integer primitives ────────────────────────────────────────────

def clamp_i8(x):
    """Matches alu.sv's CLAMP opcode (0x18) exactly: clamp to int8 range."""
    if x > 127:
        return 127
    if x < -128:
        return -128
    return x


def rescale(acc, mult, shift, out_zp):
    """The clamp(((acc*mult + round_bias) >> shift) + out_zp) line every
    conv/depthwise/pointwise/FC kernel ends with; round_bias derived
    in-kernel as 1<<(shift-1), same as every existing kernel."""
    return clamp_i8(((acc * mult + (1 << (shift - 1))) >> shift) + out_zp)
