"""The decision pipeline (Problem Statement §10.2) and the session lifecycle.

The pipeline, for every valid, new money event:

1. Money coming in -> credit, APPROVE with ["NONE"], no rules.
2. Frozen account -> DECLINE with ["ACCOUNT_FROZEN"].
3. Funds -> DECLINE with ["INSUFFICIENT_FUNDS"].
4. Rule engine -> evaluate the live ruleset.
5. Hold capacity -> a HOLD that exceeds this hour's capacity becomes APPROVE
   with ["HOLD_CAPACITY_EXCEEDED"].
6. Freeze -> a DECLINE whose matched rule asks to freeze freezes the account.
7. Apply and store -> apply the money effect, set balance_after (available
   balance), store the response under its seq.

Steps 5-7 always follow step 4.
"""

from __future__ import annotations

import datetime as dt
import math
import os
import re
import threading
import time
from typing import Any, Mapping, Optional

from .facts import compute_facts
from .models import (
    AGE_BANDS,
    DHAKA_TZ,
    ENTRY_MODES,
    EVENT_TYPES,
    MONEY_IN_TYPES,
    MONEY_OUT_TYPES,
    RAILS,
    SEGMENTS,
    VERDICTS,
    AccountConfig,
    ErrorResponse,
    Response,
    Rule,
    Ruleset,
    SessionConfig,
    parse_ts,
)
from .rules import CompilationError, FactContext, RulesetCompiler, evaluate
from .state import AccountState, HistoryEntry, Hold, SessionState
from .waves import DEFAULT_GAP_TIMEOUT_MS

#: The plain ACK every non-money event gets (Problem Statement §8.2).
ACK_RESPONSE = Response(
    decision="ACK",
    reason_codes=["NONE"],
    matched_rules=[],
    actions=[],
)

#: Decision restrictiveness when multiple non-stopping rules match.
_DECISION_SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}

#: Default extra wait on top of gap_timeout_ms before giving up a missing seq,
#: to absorb network jitter between the grader and us (a wave staggers by up to
#: 100 ms, but the internet adds more). Safe: a late copy of a dropped event
#: arrives at least 4 s after its slot was given up (Problem Statement §6.2),
#: and the HTTP timeout is 8 s.
DEFAULT_GAP_EXTRA_S = 1.0


def _gap_extra_s() -> float:
    """Read NIGHTWATCH_GAP_EXTRA_S dynamically (supports .env and safe fallback)."""
    raw = os.environ.get("NIGHTWATCH_GAP_EXTRA_S")
    if raw is None or not raw.strip():
        return DEFAULT_GAP_EXTRA_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_GAP_EXTRA_S
    if not math.isfinite(value):
        return DEFAULT_GAP_EXTRA_S
    return max(0.0, value)


GAP_EXTRA_S = _gap_extra_s()


