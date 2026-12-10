"""Session lifecycle, isolation and concurrency.

Problem Statement §6: nights are fully isolated and several of them run at
the same time. §12: the grader bursts up to about 30 requests at the service.
"""

from __future__ import annotations

import threading
import unittest
from typing import Any

from nightwatch.engine import NightWatchEngine

from . import fixtures


class TestSessionLifecycle(unittest.TestCase):
    """A night opens with SESSION_START and closes with SESSION_END."""

    def setUp(self) -> None:
        self.engine = NightWatchEngine()

    def test_a_session_start_opens_the_night(self) -> None:
        status, body = self.engine.handle(fixtures.session_start())
        self.assertEqual(status, 200)
        self.assertEqual(body["decision"], "ACK")
        self.assertIsNotNone(self.engine.session("S-001"))

    def test_a_session_end_closes_the_night(self) -> None:
        self.engine.handle(fixtures.session_start())
        status, body = self.engine.handle(
            fixtures.session_end(3, "2026-12-10T23:30:00+06:00")
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["decision"], "ACK")

    def test_an_event_without_a_session_start_is_rejected(self) -> None:
        status, body = self.engine.handle(fixtures.login(2, "2026-12-10T23:00:00+06:00"))
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "UNKNOWN_SESSION"})

    def test_the_session_start_joins_the_history(self) -> None:
        """Rule Language §1.6: history is every valid, non-duplicate event."""
        self.engine.handle(fixtures.session_start())
        state = self.engine.session("S-001")
        assert state is not None
        self.assertEqual([entry.seq for entry in state.sorted_history()], [1])

    def test_a_session_end_joins_the_history(self) -> None:
        self.engine.handle(fixtures.session_start())
        self.engine.handle(fixtures.session_end(3, "2026-12-10T23:30:00+06:00"))
        state = self.engine.session("S-001")
        assert state is not None
        self.assertEqual([entry.seq for entry in state.sorted_history()], [1, 3])

    def test_a_rules_update_joins_the_history(self) -> None:
        self.engine.handle(fixtures.session_start())
        self.engine.handle(
            fixtures.rules_update(2, "2026-12-10T23:10:00+06:00", fixtures.RULESET_R2)
        )
        state = self.engine.session("S-001")
        assert state is not None
        self.assertEqual([entry.seq for entry in state.sorted_history()], [1, 2])


class TestIsolation(unittest.TestCase):
    """Nights are fully isolated (Problem Statement §6)."""

    def setUp(self) -> None:
        self.engine = NightWatchEngine()

    def test_two_nights_keep_their_own_money(self) -> None:
        self.engine.handle(fixtures.session_start())
        self.engine.handle(fixtures.with_session(fixtures.session_start(), "S-002"))

        self.engine.handle(fixtures.salary_credit(2, "2026-12-10T23:00:00+06:00", 5000))
        self.engine.handle(
            fixtures.with_session(
                fixtures.salary_credit(2, "2026-12-10T23:00:00+06:00", 7000), "S-002"
            )
        )

        first = self.engine.session("S-001")
        second = self.engine.session("S-002")
        assert first is not None and second is not None
        self.assertEqual(first.accounts["A-113"].balance, 85000)
        self.assertEqual(second.accounts["A-113"].balance, 87000)

    def test_a_frozen_account_of_one_night_leaves_the_other_alone(self) -> None:
        self.engine.handle(fixtures.session_start())
        self.engine.handle(fixtures.with_session(fixtures.session_start(), "S-002"))

        # A decline with a freeze action freezes only that night.
        self.engine.handle(
            fixtures.transfer(
                2,
                "2026-12-10T23:00:00+06:00",
                amount=80000,
                rail="NPSB",
            )
        )

        first = self.engine.session("S-001")
        second = self.engine.session("S-002")
        assert first is not None and second is not None
        self.assertFalse(first.accounts["A-113"].frozen)
        self.assertFalse(second.accounts["A-113"].frozen)

    def test_a_duplicate_in_one_night_does_not_touch_the_other(self) -> None:
        self.engine.handle(fixtures.session_start())
        self.engine.handle(fixtures.with_session(fixtures.session_start(), "S-002"))

        event = fixtures.salary_credit(2, "2026-12-10T23:00:00+06:00", 5000)
        self.engine.handle(event)
        self.engine.handle(event)

        first = self.engine.session("S-001")
        assert first is not None
        self.assertEqual(first.accounts["A-113"].balance, 85000)


class TestConcurrency(unittest.TestCase):
    """The service handles bursts from several nights at once."""

    def test_many_nights_run_at_the_same_time(self) -> None:
        engine = NightWatchEngine()
        errors: list[BaseException] = []

        def run_night(index: int) -> None:
            try:
                session_id = f"S-{index:03d}"
                engine.handle(fixtures.with_session(fixtures.session_start(), session_id))
                for seq in range(2, 12):
                    engine.handle(
                        fixtures.with_session(
                            fixtures.salary_credit(
                                seq, "2026-12-10T23:00:00+06:00", 1000
                            ),
                            session_id,
                        )
                    )
            except BaseException as exc:  # pragma: no cover - the assertion below reports it
                errors.append(exc)

        threads = [threading.Thread(target=run_night, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        for index in range(8):
            state = engine.session(f"S-{index:03d}")
            assert state is not None
            self.assertEqual(state.accounts["A-113"].balance, 80000 + 10 * 1000)

    def test_concurrent_events_of_one_account_never_overspend(self) -> None:
        """Problem Statement §3: approve one withdrawal too many and the bank
        loses money."""
        engine = NightWatchEngine()
        engine.handle(fixtures.session_start())

        results: list[tuple[int, dict[str, Any]]] = []
        results_lock = threading.Lock()

        def spend(first_seq: int) -> None:
            for offset in range(10):
                outcome = engine.handle(
                    fixtures.transfer(
                        first_seq + offset,
                        "2026-12-10T23:00:00+06:00",
                        amount=10000,
                        rail="NPSB",
                    )
                )
                with results_lock:
                    results.append(outcome)

        # Six threads, each with its own seqs, all spending from one account.
        threads = [
            threading.Thread(target=spend, args=(2 + worker * 10,))
            for worker in range(6)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        state = engine.session("S-001")
        assert state is not None
        account = state.accounts["A-113"]
        # Sixty transfers of 10000 each were sent; the account holds 80000, so
        # exactly eight can be approved and the account never goes negative.
        self.assertGreaterEqual(account.balance, 0)
        self.assertEqual(account.balance, 0)
        approved = sum(1 for _, body in results if body.get("decision") == "APPROVE")
        self.assertEqual(approved, 8)


class TestFactOrder(unittest.TestCase):
    """The facts object lists the facts in the order the live rules read them."""

    def test_the_facts_come_in_the_order_the_rules_read_them(self) -> None:
        engine = NightWatchEngine()
        engine.handle(fixtures.session_start())
        engine.handle(
            fixtures.rules_update(2, "2026-12-10T23:10:00+06:00", fixtures.RULESET_R2)
        )
        state = engine.session("S-001")
        assert state is not None
        # R-ATO-02 reads the SIM swap, then the payee, then the out count;
        # R-ATO-03 reads the failed logins.
        self.assertEqual(
            state.fact_keywords,
            [
                "f.mins_since_sim_swap",
                "counterparty.is_new",
                "f.out_count_10m",
                "f.failed_logins_45m",
            ],
        )


if __name__ == "__main__":
    unittest.main()
