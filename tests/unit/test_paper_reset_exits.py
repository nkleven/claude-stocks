"""A paper reset waits for its market exits to fill before the final reconciliation."""

from types import SimpleNamespace

from backend.execution.paper_reset import PaperAccountReset


class AsyncFillBroker:
    """Positions disappear only after a few polls, as with a real broker."""

    def __init__(self, polls_until_filled: int):
        self.remaining = polls_until_filled
        self.polls = 0

    def get_positions(self):
        self.polls += 1
        if self.remaining > 0:
            self.remaining -= 1
            return [SimpleNamespace(symbol="AAA")]
        return []

    def list_orders(self, status="open"):
        return []


def _reset(broker, sleeps, timeout=10.0):
    reset = object.__new__(PaperAccountReset)
    reset.broker = broker
    reset.deadline = None
    reset.trader = SimpleNamespace(
        config=SimpleNamespace(execution=SimpleNamespace(cancel_confirm_timeout_seconds=timeout)),
        sleep=sleeps.append,
    )
    reset.require_paper = lambda: None
    return reset


def test_exits_are_awaited_until_the_positions_are_gone():
    sleeps: list[float] = []
    broker = AsyncFillBroker(polls_until_filled=3)
    _reset(broker, sleeps)._await_exits({"AAA"})
    assert broker.polls == 4 and len(sleeps) == 3


def test_an_unfilled_exit_stops_waiting_at_the_deadline_without_raising(monkeypatch):
    import backend.execution.paper_reset as module

    now = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    sleeps: list[float] = []

    def advance(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    broker = AsyncFillBroker(polls_until_filled=10_000)
    reset = _reset(broker, sleeps, timeout=1.0)
    reset.trader.sleep = advance
    reset._await_exits({"AAA"})  # the final flat check reports the failure
    assert 0 < len(sleeps) <= 7
