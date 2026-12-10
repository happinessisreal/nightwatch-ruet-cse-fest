"""The keyword table (Rule Language §2) as executable data.

Every feature is declared once, here, with the exact semantics the table gives:
which event types count, the key that must match, the window in minutes, whether
the current event counts, and the value when nothing counts.

The compiler in `nightwatch.rules` uses the *plain names* in this module to turn
an English rule text into a condition tree over these keywords.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

# ---------------------------------------------------------------------------
# Feature declarations
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Feature:
    """One `f.<name>` keyword.

    Attributes:
        name: the keyword, e.g. ``f.out_count_10m``.
        event_types: event types the feature looks at.
        key: the "same account / customer / card / device / payee" the past event
            must share with the current event.
        window: minutes before the current event, both ends included.
        includes_current: whether the current event itself counts.
        kind: how the matching past events are reduced - ``count``,
            ``distinct``, ``sum``, ``max`` or ``latest``.
        amount_min / amount_max: optional filters on ``event.amount``.
        predicate: optional extra filter callable.
        value_key: for ``latest``, which field of the past event to return.
    """

    name: str
    event_types: frozenset[str]
    key: str
    window: int
    kind: str
    includes_current: bool = False
    amount_min: Optional[int] = None
    amount_max: Optional[int] = None
    predicate: Optional[Callable[[dict[str, Any]], bool]] = None
    value_key: Optional[str] = None


def _types(*names: str) -> frozenset[str]:
    return frozenset(names)


#: The four outgoing payment kinds, always named together by the desk.
_OUT = _types("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")


FEATURES: dict[str, Feature] = {}


def _feature(feature: Feature) -> Feature:
    FEATURES[feature.name] = feature
    return feature


# -- counts -----------------------------------------------------------------

_feature(Feature("f.agents_90m", _types("MFS_CASHOUT"), "account_id", 90, "distinct",
                 includes_current=True, value_key="agent_id"))
_feature(Feature("f.bills_20m", _types("BILL_PAY"), "account_id", 20, "count"))
_feature(Feature("f.card_30m", _types("CARD_TXN"), "card_id", 30, "count"))
_feature(Feature("f.card_cnt_5m", _types("CARD_TXN"), "card_id", 5, "count"))
_feature(Feature("f.card_count_10m", _types("CARD_TXN"), "card_id", 10, "count"))
_feature(Feature("f.card_txn_15m", _types("CARD_TXN"), "card_id", 15, "count"))
_feature(Feature("f.cash_count_60m", _types("MFS_CASHOUT"), "customer_id", 60, "count"))
_feature(Feature("f.cashouts_10m", _types("MFS_CASHOUT"), "account_id", 10, "count"))
_feature(Feature("f.cp_senders_30m", _types("TRANSFER"), "counterparty_account_id", 30, "distinct",
                 includes_current=True, value_key="account_id"))
_feature(Feature("f.dev_big_60m", _types("TRANSFER", "MFS_CASHOUT"), "device_id", 60, "count",
                 amount_min=10000))
_feature(Feature("f.dev_fail_30m", _types("LOGIN"), "device_id", 30, "count",
                 predicate=lambda raw: raw.get("success") is False))
_feature(Feature("f.dev_people_60m", _types("LOGIN", "TRANSFER"), "device_id", 60, "distinct",
                 value_key="customer_id"))
_feature(Feature("f.devices_60m", _types("LOGIN"), "customer_id", 60, "distinct",
                 value_key="device_id"))
_feature(Feature("f.failed_25m", _types("LOGIN"), "customer_id", 25, "count",
                 predicate=lambda raw: raw.get("success") is False))
_feature(Feature("f.failed_logins_45m", _types("LOGIN"), "customer_id", 45, "count",
                 predicate=lambda raw: raw.get("success") is False))
_feature(Feature("f.failed_logins_60m", _types("LOGIN"), "customer_id", 60, "count",
                 predicate=lambda raw: raw.get("success") is False))
_feature(Feature("f.failed_logins_20m", _types("LOGIN"), "customer_id", 20, "count",
                 predicate=lambda raw: raw.get("success") is False))
_feature(Feature("f.failed_logins_30m", _types("LOGIN"), "customer_id", 30, "count",
                 predicate=lambda raw: raw.get("success") is False))
_feature(Feature("f.out_cnt_60m", _OUT, "account_id", 60, "count"))
_feature(Feature("f.out_count_10m", _OUT, "account_id", 10, "count"))
_feature(Feature("f.out_count_15m", _OUT, "account_id", 15, "count"))
_feature(Feature("f.out_count_20m", _OUT, "account_id", 20, "count"))
_feature(Feature("f.out_count_25m", _OUT, "account_id", 25, "count"))
_feature(Feature("f.out_count_30m", _OUT, "account_id", 30, "count"))
_feature(Feature("f.payers_60m", _types("TRANSFER"), "counterparty_account_id", 60, "distinct",
                 value_key="account_id"))
_feature(Feature("f.senders_15m", _types("TRANSFER"), "counterparty_account_id", 15, "distinct",
                 includes_current=True, value_key="account_id"))
_feature(Feature("f.senders_to_cp_60m", _types("TRANSFER"), "counterparty_account_id", 60, "distinct",
                 includes_current=True, value_key="account_id"))
_feature(Feature("f.small_card_10m", _types("CARD_TXN"), "card_id", 10, "count",
                 amount_max=100))

# -- sums -------------------------------------------------------------------

_feature(Feature("f.cust_amt_60m", _types("TRANSFER", "LOGIN"), "customer_id", 60, "sum"))
_feature(Feature("f.out_new_sum_90m", _types("TRANSFER"), "account_id", 90, "sum",
                 predicate=lambda raw: (raw.get("counterparty") or {}).get("first_seen") is None
                 if isinstance(raw.get("counterparty"), dict) else True))
_feature(Feature("f.out_sum_15m", _OUT, "account_id", 15, "sum"))
_feature(Feature("f.out_sum_30m", _OUT, "account_id", 30, "sum"))
_feature(Feature("f.out_sum_60m", _OUT, "account_id", 60, "sum"))
_feature(Feature("f.out_sum_90m", _OUT, "account_id", 90, "sum"))
_feature(Feature("f.out_sum_30m_inc", _OUT, "account_id", 30, "sum", includes_current=True))

# -- maxima -----------------------------------------------------------------

_feature(Feature("f.card_max_30m", _types("CARD_TXN"), "card_id", 30, "max"))
_feature(Feature("f.card_max_120m", _types("CARD_TXN"), "card_id", 120, "max",
                 includes_current=True))
_feature(Feature("f.cash_max_45m", _types("MFS_CASHOUT"), "account_id", 45, "max"))
_feature(Feature("f.tr_max_60m", _types("TRANSFER"), "account_id", 60, "max"))

# -- "latest earlier" values ------------------------------------------------

_feature(Feature("f.last_memo", _types("TRANSFER"), "account_id", None, "latest",
                 value_key="memo"))
_feature(Feature("f.last_out_memo", _types("TRANSFER", "MFS_CASHOUT"), "account_id", None, "latest",
                 value_key="memo"))
_feature(Feature("f.last_reset_method", _types("PASSWORD_RESET"), "customer_id", None, "latest",
                 value_key="method"))
_feature(Feature("f.new_device", _types("DEVICE_CHANGE"), "customer_id", None, "latest",
                 value_key="new_device_id"))

# -- "minutes since" --------------------------------------------------------

_feature(Feature("f.mins_since_device_change", _types("DEVICE_CHANGE"), "customer_id", None, "mins_since"))
_feature(Feature("f.mins_since_fail", _types("LOGIN"), "customer_id", None, "mins_since",
                 predicate=lambda raw: raw.get("success") is False))
_feature(Feature("f.mins_since_login", _types("LOGIN"), "customer_id", None, "mins_since",
                 predicate=lambda raw: raw.get("success") is True))
_feature(Feature("f.mins_since_out", _OUT, "account_id", None, "mins_since"))
_feature(Feature("f.mins_since_reset", _types("PASSWORD_RESET"), "customer_id", None, "mins_since"))
_feature(Feature("f.mins_since_sim_swap", _types("SIM_SWAP"), "customer_id", None, "mins_since"))

# ---------------------------------------------------------------------------
# Built-in facts
# ---------------------------------------------------------------------------

#: The built-in facts of Rule Language §1.5, part 2.
BUILTIN_FACTS = (
    "account.balance",
    "txn.hour",
    "txn.geo_is_home",
    "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new",
    "counterparty.first_seen_days",
    "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
)

#: The event fields of Rule Language §2, "Event fields".
EVENT_FIELDS = (
    "event.type",
    "event.amount",
    "event.account_id",
    "event.customer.id",
    "event.customer.segment",
    "event.customer.age_band",
    "event.customer.account_age_days",
    "event.customer.last_active_days",
    "event.customer.avg_monthly_out",
    "event.customer.home_geo",
    "event.geo",
    "event.device_id",
    "event.rail",
    "event.memo",
    "event.counterparty.account_id",
    "event.counterparty.bank",
    "event.counterparty.name",
    "event.counterparty.first_seen",
    "event.agent_id",
    "event.card_id",
    "event.merchant.id",
    "event.merchant.category",
    "event.merchant.country",
    "event.entry_mode",
    "event.biller_category",
    "event.source",
    "event.source_country",
    "event.success",
    "event.old_device_id",
    "event.new_device_id",
    "event.method",
    "event.beneficiary.account_id",
    "event.beneficiary.bank",
    "event.beneficiary.name",
    "event.ref_seq",
    "event.verdict",
)

#: Every keyword a rule may read: built-in facts, features and event fields.
ALL_KEYWORDS = frozenset(BUILTIN_FACTS) | frozenset(FEATURES) | frozenset(EVENT_FIELDS)


def is_known_keyword(name: str) -> bool:
    """True when `name` is a keyword of the table; anything else is missing."""
    return name in ALL_KEYWORDS


def feature_names() -> Sequence[str]:
    return tuple(FEATURES)
