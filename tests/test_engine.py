"""The decision pipeline (Problem Statement §10) and the session lifecycle."""

from __future__ import annotations

import unittest

from nightwatch.engine import NightWatchEngine

from . import fixtures


class PipelineTestCase(unittest.TestCase):
    """A test case with a fresh engine and a started session."""

    def setUp(self) -> None:
        self.engine = NightWatchEngine()
        status, body = self.engine.handle(fixtures.session_start())
        self.assertEqual(status, 200)
        self.assertEqual(body["decision"], "ACK")

    def send(self, event: dict) -> tuple[int, dict]:
        return self.engine.handle(event)


class TestNonMoneyEvents(PipelineTestCase):
    """Everything that is not a money event gets the plain ACK."""

    def test_a_login_is_acked(self) -> None:
        status, body = self.send(fixtures.login(2, "2026-12-10T23:00:00+06:00"))
        self.assertEqual(status, 200)
        self.assertEqual(
            body,
            {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []},
        )

    def test_a_sim_swap_is_acked(self) -> None:
        status, body = self.send(fixtures.sim_swap(2, "2026-12-10T23:05:00+06:00"))
        self.assertEqual(status, 200)
        self.assertEqual(body["decision"], "ACK")

    def test_a_rules_update_is_acked(self) -> None:
        status, body = self.send(
            fixtures.rules_update(2, "2026-12-10T23:10:00+06:00", fixtures.RULESET_R2)
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["decision"], "ACK")


class TestMoneyIn(PipelineTestCase):
    """Step 1: money coming in is always credited."""

    def test_a_salary_credit_is_approved_and_credited(self) -> None:
        event = {
            "session_id": "S-001",
            "seq": 2,
            "type": "SALARY_CREDIT",
            "ts": "2026-12-10T23:00:00+06:00",
            "received_at": "2026-12-10T23:00:00+06:00",
            "customer": dict(fixtures.CUSTOMER),
            "account_id": "A-113",
            "amount": 25000,
            "source": "Acme Ltd",
        }
        status, body = self.send(event)
        self.assertEqual(status, 200)
        self.assertEqual(body["decision"], "APPROVE")
        self.assertEqual(body["reason_codes"], ["NONE"])
        self.assertEqual(body["balance_after"], 105000)

    def test_money_in_is_credited_even_into_a_frozen_account(self) -> None:
        """Problem Statement §10.5."""
        # Freeze the account by declining a transfer with a freezing rule.
        self.send(fixtures.sim_swap(2, "2026-12-10T23:00:00+06:00"))
        self.send(fixtures.transfer(3, "2026-12-10T23:05:00+06:00", amount=60000))
        state = self.engine.session("S-001")
        self.assertTrue(state.accounts["A-113"].frozen)

        credit = {
            "session_id": "S-001",
            "seq": 4,
            "type": "REMITTANCE_IN",
            "ts": "2026-12-10T23:10:00+06:00",
            "received_at": "2026-12-10T23:10:00+06:00",
            "customer": dict(fixtures.CUSTOMER),
            "account_id": "A-113",
            "amount": 5000,
            "source_country": "AE",
        }
        status, body = self.send(credit)
        self.assertEqual(status, 200)
        self.assertEqual(body["decision"], "APPROVE")
        self.assertEqual(body["balance_after"], 80000 + 5000)


