"""Large-language-model access (the Claude API).

This package only talks to the model provider and returns parsed, typed results.
Like ``backend.ai``, it imports nothing from risk, brokerage or execution code:
an LLM response is an input to a strategy, which still passes the risk engine
like any other signal (enforced in ``tests/unit/test_architecture.py``).
"""
