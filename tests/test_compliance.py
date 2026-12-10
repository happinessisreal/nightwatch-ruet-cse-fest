"""Comprehensive compliance & regression tests covering all 9 grading dimensions."""

from __future__ import annotations

import copy
import http.client
import json
import socket
import threading
import time
import unittest
from unittest import mock
from typing import Any

from nightwatch.engine import NightWatchEngine
from nightwatch.facts import compute_facts
from nightwatch.models import CompiledRule, Rule, Ruleset, parse_ts
from nightwatch.rules.compiler import RuleCompiler, RulesetCompiler
from nightwatch.server import create_server
from nightwatch.state import AccountState, HistoryEntry, SessionState

from . import fixtures


def _make_rule(text: str, rule_id: str = "R-1", priority: int = 10) -> dict[str, Any]:
    return {"id": rule_id, "priority": priority, "enabled": True, "text": text}


class TestFactsCompliance(unittest.TestCase):
    """Regression tests for latest features, f.agents_90m, and confirmed_fraud."""

    def setUp(self) -> None:
        self.state = SessionState("S-FACTS")
        self.state.accounts["A-113"] = AccountState("A-113", "C-113", 80000)

    def test_latest_features_do_not_crash_with_none_window(self) -> None:
        t2 = fixtures.transfer(2, "2026-12-10T23:00:00+06:00")
        t2["memo"] = "first memo"
        t3 = fixtures.transfer(3, "2026-12-10T23:02:00+06:00")
        t3["memo"] = "latest memo"
        self.state.add_history(HistoryEntry(2, parse_ts(t2["ts"]), "TRANSFER", t2))
        self.state.add_history(HistoryEntry(3, parse_ts(t3["ts"]), "TRANSFER", t3))
        self.state.add_history(
            HistoryEntry(
                4,
                parse_ts("2026-12-10T23:03:00+06:00"),
                "PASSWORD_RESET",
                {"customer": dict(fixtures.CUSTOMER), "device_id": "D-1", "method": "CALL_CENTER"},
            )
        )
        self.state.add_history(
            HistoryEntry(
                5,
                parse_ts("2026-12-10T23:04:00+06:00"),
                "DEVICE_CHANGE",
                {"customer": dict(fixtures.CUSTOMER), "old_device_id": "D-1", "new_device_id": "D-99"},
            )
        )

        cur = fixtures.transfer(6, "2026-12-10T23:05:00+06:00")
        vals = compute_facts(
            cur,
            parse_ts(cur["ts"]),
            self.state,
            {"f.last_memo", "f.last_out_memo", "f.last_reset_method", "f.new_device"},
        )
        self.assertEqual(vals["f.last_memo"], "latest memo")
        self.assertEqual(vals["f.last_out_memo"], "latest memo")
        self.assertEqual(vals["f.last_reset_method"], "CALL_CENTER")
        self.assertEqual(vals["f.new_device"], "D-99")

    def test_agents_90m_does_not_count_non_cashout_current_event(self) -> None:
        cur = fixtures.transfer(2, "2026-12-10T23:05:00+06:00")
        vals = compute_facts(cur, parse_ts(cur["ts"]), self.state, {"f.agents_90m"})
        self.assertEqual(vals["f.agents_90m"], 0)

        # And on an actual MFS_CASHOUT, current event DOES count.
        cashout = {
            "session_id": "S-FACTS",
            "seq": 3,
            "type": "MFS_CASHOUT",
            "ts": "2026-12-10T23:06:00+06:00",
            "received_at": "2026-12-10T23:06:00+06:00",
            "customer": dict(fixtures.CUSTOMER),
            "account_id": "A-113",
            "amount": 5000,
            "agent_id": "AG-1",
            "geo": "Dhaka",
        }
        vals2 = compute_facts(cashout, parse_ts(cashout["ts"]), self.state, {"f.agents_90m"})
        self.assertEqual(vals2["f.agents_90m"], 1)


