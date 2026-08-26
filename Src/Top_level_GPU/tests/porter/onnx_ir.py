"""
ONNX graph parser + minimal typed IR (Part 1c, Phase 0, step 2).

Deliberately thin: this reads an .onnx file's GraphProto into a
topologically-ordered list of IRNode plus a name->IRTensor map (shapes,
dtypes, and quantization scale/zero-point where present), using only the
`onnx` pip package (schema/protobuf reader -- a permanent host dependency,
same status as the `tflite` package used for DS-CNN, not onnxruntime).
No graph execution, no shape inference beyond what's already recorded in
the model, no numeric computation -- that's op_inventory.py / the porter
Phases 1+ jobs. This module's only claim is "here is what op is at each
node, with what shapes/attributes/inputs/outputs, in dependency order."

Quantization info is extracted opportunistically: for QOperator-format
nodes (QLinearConv, QLinearMatMul, ...) the scale/zero-point initializer
inputs are resolved directly; for a plain float graph, IRTensor.scale/
zero_point stay None (import-only, not quantized -- porter_calibrate.py,
Phase 3, is what turns a float graph int8). QDQ-format graphs (explicit
QuantizeLinear/DequantizeLinear node pairs around float ops) are read
structurally (the Q/DQ nodes appear as ordinary IRNodes) but not yet
folded into their neighbor's scale/zero_point -- documented gap, not
silently mishandled: op_inventory.py reports QuantizeLinear/
DequantizeLinear as their own op_types like any other node.
"""

from dataclasses import dataclass, field

import onnx
from onnx import numpy_helper


@dataclass
class IRTensor:
    name: str
    shape: tuple  # tuple of int or None (None = unknown/symbolic dim)
    dtype: str  # onnx elem type name, e.g. "INT8", "FLOAT", "INT32"
    is_initializer: bool = False
    scale: list = None
    zero_point: list = None
    data: list = None  # flat row-major values, populated for initializers only
                        # (static graph data already in the file, same
                        # category as shape/dtype -- not "executing" the
                        # graph, see module docstring)


@dataclass
class IRNode:
    name: str
    op_type: str
    inputs: list
    outputs: list
    attrs: dict = field(default_factory=dict)


@dataclass
class IRGraph:
    nodes: list  # topologically ordered IRNode
    tensors: dict  # name -> IRTensor (initializers + activations + graph I/O)
    graph_inputs: list  # tensor names that are real graph inputs (not initializers)
    graph_outputs: list  # tensor names

    def node_by_output(self, tensor_name):
        for n in self.nodes:
            if tensor_name in n.outputs:
                return n
        return None


_ELEM_TYPE_NAMES = {v: k for k, v in onnx.TensorProto.DataType.items()}


def _dim_value(dim):
    if dim.HasField("dim_value"):
        return dim.dim_value
    return None  # symbolic/dynamic dim


def _value_info_tensor(vi, is_initializer=False):
    shape = None
    dtype = "UNKNOWN"
    t = vi.type.tensor_type
    if t.HasField("elem_type"):
        dtype = _ELEM_TYPE_NAMES.get(t.elem_type, str(t.elem_type))
    if t.HasField("shape"):
        shape = tuple(_dim_value(d) for d in t.shape.dim)
    return IRTensor(name=vi.name, shape=shape, dtype=dtype, is_initializer=is_initializer)


def _attr_value(attr):
    """Decode one onnx.AttributeProto to a plain Python value."""
    kind = attr.type
    if kind == onnx.AttributeProto.INT:
        return attr.i
    if kind == onnx.AttributeProto.FLOAT:
        return attr.f
    if kind == onnx.AttributeProto.STRING:
        return attr.s.decode()
    if kind == onnx.AttributeProto.INTS:
        return list(attr.ints)
    if kind == onnx.AttributeProto.FLOATS:
        return list(attr.floats)
    if kind == onnx.AttributeProto.STRINGS:
        return [s.decode() for s in attr.strings]
    if kind == onnx.AttributeProto.TENSOR:
        return numpy_helper.to_array(attr.t)
    return attr  # graph/sparse-tensor/etc attrs left as raw proto -- rare, not needed yet


