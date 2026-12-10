"""Compute the facts a rule may read (Rule Language §1.5 and §1.6).

Two families of fact:

* **Built-in facts** - `account.balance`, `txn.hour`, `txn.geo_is_home`,
  `txn.amount_pct_of_monthly_avg` and the `counterparty.*` family. Each one is
  defined for a particular kind of event and is missing elsewhere.
* **Features** - `f.<name>`, computed from the night's history over a window
  whose two ends are both included: a past event counts when its `ts` lies in
  `[t - W, t]`, where `t` is the current event's `ts`.

Only the keywords the live ruleset reads are computed; the response's `facts`
object carries exactly those (Problem Statement §8.2).
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Mapping, Optional

from .keywords import FEATURES, Feature
from .models import DHAKA_TZ
from .state import HistoryEntry, SessionState

#: The four outgoing payment kinds the desk always names together.
_OUT_TYPES = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})

#: The money-out event types.
_MONEY_OUT_TYPES = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})


def _raw_amount(raw: Mapping[str, Any]) -> Optional[int]:
    value = raw.get("amount")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _raw_customer(raw: Mapping[str, Any]) -> Mapping[str, Any]:
    customer = raw.get("customer")
    return customer if isinstance(customer, Mapping) else {}


def _raw_counterparty(raw: Mapping[str, Any]) -> Mapping[str, Any]:
    counterparty = raw.get("counterparty")
    return counterparty if isinstance(counterparty, Mapping) else {}


def _in_window(entry: HistoryEntry, now: dt.datetime, minutes: Optional[int]) -> bool:
    """Both ends of the window are included (Rule Language §1.6, item 4).

    When ``minutes`` is None (unbounded ``latest`` features), any earlier
    event with ``entry.ts <= now`` qualifies.
    """
    delta = (now - entry.ts).total_seconds()
    if minutes is None:
        return delta >= -1e-9
    return -1e-9 <= delta <= minutes * 60 + 1e-9


# ---------------------------------------------------------------------------
# Features
# ---------------------------------------------------------------------------


def compute_feature(
    feature: Feature,
    event: Mapping[str, Any],
    event_ts: dt.datetime,
    history: list[HistoryEntry],
) -> Any:
    """Compute one feature for one event.

    Returns the feature's value, or `None` when it is missing.
    """
    # The key the past event must share with the current event.
    current_key = _feature_key(feature, event)
    if current_key is None:
        # "If the current event has no value there, the feature is missing."
        return None

    amount = _raw_amount(event)

    current_seq = event.get("seq")
    if not isinstance(current_seq, int) or isinstance(current_seq, bool):
        current_seq = None

    if feature.kind == "mins_since":
        return _mins_since(feature, current_key, event_ts, history, current_seq)

    candidates = _candidates(feature, current_key, event_ts, history, current_seq)
    if feature.includes_current and _current_qualifies(feature, event, amount):
        candidates = list(candidates) + [(event_ts, current_seq or 0, event)]

    if feature.kind == "count":
        return len(candidates)
    if feature.kind == "distinct":
        distinct_vals = set()
        for _, _, raw in candidates:
            dv = _distinct_value(feature, raw)
            if dv is not None:
                distinct_vals.add(dv)
        return len(distinct_vals)
    if feature.kind == "sum":
        total = 0
        for _, _, raw in candidates:
            value = _raw_amount(raw)
            if value is not None:
                total += value
        return total
    if feature.kind == "max":
        values = [v for v in (_raw_amount(raw) for _, _, raw in candidates) if v is not None]
        return max(values) if values else None
    if feature.kind == "latest":
        if not candidates:
            return None
        latest = max(candidates, key=lambda triple: (triple[0], triple[1]))
        value = latest[2].get(feature.value_key or "")
        return value if isinstance(value, str) else None
    return None


def _feature_key(feature: Feature, event: Mapping[str, Any]) -> Any:
    """The value the current event has at the feature's key."""
    if feature.key == "account_id":
        value = event.get("account_id")
    elif feature.key == "customer_id":
        value = _raw_customer(event).get("id")
    elif feature.key == "card_id":
        value = event.get("card_id")
    elif feature.key == "device_id":
        value = event.get("device_id")
    elif feature.key == "counterparty_account_id":
        value = _raw_counterparty(event).get("account_id")
    else:
        value = None
    return value if isinstance(value, str) else None