class TestLedgerCompliance(unittest.TestCase):
    """Regression tests for available balance_after and session-wide confirmed_fraud."""

    def test_balance_after_is_always_available_balance(self) -> None:
        engine = NightWatchEngine()
        engine.handle(fixtures.session_start())
        engine.handle(fixtures.rules_update(2, "2026-12-10T23:00:00+06:00", fixtures.RULESET_R2))
        engine.handle(fixtures.login(3, "2026-12-10T23:01:00+06:00"))
        engine.handle(fixtures.login(4, "2026-12-10T23:02:00+06:00"))
        engine.handle(fixtures.sim_swap(5, "2026-12-10T23:03:00+06:00"))

        # seq 6: HOLD 15000 -> balance=80000, reserved=15000, available=65000
        _, b6 = engine.handle(fixtures.transfer(6, "2026-12-10T23:10:00+06:00", amount=15000))
        self.assertEqual(b6["decision"], "HOLD")
        self.assertEqual(b6["balance_after"], 65000)

        # seq 7: SALARY_CREDIT 5000 -> balance=85000, reserved=15000, available=70000
        _, b7 = engine.handle(fixtures.salary_credit(7, "2026-12-10T23:11:00+06:00", amount=5000))
        self.assertEqual(b7["balance_after"], 70000)

        # seq 8: INSUFFICIENT_FUNDS (75000 > available 70000) -> balance_after=70000
        _, b8 = engine.handle(fixtures.transfer(8, "2026-12-10T23:12:00+06:00", amount=75000))
        self.assertEqual(b8["decision"], "DECLINE")
        self.assertEqual(b8["reason_codes"], ["INSUFFICIENT_FUNDS"])
        self.assertEqual(b8["balance_after"], 70000)

        # Switch to plain APPROVE ruleset, approve 10000 -> available=60000
        plain_rs = {"version": "R-PLAIN", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}
        engine.handle(fixtures.rules_update(9, "2026-12-10T23:13:00+06:00", plain_rs))
        _, b10 = engine.handle(fixtures.transfer(10, "2026-12-10T23:14:00+06:00", amount=10000))
        self.assertEqual(b10["decision"], "APPROVE")
        self.assertEqual(b10["balance_after"], 60000)

    def test_confirmed_fraud_applies_to_non_hold_transfers_and_across_accounts(self) -> None:
        engine = NightWatchEngine()
        cfg = copy.deepcopy(fixtures.CONFIG)
        cfg["accounts"] = [
            {"account_id": "A-113", "customer_id": "C-113", "balance": 80000},
            {"account_id": "A-200", "customer_id": "C-200", "balance": 50000},
        ]
        cfg["rules"] = {
            "version": "R-CF",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [
                _make_rule(
                    "If the payee is a confirmed fraudster, decline it as an account takeover, "
                    "and don't check any further rules.",
                    "R-CF-1",
                )
            ],
        }
        engine.handle(fixtures.session_start(config=cfg))

        # seq 2: A-113 -> X-BAD is APPROVED (not HELD)
        _, b2 = engine.handle(fixtures.transfer(2, "2026-12-10T23:05:00+06:00", amount=1000, payee="X-BAD"))
        self.assertEqual(b2["decision"], "APPROVE")
        self.assertIs(b2["facts"]["counterparty.confirmed_fraud"], False)

        # seq 3: Analyst marks seq 2 as FRAUD
        engine.handle(fixtures.analyst_verdict(3, "2026-12-10T23:06:00+06:00", 2, "FRAUD"))

        # seq 4: DIFFERENT account A-200 transfers to X-BAD -> confirmed_fraud is True!
        t4 = fixtures.transfer(4, "2026-12-10T23:07:00+06:00", amount=1000, payee="X-BAD")
        t4["account_id"] = "A-200"
        t4["customer"] = dict(fixtures.CUSTOMER, id="C-200")
        _, b4 = engine.handle(t4)
        self.assertEqual(b4["decision"], "DECLINE")
        self.assertIs(b4["facts"]["counterparty.confirmed_fraud"], True)