class TestMoneyOut(PipelineTestCase):
    """Steps 2, 3, 4, 5, 6 and 7 of the pipeline."""

    def test_a_plain_transfer_is_approved_by_default(self) -> None:
        status, body = self.send(fixtures.transfer(2, "2026-12-10T23:00:00+06:00"))
        self.assertEqual(status, 200)
        self.assertEqual(body["decision"], "APPROVE")
        self.assertEqual(body["reason_codes"], ["NONE"])
        self.assertEqual(body["balance_after"], 65000)

    def test_insufficient_funds_are_declined(self) -> None:
        """Step 3."""
        status, body = self.send(fixtures.transfer(2, "2026-12-10T23:00:00+06:00", amount=90000))
        self.assertEqual(status, 200)
        self.assertEqual(body["decision"], "DECLINE")
        self.assertEqual(body["reason_codes"], ["INSUFFICIENT_FUNDS"])
        self.assertEqual(body["matched_rules"], [])
        self.assertEqual(body["actions"], [])
        self.assertEqual(body["balance_after"], 80000)

    def test_a_frozen_account_is_declined(self) -> None:
        """Step 2."""
        self.send(fixtures.sim_swap(2, "2026-12-10T23:00:00+06:00"))
        self.send(fixtures.transfer(3, "2026-12-10T23:05:00+06:00", amount=60000))
        state = self.engine.session("S-001")
        self.assertTrue(state.accounts["A-113"].frozen)

        status, body = self.send(fixtures.transfer(4, "2026-12-10T23:10:00+06:00", amount=1000))
        self.assertEqual(status, 200)
        self.assertEqual(body["decision"], "DECLINE")
        self.assertEqual(body["reason_codes"], ["ACCOUNT_FROZEN"])
        self.assertEqual(body["matched_rules"], [])
        self.assertEqual(body["actions"], [])

    def test_a_freezing_rule_freezes_the_account(self) -> None:
        """Step 6."""
        self.send(fixtures.sim_swap(2, "2026-12-10T23:00:00+06:00"))
        status, body = self.send(fixtures.transfer(3, "2026-12-10T23:05:00+06:00", amount=60000))
        self.assertEqual(body["decision"], "DECLINE")
        self.assertEqual(body["reason_codes"], ["ACCOUNT_TAKEOVER"])
        self.assertEqual(body["matched_rules"], ["R-ATO-02"])
        self.assertEqual(body["actions"], [{"type": "FREEZE", "account_id": "A-113"}])

    def test_a_hold_reserves_the_amount(self) -> None:
        """A hold lowers the available balance until an analyst decides."""
        self.send(fixtures.rules_update(2, "2026-12-10T23:00:00+06:00", fixtures.RULESET_R2))
        self.send(fixtures.login(3, "2026-12-10T23:01:00+06:00"))
        self.send(fixtures.login(4, "2026-12-10T23:02:00+06:00"))
        self.send(fixtures.sim_swap(5, "2026-12-10T23:03:00+06:00"))

        status, body = self.send(fixtures.transfer(6, "2026-12-10T23:20:00+06:00"))
        self.assertEqual(body["decision"], "HOLD")
        self.assertEqual(body["reason_codes"], ["ACCOUNT_TAKEOVER"])
        self.assertEqual(body["matched_rules"], ["R-ATO-03"])
        self.assertEqual(body["balance_after"], 65000)

        # The amount is reserved, so a second transfer cannot spend it.
        state = self.engine.session("S-001")
        self.assertEqual(state.accounts["A-113"].available, 65000)

    def test_hold_capacity_is_exhausted_per_hour(self) -> None:
        """Step 5: only final HOLDs use capacity."""
        # Only the HOLD rule, so the capacity is what decides.
        ruleset = {
            "version": "R-9",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [dict(fixtures.RULE_R3)],
        }
        self.send(fixtures.rules_update(2, "2026-12-10T23:00:00+06:00", ruleset))
        self.send(fixtures.login(3, "2026-12-10T23:01:00+06:00"))
        self.send(fixtures.login(4, "2026-12-10T23:02:00+06:00"))
        self.send(fixtures.sim_swap(5, "2026-12-10T23:03:00+06:00"))

        # The capacity is 5, so the sixth hold in this hour becomes APPROVE.
        for index in range(6):
            status, body = self.send(
                fixtures.transfer(6 + index, "2026-12-10T23:20:00+06:00", amount=1000)
            )
            if index < 5:
                self.assertEqual(body["decision"], "HOLD")
            else:
                self.assertEqual(body["decision"], "APPROVE")
                self.assertEqual(body["reason_codes"], ["HOLD_CAPACITY_EXCEEDED"])
                # matched_rules does not change when the capacity runs out.
                self.assertEqual(body["matched_rules"], ["R-ATO-03"])

    def test_the_default_is_used_when_no_rule_matches(self) -> None:
        status, body = self.send(fixtures.transfer(2, "2026-12-10T23:00:00+06:00"))
        self.assertEqual(body["decision"], "APPROVE")
        self.assertEqual(body["reason_codes"], ["NONE"])
        self.assertEqual(body["matched_rules"], [])


