"""
Graph-driven memory-layout planner (Part 1c, Phase 1, step 6). Generalizes
test_dscnn_chain.py's AddrAlloc/write_array/read_plane (a hand-driven bump
allocator + memory-dict helpers) so the same mechanism can be driven from
a parsed IRGraph instead of hand-written per-layer alloc() calls.

Deliberately scoped to SIZES and ADDRESSES only, not VALUES: at this
planning stage we know each buffer's word count from IR tensor shapes
(weight tensor shape, output tensor shape) and each matched KernelSpec's
packing convention (1-per-word vs 4-per-word dot4 packing), but not the
real weight/bias/mult/shift numbers -- those need actual initializer data
plus quant_layout.py's derivation math, which is launch_plan.py's job
(Phase 2), operating on the plan this module produces.
"""

import math
from dataclasses import dataclass, field

try:
    from .kernel_catalog import classify, _matmul_shape, _conv_weight_shape
except ImportError:
    from kernel_catalog import classify, _matmul_shape, _conv_weight_shape


ACCEL_CTRL_BASE = 0x1F0
ACCEL_CTRL_TOP = 0x1FF
DEFAULT_START = 0x200  # past the accelerator's ctrl-reg window, same convention
                        # test_dscnn_chain.py uses -- see project memory
                        # project_accel_ctrl_address_ceiling.md


class AddrAlloc:
    """Simple bump allocator for data_memory addresses. Direct port of
    test_dscnn_chain.py's AddrAlloc -- same behavior, moved here so any
    graph-driven plan (not just the hand-written DS-CNN chain) can share
    it."""

    def __init__(self, start=DEFAULT_START):
        self.cursor = start

    def alloc(self, size):
        if size <= 0:
            raise ValueError(f"alloc size must be positive, got {size}")
        addr = self.cursor
        self.cursor += size
        return addr


def u32_to_signed(word):
    """Local copy of common.py's u32_to_signed -- kept here rather than
    importing common.py, which pulls in cocotb at module scope; this
    module stays usable from pure-Python (RTL-free) tooling and tests."""
    word &= 0xFFFFFFFF
    return word - (1 << 32) if word & 0x80000000 else word


def write_array(data_memory, base, values):
    for i, v in enumerate(values):
        data_memory[base + i] = v & 0xFFFFFFFF


def read_plane(data_memory, base, length):
    return [u32_to_signed(data_memory.get(base + i, 0)) for i in range(length)]


# ── Graph-driven sizing ──────────────────────────────────────────────────────
#
# How many words each param buffer needs, per matched kernel key, computed
# from IR tensor SHAPES (not real data). Mirrors the exact packing
# conventions quant_layout.pack_taps_flat/pack4_taps use -- kept in sync
# with kernel_catalog.py's `notes` for each entry rather than re-deriving
# packing logic independently.

def _prod(shape):
    r = 1
    for d in shape:
        if d is None:
            return None
        r *= d
    return r