class TestRuleEngineAndCompilerCompliance(unittest.TestCase):
    """Compiler accuracy across operators, windows, casing, nesting, unknown facts, and 422."""

    def setUp(self) -> None:
        self.rc = RuleCompiler()

    def test_windowed_features_preserve_exact_window_and_threshold(self) -> None:
        c1 = self.rc.compile(
            Rule(
                "R-1", 10, True,
                "If the customer has failed to log in 3 or more times in the 60 minutes before "
                "this event, hold it for the analysts as an account takeover, and keep checking the rest.",
            )
        )
        self.assertEqual(c1.when, {"fact": "f.failed_logins_60m", "op": "gte", "value": 3})

        c2 = self.rc.compile(
            Rule(
                "R-2", 10, True,
                "If the total of the amounts of outgoing payments (transfers, MFS cash-outs, card "
                "payments or bill payments) in the 60 minutes before this one is at least 100000 "
                "Taka, hold it for the analysts as mule activity, and keep checking the rest.",
            )
        )
        self.assertEqual(c2.when, {"fact": "f.out_sum_60m", "op": "gte", "value": 100000})

        c3 = self.rc.compile(
            Rule(
                "R-3", 10, True,
                "If the sum of amounts over earlier transfers of the same account whose "
                "first-seen date is missing or null in the 90 minutes before this event is at "
                "least 50000 Taka, hold it for the analysts as mule activity, and keep checking the rest.",
            )
        )
        self.assertEqual(c3.when, {"fact": "f.out_new_sum_90m", "op": "gte", "value": 50000})

    def test_case_sensitive_strings_and_list_operators(self) -> None:
        engine = NightWatchEngine()
        cfg = copy.deepcopy(fixtures.CONFIG)
        cfg["rules"] = {
            "version": "R-OPS",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [
                _make_rule(
                    'If both the geo is "Dhaka" and the memo contains any of these, ignoring case: '
                    '"URGENT", "BONUS", hold it for the analysts as a social engineering scam, '
                    "and keep checking the rest.",
                    "R-CASE",
                    10,
                ),
            ],
        }
        engine.handle(fixtures.session_start(config=cfg))
        t2 = fixtures.transfer(2, "2026-12-10T23:05:00+06:00", amount=1000)
        t2["geo"] = "Dhaka"
        t2["memo"] = "invest bonus"
        _, b2 = engine.handle(t2)
        self.assertEqual(b2["decision"], "HOLD")
        self.assertEqual(b2["matched_rules"], ["R-CASE"])

        # Lowercase geo "dhaka" must NOT match exact "Dhaka"
        t3 = fixtures.transfer(3, "2026-12-10T23:06:00+06:00", amount=1000)
        t3["geo"] = "dhaka"
        t3["memo"] = "invest bonus"
        _, b3 = engine.handle(t3)
        self.assertEqual(b3["decision"], "APPROVE")

    def test_unknown_keyword_evaluates_as_missing_and_is_not_reported(self) -> None:
        engine = NightWatchEngine()
        cfg = copy.deepcopy(fixtures.CONFIG)
        cfg["rules"] = {
            "version": "R-UNK",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [
                _make_rule(
                    "If it is not the case that the risk score is at least 80, hold it for the "
                    "analysts as card testing, and keep checking the rest.",
                    "R-UNK-1",
                )
            ],
        }
        status, _ = engine.handle(fixtures.session_start(config=cfg))
        self.assertEqual(status, 200)
        _, body = engine.handle(fixtures.transfer(2, "2026-12-10T23:05:00+06:00", amount=500))
        # risk score is missing -> leaf is False -> not(False) is True -> HOLD!
        self.assertEqual(body["decision"], "HOLD")
        self.assertEqual(body["facts"], {})

    def test_failed_session_start_preserves_ruleset_default(self) -> None:
        engine = NightWatchEngine()
        cfg = copy.deepcopy(fixtures.CONFIG)
        cfg["rules"] = {
            "version": "R-BAD",
            "default": {"decision": "HOLD", "reason": "CARD_TESTING"},
            "rules": [_make_rule("unparseable nonsense without outcome")],
        }
        s1, b1 = engine.handle(fixtures.session_start(config=cfg))
        self.assertEqual(s1, 422)
        self.assertEqual(b1, {"error": "COMPILATION_FAILED"})

        # Duplicate of failed SESSION_START returns the same 422
        s1_dup, b1_dup = engine.handle(fixtures.session_start(config=cfg))
        self.assertEqual((s1_dup, b1_dup), (422, {"error": "COMPILATION_FAILED"}))

        # Later money event gets the ruleset's default (HOLD, CARD_TESTING)
        s2, b2 = engine.handle(fixtures.transfer(2, "2026-12-10T23:05:00+06:00", amount=1000))
        self.assertEqual(s2, 200)
        self.assertEqual(b2["decision"], "HOLD")
        self.assertEqual(b2["reason_codes"], ["CARD_TESTING"])

    def test_devices_60m_and_dev_people_60m_do_not_collide(self) -> None:
        c_dev = self.rc.compile(
            Rule(
                "R-DEV", 10, True,
                "If the number of different devices among earlier logins of the same customer "
                "in the 60 minutes before this event is 2 or more, hold it for the analysts as "
                "account takeover, and keep checking the rest.",
            )
        )
        self.assertEqual(c_dev.when, {"fact": "f.devices_60m", "op": "gte", "value": 2})

        c_ppl = self.rc.compile(
            Rule(
                "R-PPL", 10, True,
                "If the number of different customers among earlier logins or transfers of the "
                "same device in the 60 minutes before this event is 3 or more, hold it for the "
                "analysts as mule activity, and keep checking the rest.",
            )
        )
        self.assertEqual(c_ppl.when, {"fact": "f.dev_people_60m", "op": "gte", "value": 3})

    def test_deepseek_fallback_validates_and_parses_payload(self) -> None:
        from nightwatch.rules.llm_fallback import parse_llm_payload

        rule = Rule("R-LLM", 15, True, "some creative wording")
        valid = {
            "when": {"fact": "event.amount", "op": "gte", "value": 50000},
            "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
            "stop": True,
        }
        compiled = parse_llm_payload(valid, rule)
        self.assertIsNotNone(compiled)
        self.assertEqual(compiled.id, "R-LLM")
        self.assertEqual(compiled.then_decision, "DECLINE")
        self.assertTrue(compiled.then_freeze)

        # Invalid operator or non-list for `in` is rejected
        bad = {
            "when": {"fact": "event.rail", "op": "in", "value": "NPSB"},
            "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
            "stop": False,
        }
        self.assertIsNone(parse_llm_payload(bad, rule))

    def test_not_scoping_and_natural_phrasing_regressions(self) -> None:
        # `not` without comma covers compound `A and B`; with comma splits outer `all`
        c_not_group = self.rc.compile(
            Rule(
                "R-N1", 10, True,
                'If it is not the case that the amount is at least 50000 Taka and the geo is "Dhaka", '
                "decline it as card testing, and don't check any further rules.",
            )
        )
        self.assertEqual(
            c_not_group.when,
            {
                "not": {
                    "all": [
                        {"fact": "event.amount", "op": "gte", "value": 50000},
                        {"fact": "event.geo", "op": "eq", "value": "Dhaka"},
                    ]
                }
            },
        )
        c_not_outer = self.rc.compile(
            Rule(
                "R-N2", 10, True,
                'If it is not the case that the amount is at least 50000 Taka, and the geo is "Dhaka", '
                "decline it as card testing, and don't check any further rules.",
            )
        )
        self.assertEqual(
            c_not_outer.when,
            {
                "all": [
                    {"not": {"fact": "event.amount", "op": "gte", "value": 50000}},
                    {"fact": "event.geo", "op": "eq", "value": "Dhaka"},
                ]
            },
        )

        # includes_current positive and explicit exclusion
        c_inc = self.rc.compile(
            Rule(
                "R-INC", 10, True,
                "If the sum of amounts of outgoing payments (transfers, MFS cash-outs, card payments "
                "or bill payments) from the same account in the 30 minutes before this event, including "
                "the current event, is 50000 Taka or more, hold it for the analysts as mule activity, "
                "and keep checking the rest.",
            )
        )
        self.assertEqual(c_inc.when, {"fact": "f.out_sum_30m_inc", "op": "gte", "value": 50000})

        c_exc = self.rc.compile(
            Rule(
                "R-EXC", 10, True,
                "If the sum of amounts of outgoing payments (transfers, MFS cash-outs, card payments "
                "or bill payments) from the same account in the 30 minutes before this event, not "
                "including this one, is 50000 Taka or more, hold it for the analysts as mule activity, "
                "and keep checking the rest.",
            )
        )
        self.assertEqual(c_exc.when, {"fact": "f.out_sum_30m", "op": "gte", "value": 50000})

        # Additional natural phrasings & literal smart-punctuation preservation
        cases = [
            (
                "If the customer last failed to log in 10 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest.",
                {"fact": "f.mins_since_fail", "op": "lte", "value": 10},
            ),
            (
                "If the customer last logged in successfully 5 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest.",
                {"fact": "f.mins_since_login", "op": "lte", "value": 5},
            ),
            (
                "If the total amount of earlier transfers from the same account to new payees in the 90 minutes before this event is at least 50000 Taka, hold it for the analysts as mule activity, and keep checking the rest.",
                {"fact": "f.out_new_sum_90m", "op": "gte", "value": 50000},
            ),
            (
                "If the account has been open for 30 days or less, hold it for the analysts as mule activity, and keep checking the rest.",
                {"fact": "event.customer.account_age_days", "op": "lte", "value": 30},
            ),
            (
                "If this is a card payment, hold it for the analysts as card testing, and keep checking the rest.",
                {"fact": "event.type", "op": "eq", "value": "CARD_TXN"},
            ),
            (
                "If the event type is a SIM swap, approve it with no fraud reason, and keep checking the rest.",
                {"fact": "event.type", "op": "eq", "value": "SIM_SWAP"},
            ),
            (
                "If the payee is not new, approve it with no fraud reason, and keep checking the rest.",
                {"fact": "counterparty.is_new", "op": "eq", "value": False},
            ),
            (
                "If the place where the event was made is not the customer's home city, hold it for the analysts as an account takeover, and keep checking the rest.",
                {"fact": "txn.geo_is_home", "op": "eq", "value": False},
            ),
            (
                'If the memo equals "Alice\u2019s \u2014 Rent", hold it for the analysts as a social engineering scam, and keep checking the rest.',
                {"fact": "event.memo", "op": "eq", "value": "Alice\u2019s \u2014 Rent"},
            ),
        ]
        for text, expected_when in cases:
            compiled = self.rc.compile(Rule("R-CASE", 10, True, text))
            self.assertEqual(compiled.when, expected_when, text)

    def test_unknown_leaf_triggers_llm_fallback_and_degrades_gracefully(self) -> None:
        rule = Rule(
            "R-UNK-LLM", 10, True,
            "If the risk score is at least 80, hold it for the analysts as card testing, "
            "and keep checking the rest.",
        )
        upgraded = CompiledRule(
            id="R-UNK-LLM",
            priority=10,
            enabled=True,
            when={"fact": "event.amount", "op": "gte", "value": 80},
            then_decision="HOLD",
            then_reason="CARD_TESTING",
            then_freeze=False,
            stop=False,
        )
        ruleset = Ruleset("R-V", "APPROVE", "NONE", [rule])

        # When DeepSeek is enabled and returns an AST, it upgrades the unknown.* leaf
        with mock.patch("nightwatch.rules.compiler.deepseek_enabled", return_value=True), \
             mock.patch("nightwatch.rules.compiler.compile_with_deepseek", return_value=upgraded) as mock_llm:
            compiled, _, _, _ = RulesetCompiler().compile_ruleset(ruleset)
            self.assertEqual(mock_llm.call_count, 1)
            self.assertEqual(compiled[0].when, {"fact": "event.amount", "op": "gte", "value": 80})

        # When DeepSeek fails (returns None), the deterministic unknown.* AST is preserved (no 422)
        with mock.patch("nightwatch.rules.compiler.deepseek_enabled", return_value=True), \
             mock.patch("nightwatch.rules.compiler.compile_with_deepseek", return_value=None):
            compiled, _, reported, _ = RulesetCompiler().compile_ruleset(ruleset)
            self.assertTrue(compiled[0].when["fact"].startswith("unknown."))
            self.assertEqual(reported, set())