def _entry_key(entry: HistoryEntry, feature: Feature) -> Any:
    return entry.key(feature.key)


def _candidates(
    feature: Feature,
    current_key: Any,
    event_ts: dt.datetime,
    history: list[HistoryEntry],
    current_seq: Optional[int] = None,
) -> list[tuple[dt.datetime, int, Mapping[str, Any]]]:
    """The earlier events that qualify for the feature."""
    found: list[tuple[dt.datetime, int, Mapping[str, Any]]] = []
    for entry in history:
        if current_seq is not None and entry.seq >= current_seq:
            continue
        if entry.type not in feature.event_types:
            continue
        if _entry_key(entry, feature) != current_key:
            continue
        if not _in_window(entry, event_ts, feature.window):
            continue
        amount = _raw_amount(entry.raw)
        if feature.amount_min is not None and (amount is None or amount < feature.amount_min):
            continue
        if feature.amount_max is not None and (amount is None or amount > feature.amount_max):
            continue
        if feature.predicate is not None and not feature.predicate(entry.raw):
            continue
        found.append((entry.ts, entry.seq, entry.raw))
    return found


def _current_qualifies(feature: Feature, event: Mapping[str, Any], amount: Optional[int]) -> bool:
    """Does the current event itself count for this feature?"""
    if event.get("type") not in feature.event_types:
        return False
    if feature.amount_min is not None and (amount is None or amount < feature.amount_min):
        return False
    if feature.amount_max is not None and (amount is None or amount > feature.amount_max):
        return False
    if feature.predicate is not None and not feature.predicate(event):
        return False
    return True


def _distinct_value(feature: Feature, raw: Mapping[str, Any]) -> Any:
    """The value a distinct count is taken over, or None if missing."""
    if feature.value_key == "agent_id":
        value = raw.get("agent_id")
    elif feature.value_key == "account_id":
        value = raw.get("account_id")
    elif feature.value_key == "customer_id":
        value = _raw_customer(raw).get("id")
    elif feature.value_key == "device_id":
        value = raw.get("device_id")
    else:
        value = None
    if value is None:
        return None
    # "Values of different types differ" - keep the type in the key.
    return (type(value).__name__, value)


