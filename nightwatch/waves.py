"""Sequencing, out-of-order waves and the gap buffer (Problem Statement §6).

Within a night the events are numbered `seq = 1 … N`, and `ts` is strictly
increasing with seq: a higher seq always happened later. But the events do not
necessarily *arrive* in that order - the mobile network is congested, so they
reach the service late, twice, out of order, or not at all.

That gives two rules:

* An event that arrives **early** (its seq is not yet due) is held in a buffer
  until the events before it have been processed, so that the features it
  reads see everything that happened before it.
* An event whose turn never comes - the one that was lost - must not stall the
  night for ever. After `gap_timeout_ms` its slot is given up and the night
  moves past it.

A duplicate delivery is answered with the response the service gave that seq
the first time, even if the rules have changed since.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional

#: How long to wait for a missing event before giving up its slot, in
#: milliseconds. Every night uses 1500 ms (Problem Statement §6.2).
DEFAULT_GAP_TIMEOUT_MS = 1500


@dataclass
class BufferedEvent:
    """An event that arrived before its turn."""

    seq: int
    payload: Mapping[str, Any]
    received_at: dt.datetime


@dataclass
class GapBuffer:
    """Holds the events that arrived before their turn.

    The buffer is keyed by seq. When the night reaches a seq that is missing,
    it waits for it until the gap timeout expires; when the timeout expires the
    slot is given up and the buffer is released in seq order.
    """

    gap_timeout_ms: int = DEFAULT_GAP_TIMEOUT_MS

    #: Events waiting for their turn, by seq.
    pending: dict[int, BufferedEvent] = field(default_factory=dict)

    #: The seq the night has reached.
    next_seq: int = 1

    def offer(self, seq: int, payload: Mapping[str, Any], received_at: dt.datetime) -> None:
        """Take an event that arrived before its turn."""
        self.pending[seq] = BufferedEvent(seq, payload, received_at)

    def take(self, seq: int) -> Optional[Mapping[str, Any]]:
        """Take the event for a seq, if it has arrived."""
        buffered = self.pending.pop(seq, None)
        return buffered.payload if buffered else None

    def has(self, seq: int) -> bool:
        return seq in self.pending

    def earliest_pending(self) -> Optional[int]:
        """The lowest seq still waiting."""
        return min(self.pending) if self.pending else None

    def gap_expired(self, now: dt.datetime, seq: int) -> bool:
        """Has the wait for a missing seq run out?

        The wait starts when the night first reaches the seq and nothing is
        there. `gap_timeout_ms` is measured from that moment.
        """
        if seq in self.pending:
            return False
        waited = now - self._waiting_since.get(seq, now)
        return waited.total_seconds() * 1000 >= self.gap_timeout_ms

    #: When the night first waited for each missing seq.
    _waiting_since: dict[int, dt.datetime] = field(default_factory=dict)

    def note_waiting(self, seq: int, now: dt.datetime) -> None:
        """Record that the night started waiting for a seq."""
        self._waiting_since.setdefault(seq, now)

    def clear_waiting(self, seq: int) -> None:
        self._waiting_since.pop(seq, None)