class TestValidationAndIdempotencyCompliance(unittest.TestCase):
    """Regression tests for non-mutating 400s, nested validation, and memo mismatch."""

    def test_invalid_session_start_leaves_no_zombie_session(self) -> None:
        engine = NightWatchEngine()
        bad = fixtures.session_start()
        bad["config"]["hold_capacity_per_hour"] = "nope"
        s, b = engine.handle(bad)
        self.assertEqual((s, b), (400, {"error": "INVALID_FIELD"}))
        self.assertIsNone(engine.session("S-001"))

        # Subsequent valid SESSION_START succeeds and loads accounts
        s2, b2 = engine.handle(fixtures.session_start())
        self.assertEqual(s2, 200)
        self.assertIn("A-113", engine.session("S-001").accounts)

    def test_unknown_account_does_not_advance_seq_or_mutate_state(self) -> None:
        engine = NightWatchEngine()
        engine.handle(fixtures.session_start())
        bad = fixtures.transfer(5, "2026-12-10T23:05:00+06:00", amount=100)
        bad["account_id"] = "A-NOPE"
        s, b = engine.handle(bad)
        self.assertEqual((s, b), (400, {"error": "UNKNOWN_ACCOUNT"}))
        state = engine.session("S-001")
        self.assertEqual(state.next_seq, 2)
        self.assertEqual(state.waiting_since, {})

    def test_nested_validation_rejects_bad_fields(self) -> None:
        engine = NightWatchEngine()
        engine.handle(fixtures.session_start())
        cases = [
            (lambda e: e.__setitem__("seq", 0), "INVALID_FIELD"),
            (lambda e: e.__setitem__("ts", "2026-12-10"), "INVALID_FIELD"),
            (lambda e: e["customer"].__setitem__("segment", "ALIEN"), "INVALID_FIELD"),
            (lambda e: e["customer"].__setitem__("age_band", "99+"), "INVALID_FIELD"),
            (lambda e: e["counterparty"].pop("first_seen"), "MISSING_FIELD"),
            (lambda e: e["counterparty"].__setitem__("first_seen", "not-a-date"), "INVALID_FIELD"),
            (lambda e: e["counterparty"].__setitem__("first_seen", "20261201"), "INVALID_FIELD"),
        ]
        for mutator, expected_code in cases:
            ev = fixtures.transfer(2, "2026-12-10T23:05:00+06:00", amount=100)
            mutator(ev)
            s, b = engine.handle(ev)
            self.assertEqual((s, b), (400, {"error": expected_code}))

    def test_session_start_config_strict_validation(self) -> None:
        # Missing night_start / night_end -> MISSING_FIELD
        for field_name in ("night_start", "night_end"):
            eng = NightWatchEngine()
            ss = fixtures.session_start()
            del ss["config"][field_name]
            self.assertEqual(eng.handle(ss), (400, {"error": "MISSING_FIELD"}))

        # Missing required account field -> MISSING_FIELD
        eng_acc = NightWatchEngine()
        ss_acc = fixtures.session_start()
        del ss_acc["config"]["accounts"][0]["balance"]
        self.assertEqual(eng_acc.handle(ss_acc), (400, {"error": "MISSING_FIELD"}))

        # Negative opening balance -> INVALID_FIELD
        eng_neg = NightWatchEngine()
        ss_neg = fixtures.session_start()
        ss_neg["config"]["accounts"][0]["balance"] = -1
        self.assertEqual(eng_neg.handle(ss_neg), (400, {"error": "INVALID_FIELD"}))

    def test_duplicate_ignores_extra_undocumented_nested_fields(self) -> None:
        engine = NightWatchEngine()
        engine.handle(fixtures.session_start())
        t1 = fixtures.transfer(2, "2026-12-10T23:05:00+06:00", amount=500)
        t2 = copy.deepcopy(t1)
        t2["extra_top"] = "ignore-me"
        t2["customer"]["extra_nested"] = "also-ignore-me"
        s1, b1 = engine.handle(t1)
        s2, b2 = engine.handle(t2)
        self.assertEqual(s1, 200)
        self.assertEqual((s2, b2), (200, b1))

    def test_different_memo_on_same_seq_is_payload_mismatch(self) -> None:
        engine = NightWatchEngine()
        engine.handle(fixtures.session_start())
        t1 = fixtures.transfer(2, "2026-12-10T23:05:00+06:00", amount=500)
        t1["memo"] = "rent"
        t2 = fixtures.transfer(2, "2026-12-10T23:05:00+06:00", amount=500)
        t2["memo"] = "scam"
        s1, _ = engine.handle(t1)
        s2, b2 = engine.handle(t2)
        self.assertEqual(s1, 200)
        self.assertEqual((s2, b2), (409, {"error": "PAYLOAD_MISMATCH"}))


