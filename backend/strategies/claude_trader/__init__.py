"""``claude_trader``: a paper-only strategy whose decisions come from the Claude API.

* ``service``: once per session, after the close (the worker's market-analysis
  job), builds a point-in-time context, asks Claude for one decision per
  candidate, validates them and stores everything (``claude_trader_calls``).
* ``strategy``: during the next session's trading cycles, turns the stored,
  validated decisions into standard ``Signal`` objects. From there the regime
  policy, the risk engine (sizing and approval), the order gateway, protective
  stops, the journal and reports treat it exactly like every other strategy.

Claude never sets a quantity, never touches a risk limit, halt or the kill
switch, and the strategy refuses to act outside paper mode.
"""
