"""
Host-side tooling for the Sobel edge-detection kernel (sobel_edge.axelc).

Mirrors dscnn_reference.py's role for the DS-CNN pipeline: image generation,
a bit-exact integer reference implementation (same arithmetic as the
in-kernel fma/relu/clamp sequence, so a match here is a real correctness
check, not just "close enough"), padding, and -- new for this kernel --
rendering the input/output buffers to actual viewable PNG files. No PIL/
Pillow dependency: PNG's compressed-scanline format only needs zlib, which
is in the Python stdlib, so the writer below is fully self-contained.
"""

import struct
import zlib

import numpy as np

# Sobel 3x3 kernels, tap = kh*3 + kw (row-major, matches sobel_edge.axelc's
# tap/3, tap%3 decode).
GX_WEIGHTS = [-1, 0, 1, -2, 0, 2, -1, 0, 1]
GY_WEIGHTS = [-1, -2, -1, 0, 0, 0, 1, 2, 1]


def clamp_int8(x):
    """Same saturation as alu.sv opcode 0x18 (CLAMP)."""
    if x > 127:
        return 127
    if x < -128:
        return -128
    return x


def relu(x):
    return x if x > 0 else 0


def make_test_image(H, W, pattern="circle"):
    """
    Synthetic grayscale test image (uint8, 0..255), deterministic (no
    external file dependency -- axelcc has no real-world image dataset the
    way the DS-CNN phase had the voice-fan-controller WAV corpus, so a
    generated image is the right substitute here). "circle" gives a clean,
    visually obvious edge ring; useful for eyeballing the rendered PNG.
    """
    yy, xx = np.mgrid[0:H, 0:W]
    if pattern == "circle":
        cy, cx = H / 2.0, W / 2.0
        r = min(H, W) / 3.0
        dist = np.sqrt((yy - cy) ** 2 + (xx - cx) ** 2)
        img = np.where(dist < r, 220, 40).astype(np.uint8)
    elif pattern == "checkerboard":
        block = max(1, min(H, W) // 8)
        img = (((yy // block) + (xx // block)) % 2 * 200 + 20).astype(np.uint8)
    else:
        raise ValueError(f"unknown pattern {pattern!r}")
    return img


def center(img_u8):
    """uint8 [0,255] -> signed int8 [-128,127], this project's TFLite-style
    symmetric convention (zero_point = 0 at pixel value 128)."""
    return img_u8.astype(np.int32) - 128


def pad_with_zero_point(img_signed, pad=1):
    """Border-pad with 0 (the zero-point of the centered convention), same
    host-side padding idiom as the DS-CNN kernels -- axelcc's `if` can't
    express a 2D bounds check in one comparison."""
    H, W = img_signed.shape
    padded = np.zeros((H + 2 * pad, W + 2 * pad), dtype=np.int32)
    padded[pad:pad + H, pad:pad + W] = img_signed
    return padded


def sobel_reference(img_u8):
    """
    Bit-exact reference: same integer arithmetic as sobel_edge.axelc
    (fma accumulate, relu-based abs, clamp), computed independently in
    Python/numpy rather than derived from the kernel itself.
    Returns int8 output, same shape as img_u8.
    """
    H, W = img_u8.shape
    padded = pad_with_zero_point(center(img_u8), pad=1)
    out = np.zeros((H, W), dtype=np.int32)
    for row in range(H):
        for col in range(W):
            gx = 0
            gy = 0
            for tap in range(9):
                kh, kw = tap // 3, tap % 3
                pix = int(padded[row + kh, col + kw])
                gx += pix * GX_WEIGHTS[tap]
                gy += pix * GY_WEIGHTS[tap]
            mag = relu(gx) + relu(-gx) + relu(gy) + relu(-gy)
            out[row, col] = clamp_int8(mag)
    return out


def to_data_memory(padded_signed, base, data_memory):
    """Flatten a padded (H_padded, W_padded) int32 array into data_memory
    starting at `base`, row-major -- matches sobel_edge.axelc's
    (row+tap/3)*W_padded + (col+tap%3) addressing."""
    H_padded, W_padded = padded_signed.shape
    for r in range(H_padded):
        for c in range(W_padded):
            data_memory[base + r * W_padded + c] = int(padded_signed[r, c]) & 0xFFFFFFFF


def signed_int8_to_u8_display(mag_int8_array):
    """Map the clamped [0,127] magnitude (edge maps never go negative --
    it's a sum of relu() outputs) to a full-contrast [0,255] uint8 image
    for rendering: doubling gives more visible contrast than a plain +128
    offset would for what is normally a sparse, mostly-dark edge map."""
    mag = np.clip(mag_int8_array, 0, 127).astype(np.int32)
    return np.clip(mag * 2, 0, 255).astype(np.uint8)


def write_png_grayscale(path, img_u8):
    """
    Minimal, dependency-free 8-bit grayscale PNG writer (stdlib zlib only,
    no PIL) -- this is the actual "render the image" step: takes a 2D
    uint8 array and produces a real, openable image file.
    """
    H, W = img_u8.shape

    def chunk(tag, data):
        c = tag + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xFFFFFFFF)

    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", W, H, 8, 0, 0, 0, 0)  # bit depth 8, color type 0 (grayscale)

    raw = bytearray()
    for row in range(H):
        raw.append(0)  # filter type 0 (none) per scanline
        raw.extend(img_u8[row].tobytes())
    idat = zlib.compress(bytes(raw), 9)

    with open(path, "wb") as f:
        f.write(sig)
        f.write(chunk(b"IHDR", ihdr))
        f.write(chunk(b"IDAT", idat))
        f.write(chunk(b"IEND", b""))