def _mins_since(
    feature: Feature,
    current_key: Any,
    event_ts: dt.datetime,
    history: list[HistoryEntry],
    current_seq: Optional[int] = None,
) -> Optional[int]:
    """Whole minutes, rounded down, since the latest qualifying earlier event."""
    best: Optional[dt.datetime] = None
    for entry in history:
        if current_seq is not None and entry.seq >= current_seq:
            continue
        if entry.ts > event_ts:
            continue
        if entry.type not in feature.event_types:
            continue
        if _entry_key(entry, feature) != current_key:
            continue
        if feature.predicate is not None and not feature.predicate(entry.raw):
            continue
        if best is None or entry.ts > best:
            best = entry.ts
    if best is None:
        return None
    return int((event_ts - best).total_seconds() // 60)


# ---------------------------------------------------------------------------
# Built-in facts
# ---------------------------------------------------------------------------


def compute_builtin_fact(
    keyword: str,
    event: Mapping[str, Any],
    event_ts: dt.datetime,
    state: SessionState,
) -> Any:
    """Compute one built-in fact, or `None` when it is missing for this event."""
    event_type = event.get("type")

    if keyword == "account.balance":
        if event_type not in _MONEY_OUT_TYPES:
            return None
        account = state.account_for(event.get("account_id") or "")
        return account.available if account else None

    if keyword == "txn.hour":
        if event_type not in _MONEY_OUT_TYPES:
            return None
        return event_ts.astimezone(DHAKA_TZ).hour

    if keyword == "txn.geo_is_home":
        if event_type not in _MONEY_OUT_TYPES:
            return None
        geo = event.get("geo")
        if not isinstance(geo, str):
            return None
        home_geo = _raw_customer(event).get("home_geo")
        if not isinstance(home_geo, str):
            return None
        return geo == home_geo

    if keyword == "txn.amount_pct_of_monthly_avg":
        if event_type not in _MONEY_OUT_TYPES:
            return None
        amount = _raw_amount(event)
        if amount is None:
            return None
        average = _raw_customer(event).get("avg_monthly_out")
        if not isinstance(average, int) or isinstance(average, bool):
            average = 0
        return (amount * 100) // max(1, average)

    if keyword == "counterparty.is_new":
        if event_type != "TRANSFER":
            return None
        counterparty = _raw_counterparty(event)
        if "first_seen" not in counterparty:
            return None
        return counterparty.get("first_seen") is None

    if keyword == "counterparty.first_seen_days":
        if event_type != "TRANSFER":
            return None
        first_seen = _raw_counterparty(event).get("first_seen")
        if not isinstance(first_seen, str):
            return None
        return _days_since_dhaka(first_seen, event_ts)

    if keyword == "counterparty.confirmed_fraud":
        if event_type != "TRANSFER":
            return None
        payee = _raw_counterparty(event).get("account_id")
        if not isinstance(payee, str):
            return False
        return payee in state.confirmed_fraud_payees

    if keyword == "counterparty.mins_since_beneficiary_add":
        if event_type != "TRANSFER":
            return None
        payee = _raw_counterparty(event).get("account_id")
        if not isinstance(payee, str):
            return None
        customer_id = _raw_customer(event).get("id")
        if not isinstance(customer_id, str):
            return None
        current_seq = event.get("seq")
        if not isinstance(current_seq, int) or isinstance(current_seq, bool):
            current_seq = None
        best: Optional[dt.datetime] = None
        for entry in state.history:
            if current_seq is not None and entry.seq >= current_seq:
                continue
            if entry.ts > event_ts:
                continue
            if entry.type != "BENEFICIARY_ADD":
                continue
            if _raw_customer(entry.raw).get("id") != customer_id:
                continue
            added = entry.raw.get("beneficiary")
            if not isinstance(added, Mapping):
                continue
            if added.get("account_id") != payee:
                continue
            if best is None or entry.ts > best:
                best = entry.ts
        if best is None:
            return None
        return int((event_ts - best).total_seconds() // 60)

    return None


def _days_since_dhaka(first_seen: str, event_ts: dt.datetime) -> Optional[int]:
    """How many days ago, counted on a calendar in Dhaka."""
    try:
        seen = dt.date.fromisoformat(first_seen)
    except ValueError:
        return None
    today = event_ts.astimezone(DHAKA_TZ).date()
    return (today - seen).days


# ---------------------------------------------------------------------------
# The fact set for one event
# ---------------------------------------------------------------------------


def compute_facts(
    event: Mapping[str, Any],
    event_ts: dt.datetime,
    state: SessionState,
    keywords: set[str],
) -> dict[str, Any]:
    """Compute every keyword the live ruleset reads, for this event.

    The returned mapping holds one entry per keyword, with `None` for a missing
    value. Only the keywords the live ruleset reads are computed.
    """
    history = state.sorted_history()
    values: dict[str, Any] = {}

    for keyword in sorted(keywords):
        feature = FEATURES.get(keyword)
        if feature is not None:
            values[keyword] = compute_feature(feature, event, event_ts, history)
            continue
        if keyword.startswith("event."):
            values[keyword] = _read_event_field(event, keyword)
            continue
        values[keyword] = compute_builtin_fact(keyword, event, event_ts, state)

    return values


def _read_event_field(event: Mapping[str, Any], path: str) -> Any:
    """Read a dotted path off the current event.

    A path that is absent, or whose value is null, is missing. An empty string
    is present (Rule Language §1.5).
    """
    current: Any = event
    for part in path.split(".")[1:]:
        if not isinstance(current, Mapping) or part not in current:
            return None
        current = current[part]
    return current
