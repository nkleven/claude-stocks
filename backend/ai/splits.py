"""Walk-forward folds with purging and an embargo.

Samples come from many symbols on shared sessions. Folds are defined on the
sorted unique decision times ("sessions"): each test block is a run of
consecutive sessions after an expanding training window.

* **Purge**: a training row is dropped when its label window ends at or after
  the start of the test block (its label would overlap the test period).
* **Embargo**: ``embargo`` more sessions are dropped: a training row is kept
  only if its label ends before ``test_start - embargo``. This covers serial
  correlation between the end of training and the start of testing.

The same rule splits each training window into a fitting part and a later
calibration holdout, so calibration is always fitted on data the model did not
see, and its labels do not overlap the fitting rows either.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class Positions:
    """Each sample's decision time and label end as session positions."""

    sessions: np.ndarray  # sorted unique decision times (int64 ns)
    time: np.ndarray  # session position of each sample
    end: np.ndarray  # session position of each sample's label end (may be len(sessions))

    @classmethod
    def build(cls, times: np.ndarray, label_ends: np.ndarray) -> Positions:
        times = np.asarray(times, dtype="int64")
        label_ends = np.asarray(label_ends, dtype="int64")
        if len(times) != len(label_ends):
            raise ValueError("times and label ends differ in length")
        if (label_ends <= times).any():
            raise ValueError("every label must end after its decision time")
        sessions = np.unique(times)
        return cls(
            sessions,
            np.searchsorted(sessions, times, side="left"),
            # A label ending between two sessions counts from the next one; one
            # ending after the last decision time is len(sessions) (always purged).
            np.searchsorted(sessions, label_ends, side="left"),
        )


@dataclass(frozen=True)
class Fold:
    index: int
    train: np.ndarray  # row indices
    test: np.ndarray
    test_start: int  # session positions [test_start, test_end)
    test_end: int
    purged: int  # training rows dropped by the purge and embargo

    def describe(self, sessions: np.ndarray) -> dict:
        return {
            "index": self.index,
            "train_rows": len(self.train),
            "test_rows": len(self.test),
            "purged_rows": self.purged,
            "test_start": int(sessions[self.test_start]),
            "test_end": int(sessions[self.test_end - 1]),
        }


def clean_rows(pos: Positions, rows: np.ndarray, boundary: int, embargo: int) -> np.ndarray:
    """Rows decided before ``boundary`` whose labels end before ``boundary - embargo``."""
    rows = rows[pos.time[rows] < boundary]
    return rows[pos.end[rows] < boundary - embargo]


def walk_forward_folds(
    pos: Positions,
    *,
    n_splits: int,
    min_train_sessions: int,
    test_sessions: int,
    embargo: int,
) -> list[Fold]:
    """Up to ``n_splits`` consecutive test blocks at the end of the data, each after
    at least ``min_train_sessions`` sessions. Fewer folds are made when the data
    is short; fewer than two is an error."""
    n_sessions = len(pos.sessions)
    available = n_sessions - min_train_sessions
    n = min(n_splits, available // test_sessions) if available > 0 else 0
    if n < 2:
        raise ValueError(
            f"walk-forward needs at least {min_train_sessions + 2 * test_sessions} sessions "
            f"({min_train_sessions} training + 2 test blocks of {test_sessions}); "
            f"the data has {n_sessions}"
        )
    all_rows = np.arange(len(pos.time))
    folds = []
    first_test = n_sessions - n * test_sessions
    for k in range(n):
        a = first_test + k * test_sessions
        b = a + test_sessions
        before = all_rows[pos.time < a]
        train = clean_rows(pos, before, a, embargo)
        test = all_rows[(pos.time >= a) & (pos.time < b)]
        folds.append(Fold(k, train, test, a, b, len(before) - len(train)))
    return folds


def calibration_split(
    pos: Positions, train: np.ndarray, fraction: float, embargo: int
) -> tuple[np.ndarray, np.ndarray]:
    """Split training rows into (fit, holdout): the holdout is the last ``fraction``
    of the training sessions; fitting rows are purged and embargoed against it."""
    if len(train) == 0:
        return train, train
    first = int(pos.time[train].min())
    last = int(pos.time[train].max())
    span = last - first + 1
    boundary = last + 1 - max(1, round(span * fraction))
    holdout = train[pos.time[train] >= boundary]
    fit = clean_rows(pos, train, boundary, embargo)
    return fit, holdout