class NightWatchEngine:
    """Holds the state of every session and decides every event.

    Sessions are isolated: nothing carries over from one night to another.
    Within each session, a `threading.Condition` coordinates strict `seq`
    ordering across concurrent requests and out-of-order waves, holding early
    events up to `config.gap_timeout_ms` before giving up a missing slot.
    """

    def __init__(self, gap_extra_s: Optional[float] = None) -> None:
        self._sessions: dict[str, SessionState] = {}
        #: Guards the session registry itself.
        self._lock = threading.Lock()
        self._compiler = RulesetCompiler()
        self._configured_gap_extra_s = gap_extra_s

    # -- session lifecycle -----------------------------------------------------

    def session(self, session_id: str) -> Optional[SessionState]:
        with self._lock:
            return self._sessions.get(session_id)

    def reset(self) -> None:
        with self._lock:
            self._sessions.clear()

    # -- the entry point -------------------------------------------------------

    def handle(self, raw: Any) -> tuple[int, dict[str, Any]]:
        """Handle one delivered event. Returns (status, body)."""
        if not isinstance(raw, Mapping):
            return 400, {"error": "MALFORMED_JSON"}

        validation = self._validate(raw)
        if validation is not None:
            return validation.status, validation.to_body()

        session_id = raw["session_id"]
        seq = raw["seq"]

        # Validate SESSION_START config BEFORE touching the session registry so
        # an invalid SESSION_START (400) never leaves a zombie session (§8.4).
        if raw["type"] == "SESSION_START":
            with self._lock:
                existing = self._sessions.get(session_id)
            if existing is None:
                parsed_cfg, cfg_err = self._parse_session_config(raw["config"])
                if cfg_err is not None:
                    return cfg_err.status, cfg_err.to_body()
                assert parsed_cfg is not None
                with self._lock:
                    existing = self._sessions.get(session_id)
                    if existing is None:
                        state = SessionState(session_id=session_id)
                        self._sessions[session_id] = state
                        fresh = True
                    else:
                        state = existing
                        fresh = False
                with state.cond:
                    if fresh:
                        return self._handle_session_start(state, raw, parsed_cfg)
                    # Duplicate or conflicting SESSION_START after concurrent creation
                    stored = state.responses.get(seq)
                    if stored is not None:
                        if _same_payload(state.payloads.get(seq), raw):
                            return stored
                        return 409, {"error": "PAYLOAD_MISMATCH"}
                    return 409, {"error": "STALE_SEQ"}
            else:
                state = existing
        else:
            with self._lock:
                state = self._sessions.get(session_id)
            if state is None:
                return 400, {"error": "UNKNOWN_SESSION"}

        with state.cond:
            return self._handle_in_session(state, raw)

    # -- per-session sequencing & gap buffer -----------------------------------

    def _handle_in_session(
        self, state: SessionState, raw: Mapping[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        """Coordinate strict seq order inside `state.cond` (already held)."""
        seq = raw["seq"]

        while True:
            # 1. Duplicate delivery (including duplicates of 422 / SESSION_START)
            stored = state.responses.get(seq)
            if stored is not None:
                if _same_payload(state.payloads.get(seq), raw):
                    return stored
                return 409, {"error": "PAYLOAD_MISMATCH"}

            # 2. Late copy of a skipped / passed seq -> 409 STALE_SEQ
            if seq in state.skipped_seqs or seq < state.next_seq:
                return 409, {"error": "STALE_SEQ"}

            # 3. Validate UNKNOWN_ACCOUNT before waiting or mutating any state (§8.4)
            acc_err = self._validate_accounts(state, raw)
            if acc_err is not None:
                return acc_err.status, acc_err.to_body()

            # 4. Our turn!
            if seq == state.next_seq:
                state.waiting_since.pop(seq, None)
                result = self._handle_event(state, raw)
                state.current_seq = max(state.current_seq, seq)
                state.next_seq = seq + 1
                state.cond.notify_all()
                return result

            # 5. Early arrival (seq > state.next_seq): wait up to gap_timeout_ms
            #    (+ jitter allowance) for the missing slot(s) before giving them up (§6.2).
            now = _monotonic()
            timeout_s = max(0.0, self._gap_timeout_ms(state) / 1000.0 + self._gap_extra_s())

            for missing in range(state.next_seq, seq):
                if missing not in state.responses and missing not in state.skipped_seqs:
                    state.waiting_since.setdefault(missing, now)

            gap = state.next_seq
            started = state.waiting_since.setdefault(gap, now)
            remaining = timeout_s - (now - started)

            if remaining <= 0.0:
                # Give up this missing slot permanently and advance.
                state.skipped_seqs.add(gap)
                state.waiting_since.pop(gap, None)
                state.next_seq += 1
                state.cond.notify_all()
                continue

            state.cond.wait(timeout=remaining)

    def _gap_timeout_ms(self, state: SessionState) -> float:
        return (
            state.config.gap_timeout_ms if state.config else DEFAULT_GAP_TIMEOUT_MS
        )

    def _gap_extra_s(self) -> float:
        if self._configured_gap_extra_s is not None:
            return max(0.0, float(self._configured_gap_extra_s))
        return _gap_extra_s()

    # -- validation ------------------------------------------------------------

    def _validate(self, raw: Mapping[str, Any]) -> Optional[ErrorResponse]:
        """Check the envelope and the fields of the event's type (§7, §8.4)."""
        for field_name in ("session_id", "seq", "type", "ts", "received_at"):
            if field_name not in raw or raw[field_name] is None:
                return ErrorResponse(400, "MISSING_FIELD")

        if not isinstance(raw["session_id"], str) or not raw["session_id"]:
            return ErrorResponse(400, "INVALID_FIELD")
        if isinstance(raw["seq"], bool) or not isinstance(raw["seq"], int) or raw["seq"] <= 0:
            return ErrorResponse(400, "INVALID_FIELD")
        if not isinstance(raw["type"], str):
            return ErrorResponse(400, "INVALID_FIELD")

        event_type = raw["type"]
        if event_type not in EVENT_TYPES:
            return ErrorResponse(400, "UNKNOWN_TYPE")

        try:
            ts_val = parse_ts(raw["ts"])
            received_val = parse_ts(raw["received_at"])
        except (ValueError, TypeError):
            return ErrorResponse(400, "INVALID_FIELD")
        if received_val < ts_val:
            return ErrorResponse(400, "INVALID_FIELD")

        # Required top-level fields for this event type (§7.3).
        required = _REQUIRED_FIELDS.get(event_type, ())
        for field_name in required:
            if field_name not in raw or raw[field_name] is None:
                return ErrorResponse(400, "MISSING_FIELD")

        # String fields (§7.4)
        for str_field in _STRING_FIELDS.get(event_type, ()):
            val = raw.get(str_field)
            if not isinstance(val, str) or not val:
                return ErrorResponse(400, "INVALID_FIELD")

        # Optional memo (§7.3–7.4): absent or null is fine; otherwise must be string.
        if event_type in ("TRANSFER", "MFS_CASHOUT"):
            memo = raw.get("memo")
            if memo is not None and not isinstance(memo, str):
                return ErrorResponse(400, "INVALID_FIELD")

        # Money amount must be a positive whole integer (§7.4).
        if event_type in MONEY_IN_TYPES or event_type in MONEY_OUT_TYPES:
            amount = raw.get("amount")
            if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
                return ErrorResponse(400, "INVALID_FIELD")

        # Customer block (§7.5)
        if "customer" in required:
            err = self._validate_customer(raw.get("customer"))
            if err is not None:
                return err

        # Type-specific blocks & enums (§7.4, §7.6)
        if event_type == "TRANSFER":
            if raw.get("rail") not in RAILS:
                return ErrorResponse(400, "INVALID_FIELD")
            err = self._validate_counterparty(raw.get("counterparty"))
            if err is not None:
                return err

        elif event_type == "CARD_TXN":
            if raw.get("entry_mode") not in ENTRY_MODES:
                return ErrorResponse(400, "INVALID_FIELD")
            err = self._validate_merchant(raw.get("merchant"))
            if err is not None:
                return err

        elif event_type == "BENEFICIARY_ADD":
            err = self._validate_beneficiary(raw.get("beneficiary"))
            if err is not None:
                return err

        elif event_type == "LOGIN":
            if not isinstance(raw.get("success"), bool):
                return ErrorResponse(400, "INVALID_FIELD")

        elif event_type == "ANALYST_VERDICT":
            ref_seq = raw.get("ref_seq")
            if isinstance(ref_seq, bool) or not isinstance(ref_seq, int) or ref_seq <= 0:
                return ErrorResponse(400, "INVALID_FIELD")
            if raw.get("verdict") not in VERDICTS:
                return ErrorResponse(400, "INVALID_FIELD")

        elif event_type == "RULES_UPDATE":
            if not isinstance(raw.get("rules"), Mapping):
                return ErrorResponse(400, "INVALID_FIELD")

        elif event_type == "SESSION_START":
            if not isinstance(raw.get("config"), Mapping):
                return ErrorResponse(400, "INVALID_FIELD")

        return None

    def _validate_customer(self, customer: Any) -> Optional[ErrorResponse]:
        if not isinstance(customer, Mapping):
            return ErrorResponse(400, "INVALID_FIELD")
        for key in (
            "id", "segment", "age_band", "account_age_days",
            "last_active_days", "avg_monthly_out", "home_geo",
        ):
            if key not in customer or customer[key] is None:
                return ErrorResponse(400, "MISSING_FIELD")
        if not isinstance(customer["id"], str) or not customer["id"]:
            return ErrorResponse(400, "INVALID_FIELD")
        if customer["segment"] not in SEGMENTS:
            return ErrorResponse(400, "INVALID_FIELD")
        if customer["age_band"] not in AGE_BANDS:
            return ErrorResponse(400, "INVALID_FIELD")
        for int_key in ("account_age_days", "last_active_days", "avg_monthly_out"):
            val = customer[int_key]
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                return ErrorResponse(400, "INVALID_FIELD")
        if not isinstance(customer["home_geo"], str) or not customer["home_geo"]:
            return ErrorResponse(400, "INVALID_FIELD")
        return None

    def _validate_counterparty(self, cp: Any) -> Optional[ErrorResponse]:
        if not isinstance(cp, Mapping):
            return ErrorResponse(400, "INVALID_FIELD")
        for key in ("account_id", "bank", "name"):
            if key not in cp or cp[key] is None:
                return ErrorResponse(400, "MISSING_FIELD")
            if not isinstance(cp[key], str) or not cp[key]:
                return ErrorResponse(400, "INVALID_FIELD")
        # §7.6: "first_seen: The date (YYYY-MM-DD) ... or null. The key itself is required."
        if "first_seen" not in cp:
            return ErrorResponse(400, "MISSING_FIELD")
        first_seen = cp["first_seen"]
        if first_seen is not None:
            if not isinstance(first_seen, str) or not _ISO_DATE_RE.match(first_seen):
                return ErrorResponse(400, "INVALID_FIELD")
            try:
                dt.date.fromisoformat(first_seen)
            except ValueError:
                return ErrorResponse(400, "INVALID_FIELD")
        return None

    def _validate_beneficiary(self, ben: Any) -> Optional[ErrorResponse]:
        if not isinstance(ben, Mapping):
            return ErrorResponse(400, "INVALID_FIELD")
        for key in ("account_id", "bank", "name"):
            if key not in ben or ben[key] is None:
                return ErrorResponse(400, "MISSING_FIELD")
            if not isinstance(ben[key], str) or not ben[key]:
                return ErrorResponse(400, "INVALID_FIELD")
        return None

    def _validate_merchant(self, merchant: Any) -> Optional[ErrorResponse]:
        if not isinstance(merchant, Mapping):
            return ErrorResponse(400, "INVALID_FIELD")
        for key in ("id", "category", "country"):
            if key not in merchant or merchant[key] is None:
                return ErrorResponse(400, "MISSING_FIELD")
            if not isinstance(merchant[key], str) or not merchant[key]:
                return ErrorResponse(400, "INVALID_FIELD")
        return None

    def _validate_accounts(
        self, state: SessionState, raw: Mapping[str, Any]
    ) -> Optional[ErrorResponse]:
        event_type = raw["type"]
        if event_type in MONEY_IN_TYPES or event_type in MONEY_OUT_TYPES:
            account_id = raw.get("account_id")
            if not isinstance(account_id, str) or account_id not in state.accounts:
                return ErrorResponse(400, "UNKNOWN_ACCOUNT")
            if event_type == "TRANSFER" and raw.get("rail") == "INTERNAL":
                counterparty = raw.get("counterparty") or {}
                payee = counterparty.get("account_id")
                if not isinstance(payee, str) or payee not in state.accounts:
                    return ErrorResponse(400, "UNKNOWN_ACCOUNT")
        return None

    def _parse_session_config(
        self, config_raw: Mapping[str, Any]
    ) -> tuple[Optional[SessionConfig], Optional[ErrorResponse]]:
        for req_key in (
            "night_start",
            "night_end",
            "hold_capacity_per_hour",
            "gap_timeout_ms",
            "accounts",
            "rules",
        ):
            if req_key not in config_raw or config_raw[req_key] is None:
                return None, ErrorResponse(400, "MISSING_FIELD")

        accounts_raw = config_raw.get("accounts")
        if not isinstance(accounts_raw, list):
            return None, ErrorResponse(400, "INVALID_FIELD")

        accounts: list[AccountConfig] = []
        for entry in accounts_raw:
            if not isinstance(entry, Mapping):
                return None, ErrorResponse(400, "INVALID_FIELD")
            for req_acc_key in ("account_id", "customer_id", "balance"):
                if req_acc_key not in entry or entry[req_acc_key] is None:
                    return None, ErrorResponse(400, "MISSING_FIELD")
            account_id = entry["account_id"]
            customer_id = entry["customer_id"]
            balance = entry["balance"]
            if not isinstance(account_id, str) or not account_id:
                return None, ErrorResponse(400, "INVALID_FIELD")
            if not isinstance(customer_id, str) or not customer_id:
                return None, ErrorResponse(400, "INVALID_FIELD")
            if isinstance(balance, bool) or not isinstance(balance, int) or balance < 0:
                return None, ErrorResponse(400, "INVALID_FIELD")
            accounts.append(AccountConfig(account_id, customer_id, balance))

        capacity = config_raw.get("hold_capacity_per_hour")
        gap_timeout = config_raw.get("gap_timeout_ms")
        if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity < 0:
            return None, ErrorResponse(400, "INVALID_FIELD")
        if isinstance(gap_timeout, bool) or not isinstance(gap_timeout, int) or gap_timeout < 0:
            return None, ErrorResponse(400, "INVALID_FIELD")

        night_start = _optional_ts(config_raw.get("night_start"))
        night_end = _optional_ts(config_raw.get("night_end"))
        if night_start is None or night_end is None:
            return None, ErrorResponse(400, "INVALID_FIELD")

        return SessionConfig(night_start, night_end, capacity, gap_timeout, accounts), None

    # -- SESSION_START ---------------------------------------------------------

    def _handle_session_start(
        self,
        state: SessionState,
        raw: Mapping[str, Any],
        config: SessionConfig,
    ) -> tuple[int, dict[str, Any]]:
        seq = raw["seq"]
        config_raw = raw["config"]

        state.config = config
        state.current_seq = seq
        state.next_seq = seq + 1
        for entry in config.accounts:
            state.accounts[entry.account_id] = AccountState(
                account_id=entry.account_id,
                customer_id=entry.customer_id,
                balance=entry.balance,
            )
            state.customer_to_account[entry.customer_id] = entry.account_id

        ruleset_raw = config_raw.get("rules")
        compiled_ok = True
        if isinstance(ruleset_raw, Mapping):
            try:
                self._install_ruleset(state, ruleset_raw)
            except (CompilationError, ValueError):
                compiled_ok = False
                # Rule Language §1.8: "After a failed SESSION_START the night exists
                # with its config and accounts but no rules: every event that reaches
                # the rule engine gets the ruleset's default."
                default_raw = ruleset_raw.get("default")
                if isinstance(default_raw, Mapping):
                    d_dec = default_raw.get("decision", "APPROVE")
                    d_rsn = default_raw.get("reason", "NONE")
                else:
                    d_dec, d_rsn = "APPROVE", "NONE"
                if d_dec not in ("APPROVE", "HOLD", "DECLINE"):
                    d_dec = "APPROVE"
                if not isinstance(d_rsn, str):
                    d_rsn = "NONE"
                state.ruleset = Ruleset(
                    version=str(ruleset_raw.get("version") or ""),
                    default_decision=d_dec,
                    default_reason=d_rsn,
                    rules=[],
                )
                state.compiled_rules = []
                state.live_keywords = set()
                state.fact_keywords = []
        else:
            compiled_ok = False

        # The night starts with this event in its history (Rule Language §1.6).
        self._record(state, raw, parse_ts(raw["ts"]))

        if not compiled_ok:
            # 422 takes its seq's turn (Rule Language §1.8).
            state.responses[seq] = (422, {"error": "COMPILATION_FAILED"})
            state.payloads[seq] = raw
            state.cond.notify_all()
            return 422, {"error": "COMPILATION_FAILED"}

        response = ACK_RESPONSE
        state.responses[seq] = (200, response.to_body())
        state.payloads[seq] = raw
        state.cond.notify_all()
        return 200, response.to_body()

    # -- RULES_UPDATE ----------------------------------------------------------

    def _handle_rules_update(
        self, state: SessionState, raw: Mapping[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        event_ts = parse_ts(raw["ts"])
        seq = raw["seq"]
        try:
            self._install_ruleset(state, raw["rules"])
        except (CompilationError, ValueError):
            # Rule Language §1.8: previous ruleset stays in force, event takes its turn.
            state.responses[seq] = (422, {"error": "COMPILATION_FAILED"})
            state.payloads[seq] = raw
            return 422, {"error": "COMPILATION_FAILED"}

        response = ACK_RESPONSE
        self._record(state, raw, event_ts)
        state.responses[seq] = (200, response.to_body())
        state.payloads[seq] = raw
        return 200, response.to_body()

    def _install_ruleset(self, state: SessionState, ruleset_raw: Mapping[str, Any]) -> None:
        """Compile a ruleset and make it the one in force."""
        rules = ruleset_raw.get("rules")
        if not isinstance(rules, list):
            raise CompilationError("rules must be a list")

        parsed: list[Rule] = []
        for entry in rules:
            if not isinstance(entry, Mapping):
                raise CompilationError("rule must be an object")
            rule_id = entry.get("id")
            priority = entry.get("priority")
            enabled = entry.get("enabled")
            text = entry.get("text")
            if not isinstance(rule_id, str) or not rule_id:
                raise CompilationError("rule id must be a string")
            if isinstance(priority, bool) or not isinstance(priority, int):
                raise CompilationError("rule priority must be an integer")
            if not isinstance(enabled, bool):
                raise CompilationError("rule enabled must be a boolean")
            if not isinstance(text, str):
                raise CompilationError("rule text must be a string")
            parsed.append(Rule(rule_id, priority, enabled, text))

        default = ruleset_raw.get("default") or {}
        if not isinstance(default, Mapping):
            raise CompilationError("default must be an object")
        default_decision = default.get("decision", "APPROVE")
        default_reason = default.get("reason", "NONE")
        if default_decision not in ("APPROVE", "HOLD", "DECLINE"):
            raise CompilationError("bad default decision")
        if not isinstance(default_reason, str):
            raise CompilationError("bad default reason")

        ruleset = Ruleset(
            version=str(ruleset_raw.get("version") or ""),
            default_decision=default_decision,
            default_reason=default_reason,
            rules=parsed,
        )

        compiled, keywords, _reported, ordered = self._compiler.compile_ruleset(ruleset)

        # Only now, once everything compiled, does the new ruleset go in force.
        state.ruleset = ruleset
        state.compiled_rules = compiled
        state.live_keywords = keywords
        state.fact_keywords = ordered
        state.rules_version = ruleset.version

    # -- every other event -----------------------------------------------------

    def _handle_event(
        self, state: SessionState, raw: Mapping[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        event_type = raw["type"]
        seq = raw["seq"]

        if event_type == "RULES_UPDATE":
            return self._handle_rules_update(state, raw)

        if event_type == "SESSION_END":
            self._record(state, raw, parse_ts(raw["ts"]))
            body = ACK_RESPONSE.to_body()
            state.responses[seq] = (200, body)
            state.payloads[seq] = raw
            return 200, body

        if event_type == "ANALYST_VERDICT":
            return self._handle_analyst_verdict(state, raw)

        event_ts = parse_ts(raw["ts"])

        if event_type in MONEY_OUT_TYPES:
            body = self._decide_money_out(state, raw, event_ts)
        elif event_type in MONEY_IN_TYPES:
            body = self._decide_money_in(state, raw, event_ts)
        else:
            body = self._decide_non_money(state, raw, event_ts)

        state.responses[seq] = (200, body)
        state.payloads[seq] = raw
        return 200, body

    # -- the pipeline ----------------------------------------------------------

    def _decide_non_money(
        self, state: SessionState, raw: Mapping[str, Any], event_ts: dt.datetime
    ) -> dict[str, Any]:
        """A non-money event: the plain ACK, and it joins the history."""
        self._record(state, raw, event_ts)
        return ACK_RESPONSE.to_body()

    def _decide_money_in(
        self, state: SessionState, raw: Mapping[str, Any], event_ts: dt.datetime
    ) -> dict[str, Any]:
        """Step 1: money coming in is always credited, even into a frozen account."""
        account = state.accounts[raw["account_id"]]
        amount = raw["amount"]

        account.balance += amount
        self._record(state, raw, event_ts)

        return Response(
            decision="APPROVE",
            reason_codes=["NONE"],
            matched_rules=[],
            actions=[],
            balance_after=account.available,
            explanation=f"Credited {amount} Taka into {account.account_id}.",
        ).to_body()

    def _decide_money_out(
        self, state: SessionState, raw: Mapping[str, Any], event_ts: dt.datetime
    ) -> dict[str, Any]:
        """Steps 2-7 for a money-out event."""
        account = state.accounts[raw["account_id"]]
        amount = raw["amount"]

        # Step 2: a frozen account is declined.
        if account.frozen:
            body = Response(
                decision="DECLINE",
                reason_codes=["ACCOUNT_FROZEN"],
                matched_rules=[],
                actions=[],
                balance_after=account.available,
                explanation=f"{account.account_id} is frozen.",
            ).to_body()
            self._record(state, raw, event_ts)
            return body

        # Step 3: not enough funds.
        if account.available < amount:
            body = Response(
                decision="DECLINE",
                reason_codes=["INSUFFICIENT_FUNDS"],
                matched_rules=[],
                actions=[],
                balance_after=account.available,
                explanation=(
                    f"Available balance {account.available} is below the amount {amount}."
                ),
            ).to_body()
            self._record(state, raw, event_ts)
            return body

        # Step 4: the rule engine.
        facts = compute_facts(raw, event_ts, state, state.live_keywords)
        context = FactContext(facts)

        decision: Optional[str] = None
        reason_codes: list[str] = []
        matched_rules: list[str] = []
        freeze_requested = False
        explanation_parts: list[str] = []

        for rule in state.compiled_rules:
            if not evaluate(rule.when, context):
                continue

            matched_rules.append(rule.id)
            if rule.then_reason and rule.then_reason != "NONE":
                if rule.then_reason not in reason_codes:
                    reason_codes.append(rule.then_reason)
            explanation_parts.append(
                f"{rule.then_decision} by {rule.id} ({rule.then_reason})"
            )

            if decision is None or _DECISION_SEVERITY[rule.then_decision] > _DECISION_SEVERITY[decision]:
                decision = rule.then_decision

            if rule.then_decision == "DECLINE" and rule.then_freeze:
                freeze_requested = True

            if rule.stop:
                break

        if not matched_rules:
            if state.ruleset is not None:
                decision = state.ruleset.default_decision
                reason_codes = [state.ruleset.default_reason]
            else:
                decision = "APPROVE"
                reason_codes = ["NONE"]
        elif decision is None:
            decision = "APPROVE"

        if not reason_codes:
            reason_codes = ["NONE"]

        # Step 5: hold capacity.
        dhaka_ts = event_ts.astimezone(DHAKA_TZ)
        hour_key = (dhaka_ts.date(), dhaka_ts.hour)
        if decision == "HOLD":
            capacity = state.config.hold_capacity_per_hour if state.config else 0
            if not state.take_hold_capacity(hour_key, capacity):
                decision = "APPROVE"
                reason_codes = ["HOLD_CAPACITY_EXCEEDED"]

        # Step 6: freeze (Problem Statement §10.2, step 6).
        if decision == "DECLINE" and freeze_requested:
            actions: list[dict[str, Any]] = [
                {"type": "FREEZE", "account_id": account.account_id}
            ]
            account.frozen = True
        else:
            actions = []

        # Step 7: apply and store.
        if decision == "APPROVE":
            account.balance -= amount
        elif decision == "HOLD":
            account.reserved += amount
            counterparty = raw.get("counterparty") or {}
            payee = counterparty.get("account_id")
            state.holds[raw["seq"]] = Hold(
                ref_seq=raw["seq"],
                account_id=account.account_id,
                amount=amount,
                hour=dhaka_ts.hour,
                rail=raw.get("rail"),
                counterparty_account_id=payee if isinstance(payee, str) else None,
            )

        if raw.get("rail") == "INTERNAL" and decision == "APPROVE":
            counterparty = raw.get("counterparty") or {}
            payee = counterparty.get("account_id")
            if isinstance(payee, str) and payee in state.accounts:
                state.accounts[payee].balance += amount

        # Problem Statement §8.2: balance_after is always the available balance.
        balance_after = account.available

        self._record(state, raw, event_ts)

        explanation = self._explain(
            decision, reason_codes, matched_rules, facts, explanation_parts,
            state.fact_keywords, account, amount,
        )

        return Response(
            decision=decision,
            reason_codes=reason_codes,
            matched_rules=matched_rules,
            actions=actions,
            balance_after=balance_after,
            facts={
                keyword: facts.get(keyword) for keyword in state.fact_keywords
            },
            explanation=explanation,
        ).to_body()

    def _explain(
        self,
        decision: str,
        reason_codes: list[str],
        matched_rules: list[str],
        facts: Mapping[str, Any],
        parts: list[str],
        reported: list[str],
        account: AccountState,
        amount: int,
    ) -> str:
        """A human-readable explanation of the decision (not scored)."""
        if parts:
            head = "; ".join(parts)
        else:
            head = f"{decision} by default"
        if not reported:
            return f"{head}."
        rendered = ", ".join(
            f"{keyword}={_render_fact(facts.get(keyword))}"
            for keyword in reported
        )
        return f"{head}; facts: {rendered}."

    # -- analyst verdicts ------------------------------------------------------

    def _handle_analyst_verdict(
        self, state: SessionState, raw: Mapping[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        """Apply an analyst verdict to an earlier event (Problem Statement §10.4)."""
        seq = raw["seq"]
        ref_seq = raw.get("ref_seq")
        verdict = raw.get("verdict")

        if isinstance(ref_seq, int) and not isinstance(ref_seq, bool):
            hold = state.holds.get(ref_seq)
            if hold is not None and not hold.resolved:
                account = state.accounts.get(hold.account_id)
                if account is not None:
                    account.reserved -= hold.amount
                    if verdict == "LEGIT":
                        account.balance -= hold.amount
                        if hold.rail == "INTERNAL" and hold.counterparty_account_id:
                            receiver = state.accounts.get(hold.counterparty_account_id)
                            if receiver is not None:
                                receiver.balance += hold.amount
                    hold.resolved = True

            # Problem Statement §10.4: "A FRAUD verdict on a TRANSFER also tells
            # you that its payee (counterparty.account_id) is a fraudster,
            # whatever you decided about that transfer. From then on,
            # counterparty.confirmed_fraud is true for every transfer to that payee."
            if verdict == "FRAUD":
                event = state.payloads.get(ref_seq)
                if isinstance(event, Mapping) and event.get("type") == "TRANSFER":
                    counterparty = event.get("counterparty") or {}
                    payee = counterparty.get("account_id")
                    if isinstance(payee, str) and payee:
                        state.confirmed_fraud_payees.add(payee)

        event_ts = parse_ts(raw["ts"])
        self._record(state, raw, event_ts)
        body = ACK_RESPONSE.to_body()
        state.responses[seq] = (200, body)
        state.payloads[seq] = raw
        return 200, body

    # -- history ---------------------------------------------------------------

    def _record(
        self, state: SessionState, raw: Mapping[str, Any], event_ts: dt.datetime
    ) -> None:
        """Add an event to the night's history (Rule Language §1.6)."""
        state.add_history(
            HistoryEntry(
                seq=raw["seq"],
                ts=event_ts,
                type=raw["type"],
                raw=raw,
            )
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

#: The fields each event type requires (Problem Statement §7.3).
_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "ANALYST_VERDICT": ("ref_seq", "verdict"),
    "BENEFICIARY_ADD": ("customer", "beneficiary"),
    "BILL_PAY": ("customer", "account_id", "amount", "biller_category"),
    "CARD_TXN": ("customer", "account_id", "amount", "card_id", "merchant", "entry_mode"),
    "DEVICE_CHANGE": ("customer", "old_device_id", "new_device_id"),
    "LOGIN": ("customer", "device_id", "geo", "success"),
    "MFS_CASHOUT": ("customer", "account_id", "amount", "agent_id", "geo"),
    "PASSWORD_RESET": ("customer", "device_id", "method"),
    "REMITTANCE_IN": ("customer", "account_id", "amount", "source_country"),
    "RULES_UPDATE": ("rules",),
    "SALARY_CREDIT": ("customer", "account_id", "amount", "source"),
    "SESSION_START": ("config",),
    "SIM_SWAP": ("customer",),
    "TRANSFER": (
        "customer", "account_id", "amount", "rail", "device_id", "geo", "counterparty",
    ),
}

#: Required non-empty string fields per event type.
_STRING_FIELDS: dict[str, tuple[str, ...]] = {
    "BILL_PAY": ("account_id", "biller_category"),
    "CARD_TXN": ("account_id", "card_id"),
    "DEVICE_CHANGE": ("old_device_id", "new_device_id"),
    "LOGIN": ("device_id", "geo"),
    "MFS_CASHOUT": ("account_id", "agent_id", "geo"),
    "PASSWORD_RESET": ("device_id", "method"),
    "REMITTANCE_IN": ("account_id", "source_country"),
    "SALARY_CREDIT": ("account_id", "source"),
    "TRANSFER": ("account_id", "device_id", "geo"),
}


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_NESTED_FIELDS: dict[str, tuple[str, ...]] = {
    "customer": (
        "id", "segment", "age_band", "account_age_days",
        "last_active_days", "avg_monthly_out", "home_geo",
    ),
    "counterparty": ("account_id", "bank", "name", "first_seen"),
    "beneficiary": ("account_id", "bank", "name"),
    "merchant": ("id", "category", "country"),
}


def _strict_equal(a: Any, b: Any) -> bool:
    """JSON-typed structural equality where booleans never equal integers."""
    if type(a) is not type(b):
        return False
    if isinstance(a, Mapping):
        if a.keys() != b.keys():
            return False
        return all(_strict_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_strict_equal(x, y) for x, y in zip(a, b))
    return a == b


def _same_payload(
    stored: Optional[Mapping[str, Any]], incoming: Mapping[str, Any]
) -> bool:
    """Is this the same event we already answered?

    Compares the envelope (excluding `received_at`) and all documented fields
    for the event's type, including optional `memo` when applicable, ignoring
    undocumented extra fields at both top level and inside nested blocks
    (Problem Statement §7.2).
    """
    if stored is None:
        return False
    return _strict_equal(_comparable(stored), _comparable(incoming))


def _comparable(raw: Mapping[str, Any]) -> dict[str, Any]:
    """The documented part of an event that identifies it."""
    event_type = raw.get("type")
    keys = ["session_id", "seq", "type", "ts"]
    keys.extend(_REQUIRED_FIELDS.get(event_type, ()))
    if event_type in ("TRANSFER", "MFS_CASHOUT"):
        keys.append("memo")
    result: dict[str, Any] = {}
    for key in keys:
        val = raw.get(key)
        nested = _NESTED_FIELDS.get(key)
        if nested is not None and isinstance(val, Mapping):
            result[key] = {nk: val.get(nk) for nk in nested}
        else:
            result[key] = val
    return result


def _optional_ts(value: Any) -> Optional[dt.datetime]:
    if value is None:
        return None
    try:
        return parse_ts(value)
    except (ValueError, TypeError):
        return None


def _monotonic() -> float:
    return time.monotonic()


def _render_fact(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return str(value)
