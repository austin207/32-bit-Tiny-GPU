---

## Back-to-back LDR stale LSU latch bug

### Context

Phase 8 added the first multi-instruction kernel that issues two consecutive
LDR instructions:

```text
Instruction 0: LDR R1, THREAD_IDX, 0   load W_row_i
Instruction 1: LDR R2, THREAD_IDX, 4   load x
Instruction 2: DOT4 R3, R1, R2
...
```

### Symptom

```text
y[0] = 95   expected 20
y[1] = 95   expected 48
y[2] = 127  expected 25
y[3] = 127  expected 8
```

These values exactly matched `CLAMP(SAR(DOT4(W_row_i, W_row_i), 8))`, not
`CLAMP(SAR(DOT4(W_row_i, x), 8))`. Both operands to DOT4 were W_row_i,
meaning R2 = R1 = W_row_i instead of R2 = x.

Cocotb debug confirmed correct memory addresses for both LDR instructions.
Both loads accessed the correct physical addresses. The memory model returned
the correct data. The fault was in register writeback, not memory access.

### Root cause

The `lsu_done_latch` in `Src/core/core.sv` was cleared only when `lsu_en`
was asserted (when the scheduler launches a new memory request). For
back-to-back LDRs, this is too late.

Timeline:

```text
Cycle N:    LDR R1 completes. lsu_done_latch = all 1s.
Cycle N+k:  Scheduler fetches LDR R2. lsu_en fires. lsu_done_latch cleared.
Cycle N+k+1: Scheduler enters WAIT.
             BUT: lsu_done_latch is checked before lsu_en clears it,
             so all_done = 1 on the very first cycle in WAIT.
             Scheduler exits WAIT immediately with stale lsu_read_data.
```

The second LDR left the WAIT state before the memory response arrived,
using lsu_read_data still holding W_row_i from the first LDR.

### Fix

In `Src/core/core.sv`, the latch clear logic was changed to detect
a newly fetched LDR or STR instruction and clear stale completion bits
before the scheduler reaches WAIT:

```systemverilog
always_ff @(posedge clk or posedge rst) begin
    if (rst) begin
        lsu_done_latch <= '0;
    end else begin
        if (done && ((instruction_raw[31:26] == 6'h0F) ||
                     (instruction_raw[31:26] == 6'h10))) begin
            // New LDR/STR detected at fetch: clear stale bits immediately.
            lsu_done_latch <= '0;
        end else if (lsu_en) begin
            // Memory request launch: also clear defensively.
            lsu_done_latch <= '0;
        end else begin
            for (int i = 0; i < THREADS_PER_CORE; i++) begin
                if (lsu_done_raw[i]) begin
                    lsu_done_latch[i] <= 1'b1;
                end
            end
        end
    end
end
```

The key is `done && instruction_raw[31:26] == LDR/STR opcode`. When the
fetcher signals done and the incoming instruction is a memory op, the latch
is cleared one full scheduler state ahead of when lsu_en fires.

### Files changed

```text
Src/core/core.sv
```

### Verification

```text
Phase 8 Q8 MLP inference: PASS
  mem[8]  = 20
  mem[9]  = 48
  mem[10] = 25
  mem[11] = 8

kernel_cycles = 103
Full suite: all tests passing
```

### Debug instrumentation used

A temporary `[COREDBG]` block was added to `test_mlp_inference` to read
`reg_data1`, `reg_data2`, and ALU output directly before DOT4 execution.
Before the fix it showed `reg_data2 = W_row_i`. After the fix it showed
`reg_data2 = 0x117f2a55` (x).

The debug block was removed before the final commit.

### Lesson

For multi-cycle pipeline stages, clearing latched state on the NEXT instruction
fetch is not always safe. The stale state must be cleared at the EARLIEST
possible detection point — in this case, when the fetcher reports a new
LDR/STR opcode, not when the scheduler fires lsu_en.

---

## LDR base register constraint — RESOLVED (confirmed stale)

### Original claim

Earlier documentation stated that in multi-thread SIMT mode (blockDim > 1),
LDR/STR base registers must be R29/R30/R31. Using R0-R28 as base was
described as producing incorrect addresses.