class TestRuleEvaluation(PipelineTestCase):
    """Priority order, stop semantics and disabled rules."""

    def test_a_stop_rule_stops_the_evaluation(self) -> None:
        """R-ATO-02 stops, so R-ATO-03 is never evaluated."""
        self.send(fixtures.rules_update(2, "2026-12-10T23:00:00+06:00", fixtures.RULESET_R2))
        self.send(fixtures.login(3, "2026-12-10T23:01:00+06:00"))
        self.send(fixtures.login(4, "2026-12-10T23:02:00+06:00"))
        self.send(fixtures.sim_swap(5, "2026-12-10T23:03:00+06:00"))

        # A big amount makes R-ATO-02 match; it stops, so R-ATO-03 never runs.
        status, body = self.send(fixtures.transfer(6, "2026-12-10T23:20:00+06:00", amount=60000))
        self.assertEqual(body["decision"], "DECLINE")
        self.assertEqual(body["matched_rules"], ["R-ATO-02"])

    def test_a_continue_rule_keeps_evaluating(self) -> None:
        """R-ATO-03 continues, and a later rule may override the decision."""
        self.send(fixtures.rules_update(2, "2026-12-10T23:00:00+06:00", fixtures.RULESET_R2))
        self.send(fixtures.login(3, "2026-12-10T23:01:00+06:00"))
        self.send(fixtures.login(4, "2026-12-10T23:02:00+06:00"))
        self.send(fixtures.sim_swap(5, "2026-12-10T23:03:00+06:00"))

        # A small amount makes R-ATO-02 fail, so R-ATO-03 decides.
        status, body = self.send(fixtures.transfer(6, "2026-12-10T23:20:00+06:00", amount=1000))
        self.assertEqual(body["decision"], "HOLD")
        self.assertEqual(body["matched_rules"], ["R-ATO-03"])

    def test_a_disabled_rule_is_skipped(self) -> None:
        ruleset = {
            "version": "R-9",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [dict(fixtures.RULE_R3, enabled=False)],
        }
        self.send(fixtures.rules_update(2, "2026-12-10T23:00:00+06:00", ruleset))
        self.send(fixtures.login(3, "2026-12-10T23:01:00+06:00"))
        self.send(fixtures.login(4, "2026-12-10T23:02:00+06:00"))
        self.send(fixtures.sim_swap(5, "2026-12-10T23:03:00+06:00"))

        status, body = self.send(fixtures.transfer(6, "2026-12-10T23:20:00+06:00", amount=1000))
        self.assertEqual(body["decision"], "APPROVE")
        self.assertEqual(body["matched_rules"], [])
        # A disabled rule reads no facts, so none are reported.
        self.assertEqual(body["facts"], {})

    def test_rules_are_evaluated_in_priority_order(self) -> None:
        """Lower priority first; ties broken by id in code-point order."""
        ruleset = {
            "version": "R-9",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [
                {
                    "id": "R-B",
                    "priority": 20,
                    "enabled": True,
                    "text": (
                        "If the amount is 100 Taka or more, hold it for the analysts as card "
                        "testing, and keep checking the rest."
                    ),
                },
                {
                    "id": "R-A",
                    "priority": 20,
                    "enabled": True,
                    "text": (
                        "If the amount is 100 Taka or more, decline it as mule activity, "
                        "and don't check any further rules."
                    ),
                },
            ],
        }
        self.send(fixtures.rules_update(2, "2026-12-10T23:00:00+06:00", ruleset))
        status, body = self.send(fixtures.transfer(3, "2026-12-10T23:20:00+06:00"))
        # R-A and R-B share a priority, so the id decides: R-A runs first and
        # it stops.
        self.assertEqual(body["matched_rules"], ["R-A"])
        self.assertEqual(body["decision"], "DECLINE")


class TestIdempotency(PipelineTestCase):
    """A duplicate delivery gets the answer the first time gave (Problem Statement §6)."""

    def test_a_duplicate_repeats_the_first_answer(self) -> None:
        first_status, first_body = self.send(
            fixtures.transfer(2, "2026-12-10T23:00:00+06:00")
        )
        second_status, second_body = self.send(
            fixtures.transfer(2, "2026-12-10T23:00:00+06:00")
        )
        self.assertEqual(second_status, first_status)
        self.assertEqual(second_body, first_body)

    def test_a_duplicate_does_not_move_the_money_twice(self) -> None:
        self.send(fixtures.transfer(2, "2026-12-10T23:00:00+06:00"))
        self.send(fixtures.transfer(2, "2026-12-10T23:00:00+06:00"))
        state = self.engine.session("S-001")
        self.assertEqual(state.accounts["A-113"].balance, 65000)

    def test_a_duplicate_repeats_the_answer_even_after_the_rules_change(self) -> None:
        self.send(fixtures.rules_update(2, "2026-12-10T23:00:00+06:00", fixtures.RULESET_R2))
        status, body = self.send(fixtures.transfer(3, "2026-12-10T23:20:00+06:00"))
        self.assertEqual(body["decision"], "APPROVE")

        # The rules change; the duplicate still gets the answer it got first.
        self.send(fixtures.rules_update(4, "2026-12-10T23:30:00+06:00", fixtures.RULESET_R1))
        status, body = self.send(fixtures.transfer(3, "2026-12-10T23:20:00+06:00"))
        self.assertEqual(body["decision"], "APPROVE")
        self.assertEqual(body["balance_after"], 65000)

    def test_the_same_seq_with_a_different_payload_is_a_mismatch(self) -> None:
        self.send(fixtures.transfer(2, "2026-12-10T23:00:00+06:00", amount=1000))
        status, body = self.send(fixtures.transfer(2, "2026-12-10T23:00:00+06:00", amount=2000))
        self.assertEqual(status, 409)
        self.assertEqual(body, {"error": "PAYLOAD_MISMATCH"})


