"""
Universal AI-model porter: parses an ONNX graph and drives this GPU's
existing kernel-template library (dscnn_*.axelc, attn_*.axelc, and new
gap-op kernels added under this package's plan) instead of hand-writing
one kernel pipeline per model. See the project plan's "Part 1c" section
for the full architecture and phased rollout.
"""
