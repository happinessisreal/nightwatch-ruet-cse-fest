"""Shared fixtures for the Night Watch tests."""

from __future__ import annotations

import copy
import json
import pathlib
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent
NIGHT_0 = ROOT / "problem_set" / "Night_Watch_Night_0.json"

CUSTOMER = {
    "id": "C-113",
    "segment": "SALARIED",
    "age_band": "26-35",
    "account_age_days": 1460,
    "last_active_days": 1,
    "avg_monthly_out": 30000,
    "home_geo": "Rajshahi",
}

#: The ruleset of SESSION_START in Night 0, rule R-ATO-02 in its first wording.
RULE_R1 = {
    "id": "R-ATO-02",
    "priority": 10,
    "enabled": True,
    "text": (
        "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a "
        "payee they have never paid before, and on top of both of those either the amount is "
        "50000 Taka or more or the account has already sent 1 or more outgoing payments "
        "(transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before "
        "this one, then decline it as an account takeover, freeze the account, and don't check "
        "any further rules."
    ),
}

#: The ruleset of RULES_UPDATE in Night 0: R-ATO-02 reworded, plus R-ATO-03.
RULE_R2 = {
    "id": "R-ATO-02",
    "priority": 10,
    "enabled": True,
    "text": (
        "Decline it as an account takeover and freeze the account when three things come "
        "together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer "
        "to a payee this customer has never paid before, and either the amount is at least "
        "50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS "
        "cash-out, card payment or bill payment) in the 10 minutes before this one. Once that "
        "matches, don't check any further rules."
    ),
}

RULE_R3 = {
    "id": "R-ATO-03",
    "priority": 20,
    "enabled": True,
    "text": (
        "If the customer has failed to log in 2 or more times in the 45 minutes before this "
        "event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as "
        "an account takeover, and keep checking the rest."
    ),
}

RULESET_R1 = {
    "version": "R-1",
    "default": {"decision": "APPROVE", "reason": "NONE"},
    "rules": [copy.deepcopy(RULE_R1)],
}

RULESET_R2 = {
    "version": "R-2",
    "default": {"decision": "APPROVE", "reason": "NONE"},
    "rules": [copy.deepcopy(RULE_R2), copy.deepcopy(RULE_R3)],
}

CONFIG = {
    "night_start": "2026-12-10T22:30:00+06:00",
    "night_end": "2026-12-11T04:00:00+06:00",
    "hold_capacity_per_hour": 5,
    "gap_timeout_ms": 1500,
    "accounts": [
        {"account_id": "A-113", "customer_id": "C-113", "balance": 80000},
    ],
    "rules": copy.deepcopy(RULESET_R1),
}


def session_start(seq: int = 1, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """A SESSION_START event."""
    return {
        "session_id": "S-001",
        "seq": seq,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:30:00+06:00",
        "received_at": "2026-12-10T22:30:00+06:00",
        "config": copy.deepcopy(config if config is not None else CONFIG),
    }


def login(seq: int, ts: str, success: bool = False, device: str = "D-ff02") -> dict[str, Any]:
    """A LOGIN event."""
    return {
        "session_id": "S-001",
        "seq": seq,
        "type": "LOGIN",
        "ts": ts,
        "received_at": ts,
        "customer": copy.deepcopy(CUSTOMER),
        "device_id": device,
        "geo": "Dhaka",
        "success": success,
    }


def sim_swap(seq: int, ts: str) -> dict[str, Any]:
    """A SIM_SWAP event."""
    return {
        "session_id": "S-001",
        "seq": seq,
        "type": "SIM_SWAP",
        "ts": ts,
        "received_at": ts,
        "customer": copy.deepcopy(CUSTOMER),
    }


def transfer(
    seq: int,
    ts: str,
    amount: int = 15000,
    first_seen: str | None = None,
    payee: str = "X-771",
    rail: str = "NPSB",
) -> dict[str, Any]:
    """A TRANSFER event."""
    return {
        "session_id": "S-001",
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": copy.deepcopy(CUSTOMER),
        "account_id": "A-113",
        "amount": amount,
        "rail": rail,
        "device_id": "D-ff02",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": payee,
            "bank": "Eastern Bank",
            "name": "Rakib Traders",
            "first_seen": first_seen,
        },
        "memo": "invest bonus",
    }


def session_end(seq: int, ts: str) -> dict[str, Any]:
    """A SESSION_END event."""
    return {
        "session_id": "S-001",
        "seq": seq,
        "type": "SESSION_END",
        "ts": ts,
        "received_at": ts,
    }


def rules_update(seq: int, ts: str, ruleset: dict[str, Any]) -> dict[str, Any]:
    """A RULES_UPDATE event."""
    return {
        "session_id": "S-001",
        "seq": seq,
        "type": "RULES_UPDATE",
        "ts": ts,
        "received_at": ts,
        "rules": copy.deepcopy(ruleset),
    }


def analyst_verdict(seq: int, ts: str, ref_seq: int, verdict: str) -> dict[str, Any]:
    """An ANALYST_VERDICT event."""
    return {
        "session_id": "S-001",
        "seq": seq,
        "type": "ANALYST_VERDICT",
        "ts": ts,
        "received_at": ts,
        "ref_seq": ref_seq,
        "verdict": verdict,
    }


def salary_credit(seq: int, ts: str, amount: int = 5000) -> dict[str, Any]:
    """A SALARY_CREDIT event: money coming in."""
    return {
        "session_id": "S-001",
        "seq": seq,
        "type": "SALARY_CREDIT",
        "ts": ts,
        "received_at": ts,
        "customer": copy.deepcopy(CUSTOMER),
        "account_id": "A-113",
        "amount": amount,
        "source": "ACME LTD",
    }


def with_session(event: dict[str, Any], session_id: str) -> dict[str, Any]:
    """The same event, in another night."""
    clone = copy.deepcopy(event)
    clone["session_id"] = session_id
    return clone


def night_0() -> dict[str, Any]:
    """The Night 0 practice night, as delivered."""
    with NIGHT_0.open("r", encoding="utf-8") as handle:
        return json.load(handle)