class TestValidation(unittest.TestCase):
    """The error responses of Problem Statement §8.4."""

    def setUp(self) -> None:
        self.engine = NightWatchEngine()
        self.engine.handle(fixtures.session_start())

    def test_an_unknown_session_is_rejected(self) -> None:
        event = fixtures.login(2, "2026-12-10T23:00:00+06:00")
        event["session_id"] = "S-999"
        status, body = self.engine.handle(event)
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "UNKNOWN_SESSION"})

    def test_an_unknown_type_is_rejected(self) -> None:
        event = fixtures.login(2, "2026-12-10T23:00:00+06:00")
        event["type"] = "NOT_A_TYPE"
        status, body = self.engine.handle(event)
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "UNKNOWN_TYPE"})

    def test_a_missing_field_is_rejected(self) -> None:
        event = fixtures.login(2, "2026-12-10T23:00:00+06:00")
        del event["geo"]
        status, body = self.engine.handle(event)
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "MISSING_FIELD"})

    def test_a_null_field_is_rejected(self) -> None:
        event = fixtures.login(2, "2026-12-10T23:00:00+06:00")
        event["device_id"] = None
        status, body = self.engine.handle(event)
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "MISSING_FIELD"})

    def test_a_malformed_timestamp_is_rejected(self) -> None:
        event = fixtures.login(2, "2026-12-10T23:00:00+06:00")
        event["ts"] = "not a timestamp"
        status, body = self.engine.handle(event)
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "INVALID_FIELD"})

    def test_a_non_positive_amount_is_rejected(self) -> None:
        event = fixtures.transfer(2, "2026-12-10T23:00:00+06:00", amount=0)
        status, body = self.engine.handle(event)
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "INVALID_FIELD"})

    def test_an_unknown_rail_is_rejected(self) -> None:
        event = fixtures.transfer(2, "2026-12-10T23:00:00+06:00", rail="CARRIER_PIGEON")
        status, body = self.engine.handle(event)
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "INVALID_FIELD"})

    def test_an_unknown_account_is_rejected(self) -> None:
        event = fixtures.transfer(2, "2026-12-10T23:00:00+06:00")
        event["account_id"] = "A-999"
        status, body = self.engine.handle(event)
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "UNKNOWN_ACCOUNT"})

    def test_an_unknown_internal_payee_is_rejected(self) -> None:
        event = fixtures.transfer(2, "2026-12-10T23:00:00+06:00", rail="INTERNAL", payee="A-999")
        status, body = self.engine.handle(event)
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "UNKNOWN_ACCOUNT"})

    def test_an_invalid_event_does_not_change_the_state(self) -> None:
        before = self.engine.session("S-001").accounts["A-113"].balance
        event = fixtures.transfer(2, "2026-12-10T23:00:00+06:00", amount=0)
        self.engine.handle(event)
        after = self.engine.session("S-001").accounts["A-113"].balance
        self.assertEqual(before, after)


class TestIsolation(unittest.TestCase):
    """Nights are fully isolated (Problem Statement §6)."""

    def test_two_sessions_do_not_share_state(self) -> None:
        engine = NightWatchEngine()
        first = fixtures.session_start()
        engine.handle(first)

        second = fixtures.session_start()
        second["session_id"] = "S-002"
        engine.handle(second)

        engine.handle(fixtures.transfer(2, "2026-12-10T23:00:00+06:00", amount=15000))

        self.assertEqual(engine.session("S-001").accounts["A-113"].balance, 65000)
        self.assertEqual(engine.session("S-002").accounts["A-113"].balance, 80000)


if __name__ == "__main__":
    unittest.main()
