"""Core dataclasses for events, rules, facts and responses.

Everything here is plain data: the engine mutates state, this module describes it.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

# ---------------------------------------------------------------------------
# Vocabularies
# ---------------------------------------------------------------------------

DECISIONS = ("APPROVE", "HOLD", "DECLINE", "ACK")

FRAUD_REASONS = (
    "ACCOUNT_TAKEOVER",
    "MULE_ACTIVITY",
    "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING",
    "DORMANT_REACTIVATION",
    "NONE",
)

SYSTEM_REASONS = ("ACCOUNT_FROZEN", "INSUFFICIENT_FUNDS", "HOLD_CAPACITY_EXCEEDED")

RAILS = ("NPSB", "BEFTN", "RTGS", "INTERNAL")
ENTRY_MODES = ("ONLINE", "POS")
VERDICTS = ("FRAUD", "LEGIT")
SEGMENTS = ("STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL")
AGE_BANDS = ("18-25", "26-35", "36-45", "46-59", "60+")

#: Event types the grader may send (Problem Statement §7.3).
EVENT_TYPES = (
    "ANALYST_VERDICT",
    "BENEFICIARY_ADD",
    "BILL_PAY",
    "CARD_TXN",
    "DEVICE_CHANGE",
    "LOGIN",
    "MFS_CASHOUT",
    "PASSWORD_RESET",
    "REMITTANCE_IN",
    "RULES_UPDATE",
    "SALARY_CREDIT",
    "SESSION_END",
    "SESSION_START",
    "SIM_SWAP",
    "TRANSFER",
)

#: Money coming in — always credited, never rules (Problem Statement §10.1).
MONEY_IN_TYPES = frozenset({"SALARY_CREDIT", "REMITTANCE_IN"})

#: Money-out event types — every other type that carries an amount.
MONEY_OUT_TYPES = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})

#: The four kinds of outgoing payment, always named together in rule texts.
OUTGOING_KINDS = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")


# ---------------------------------------------------------------------------
# Time
# ---------------------------------------------------------------------------

DHAKA_TZ = dt.timezone(dt.timedelta(hours=6))


_TS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


def parse_ts(value: Any) -> dt.datetime:
    """Parse a `YYYY-MM-DDTHH:MM:SS+06:00` timestamp into an aware datetime.

    Raises ValueError for anything malformed (including date-only or naive
    timestamps); the caller turns that into an INVALID_FIELD error response.
    """
    if not isinstance(value, str):
        raise ValueError("timestamp must be a string")
    text = value.strip()
    if not _TS_RE.match(text):
        raise ValueError("timestamp must include date, time and timezone offset")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return parsed


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Rule:
    """One rule as delivered by the grader (Problem Statement §9)."""

    id: str
    priority: int
    enabled: bool
    text: str


@dataclass(frozen=True)
class Ruleset:
    """A complete ruleset: the JSON envelope plus its compiled rules."""

    version: str
    default_decision: str
    default_reason: str
    rules: Sequence[Rule]

    def ordered(self) -> list[Rule]:
        """Enabled rules in evaluation order: priority ascending, ties by id.

        Rule Language §1.2: "Lower is evaluated first. Ties are broken by id in
        ascending code-point order."
        """
        return sorted(
            (rule for rule in self.rules if rule.enabled),
            key=lambda rule: (rule.priority, rule.id),
        )


@dataclass(frozen=True)
class CompiledRule:
    """A rule translated from English into the exact rule language (§1.1)."""

    id: str
    priority: int
    enabled: bool
    when: Mapping[str, Any]
    then_decision: str
    then_reason: str
    then_freeze: bool
    stop: bool


# ---------------------------------------------------------------------------
# Events and responses
# ---------------------------------------------------------------------------


@dataclass
class Event:
    """One delivered event, with its envelope parsed."""

    session_id: str
    seq: int
    type: str
    ts: dt.datetime
    received_at: Optional[dt.datetime]
    raw: Mapping[str, Any]

    @property
    def customer_id(self) -> Optional[str]:
        customer = self.raw.get("customer")
        if isinstance(customer, Mapping):
            value = customer.get("id")
            return value if isinstance(value, str) else None
        return None

    @property
    def account_id(self) -> Optional[str]:
        value = self.raw.get("account_id")
        return value if isinstance(value, str) else None

    @property
    def amount(self) -> Optional[int]:
        value = self.raw.get("amount")
        return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass
class Response:
    """One HTTP 200 response body (Problem Statement §8)."""

    decision: str
    reason_codes: list[str]
    matched_rules: list[str]
    actions: list[dict[str, Any]]
    balance_after: Optional[int] = None
    facts: Optional[dict[str, Any]] = None
    explanation: Optional[str] = None

    def to_body(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "decision": self.decision,
            "reason_codes": list(self.reason_codes),
            "matched_rules": list(self.matched_rules),
            "actions": [dict(action) for action in self.actions],
        }
        if self.balance_after is not None:
            body["balance_after"] = self.balance_after
        if self.facts is not None:
            body["facts"] = dict(self.facts)
        if self.explanation is not None:
            body["explanation"] = self.explanation
        return body


@dataclass(frozen=True)
class ErrorResponse:
    """A non-200 response body (Problem Statement §8.4)."""

    status: int
    code: str

    def to_body(self) -> dict[str, str]:
        return {"error": self.code}


# ---------------------------------------------------------------------------
# Session configuration
# ---------------------------------------------------------------------------


@dataclass
class AccountConfig:
    account_id: str
    customer_id: str
    balance: int


@dataclass
class SessionConfig:
    night_start: Optional[dt.datetime]
    night_end: Optional[dt.datetime]
    hold_capacity_per_hour: int
    gap_timeout_ms: int
    accounts: list[AccountConfig]