def _topo_sort(node_protos):
    """Stable topological sort by data dependency (Kahn's algorithm).
    ONNX graphs are usually already in topo order, but this doesn't trust
    that -- initializers/graph inputs count as already-available."""
    produced_by = {}
    for i, n in enumerate(node_protos):
        for out in n.output:
            produced_by[out] = i

    indeg = [0] * len(node_protos)
    deps = [[] for _ in node_protos]  # deps[i] = node indices that must come before i
    for i, n in enumerate(node_protos):
        seen = set()
        for inp in n.input:
            if inp in produced_by and produced_by[inp] != i and produced_by[inp] not in seen:
                deps[i].append(produced_by[inp])
                seen.add(produced_by[inp])
        indeg[i] = len(deps[i])

    dependents = [[] for _ in node_protos]
    for i, dlist in enumerate(deps):
        for d in dlist:
            dependents[d].append(i)

    ready = [i for i in range(len(node_protos)) if indeg[i] == 0]
    order = []
    while ready:
        i = ready.pop(0)
        order.append(i)
        for j in dependents[i]:
            indeg[j] -= 1
            if indeg[j] == 0:
                ready.append(j)

    if len(order) != len(node_protos):
        raise ValueError("graph has a cycle or unresolved dependency -- cannot topo-sort")
    return [node_protos[i] for i in order]


# QOperator-format ops that carry (x_scale, x_zero_point, w_scale, w_zero_point,
# y_scale, y_zero_point) as extra scalar/1D-tensor inputs at fixed positions,
# per the ONNX quantized-op spec. Maps op_type -> input index of each.
_QOP_SCALE_ZP_INPUTS = {
    "QLinearConv": {"x": (1, 2), "w": (4, 5), "y": (6, 7)},
    "QLinearMatMul": {"x": (1, 2), "w": (4, 5), "y": (6, 7)},
}


def load_graph(path):
    model = onnx.load(path)
    onnx.checker.check_model(model, full_check=False)
    g = model.graph

    tensors = {}

    for init in g.initializer:
        arr = numpy_helper.to_array(init)
        tensors[init.name] = IRTensor(
            name=init.name,
            shape=tuple(arr.shape),
            dtype=_ELEM_TYPE_NAMES.get(init.data_type, str(init.data_type)),
            is_initializer=True,
            data=arr.flatten().tolist(),
        )

    graph_inputs = []
    for vi in g.input:
        if vi.name in tensors:
            continue  # some exporters list initializers in graph.input too
        tensors[vi.name] = _value_info_tensor(vi)
        graph_inputs.append(vi.name)

    graph_outputs = [vi.name for vi in g.output]
    for vi in g.output:
        if vi.name not in tensors:
            tensors[vi.name] = _value_info_tensor(vi)

    for vi in g.value_info:
        if vi.name not in tensors:
            tensors[vi.name] = _value_info_tensor(vi)

    ordered_protos = _topo_sort(list(g.node))

    nodes = []
    for i, n in enumerate(ordered_protos):
        attrs = {a.name: _attr_value(a) for a in n.attribute}
        node_name = n.name or f"{n.op_type}_{i}"
        nodes.append(IRNode(
            name=node_name,
            op_type=n.op_type,
            inputs=list(n.input),
            outputs=list(n.output),
            attrs=attrs,
        ))
        for out in n.output:
            if out not in tensors:
                tensors[out] = IRTensor(name=out, shape=None, dtype="UNKNOWN")

    # Opportunistic QOperator scale/zero-point resolution.
    def const_val(name):
        t = tensors.get(name)
        return t.data if (t is not None and t.is_initializer) else None

    for node in nodes:
        spec = _QOP_SCALE_ZP_INPUTS.get(node.op_type)
        if spec is None:
            continue
        for role, (scale_idx, zp_idx) in spec.items():
            if role == "y":
                target_names = node.outputs[:1]
            elif role == "x":
                target_names = node.inputs[:1]
            else:  # "w"
                target_names = node.inputs[3:4]
            if not target_names or scale_idx >= len(node.inputs):
                continue
            scale = const_val(node.inputs[scale_idx])
            zp = const_val(node.inputs[zp_idx]) if zp_idx < len(node.inputs) else None
            tname = target_names[0]
            if tname in tensors and scale is not None:
                t = tensors[tname]
                t.scale = scale if isinstance(scale, list) else [scale]
                t.zero_point = (zp if isinstance(zp, list) else [zp]) if zp is not None else [0]

    return IRGraph(nodes=nodes, tensors=tensors, graph_inputs=graph_inputs, graph_outputs=graph_outputs)
