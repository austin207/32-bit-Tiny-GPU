"""
Op inventory tool (Part 1c, Phase 0, step 4 -- the smallest useful slice
of the whole porter): walks a parsed ONNX graph against kernel_catalog.py
and reports, per node, whether a proven kernel template exists for it.
Pure static analysis -- no RTL, no kernel emission, no launches. Safe to
run against any real .onnx file to get an honest answer before investing
in porting it.
"""

from dataclasses import dataclass

try:
    from .kernel_catalog import CATALOG, classify
except ImportError:
    from kernel_catalog import CATALOG, classify


# Ops with no analog anywhere in this hardware/compiler -- genuine
# architectural walls (see Part 1c's plan section), not "no template yet"
# gaps. Reported with a distinct, more definitive reason than an ordinary
# unsupported op, so a report never implies "just needs a new kernel."
HARD_WALL_OPS = {
    "If": "data-dependent subgraph branching has no analog in this hardware "
          "or compiler (axelcc's `if` is a single depth-1 comparison inside "
          "one kernel body, not a mechanism to choose which subgraph runs)",
    "Loop": "data-dependent iteration count has no analog (axelcc `for` "
            "bounds must be a plain expression evaluated once per launch, "
            "not a graph-level control construct)",
    "Scan": "same structural wall as Loop",
    "LSTM": "not a hard wall, but not implemented -- needs porter/"
            "lstm_unroll.py (Phase 5): host-side fixed-timestep unrolling "
            "into sequential kernel launches is possible, but gate "
            "activations need DIV, which is stubbed to zero in the real "
            "ASIC synthesis flow (RTL-simulation-only, not real-hardware-"
            "portable) -- see gds/README.md",
    "GRU": "same caveat as LSTM",
    "RNN": "same caveat as LSTM",
}


@dataclass
class NodeReport:
    node_name: str
    op_type: str
    supported: bool
    matched_keys: list
    reason: str


def inventory(graph):
    """Returns list[NodeReport], one per node in the graph, in graph order."""
    op_types_in_catalog = {ot for spec in CATALOG for ot in spec.op_types}
    reports = []
    for node in graph.nodes:
        if node.op_type in HARD_WALL_OPS:
            reports.append(NodeReport(
                node.name, node.op_type, False, [], HARD_WALL_OPS[node.op_type],
            ))
            continue

        matches = classify(node, graph)
        if matches:
            reports.append(NodeReport(
                node.name, node.op_type, True, [m.key for m in matches], "",
            ))
            continue

        if node.op_type not in op_types_in_catalog:
            reason = f"no kernel template exists for op_type={node.op_type!r} at all"
        else:
            reason = (
                f"kernel template(s) exist for op_type={node.op_type!r} but "
                f"none match this node's shape/attrs -- see kernel_catalog.py "
                f"entries for op_type={node.op_type!r} and their `notes` for "
                f"exactly what shapes are supported"
            )
        reports.append(NodeReport(node.name, node.op_type, False, [], reason))

    return reports


def summarize(reports):
    total = len(reports)
    supported = sum(1 for r in reports if r.supported)
    return {
        "total": total,
        "supported": supported,
        "unsupported": total - supported,
        "fraction_supported": (supported / total) if total else 1.0,
    }


def format_report(reports):
    lines = []
    for r in reports:
        status = "OK  " if r.supported else "MISS"
        detail = ", ".join(r.matched_keys) if r.supported else r.reason
        lines.append(f"[{status}] {r.node_name:20s} {r.op_type:20s} {detail}")
    summary = summarize(reports)
    lines.append(
        f"\n{summary['supported']}/{summary['total']} nodes supported "
        f"({summary['fraction_supported']*100:.0f}%)"
    )
    return "\n".join(lines)
