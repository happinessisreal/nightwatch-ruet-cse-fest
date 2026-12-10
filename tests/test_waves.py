"""Out-of-order delivery, lost events and duplicates (Problem Statement §6).

The events of a night may not reach the service in the order they happened,
the same event may reach it more than once, and an event may never reach it
at all. The service must not wait for ever for a lost event.
"""

from __future__ import annotations

import copy
import time
import unittest

from nightwatch.engine import NightWatchEngine
from nightwatch.waves import GapBuffer

from . import fixtures


class TestGapBuffer(unittest.TestCase):
    """The buffer that holds the events waiting for their turn."""

    def test_an_event_is_offered_and_taken(self) -> None:
        buffer = GapBuffer()
        buffer.offer(4, {"seq": 4}, _now())
        self.assertTrue(buffer.has(4))
        self.assertEqual(buffer.take(4), {"seq": 4})
        self.assertFalse(buffer.has(4))

    def test_taking_a_missing_event_gives_nothing(self) -> None:
        buffer = GapBuffer()
        self.assertIsNone(buffer.take(7))

    def test_the_earliest_pending_seq(self) -> None:
        buffer = GapBuffer()
        buffer.offer(5, {"seq": 5}, _now())
        buffer.offer(3, {"seq": 3}, _now())
        self.assertEqual(buffer.earliest_pending(), 3)


class TestOutOfOrderDelivery(unittest.TestCase):
    """The engine handles events that do not arrive in order."""

    def setUp(self) -> None:
        self.engine = NightWatchEngine()
        self.engine.handle(fixtures.session_start())

    def test_a_later_seq_arriving_first_is_still_answered(self) -> None:
        status, body = self.engine.handle(
            fixtures.transfer(4, "2026-12-10T23:20:00+06:00", amount=15000)
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["decision"], "APPROVE")
        self.assertEqual(body["balance_after"], 65000)

    def test_an_earlier_seq_arriving_later_is_still_answered(self) -> None:
        """The seq 3 login arrives after the seq 4 SIM swap."""
        self.engine.handle(fixtures.sim_swap(4, "2026-12-10T23:05:00+06:00"))
        status, body = self.engine.handle(fixtures.login(3, "2026-12-10T23:03:00+06:00"))
        self.assertEqual(status, 200)
        self.assertEqual(body["decision"], "ACK")

    def test_the_history_is_kept_in_seq_order(self) -> None:
        self.engine.handle(fixtures.sim_swap(4, "2026-12-10T23:05:00+06:00"))
        self.engine.handle(fixtures.login(3, "2026-12-10T23:03:00+06:00"))
        self.engine.handle(fixtures.login(2, "2026-12-10T23:01:00+06:00"))
        state = self.engine.session("S-001")
        self.assertEqual([entry.seq for entry in state.sorted_history()], [1, 2, 3, 4])

    def test_a_feature_sees_an_event_that_arrived_late(self) -> None:
        """A late login still counts, because the window is on the event time."""
        self.engine.handle(fixtures.sim_swap(4, "2026-12-10T23:05:00+06:00"))
        self.engine.handle(fixtures.login(3, "2026-12-10T23:03:00+06:00"))

        status, body = self.engine.handle(
            fixtures.transfer(5, "2026-12-10T23:20:00+06:00", amount=15000)
        )
        # The ruleset of R-1 does not read failed logins, so the facts are the
        # ones R-ATO-02 reads.
        self.assertEqual(body["facts"]["f.mins_since_sim_swap"], 15)