### Resolution

The constraint was a misdiagnosis. The symptoms were caused entirely by the
stale lsu_done_latch bug documented above. After that fix, general-purpose
register bases work correctly in all configurations.

Verified by test_ldr_regbase_broadcast in test_top_level_gpu.py:

```text
Config  : 1 block, 4 threads (blockDim = 4)
Kernel  : CONST R6=4 | LDR R1, R6, 0 | STR R1, THREAD_IDX, 8 | RET
Pre-load: mem[4] = 0x12345678

Result:
  thread 0 | mem[8]  = 0x12345678  PASS
  thread 1 | mem[9]  = 0x12345678  PASS
  thread 2 | mem[10] = 0x12345678  PASS
  thread 3 | mem[11] = 0x12345678  PASS

kernel_cycles = 55
```

All 4 threads loaded from the same address via R6 base. Round-robin
memory controller serialized the 4 requests correctly. lsu_done_latch
accumulated all 4 completions before scheduler exited WAIT.

### Files updated

```text
assembler/examples/phase8_mlp_inference.c   (stale constraint comment removed)
docs/debug_log.md                           (this entry)
Src/Top_level_GPU/test_top_level_gpu.py     (two new tests added)
assembler/examples/phase9_ldr_regbase_single.c
assembler/examples/phase9_ldr_regbase_broadcast.c
```

### ISA constraint status

No LDR/STR base register restriction exists. R0-R31 all valid as base
in single-thread and multi-thread SIMT configurations.

---

## Core-3 data corruption under 4-way concurrent block execution (RETRACTED -- not an RTL bug)

**Update:** traced address-by-address after the initial report below and
found the real cause: a test-authoring bug in `test_sobel_edge.py`, not
RTL. That test used `in_base=0` for an 18x18 (324-word) padded image,
which silently overlaps `PARAM_BASE` (`0x100` = 256, see
`Src/Top_level_GPU/tests/common.py`) -- the kernel's own 6 parameters
(`in_base, out_base, w_gx_base, w_gy_base, W_out, W_padded`) live at
words 256-261. Any padded-pixel address >= 256 read back a stale
parameter value instead of the intended (zero) pixel. This only started
happening once the image was large enough for its padded region to reach
address 256, which is exactly the H=16+ / num_blocks>=4 threshold that
made it look like a concurrency-triggered RTL bug -- traced with
`data_memory_model(..., debug=True)` and confirmed: `mem[257] =>
0x00002000` was `out_base`'s own parameter value (`0x101` = word 257),
not garbage. Fixed by moving `in_base` to `0x1000`, clear of both
`PARAM_BASE` and the accel ctrl window (`0x1F0-0x1FF`); re-ran at
H=24/num_blocks=6 (full 4-core concurrency, two dispatch waves) and it
passed bit-exact. **No RTL changes are needed.** Left the original
(incorrect) report below for the record -- the diagnostic process itself
(ruling out compiler/testbench-loop causes, tracing to a specific
address) was sound; the conclusion it initially pointed toward was wrong
because a live hypothesis (address-space collision with kernel params)
hadn't been checked yet.

### Original (incorrect) report

### Context

Found during bring-up of `sobel_edge.axelc` (Sobel edge-detection kernel,
axelcc/examples/sobel_edge.axelc), the first kernel in this codebase where
every block reads a shared, identical set of addresses (the 9-word Gx/Gy
weight arrays) instead of per-block-disjoint memory regions the way every
prior kernel (DS-CNN depthwise/pointwise conv, attention, MLP/matmul
phases) has always been structured. Row-parallel: block b, thread t
computes output row `b*4 + t`; `num_blocks = H/4`.

### Symptom

With `num_blocks = 4` (H=16, exactly filling all 4 cores in a single
dispatch wave, no waiting for a core to free up), output rows 12-15 --
exactly block 3 / core 3's rows -- contain garbage nonzero values on a
subset of columns. Confirmed **data-independent**: replacing the test
image with a perfectly flat all-zero field (centered convention, zero
gradient everywhere by construction, correct output is 0 at every pixel)
still produces nonzero garbage at the same rows:

```text
flat-field H=16: num nonzero (should be 0): 21 / 256
  (12,3)=127  (12,4)=127  (12,5)=127  (12,6)=127  (12,7)=127  (12,8)=68  (12,9)=36
  (13,3)=127  (13,4)=127  (13,5)=127  (13,6)=127  (13,7)=127  (13,8)=32  (13,9)=36
  (14,3)=127  (14,4)=127  (14,5)=127  (14,6)=127  (14,7)=127  (14,8)=68
```

Row 15 (thread 3 of block 3) is clean. Rows 0-11 (cores 0/1/2) are clean.
Columns 0-2 and 10-15 within the affected rows are also clean -- only a
mid-loop column window on 3 of the 4 threads in core 3 is affected.

### What's been ruled out

- **Not a compiler/codegen bug.** Manually disassembled `sobel_edge.hex`
  (opcode table from `docs/isa.md`) end to end -- register allocation is
  clean, no aliasing, no stale-register reuse (gx=R9, gy=R10 stay live and
  distinct through both `fma` calls, temp R20/R21 always written
  immediately before use). Confirmed correct at 8x8 (num_blocks=2, PASS,
  0/64 diffs) and 12x12 (num_blocks=3, PASS, 0/144 diffs) with identical
  compiled binary and identical logic -- only the block/core count changed.
- **Not image-data-dependent.** Reproduces with an all-zero flat field
  where the correct answer has no data dependency at all.
- **Not the cocotb memory model.** `data_memory_model` in
  `tests/memory_models.py` serves each core's `mc` (mem_controller)
  hierarchically and independently (real per-core `req`/`resp` signals,
  no shared arbitration in the model) -- a same-address read from two
  cores is just two independent dict reads, not a race in the testbench.
- **Not simply "core 3 is broken."** `dscnn_dwconv` already exercises
  `num_blocks=4` (C=16 case) successfully across all 4 cores including
  core 3 in the verified full DS-CNN chain (commit `fd17e29`). The
  distinguishing factor is specifically *concurrent cross-core reads to
  the same shared address* (the weight arrays), which no prior kernel in
  this codebase has ever done -- every previous multi-block kernel used
  per-block-disjoint addressing (e.g. `w_base + channel*9 + tap`).

### Root cause

**Not yet identified** -- this needs RTL-level investigation (waveform
trace on `core_gen[3]`, focused on the cycles where all 4 cores are
issuing memory requests concurrently to the shared read-only weight
addresses). Leading candidates worth checking first, ranked by how well
they fit the "core 3 only, mid-loop columns only, thread 3 clean" shape:

1. Something specific to `mem_controller.sv`'s round-robin FSM state
   interacting badly with the *value* of a concurrently-read address that
   happens to be identical to what another core is reading in the same
   cycle (not a testbench-model issue, since the model already proved
   clean same-address concurrent reads -- but real RTL might latch/forward
   something address-content-dependent that the model doesn't emulate).
2. A per-core instantiation issue specific to `core_gen[3]` (last
   `generate` instance) -- worth diffing core 3's synthesized/simulated
   connections against core 0-2's for any generate-loop indexing bug.
3. Scheduler/dispatcher timing that only manifests when all 4
   `core_start` signals fire the same cycle (dispatcher's "launch into
   every free core the same cycle" path, only exercised end-to-end here
   for the first time with this exact overlapping-read shape).

### Repro

```text
Src/Top_level_GPU/tests/test_sobel_edge.py demonstrates a clean pass at
H=12 (num_blocks=3). To reproduce the bug, change H,W to 16 in that test
(or larger) and rerun -- diffs will appear at rows [4*3 .. 4*3+2].
```

### Status

Not fixed. `test_sobel_edge.py` deliberately stays at H=12 (num_blocks=3)
so `make test` remains green while this is open -- not a workaround, a
known limitation until the RTL is debugged. Once fixed, widen that test
back to H>=16 to add 4-core-concurrency coverage.

---

## Porter capstone: launch plan built as one batch read back zeros instead of real RTL output (FIXED, host-tooling bug not RTL)

### Context

Part 1c's model-porter capstone (`test_porter_dscnn_autoderive.py`)
auto-derives DS-CNN's entire 11-kernel-launch pipeline and runs it
against real RTL, expected to match `test_dscnn_chain.py`'s hand-written
pipeline bit-exact. Every individual number the auto-derivation produces
(weights, bias_eff, mult, shift, in_zp, out_zp, padding shapes -- all of
it) had already been independently verified bit-exact against the real
model's reference values in pure-Python tests before this RTL run.

### Symptom

The real RTL run completed (17 minutes wall-clock, 6.56M cycles, no
timeout/crash) but the final softmax output was wrong -- suspiciously
*flat*: `rtl_out` spanned only [-117,-110] (range 7) vs. the correct
`host_out` spanning [-122,-85] (range 37), consistent with the FC layer
receiving a much less discriminative signal than it should have.

### Root cause

`launch_plan.py`'s `build_dscnn_launch_plan` (as originally written)
built the ENTIRE 11-step launch plan as one synchronous Python function
call, before any kernel had actually been launched on the DUT. For
depthwise stages, host-side repadding needs to read back the PREVIOUS
stage's real output (`read_plane(data_memory, prev_out_base + ...)`
inside `write_padded_channel_plane`'s caller) -- but since the whole
plan was built upfront, `prev_out_base` pointed at an address nothing
had written yet (real RTL execution for stem/dw0/pw0/etc. only happens
AFTER the plan-building function returns), so every depthwise stage's
input past the very first one was silently padded from zeros/garbage
instead of the real prior activation.

`test_dscnn_chain.py`'s original hand-written code never had this bug
because it naturally interleaves: launch stem, `await` its real
completion, THEN build dw0's padded input (data_memory now genuinely
holds stem's real output), launch dw0, await, etc. Phase 1's pure-Python
tests for the extracted `build_dscnn_launch_plan` function didn't catch
this either -- they checked address/value correctness using a synthetic
all-zero/all-one image and only spot-checked STEM's padding (the one
stage whose input comes directly from `features_int8`, never from a
read-back of a previous stage's output) -- a real blind spot in test
design, not just in the implementation.

### Fix

Converted `build_dscnn_launch_plan` into a generator,
`iter_dscnn_launch_plan`, that yields one `LaunchStep` at a time. The
caller drives real RTL execution (`await launch_kernel(...)`) between
each `next()`/loop iteration via a plain `for step in
iter_dscnn_launch_plan(...): ...` loop -- Python generators only resume
past a `yield` when the caller asks for the next item, which a `for`
loop only does after the current iteration's body (including the
`await`) has fully run. `data_memory`/`alloc` are now caller-supplied
(not returned), so the caller's real RTL writes and the generator's
future read-backs share the same mutable dict by construction.

Added `test_repad_reads_caller_supplied_stage_output` to
`test_launch_plan.py` -- the test that would have caught this: drives
the generator step by step, injects a distinctive fake "RTL output"
right after the stem step (mirroring what a real `await
launch_kernel(...)` would leave in `data_memory`), and confirms dw0's
padded input actually reflects it. All prior Phase 1 tests still pass
unmodified in behavior (only updated to the new generator call shape).

### Files changed

```text
Src/Top_level_GPU/tests/porter/launch_plan.py
Src/Top_level_GPU/tests/porter/test_launch_plan.py
Src/Top_level_GPU/tests/porter/test_porter_dscnn_autoderive.py
```

### Verification

Full porter test suite (23 tests) green after the fix. Capstone RTL
re-run (real WAV file, real RTL, 6,565,826 cycles, ~18.4 min wall-clock):
`rtl_out == host_out` bit-for-bit, all 18 softmax output elements
identical:
```text
rtl_out =[-122,-119,-85,-96,-121,-117,-119,-107,-120,-121,-118,-116,-114,-112,-119,-119,-113,-118]
host_out=[-122,-119,-85,-96,-121,-117,-119,-107,-120,-121,-118,-116,-114,-112,-119,-119,-113,-118]
```
Confirms the porter's ONNX-graph-driven derivation produces a real RTL
pipeline output identical to `test_dscnn_chain.py`'s independent
hand-written pipeline. Part 1c Phase 2 capstone: PASSED.