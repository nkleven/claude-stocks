"""Prediction models, text analysis and the model registry.

Everything here produces *inputs* for strategies (features, filters, scores).
Nothing in this package can reach a broker, the order gateway or the risk
controls (enforced by tests/unit/test_architecture.py), and no model is used
until an administrator approves and promotes it.
"""