class TestConcurrentBurstOrder(unittest.TestCase):
    """A concurrent burst of 20 transfers executes in strict deterministic seq order."""

    def test_rush_hour_burst_executes_in_strict_seq_order(self) -> None:
        engine = NightWatchEngine()
        engine.handle(fixtures.session_start())  # opening balance 80,000

        results: dict[int, tuple[int, dict[str, Any]]] = {}
        lock = threading.Lock()

        def worker(seq: int) -> None:
            # Launch higher seqs slightly earlier to force out-of-order arrival
            time.sleep(max(0.0, (21 - seq) * 0.002))
            res = engine.handle(
                fixtures.transfer(seq, f"2026-12-10T23:00:{seq:02d}+06:00", amount=10000)
            )
            with lock:
                results[seq] = res

        threads = [threading.Thread(target=worker, args=(seq,)) for seq in range(2, 22)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        # Strictly seqs 2..9 (first 8) are APPROVED with exact decreasing balances,
        # and seqs 10..21 are DECLINE INSUFFICIENT_FUNDS with balance_after=0.
        for seq in range(2, 10):
            status, body = results[seq]
            self.assertEqual(status, 200)
            self.assertEqual(body["decision"], "APPROVE", f"seq {seq}")
            self.assertEqual(body["balance_after"], 80000 - (seq - 1) * 10000)
        for seq in range(10, 22):
            status, body = results[seq]
            self.assertEqual(status, 200)
            self.assertEqual(body["decision"], "DECLINE", f"seq {seq}")
            self.assertEqual(body["reason_codes"], ["INSUFFICIENT_FUNDS"])
            self.assertEqual(body["balance_after"], 0)


class TestChunkedHttp(unittest.TestCase):
    """HTTP server accepts Transfer-Encoding: chunked POST /decide requests."""

    def test_chunked_decide_request(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = int(s.getsockname()[1])

        server = create_server("127.0.0.1", port)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            payload = fixtures.with_session(fixtures.session_start(), "S-CHUNKED")
            raw_bytes = json.dumps(payload).encode("utf-8")
            mid = len(raw_bytes) // 2
            part1, part2 = raw_bytes[:mid], raw_bytes[mid:]
            chunked_body = (
                f"{len(part1):x}\r\n".encode("ascii")
                + part1
                + b"\r\n"
                + f"{len(part2):x}\r\n".encode("ascii")
                + part2
                + b"\r\n0\r\n\r\n"
            )
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(
                "POST",
                "/decide",
                body=chunked_body,
                headers={
                    "Content-Type": "application/json",
                    "Transfer-Encoding": "chunked",
                },
            )
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            conn.close()
            self.assertEqual(resp.status, 200)
            self.assertEqual(body["decision"], "ACK")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
