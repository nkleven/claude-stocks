"""Technical indicators, the strategy interface, and the initial strategies.

Strategies only *propose* signals. They never size final orders, never submit
orders and cannot change risk limits: every signal must pass the independent
risk engine (Phase 4) before anything is traded.
"""
