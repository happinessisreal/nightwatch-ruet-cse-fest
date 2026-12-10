"""The features and built-in facts (Rule Language §1.5 and §1.6).

The window is "the W minutes before this event (both ends of the window
included)", so a past event counts when its `ts` lies in [t-W, t]. Minutes
"since" are whole minutes, rounded down.
"""

from __future__ import annotations

import datetime as dt
import unittest

from nightwatch.facts import compute_facts
from nightwatch.keywords import FEATURES
from nightwatch.models import DHAKA_TZ, parse_ts
from nightwatch.state import AccountState, HistoryEntry, SessionState

from . import fixtures


def ts(text: str) -> dt.datetime:
    return parse_ts(text)


class FeatureTestCase(unittest.TestCase):
    """A session with a history the test fills in."""

    def setUp(self) -> None:
        self.state = SessionState(session_id="S-001")
        self.state.accounts["A-113"] = AccountState("A-113", "C-113", 80000)
        self.state.customer_to_account["C-113"] = "A-113"

    def add(self, seq: int, when: str, event_type: str, raw: dict) -> None:
        self.state.add_history(
            HistoryEntry(seq=seq, ts=ts(when), type=event_type, raw=raw)
        )

    def facts(self, event: dict, when: str, keywords: set[str]) -> dict:
        return compute_facts(event, ts(when), self.state, keywords)


class TestMinutesSince(FeatureTestCase):
    """`f.mins_since_*` facts."""

    def test_minutes_since_sim_swap(self) -> None:
        self.add(2, "2026-12-10T23:05:00+06:00", "SIM_SWAP", fixtures.sim_swap(2, "2026-12-10T23:05:00+06:00"))
        values = self.facts(
            fixtures.transfer(3, "2026-12-10T23:20:00+06:00"),
            "2026-12-10T23:20:00+06:00",
            {"f.mins_since_sim_swap"},
        )
        self.assertEqual(values["f.mins_since_sim_swap"], 15)

    def test_minutes_are_rounded_down(self) -> None:
        self.add(2, "2026-12-10T23:05:00+06:00", "SIM_SWAP", fixtures.sim_swap(2, "2026-12-10T23:05:00+06:00"))
        values = self.facts(
            fixtures.transfer(3, "2026-12-10T23:20:59+06:00"),
            "2026-12-10T23:20:59+06:00",
            {"f.mins_since_sim_swap"},
        )
        self.assertEqual(values["f.mins_since_sim_swap"], 15)

    def test_it_is_missing_when_there_was_no_sim_swap(self) -> None:
        values = self.facts(
            fixtures.transfer(3, "2026-12-10T23:20:00+06:00"),
            "2026-12-10T23:20:00+06:00",
            {"f.mins_since_sim_swap"},
        )
        self.assertIsNone(values["f.mins_since_sim_swap"])

    def test_the_latest_sim_swap_wins(self) -> None:
        self.add(2, "2026-12-10T22:50:00+06:00", "SIM_SWAP", fixtures.sim_swap(2, "2026-12-10T22:50:00+06:00"))
        self.add(3, "2026-12-10T23:05:00+06:00", "SIM_SWAP", fixtures.sim_swap(3, "2026-12-10T23:05:00+06:00"))
        values = self.facts(
            fixtures.transfer(4, "2026-12-10T23:20:00+06:00"),
            "2026-12-10T23:20:00+06:00",
            {"f.mins_since_sim_swap"},
        )
        self.assertEqual(values["f.mins_since_sim_swap"], 15)

    def test_a_sim_swap_of_another_customer_does_not_count(self) -> None:
        other = fixtures.sim_swap(2, "2026-12-10T23:05:00+06:00")
        other["customer"] = dict(fixtures.CUSTOMER, id="C-999")
        self.add(2, "2026-12-10T23:05:00+06:00", "SIM_SWAP", other)
        values = self.facts(
            fixtures.transfer(3, "2026-12-10T23:20:00+06:00"),
            "2026-12-10T23:20:00+06:00",
            {"f.mins_since_sim_swap"},
        )
        self.assertIsNone(values["f.mins_since_sim_swap"])