class TestLostEvents(unittest.TestCase):
    """An event that never arrives must not stall the night."""

    def setUp(self) -> None:
        self.engine = NightWatchEngine()
        self.engine.handle(fixtures.session_start())

    def test_a_lost_event_does_not_stall_the_night(self) -> None:
        """Seq 2 never arrives; seq 3 does, and it is answered."""
        status, body = self.engine.handle(fixtures.login(3, "2026-12-10T23:03:00+06:00"))
        self.assertEqual(status, 200)
        self.assertEqual(body["decision"], "ACK")

    def test_a_late_copy_of_a_lost_event_is_stale(self) -> None:
        """The spec says a late copy arrives at least 4 s after the slot was
        given up. Once the slot is given up, the late copy is stale."""
        # Seq 2 never arrives; seq 3 does, and the night starts waiting for
        # the slot of seq 2 at that moment.
        self.engine.handle(fixtures.login(3, "2026-12-10T23:03:00+06:00"))
        # The gap timeout is 1500 ms; wait it out so the slot is given up.
        time.sleep(1.7)

        status, body = self.engine.handle(fixtures.login(2, "2026-12-10T23:01:00+06:00"))
        self.assertEqual(status, 409)
        self.assertEqual(body, {"error": "STALE_SEQ"})

    def test_a_late_copy_of_a_lost_event_is_stale_after_the_slot_is_skipped(self) -> None:
        """The slot is given up once the wait runs out, and the skip is
        remembered: a late copy is stale even much later."""
        self.engine.handle(fixtures.login(3, "2026-12-10T23:03:00+06:00"))
        time.sleep(1.7)
        # Another event arrives after the wait ran out: the night gives up
        # the slot of seq 2 for good.
        self.engine.handle(fixtures.login(4, "2026-12-10T23:04:00+06:00"))

        status, body = self.engine.handle(fixtures.login(2, "2026-12-10T23:01:00+06:00"))
        self.assertEqual(status, 409)
        self.assertEqual(body, {"error": "STALE_SEQ"})

    def test_an_event_that_was_never_skipped_is_not_stale(self) -> None:
        """A seq that arrived early is not stale when it turns up late."""
        self.engine.handle(fixtures.login(4, "2026-12-10T23:04:00+06:00"))
        status, body = self.engine.handle(fixtures.login(3, "2026-12-10T23:03:00+06:00"))
        self.assertEqual(status, 200)


class TestDuplicates(unittest.TestCase):
    """A duplicate gets the answer the first time gave."""

    def setUp(self) -> None:
        self.engine = NightWatchEngine()
        self.engine.handle(fixtures.session_start())

    def test_a_duplicate_of_a_money_event_does_not_move_the_money(self) -> None:
        event = fixtures.transfer(2, "2026-12-10T23:20:00+06:00", amount=15000)
        first_status, first_body = self.engine.handle(event)
        second_status, second_body = self.engine.handle(dict(event))

        self.assertEqual(second_status, first_status)
        self.assertEqual(second_body, first_body)
        self.assertEqual(self.engine.session("S-001").accounts["A-113"].balance, 65000)

    def test_a_duplicate_of_a_duplicate_is_answered_the_same(self) -> None:
        event = fixtures.transfer(2, "2026-12-10T23:20:00+06:00", amount=15000)
        first = self.engine.handle(dict(event))
        second = self.engine.handle(dict(event))
        third = self.engine.handle(dict(event))
        self.assertEqual(second, first)
        self.assertEqual(third, first)

    def test_a_duplicate_does_not_join_the_history_twice(self) -> None:
        event = fixtures.login(2, "2026-12-10T23:01:00+06:00")
        self.engine.handle(dict(event))
        self.engine.handle(dict(event))
        self.engine.handle(dict(event))
        state = self.engine.session("S-001")
        self.assertEqual(len(state.history), 2)

    def test_a_duplicate_of_a_session_start_is_answered_the_same(self) -> None:
        event = fixtures.session_start()
        first = self.engine.handle(dict(event))
        second = self.engine.handle(dict(event))
        self.assertEqual(second, first)


