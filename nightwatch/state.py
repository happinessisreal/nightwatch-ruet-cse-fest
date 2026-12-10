"""Per-session state: accounts, history, holds, freezes and ledgers.

One session is one simulated night (Problem Statement §2). Nothing carries over
from one night to another.
"""

from __future__ import annotations

import datetime as dt
import threading
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from .models import Ruleset, SessionConfig

#: The key a feature shares with the current event, and where to read it from
#: the event payload.
_KEY_READERS = {
    "account_id": lambda raw: raw.get("account_id"),
    "customer_id": lambda raw: (
        raw.get("customer", {}).get("id")
        if isinstance(raw.get("customer"), Mapping) else None
    ),
    "card_id": lambda raw: raw.get("card_id"),
    "device_id": lambda raw: raw.get("device_id"),
    "counterparty_account_id": lambda raw: (
        raw.get("counterparty", {}).get("account_id")
        if isinstance(raw.get("counterparty"), Mapping) else None
    ),
}


@dataclass
class HistoryEntry:
    """One processed event, kept so features can look back over it.

    Rule Language §1.6: history is every valid, non-duplicate event already
    processed in this night, in seq order, whatever decision it got.
    """

    seq: int
    ts: dt.datetime
    type: str
    raw: Mapping[str, Any]

    def key(self, key_name: str) -> Any:
        reader = _KEY_READERS.get(key_name)
        return reader(self.raw) if reader else None


@dataclass
class AccountState:
    """The bank's ledger for one account."""

    account_id: str
    customer_id: str
    balance: int

    #: Amounts reserved by holds that are still open.
    reserved: int = 0
    #: Set when a rule freezes the account; lasts for the rest of the night.
    frozen: bool = False
    #: Payees the bank has confirmed as fraudsters (Problem Statement §10.4).
    confirmed_fraud_payees: set[str] = field(default_factory=set)

    @property
    def available(self) -> int:
        """What the customer could still spend: balance minus open holds."""
        return self.balance - self.reserved


@dataclass
class Hold:
    """One open hold (Problem Statement §10.3–10.4)."""

    ref_seq: int
    account_id: str
    amount: int
    hour: int
    #: The rail of the held event, so a LEGIT verdict on an INTERNAL transfer
    #: can credit the receiving account.
    rail: Optional[str] = None
    #: The counterparty of the held transfer, so a FRAUD verdict can mark the
    #: payee as a fraudster.
    counterparty_account_id: Optional[str] = None
    resolved: bool = False


@dataclass
class SessionState:
    """Everything one night knows."""

    session_id: str
    config: Optional[SessionConfig] = None
    accounts: dict[str, AccountState] = field(default_factory=dict)
    customer_to_account: dict[str, str] = field(default_factory=dict)

    #: Per-session condition variable (and lock) coordinating seq order and
    #: concurrent requests for this night.
    cond: threading.Condition = field(default_factory=threading.Condition)

    #: The ruleset in force. `None` until SESSION_START installs one.
    ruleset: Optional[Ruleset] = None
    #: The compiled rules of the ruleset in force.
    compiled_rules: list[Any] = field(default_factory=list)
    #: The keywords the live ruleset reads, for the `facts` object.
    live_keywords: set[str] = field(default_factory=set)
    #: The subset of `live_keywords` that the `facts` object carries: the
    #: features and built-in facts, without the event fields, in the order
    #: the live ruleset reads them.
    fact_keywords: list[str] = field(default_factory=list)
    #: The ruleset version in force, for logs.
    rules_version: str = ""

    #: Every processed event, in seq order.
    history: list[HistoryEntry] = field(default_factory=list)
    #: Responses stored by seq, for duplicate deliveries and analyst verdicts.
    responses: dict[int, Any] = field(default_factory=dict)
    #: The raw payload stored by seq, to detect PAYLOAD_MISMATCH.
    payloads: dict[int, Mapping[str, Any]] = field(default_factory=dict)
    #: The highest seq processed so far.
    current_seq: int = 0
    #: The next seq the night expects to process in order.
    next_seq: int = 1

    #: The seqs whose slot was given up because the event never arrived
    #: (Problem Statement §6.2). A late copy of one of these is stale.
    skipped_seqs: set[int] = field(default_factory=set)

    #: Payees confirmed as fraudsters by analysts across the entire night
    #: (Problem Statement §10.4).
    confirmed_fraud_payees: set[str] = field(default_factory=set)

    #: Open holds, by the seq of the held event.
    holds: dict[int, Hold] = field(default_factory=dict)
    #: Holds taken per hour, keyed by Dhaka (date, hour).
    hold_capacity_used: dict[tuple[dt.date, int], int] = field(default_factory=dict)

    #: Events that arrived before their turn, by seq (Problem Statement §6).
    pending: dict[int, Mapping[str, Any]] = field(default_factory=dict)
    #: Monotonic timestamp when the night started waiting for each missing seq.
    waiting_since: dict[int, float] = field(default_factory=dict)

    def account_for(self, account_id: str) -> Optional[AccountState]:
        return self.accounts.get(account_id)

    def add_history(self, entry: HistoryEntry) -> None:
        """Add an event to the history.

        Rule Language §1.6: the history holds every valid, non-duplicate
        event already processed in this night. A seq therefore appears at
        most once.
        """
        if any(existing.seq == entry.seq for existing in self.history):
            return
        self.history.append(entry)

    def sorted_history(self) -> list[HistoryEntry]:
        """History in seq order (Rule Language §1.6)."""
        return sorted(self.history, key=lambda entry: entry.seq)

    def take_hold_capacity(self, hour_key: tuple[dt.date, int], capacity: int) -> bool:
        """Reserve one hold for an hour. False when the hour is already full."""
        used = self.hold_capacity_used.get(hour_key, 0)
        if used >= capacity:
            return False
        self.hold_capacity_used[hour_key] = used + 1
        return True