class TestWindowBoundaries(FeatureTestCase):
    """Both ends of the window are included (Rule Language §1.6, item 4)."""

    def test_an_event_exactly_at_the_window_edge_counts(self) -> None:
        """A login exactly 45 minutes before is inside the 45-minute window."""
        self.add(2, "2026-12-10T22:35:00+06:00", "LOGIN", fixtures.login(2, "2026-12-10T22:35:00+06:00"))
        values = self.facts(
            fixtures.transfer(3, "2026-12-10T23:20:00+06:00"),
            "2026-12-10T23:20:00+06:00",
            {"f.failed_logins_45m"},
        )
        self.assertEqual(values["f.failed_logins_45m"], 1)

    def test_an_event_one_second_outside_the_window_does_not_count(self) -> None:
        self.add(2, "2026-12-10T22:34:59+06:00", "LOGIN", fixtures.login(2, "2026-12-10T22:34:59+06:00"))
        values = self.facts(
            fixtures.transfer(3, "2026-12-10T23:20:00+06:00"),
            "2026-12-10T23:20:00+06:00",
            {"f.failed_logins_45m"},
        )
        self.assertEqual(values["f.failed_logins_45m"], 0)

    def test_the_out_count_10m_window_edge_counts(self) -> None:
        self.add(2, "2026-12-10T23:10:00+06:00", "TRANSFER", fixtures.transfer(2, "2026-12-10T23:10:00+06:00"))
        values = self.facts(
            fixtures.transfer(3, "2026-12-10T23:20:00+06:00"),
            "2026-12-10T23:20:00+06:00",
            {"f.out_count_10m"},
        )
        self.assertEqual(values["f.out_count_10m"], 1)

    def test_the_out_count_10m_window_edge_outside_does_not_count(self) -> None:
        self.add(2, "2026-12-10T23:09:59+06:00", "TRANSFER", fixtures.transfer(2, "2026-12-10T23:09:59+06:00"))
        values = self.facts(
            fixtures.transfer(3, "2026-12-10T23:20:00+06:00"),
            "2026-12-10T23:20:00+06:00",
            {"f.out_count_10m"},
        )
        self.assertEqual(values["f.out_count_10m"], 0)

    def test_only_failed_logins_count(self) -> None:
        self.add(2, "2026-12-10T23:01:00+06:00", "LOGIN", fixtures.login(2, "2026-12-10T23:01:00+06:00", success=True))
        self.add(3, "2026-12-10T23:02:00+06:00", "LOGIN", fixtures.login(3, "2026-12-10T23:02:00+06:00", success=False))
        values = self.facts(
            fixtures.transfer(4, "2026-12-10T23:20:00+06:00"),
            "2026-12-10T23:20:00+06:00",
            {"f.failed_logins_45m"},
        )
        self.assertEqual(values["f.failed_logins_45m"], 1)

    def test_all_four_outgoing_kinds_count(self) -> None:
        """Transfers, MFS cash-outs, card payments and bill payments."""
        self.add(2, "2026-12-10T23:15:00+06:00", "TRANSFER", fixtures.transfer(2, "2026-12-10T23:15:00+06:00"))
        self.add(3, "2026-12-10T23:16:00+06:00", "MFS_CASHOUT", {"account_id": "A-113", "amount": 100, "agent_id": "AG-1"})
        self.add(4, "2026-12-10T23:17:00+06:00", "CARD_TXN", {"account_id": "A-113", "amount": 100, "card_id": "CARD-1"})
        self.add(5, "2026-12-10T23:18:00+06:00", "BILL_PAY", {"account_id": "A-113", "amount": 100, "biller_category": "ELECTRICITY"})
        values = self.facts(
            fixtures.transfer(6, "2026-12-10T23:20:00+06:00"),
            "2026-12-10T23:20:00+06:00",
            {"f.out_count_10m"},
        )
        self.assertEqual(values["f.out_count_10m"], 4)


class TestKeyMatching(FeatureTestCase):
    """A past event counts only when it shares the key (Rule Language §1.6)."""

    def test_another_account_does_not_count(self) -> None:
        other = fixtures.transfer(2, "2026-12-10T23:15:00+06:00")
        other["account_id"] = "A-999"
        self.add(2, "2026-12-10T23:15:00+06:00", "TRANSFER", other)
        values = self.facts(
            fixtures.transfer(3, "2026-12-10T23:20:00+06:00"),
            "2026-12-10T23:20:00+06:00",
            {"f.out_count_10m"},
        )
        self.assertEqual(values["f.out_count_10m"], 0)

    def test_a_card_feature_keys_on_the_card(self) -> None:
        self.add(2, "2026-12-10T23:15:00+06:00", "CARD_TXN", {"account_id": "A-113", "amount": 100, "card_id": "CARD-1"})
        self.add(3, "2026-12-10T23:16:00+06:00", "CARD_TXN", {"account_id": "A-113", "amount": 100, "card_id": "CARD-2"})
        current = fixtures.transfer(4, "2026-12-10T23:20:00+06:00")
        current["card_id"] = "CARD-1"
        values = self.facts(current, "2026-12-10T23:20:00+06:00", {"f.card_30m"})
        self.assertEqual(values["f.card_30m"], 1)


