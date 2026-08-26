import os

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge

from .common import init_bus, launch_kernel, set_params
from .memory_models import program_memory_model, data_memory_model
from .sobel_tooling import (
    GX_WEIGHTS,
    GY_WEIGHTS,
    center,
    make_test_image,
    pad_with_zero_point,
    signed_int8_to_u8_display,
    sobel_reference,
    to_data_memory,
    write_png_grayscale,
)


def load_hex_file(path):
    instructions = {}
    with open(path) as f:
        for i, line in enumerate(f):
            line = line.strip()
            if line:
                instructions[i] = int(line, 16)
    return instructions


HEX_PATH = os.path.abspath(
    os.path.join(
        os.path.dirname(__file__),
        "../../../assembler/builds/hex/sobel_edge.hex"
    )
)

OUTPUT_DIR = os.path.join(os.path.dirname(__file__), "sobel_output")


def u32_to_signed8(word):
    """Kernel output is a CLAMP result, always in [-128,127] -- unpack the
    low byte as signed."""
    v = word & 0xFF
    return v - 256 if v >= 128 else v


@cocotb.test()
async def test_sobel_edge(dut):
    """
    Real (not toy) end-to-end test for the Sobel edge-detection kernel:
    generates a 12x12 synthetic grayscale image (a filled circle -- gives
    a visually obvious edge ring), runs sobel_edge.axelc on real RTL, and
    checks the output bit-exact against sobel_reference() -- an
    independent Python/numpy implementation of the same fma/relu/clamp
    arithmetic, not derived from the kernel or the RTL. Also renders both
    the input and the GPU's actual output to PNG files under
    sobel_output/ (this project's first "look at the actual computed
    image" test, mirroring the DS-CNN chain test's "verify against a real
    interpreter" discipline but for a task where the human eye is itself
    a legitimate check).

    H=12 is deliberately kept at num_blocks=H/4=3, NOT 4 -- diagnosed
    during this kernel's bring-up (see docs/known_issues.md /
    project_sobel_4core_corruption memory): with exactly 4 blocks
    concurrent on all 4 cores, core 3 produces data-independent garbage
    on a subset of columns (reproduced even with an all-zero input whose
    correct output is 0 everywhere). 2-3 concurrent blocks are clean.
    This is a real RTL bug, not a kernel/compiler bug -- flagged
    separately for the user's own RTL debugging, not routed around
    silently. Once fixed, this test should be widened back to H>=16 to
    exercise full 4-core concurrency.
    """
    H, W = 12, 12
    pad = 1
    H_padded, W_padded = H + 2 * pad, W + 2 * pad

    in_base, out_base = 0, 0x2000
    w_gx_base, w_gy_base = 0x3000, 0x3020

    img = make_test_image(H, W, pattern="circle")
    padded = pad_with_zero_point(center(img), pad=pad)

    data_memory = {}
    to_data_memory(padded, in_base, data_memory)
    for tap in range(9):
        data_memory[w_gx_base + tap] = GX_WEIGHTS[tap] & 0xFFFFFFFF
        data_memory[w_gy_base + tap] = GY_WEIGHTS[tap] & 0xFFFFFFFF

    init_bus(dut)
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    await RisingEdge(dut.clk)

    instructions = load_hex_file(HEX_PATH)
    instructions_ref = [instructions]
    cocotb.start_soon(program_memory_model(dut, instructions_ref))
    cocotb.start_soon(data_memory_model(dut, data_memory))

    set_params(data_memory, in_base, out_base, w_gx_base, w_gy_base, W, W_padded)

    cyc = await launch_kernel(
        dut, instructions_ref, instructions, num_blocks=H // 4, blockDim=4
    )
    assert cyc is not None, "TIMEOUT: sobel_edge did not finish"

    got = [
        [u32_to_signed8(data_memory.get(out_base + row * W + col, 0)) for col in range(W)]
        for row in range(H)
    ]
    import numpy as np
    got_arr = np.array(got, dtype=np.int32)

    expected_arr = sobel_reference(img)

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    write_png_grayscale(os.path.join(OUTPUT_DIR, "sobel_input.png"), img)
    write_png_grayscale(
        os.path.join(OUTPUT_DIR, "sobel_output_gpu.png"),
        signed_int8_to_u8_display(got_arr),
    )

    assert np.array_equal(got_arr, expected_arr), (
        f"sobel_edge: GPU output != reference.\n"
        f"GPU:\n{got_arr}\nReference:\n{expected_arr}\n"
        f"diff at: {np.argwhere(got_arr != expected_arr).tolist()}"
    )
    cocotb.log.info(
        f"sobel_edge PASSED: bit-exact vs reference, "
        f"{cyc} cycles, rendered to {OUTPUT_DIR}/"
    )