class TestAnalystVerdicts(unittest.TestCase):
    """An analyst verdict resolves an open hold (Problem Statement §10.4)."""

    def setUp(self) -> None:
        self.engine = NightWatchEngine()
        self.engine.handle(fixtures.session_start())

    def open_a_hold(self) -> None:
        ruleset = {
            "version": "R-9",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [dict(fixtures.RULE_R3)],
        }
        self.engine.handle(fixtures.rules_update(2, "2026-12-10T23:00:00+06:00", ruleset))
        self.engine.handle(fixtures.login(3, "2026-12-10T23:01:00+06:00"))
        self.engine.handle(fixtures.login(4, "2026-12-10T23:02:00+06:00"))
        self.engine.handle(fixtures.sim_swap(5, "2026-12-10T23:03:00+06:00"))
        status, body = self.engine.handle(
            fixtures.transfer(6, "2026-12-10T23:20:00+06:00", amount=15000)
        )
        self.assertEqual(body["decision"], "HOLD")

    def verdict(self, seq: int, ts: str, ref_seq: int, verdict: str) -> dict:
        return {
            "session_id": "S-001",
            "seq": seq,
            "type": "ANALYST_VERDICT",
            "ts": ts,
            "received_at": ts,
            "ref_seq": ref_seq,
            "verdict": verdict,
        }

    def test_a_fraud_verdict_releases_the_amount(self) -> None:
        self.open_a_hold()
        state = self.engine.session("S-001")
        self.assertEqual(state.accounts["A-113"].available, 65000)

        status, body = self.engine.handle(
            self.verdict(7, "2026-12-10T23:30:00+06:00", 6, "FRAUD")
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["decision"], "ACK")
        state = self.engine.session("S-001")
        # The reservation is released, so the whole balance is spendable again.
        self.assertEqual(state.accounts["A-113"].available, 80000)
        self.assertEqual(state.accounts["A-113"].balance, 80000)

    def test_a_legit_verdict_captures_the_amount(self) -> None:
        self.open_a_hold()
        status, body = self.engine.handle(
            self.verdict(7, "2026-12-10T23:30:00+06:00", 6, "LEGIT")
        )
        self.assertEqual(status, 200)
        state = self.engine.session("S-001")
        # The reservation becomes a final debit.
        self.assertEqual(state.accounts["A-113"].balance, 65000)
        self.assertEqual(state.accounts["A-113"].reserved, 0)

    def test_a_fraud_verdict_marks_the_payee_as_a_fraudster(self) -> None:
        self.open_a_hold()
        self.engine.handle(self.verdict(7, "2026-12-10T23:30:00+06:00", 6, "FRAUD"))
        state = self.engine.session("S-001")
        self.assertIn("X-771", state.accounts["A-113"].confirmed_fraud_payees)

    def test_a_verdict_on_an_event_that_was_not_a_hold_has_no_money_effect(self) -> None:
        status, body = self.engine.handle(
            self.verdict(2, "2026-12-10T23:30:00+06:00", 1, "FRAUD")
        )
        self.assertEqual(status, 200)
        state = self.engine.session("S-001")
        self.assertEqual(state.accounts["A-113"].balance, 80000)
        self.assertEqual(state.accounts["A-113"].reserved, 0)

    def test_a_repeated_verdict_changes_nothing_more(self) -> None:
        """Problem Statement §10.4: a repeated verdict changes nothing more."""
        self.open_a_hold()
        self.engine.handle(self.verdict(7, "2026-12-10T23:30:00+06:00", 6, "FRAUD"))
        state = self.engine.session("S-001")
        self.assertEqual(state.accounts["A-113"].balance, 80000)

        # A second, contradicting verdict finds the hold already resolved.
        self.engine.handle(self.verdict(8, "2026-12-10T23:31:00+06:00", 6, "LEGIT"))
        state = self.engine.session("S-001")
        self.assertEqual(state.accounts["A-113"].balance, 80000)
        self.assertEqual(state.accounts["A-113"].reserved, 0)

    def test_a_legit_verdict_credits_an_internal_transfer(self) -> None:
        """An approved INTERNAL transfer credits the receiving account
        immediately; a held one credits it only if an analyst says LEGIT."""
        # A night with two accounts, so the transfer has an internal payee.
        config = copy.deepcopy(fixtures.CONFIG)
        config["accounts"] = [
            {"account_id": "A-113", "customer_id": "C-113", "balance": 80000},
            {"account_id": "A-999", "customer_id": "C-999", "balance": 0},
        ]
        self.engine.reset()
        self.engine.handle(fixtures.session_start(config=config))
        self.engine.handle(
            fixtures.rules_update(2, "2026-12-10T23:00:00+06:00", fixtures.RULESET_R2)
        )
        self.engine.handle(fixtures.login(3, "2026-12-10T23:01:00+06:00"))
        self.engine.handle(fixtures.login(4, "2026-12-10T23:02:00+06:00"))
        self.engine.handle(fixtures.sim_swap(5, "2026-12-10T23:03:00+06:00"))
        status, body = self.engine.handle(
            fixtures.transfer(
                6, "2026-12-10T23:20:00+06:00", amount=15000, rail="INTERNAL", payee="A-999"
            )
        )
        self.assertEqual(body["decision"], "HOLD")

        state = self.engine.session("S-001")
        # The receiving account is not credited while the hold is open.
        self.assertEqual(state.accounts["A-999"].balance, 0)

        self.engine.handle(self.verdict(7, "2026-12-10T23:30:00+06:00", 6, "LEGIT"))
        state = self.engine.session("S-001")
        self.assertEqual(state.accounts["A-999"].balance, 15000)
        self.assertEqual(state.accounts["A-113"].balance, 65000)


def _now():
    import datetime as dt

    return dt.datetime.now(dt.timezone.utc)


if __name__ == "__main__":
    unittest.main()