class TestBuiltinFacts(FeatureTestCase):
    """The built-in facts of Rule Language §1.5."""

    def test_account_balance_is_the_available_balance(self) -> None:
        values = self.facts(
            fixtures.transfer(3, "2026-12-10T23:20:00+06:00"),
            "2026-12-10T23:20:00+06:00",
            {"account.balance"},
        )
        self.assertEqual(values["account.balance"], 80000)

    def test_txn_hour_is_the_dhaka_hour(self) -> None:
        values = self.facts(
            fixtures.transfer(3, "2026-12-10T23:20:00+06:00"),
            "2026-12-10T23:20:00+06:00",
            {"txn.hour"},
        )
        self.assertEqual(values["txn.hour"], 23)

    def test_txn_geo_is_home(self) -> None:
        values = self.facts(
            fixtures.transfer(3, "2026-12-10T23:20:00+06:00"),
            "2026-12-10T23:20:00+06:00",
            {"txn.geo_is_home"},
        )
        # The customer is from Rajshahi; the transfer was made in Dhaka.
        self.assertIs(values["txn.geo_is_home"], False)

    def test_txn_amount_pct_of_monthly_avg(self) -> None:
        """floor(amount * 100 / max(1, avg_monthly_out))."""
        values = self.facts(
            fixtures.transfer(3, "2026-12-10T23:20:00+06:00", amount=15000),
            "2026-12-10T23:20:00+06:00",
            {"txn.amount_pct_of_monthly_avg"},
        )
        # 15000 * 100 / 30000 = 50
        self.assertEqual(values["txn.amount_pct_of_monthly_avg"], 50)

    def test_counterparty_is_new(self) -> None:
        values = self.facts(
            fixtures.transfer(3, "2026-12-10T23:20:00+06:00", first_seen=None),
            "2026-12-10T23:20:00+06:00",
            {"counterparty.is_new"},
        )
        self.assertIs(values["counterparty.is_new"], True)

    def test_counterparty_is_not_new_when_it_was_paid_before(self) -> None:
        values = self.facts(
            fixtures.transfer(3, "2026-12-10T23:20:00+06:00", first_seen="2026-10-01"),
            "2026-12-10T23:20:00+06:00",
            {"counterparty.is_new"},
        )
        self.assertIs(values["counterparty.is_new"], False)

    def test_counterparty_facts_are_missing_on_other_events(self) -> None:
        """The counterparty facts are TRANSFER only."""
        values = self.facts(
            fixtures.login(3, "2026-12-10T23:20:00+06:00"),
            "2026-12-10T23:20:00+06:00",
            {"counterparty.is_new", "counterparty.confirmed_fraud"},
        )
        self.assertIsNone(values["counterparty.is_new"])
        self.assertIsNone(values["counterparty.confirmed_fraud"])

    def test_account_balance_is_missing_on_other_events(self) -> None:
        """`account.balance` is money-out events only."""
        values = self.facts(
            fixtures.login(3, "2026-12-10T23:20:00+06:00"),
            "2026-12-10T23:20:00+06:00",
            {"account.balance"},
        )
        self.assertIsNone(values["account.balance"])


class TestEventFields(FeatureTestCase):
    """The event fields of Rule Language §2."""

    def test_a_present_field_is_read(self) -> None:
        values = self.facts(
            fixtures.transfer(3, "2026-12-10T23:20:00+06:00", amount=15000),
            "2026-12-10T23:20:00+06:00",
            {"event.amount", "event.rail", "event.customer.segment"},
        )
        self.assertEqual(values["event.amount"], 15000)
        self.assertEqual(values["event.rail"], "NPSB")
        self.assertEqual(values["event.customer.segment"], "SALARIED")

    def test_an_absent_field_is_missing(self) -> None:
        values = self.facts(
            fixtures.login(3, "2026-12-10T23:20:00+06:00"),
            "2026-12-10T23:20:00+06:00",
            {"event.amount", "event.memo"},
        )
        self.assertIsNone(values["event.amount"])
        self.assertIsNone(values["event.memo"])

    def test_an_empty_string_is_present(self) -> None:
        """An empty string "" is present (Rule Language §1.5)."""
        event = fixtures.transfer(3, "2026-12-10T23:20:00+06:00")
        event["memo"] = ""
        values = self.facts(event, "2026-12-10T23:20:00+06:00", {"event.memo"})
        self.assertEqual(values["event.memo"], "")


class TestFeatureTable(unittest.TestCase):
    """The keyword table itself is consistent."""

    def test_every_feature_has_a_key(self) -> None:
        for name, feature in FEATURES.items():
            self.assertTrue(name.startswith("f."), name)
            self.assertTrue(feature.event_types, name)
            self.assertTrue(feature.key, name)

    def test_the_out_count_windows_are_the_documented_ones(self) -> None:
        """N is 10, 15, 20, 25 or 30; no other window is defined."""
        for window in (10, 15, 20, 25, 30):
            self.assertIn(f"f.out_count_{window}m", FEATURES)
        self.assertNotIn("f.out_count_45m", FEATURES)

    def test_the_failed_login_windows_are_the_documented_ones(self) -> None:
        """N is 20, 30, 45 or 60; no other window is defined."""
        for window in (20, 30, 45, 60):
            self.assertIn(f"f.failed_logins_{window}m", FEATURES)
        self.assertNotIn("f.failed_logins_25m_", FEATURES)


if __name__ == "__main__":
    unittest.main()