def _conv_weight_words(node, graph, packed4):
    w_shape = _conv_weight_shape(node, graph)  # [Cout, Cin/group, KH, KW]
    if w_shape is None:
        return None
    Cout, Cin_g, KH, KW = w_shape
    taps = Cin_g * KH * KW
    if packed4:
        if taps % 4 != 0:
            raise ValueError(f"{node.name}: {taps} taps not a multiple of 4, can't dot4-pack")
        return Cout * (taps // 4)
    return Cout * taps


def _dense_weight_words(node, graph):
    _, K, N = _matmul_shape(node, graph)  # transA/transB-aware, matches kernel_catalog's own classify logic
    if K is None or N is None:
        return None
    if K % 4 != 0:
        raise ValueError(f"{node.name}: Cin={K} not a multiple of 4, can't dot4-pack")
    return N * (K // 4)


@dataclass
class BufferSpec:
    name: str  # e.g. "w", "bias", "mult", "shift", "out"
    words: int


@dataclass
class NodeLayout:
    node_name: str
    kernel_key: str
    buffers: list  # list[BufferSpec], sizes only -- addresses filled in by plan_graph_layout
    addresses: dict = field(default_factory=dict)  # buffer name -> address, filled in below


# Per-kernel-key sizing rule: (needs_weights, packed4, needs_bias_mult_shift)
_SIZING = {
    "conv_full_cin1_5x3":  dict(weight_words=lambda n, g: _conv_weight_words(n, g, packed4=False), per_channel=True),
    "conv_depthwise_3x3":  dict(weight_words=lambda n, g: _conv_weight_words(n, g, packed4=False), per_channel=True),
    "conv_pointwise_1x1":  dict(weight_words=lambda n, g: _conv_weight_words(n, g, packed4=True),  per_channel=True),
    "dense_single_row":    dict(weight_words=_dense_weight_words, per_channel=True),
    "global_max_pool":     dict(weight_words=None, per_channel=False),
    "softmax_general_n":   dict(weight_words=None, per_channel=False),
}


def _cout(node, graph, kernel_key):
    if kernel_key == "dense_single_row":
        _, _, N = _matmul_shape(node, graph)
        return N
    w_shape = _conv_weight_shape(node, graph)
    return w_shape[0] if w_shape else None


def node_buffers(node, graph, spec):
    """Returns list[BufferSpec] for one matched node -- sizes only, no
    addresses. `spec` is the KernelSpec kernel_catalog.classify() matched."""
    rule = _SIZING.get(spec.key)
    if rule is None:
        return []  # kernel keys not in this table (e.g. narrow attention
                    # kernels) aren't part of the graph-driven layout path
                    # yet -- launch_plan.py handles those specially, not a
                    # silent size-0 bug.

    buffers = []
    if rule["weight_words"] is not None:
        words = rule["weight_words"](node, graph)
        if words is not None:
            buffers.append(BufferSpec("w", words))
    if rule["per_channel"]:
        Cout = _cout(node, graph, spec.key)
        if Cout is not None:
            buffers.append(BufferSpec("bias", Cout))
            buffers.append(BufferSpec("mult", Cout))
            buffers.append(BufferSpec("shift", Cout))
    return buffers


def plan_graph_layout(graph, start=DEFAULT_START):
    """Walks graph.nodes in topo order; for every node classify() matches
    to exactly one KernelSpec with a sizing rule, allocates addresses for
    its weight/bias/mult/shift buffers (NOT its input/output activation
    buffers -- those depend on producer/consumer chaining decisions
    launch_plan.py makes, e.g. whether an upstream output is reused
    in-place). Returns (alloc, list[NodeLayout]).

    Nodes with zero, or more than one, kernel_catalog match are skipped
    (not silently defaulted) -- callers should cross-check against
    op_inventory.inventory() first for the full supported/unsupported
    picture; this function's job is address planning for the
    unambiguous, supported subset only.
    """
    alloc = AddrAlloc(start)
    layouts = []

    for node in graph.nodes:
        matches = classify(node, graph)
        if len(matches) != 1:
            continue
        spec = matches[0]
        buffers = node_buffers(node, graph, spec)
        if not buffers:
            continue

        layout = NodeLayout(node_name=node.name, kernel_key=spec.key, buffers=buffers)
        for b in buffers:
            layout.addresses[b.name] = alloc.alloc(b.words)
        layouts.append(layout)

    return alloc, layouts


def regions_overlap(a_start, a_len, b_start, b_len):
    return a_start < b_start + b_len and b_start < a_start + a_len


def check_no_overlaps(layouts):
    """Raises AssertionError with the two offending buffers if any
    allocated region overlaps another -- the core correctness property a
    bump allocator must never violate."""
    regions = []
    for layout in layouts:
        for b in layout.buffers:
            addr = layout.addresses[b.name]
            regions.append((f"{layout.node_name}.{b.name}", addr, b.words))

    for i in range(len(regions)):
        for j in range(i + 1, len(regions)):
            name_a, start_a, len_a = regions[i]
            name_b, start_b, len_b = regions[j]
            if regions_overlap(start_a, len_a, start_b, len_b):
                raise AssertionError(f"overlapping regions: {name_a} and {name_b}")
