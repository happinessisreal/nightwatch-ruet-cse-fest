"""Compile an English rule text into the exact rule language (Rule Language §1).

The desk speaks freely (§1.7): the same rule may be said differently after an
update, outcome first or last, in one sentence or two. Only the meaning is
fixed. So the compiler is built from *phrases* rather than from one big pattern
per rule:

1. **Extract the outcome** from its fixed vocabulary: decision, reason, freeze
   flag and stop flag.
2. **Find the condition leaves**: each keyword of the table is named by a
   distinctive phrase. A phrase pattern captures the keyword, the operator and
   the value together, so a leaf can never pick up a neighbour's number.
   Patterns are tried longest-first, so the most specific wording wins.
3. **Group the leaves** according to the words the desk used to join them
   ("both ... and ...", "either ... or ...", "all of these: ...", "any one of
   these: ...", a spoken list "three things: ...").

The desk's conventions (Rule Language §1.7) pin down the wording:

* Numbers are in digits, never spelled out, and may be followed by "Taka" or
  "minutes".
* Boundaries are "X or more" / "at least X" (gte), "X or less" / "no more than
  X" (lte), "more than X" (gt), "less than X" (lt). "or more" and "or less" are
  matched before "more than" and "less than", because "60 minutes ago or less"
  contains "less" but is not a "less than" boundary.
* Open text values are in double quotes.
* Published enum values may be said in plain words that fit exactly one value.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

from ..models import CompiledRule, Rule

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class CompilationError(Exception):
    """Raised when a rule text cannot be turned into an exact rule.

    The engine turns this into 422 COMPILATION_FAILED (Rule Language §1.8).
    """


# ---------------------------------------------------------------------------
# Outcome vocabulary (Rule Language §1.7, "Outcome words")
# ---------------------------------------------------------------------------

_DECISION_WORDS = (
    ("approve", "APPROVE"),
    ("hold", "HOLD"),
    ("decline", "DECLINE"),
)

_REASON_WORDS = (
    ("account takeover", "ACCOUNT_TAKEOVER"),
    ("mule activity", "MULE_ACTIVITY"),
    ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
    ("card testing", "CARD_TESTING"),
    ("dormant reactivation", "DORMANT_REACTIVATION"),
    ("no fraud reason", "NONE"),
)

_STOP_TRUE = "don't check any further rules"
_STOP_FALSE = "keep checking the rest"
_FREEZE = "freeze the account"


# ---------------------------------------------------------------------------
# Boundary phrases (Rule Language §1.7, "Boundaries")
# ---------------------------------------------------------------------------

#: Ordered longest-first so that "or less" wins over "less than".
_BOUNDARY_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\bis missing or null\b", "is_missing"),
    (r"\bcontains any of these\b", "contains_any"),
    (r"\bis something other than\b", "neq"),
    (r"\bis not equal to\b", "neq"),
    (r"\bno more than\b", "lte"),
    (r"\bat least\b", "gte"),
    (r"\bor more\b", "gte"),
    (r"\bor less\b", "lte"),
    (r"\bmore than\b", "gt"),
    (r"\bless than\b", "lt"),
    (r"\bis none of\b", "not_in"),
    (r"\bis one of\b", "in"),
)


# ---------------------------------------------------------------------------
# Value vocabulary
# ---------------------------------------------------------------------------

#: Published enum values, with the plain words the desk may use for them.
_ENUM_ALIASES: dict[str, dict[str, str]] = {
    "event.rail": {
        "national payment switch": "NPSB",
        "bangladesh electronic funds transfer": "BEFTN",
        "real time gross settlement": "RTGS",
    },
    "event.customer.segment": {
        "student": "STUDENT",
        "students": "STUDENT",
        "salaried": "SALARIED",
        "salaried people": "SALARIED",
        "salaried customers": "SALARIED",
        "business": "BUSINESS",
        "business customers": "BUSINESS",
        "elderly": "ELDERLY",
        "elderly customers": "ELDERLY",
        "senior citizens": "ELDERLY",
        "expat family": "EXPAT_FAMILY",
        "expatriate families": "EXPAT_FAMILY",
        "general": "GENERAL",
        "general customers": "GENERAL",
    },
    "event.customer.age_band": {
        "aged 18 to 25": "18-25",
        "aged 26 to 35": "26-35",
        "aged 36 to 45": "36-45",
        "aged 46 to 59": "46-59",
        "aged 60 or more": "60+",
        "aged 60 and over": "60+",
    },
    "event.entry_mode": {
        "online": "ONLINE",
        "at a point of sale": "POS",
        "point of sale": "POS",
        "in person": "POS",
    },
    "event.verdict": {
        "fraud": "FRAUD",
        "legit": "LEGIT",
        "legitimate": "LEGIT",
    },
}

#: The published values of each enum keyword.
_ENUM_VALUES: dict[str, tuple[str, ...]] = {
    "event.rail": ("NPSB", "BEFTN", "RTGS", "INTERNAL"),
    "event.customer.segment": ("STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"),
    "event.customer.age_band": ("18-25", "26-35", "36-45", "46-59", "60+"),
    "event.entry_mode": ("ONLINE", "POS"),
    "event.verdict": ("FRAUD", "LEGIT"),
}

#: A number followed by an optional unit.
_NUMBER = r"(?P<n>-?\d+)"
#: A second number, for the window a count is measured over.
_WINDOW = r"(?P<w>\d+)"
_TAKA = r"(?:\s*taka)?"


# ---------------------------------------------------------------------------
# Phrases
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Phrase:
    """One way of saying one condition.

    Attributes:
        keyword: the keyword of the table this phrase names.
        pattern: a regex that captures the keyword's value.
        op: the operator, or None to read it from the wording around the phrase.
        negated: True when the phrase states the fact is false.
    """

    keyword: str
    pattern: str
    op: Optional[str] = None
    negated: bool = False
    #: Longer patterns are tried first, so the most specific wording wins.
    weight: int = 0


def _phrase(keyword: str, pattern: str, op: Optional[str] = None, negated: bool = False) -> Phrase:
    return Phrase(keyword, pattern, op, negated, weight=len(pattern))


#: The phrases of the language, most specific first.
PHRASES: tuple[Phrase, ...] = (
    # -- minutes since a SIM swap ------------------------------------------------
    _phrase("f.mins_since_sim_swap",
            r"sim\s+(?:was\s+)?(?:swap|swapped|card\s+was\s+replaced|replaced)\s+"
            + _NUMBER + r"\s*minutes?\s+ago"),
    _phrase("f.mins_since_sim_swap",
            r"sim\s+card\s+was\s+replaced\s+" + _NUMBER + r"\s*minutes?\s+ago"),
    _phrase("f.mins_since_sim_swap",
            r"latest sim (?:swap|swapped)\s+(?:was\s+)?" + _NUMBER + r"\s*minutes?\s+ago"),
    _phrase("f.mins_since_sim_swap",
            r"sim (?:swap|swapped) happened\s+" + _NUMBER + r"\s*minutes?\s+ago"),

    # -- minutes since other things ----------------------------------------------
    _phrase("f.mins_since_login",
            r"(?:latest|most recent|last)\s+(?:earlier\s+)?successful\s+login(?:s)?\s+"
            r"(?:was\s+|were\s+|happened\s+)?" + _NUMBER + r"\s*minutes?\s+ago"),
    _phrase("f.mins_since_fail",
            r"(?:latest|most recent|last)\s+(?:earlier\s+)?(?:failed|unsuccessful)\s+login(?:s)?\s+"
            r"(?:was\s+|were\s+|happened\s+)?" + _NUMBER + r"\s*minutes?\s+ago"),
    _phrase("f.mins_since_reset",
            r"(?:latest|most recent|last)\s+(?:earlier\s+)?password\s+reset(?:s)?\s+"
            r"(?:was\s+|were\s+|happened\s+)?" + _NUMBER + r"\s*minutes?\s+ago"),
    _phrase("f.mins_since_device_change",
            r"(?:latest|most recent|last)\s+(?:earlier\s+)?device\s+change(?:s)?\s+"
            r"(?:was\s+|were\s+|happened\s+)?" + _NUMBER + r"\s*minutes?\s+ago"),
    _phrase("f.mins_since_out",
            r"(?:latest|most recent|last)\s+(?:earlier\s+)?(?:transfers?|mfs cash-?outs?|"
            r"card payments?|bill payments?|outgoing payments?)\s+"
            r"(?:was\s+|were\s+|happened\s+)?" + _NUMBER + r"\s*minutes?\s+ago"),

    # -- failed logins -------------------------------------------------------------
    _phrase("f.failed_logins_45m",
            r"failed to log in\s+" + _NUMBER + r"\s+or more times in the\s+" + _WINDOW
            + r"\s*minutes?\s+before"),
    _phrase("f.failed_logins_60m",
            r"failed to log in\s+" + _NUMBER + r"\s+or more times in the\s+" + _WINDOW
            + r"\s*minutes?\s+before"),
    _phrase("f.failed_logins_30m",
            r"failed to log in\s+" + _NUMBER + r"\s+or more times in the\s+" + _WINDOW
            + r"\s*minutes?\s+before"),
    _phrase("f.failed_logins_20m",
            r"failed to log in\s+" + _NUMBER + r"\s+or more times in the\s+" + _WINDOW
            + r"\s*minutes?\s+before"),
    _phrase("f.failed_logins_45m",
            r"(?:failed|unsuccessful) logins?\s+" + _NUMBER + r"\s+or more times in the\s+"
            + _WINDOW + r"\s*minutes?\s+before"),
    _phrase("f.failed_logins_45m",
            r"failed logins?\s+" + _NUMBER + r"\s+or more in the\s+" + _WINDOW
            + r"\s*minutes?\s+before"),

    # -- outgoing payment counts ------------------------------------------------------
    _phrase("f.out_count_10m",
            r"(?:already\s+)?(?:sent|made)\s+(?:(?:at least|at most|more than|less than)\s+)?"
            + _NUMBER + r"(?:\s+(?:or more|at least|or less|at most))?"
            + r"\s+outgoing payments?(?:\s*\([^()]*(?:\([^()]*\)[^()]*)*\))?[^.]*?\s*"
            r"in the\s+" + _WINDOW + r"\s*minutes?\s+before"),
    _phrase("f.out_count_15m",
            r"(?:already\s+)?(?:sent|made)\s+(?:(?:at least|at most|more than|less than)\s+)?"
            + _NUMBER + r"(?:\s+(?:or more|at least|or less|at most))?"
            + r"\s+outgoing payments?(?:\s*\([^()]*(?:\([^()]*\)[^()]*)*\))?[^.]*?\s*"
            r"in the\s+" + _WINDOW + r"\s*minutes?\s+before"),
    _phrase("f.out_count_20m",
            r"(?:already\s+)?(?:sent|made)\s+(?:(?:at least|at most|more than|less than)\s+)?"
            + _NUMBER + r"(?:\s+(?:or more|at least|or less|at most))?"
            + r"\s+outgoing payments?(?:\s*\([^()]*(?:\([^()]*\)[^()]*)*\))?[^.]*?\s*"
            r"in the\s+" + _WINDOW + r"\s*minutes?\s+before"),
    _phrase("f.out_count_25m",
            r"(?:already\s+)?(?:sent|made)\s+(?:(?:at least|at most|more than|less than)\s+)?"
            + _NUMBER + r"(?:\s+(?:or more|at least|or less|at most))?"
            + r"\s+outgoing payments?(?:\s*\([^()]*(?:\([^()]*\)[^()]*)*\))?[^.]*?\s*"
            r"in the\s+" + _WINDOW + r"\s*minutes?\s+before"),
    _phrase("f.out_count_30m",
            r"(?:already\s+)?(?:sent|made)\s+(?:(?:at least|at most|more than|less than)\s+)?"
            + _NUMBER + r"(?:\s+(?:or more|at least|or less|at most))?"
            + r"\s+outgoing payments?(?:\s*\([^()]*(?:\([^()]*\)[^()]*)*\))?[^.]*?\s*"
            r"in the\s+" + _WINDOW + r"\s*minutes?\s+before"),
    _phrase("f.out_cnt_60m",
            r"(?:already\s+)?(?:sent|made)\s+(?:(?:at least|at most|more than|less than)\s+)?"
            + _NUMBER + r"(?:\s+(?:or more|at least|or less|at most))?"
            + r"\s+outgoing payments?(?:\s*\([^()]*(?:\([^()]*\)[^()]*)*\))?[^.]*?\s*"
            r"in the\s+" + _WINDOW + r"\s*minutes?\s+before"),

    # -- sums of outgoing payments -----------------------------------------------------
    _phrase("f.out_sum_30m",
            r"total of the amounts? of (?:the )?outgoing payments?[^)]*\)?\s*"
            r"in the\s+" + _NUMBER + r"\s*minutes?\s+before"),
    _phrase("f.out_sum_60m",
            r"total of the amounts? of (?:the )?outgoing payments?[^)]*\)?\s*"
            r"in the\s+" + _NUMBER + r"\s*minutes?\s+before"),
    _phrase("f.out_sum_15m",
            r"total of the amounts? of (?:the )?outgoing payments?[^)]*\)?\s*"
            r"in the\s+" + _NUMBER + r"\s*minutes?\s+before"),
    _phrase("f.out_sum_90m",
            r"total of the amounts? of (?:the )?outgoing payments?[^)]*\)?\s*"
            r"in the\s+" + _NUMBER + r"\s*minutes?\s+before"),

    # -- maxima -------------------------------------------------------------------------
    _phrase("f.card_max_30m",
            r"(?:largest|highest|maximum)\s+(?:card payment|card transaction)[^.]*?amount[^.]*?in the\s+"
            + _NUMBER + r"\s*minutes?\s+before"),
    _phrase("f.card_max_120m",
            r"(?:largest|highest|maximum)\s+(?:card payment|card transaction)[^.]*?amount[^.]*?in the\s+"
            + _NUMBER + r"\s*minutes?\s+before"),
    _phrase("f.cash_max_45m",
            r"(?:largest|highest|maximum)\s+(?:mfs )?cash-?out[^.]*?amount[^.]*?in the\s+"
            + _NUMBER + r"\s*minutes?\s+before"),
    _phrase("f.tr_max_60m",
            r"(?:largest|highest|maximum)\s+transfer[^.]*?amount[^.]*?in the\s+"
            + _NUMBER + r"\s*minutes?\s+before"),

    # -- card and cash counts -------------------------------------------------------------
    _phrase("f.card_30m",
            r"(?:number|count) of (?:earlier )?card payments?[^.]*?in the\s+" + _NUMBER
            + r"\s*minutes?\s+before"),
    _phrase("f.card_cnt_5m",
            r"(?:number|count) of (?:earlier )?card payments?[^.]*?in the\s+" + _NUMBER
            + r"\s*minutes?\s+before"),
    _phrase("f.card_count_10m",
            r"(?:number|count) of (?:earlier )?card payments?[^.]*?in the\s+" + _NUMBER
            + r"\s*minutes?\s+before"),
    _phrase("f.card_txn_15m",
            r"(?:number|count) of (?:earlier )?card payments?[^.]*?in the\s+" + _NUMBER
            + r"\s*minutes?\s+before"),
    _phrase("f.small_card_10m",
            r"(?:number|count) of (?:earlier )?card payments?[^.]*?at most 100[^.]*?in the\s+"
            + _NUMBER + r"\s*minutes?\s+before"),
    _phrase("f.bills_20m",
            r"(?:number|count) of (?:earlier )?bill payments?[^.]*?in the\s+" + _NUMBER
            + r"\s*minutes?\s+before"),
    _phrase("f.cashouts_10m",
            r"(?:number|count) of (?:earlier )?(?:mfs )?cash-?outs?[^.]*?in the\s+" + _NUMBER
            + r"\s*minutes?\s+before"),
    _phrase("f.cash_count_60m",
            r"(?:number|count) of (?:earlier )?(?:mfs )?cash-?outs?[^.]*?in the\s+" + _NUMBER
            + r"\s*minutes?\s+before"),
    _phrase("f.dev_fail_30m",
            r"(?:number|count) of (?:earlier )?logins?[^.]*?failed[^.]*?in the\s+" + _NUMBER
            + r"\s*minutes?\s+before"),
    _phrase("f.dev_big_60m",
            r"(?:number|count) of (?:earlier )?(?:transfers?|mfs cash-?outs?)[^.]*?10000[^.]*?"
            r"in the\s+" + _NUMBER + r"\s*minutes?\s+before"),
    _phrase("f.failed_25m",
            r"(?:number|count) of (?:earlier )?logins?[^.]*?failed[^.]*?in the\s+" + _NUMBER
            + r"\s*minutes?\s+before"),

    # -- distinct counts -----------------------------------------------------------------
    _phrase("f.agents_90m",
            r"(?:number|count) of different agents?[^.]*?in the\s+" + _NUMBER
            + r"\s*minutes?\s+before"),
    _phrase("f.devices_60m",
            r"(?:number|count) of different devices?[^.]*?in the\s+" + _NUMBER
            + r"\s*minutes?\s+before"),
    _phrase("f.dev_people_60m",
            r"(?:number|count) of different (?:people|customers|persons)[^.]*?in the\s+" + _NUMBER
            + r"\s*minutes?\s+before"),
    _phrase("f.cp_senders_30m",
            r"(?:number|count) of different (?:senders?|accounts?)[^.]*?in the\s+" + _NUMBER
            + r"\s*minutes?\s+before"),
    _phrase("f.payers_60m",
            r"(?:number|count) of different (?:payers?|senders?)[^.]*?in the\s+" + _NUMBER
            + r"\s*minutes?\s+before"),
    _phrase("f.senders_15m",
            r"(?:number|count) of different (?:senders?|accounts?)[^.]*?in the\s+" + _NUMBER
            + r"\s*minutes?\s+before"),
    _phrase("f.senders_to_cp_60m",
            r"(?:number|count) of different (?:senders?|accounts?)[^.]*?in the\s+" + _NUMBER
            + r"\s*minutes?\s+before"),

    # -- counterparty facts ------------------------------------------------------------------
    _phrase("counterparty.is_new",
            r"transfer to a payee (?:they|this customer|the customer|he or she)"
            r"\s+(?:has|have|had)\s+never\s+paid\s+before"),
    _phrase("counterparty.is_new",
            r"transfer to a payee (?:who|that)\s+(?:they|this customer|the customer)"
            r"\s+(?:has|have|had)\s+never\s+paid\s+before"),
    _phrase("counterparty.is_new",
            r"payee (?:they|this customer|the customer)\s+(?:has|have|had)\s+never\s+paid\s+before"),
    _phrase("counterparty.is_new",
            r"payee (?:who|that)\s+(?:they|this customer|the customer)\s+"
            r"(?:has|have|had)\s+never\s+paid\s+before"),
    _phrase("counterparty.is_new",
            r"payee (?:they|this customer|the customer)\s+has\s+never\s+been\s+paid\s+before"),
    _phrase("counterparty.is_new",
            r"never\s+paid\s+before\s+(?:by\s+)?(?:them|this customer|the customer)"),
    _phrase("counterparty.confirmed_fraud",
            r"payee\s+(?:is|has been)\s+(?:a\s+)?(?:confirmed\s+)?fraudster"),
    _phrase("counterparty.first_seen_days",
            r"first paid (?:this|the) payee\s+" + _NUMBER + r"\s+days?\s+ago"),
    _phrase("counterparty.mins_since_beneficiary_add",
            r"(?:last\s+)?added (?:this|the) payee as a beneficiary\s+" + _NUMBER
            + r"\s*minutes?\s+ago"),

    # -- built-in facts ------------------------------------------------------------------------
    _phrase("txn.geo_is_home",
            r"(?:geo|place|city|district)\s+(?:is\s+)?(?:the\s+)?customer'?s?\s+home\s+"
            r"(?:city|district|geo)"),
    _phrase("txn.amount_pct_of_monthly_avg",
            r"amount\s+(?:is\s+)?" + _NUMBER + r"\s*percent\s+(?:or more\s+)?of the\s+"
            r"customer'?s?\s+average monthly"),
    _phrase("txn.hour",
            r"hour\s+(?:is\s+)?" + _NUMBER + r"(?!\s*minutes)"),
    _phrase("account.balance",
            r"(?:available\s+)?balance\s+(?:is\s+)?" + _NUMBER),

    # -- event fields --------------------------------------------------------------------------
    _phrase("event.amount",
            r"amount\s+(?:is\s+)?(?:at least|at most|more than|less than|no more than)?\s*"
            + _NUMBER + _TAKA + r"\s*(?:or more|or less|at least|at most|more than|less than)?"),
    _phrase("event.rail",
            r"(?:transfer\s+)?(?:was\s+)?sent by\s+([a-z ]+?)(?=[,.;]|\s+and\s|\s+or\s|$)"),
    _phrase("event.rail", r"rail\s+(?:is\s+)?([a-z0-9]+)"),
    _phrase("event.customer.segment",
            r"customer\s+(?:is\s+an?\s+)?([a-z ]+?)\s+customer\b"),
    _phrase("event.customer.segment",
            r"segment\s+(?:is\s+)?([a-z0-9_]+)"),
    _phrase("event.customer.age_band",
            r"aged\s+(\d\d[-–]\d\d)"),
    _phrase("event.customer.age_band",
            r"age band\s+(?:is\s+)?(\d\d[-–]\d\d)"),
    _phrase("event.entry_mode",
            r"card was used\s+(online|at a point of sale|point of sale|in person)"),
    _phrase("event.entry_mode", r"entry mode\s+(?:is\s+)?([a-z]+)"),
    _phrase("event.verdict", r"verdict\s+(?:is\s+)?([a-z]+)"),
    _phrase("event.geo",
            r"(?:geo|place|city|district)\s+(?:is\s+)?\"([^\"]*)\""),
    _phrase("event.memo", r"memo\s+(?:is\s+|contains\s+)?\"([^\"]*)\""),
    _phrase("event.merchant.category",
            r"merchant\s+(?:category\s+is\s+|sells\s+)\"([^\"]*)\""),
    _phrase("event.biller_category",
            r"biller\s+category\s+(?:is\s+)?\"([^\"]*)\""),
    _phrase("event.method",
            r"(?:reset\s+method\s+is\s+|password was reset by\s+)\"([^\"]*)\""),
    _phrase("event.customer.home_geo",
            r"home\s+(?:city|district)\s+(?:is\s+)?\"([^\"]*)\""),
)


# ---------------------------------------------------------------------------
# Text normalisation
# ---------------------------------------------------------------------------

_SMART_QUOTES = {
    "‘": "'", "’": "'", "‚": "'", "‛": "'",
    "“": '"', "”": '"', "„": '"', "‟": '"',
    "–": "-", "—": "-", "−": "-", "­": "",
    " ": " ", " ": " ", " ": " ", " ": " ",
}


def normalise(text: str) -> str:
    """Lower-case, fold smart punctuation, collapse whitespace."""
    folded = "".join(_SMART_QUOTES.get(char, char) for char in text).lower()
    return re.sub(r"\s+", " ", folded).strip()


# ---------------------------------------------------------------------------
# The compiler
# ---------------------------------------------------------------------------


@dataclass
class _Leaf:
    """A condition leaf found in the text."""

    keyword: str
    op: str
    value: Any
    start: int
    end: int


class RuleCompiler:
    """Turns one rule's English into a `CompiledRule`."""

    def compile(self, rule: Rule) -> CompiledRule:
        text = normalise(rule.text)
        outcome = self._extract_outcome(text)
        condition = self._compile_condition(text)
        return CompiledRule(
            id=rule.id,
            priority=rule.priority,
            enabled=rule.enabled,
            when=condition,
            then_decision=outcome["decision"],
            then_reason=outcome["reason"],
            then_freeze=outcome["freeze"],
            stop=outcome["stop"],
        )

    # -- outcome ---------------------------------------------------------------

    def _extract_outcome(self, text: str) -> dict[str, Any]:
        decision = None
        for word, value in _DECISION_WORDS:
            if re.search(rf"\b{word}\b", text):
                decision = value
                break
        if decision is None:
            raise CompilationError("no decision word in rule text")

        reason = None
        for word, value in _REASON_WORDS:
            if word in text:
                reason = value
                break
        if reason is None:
            raise CompilationError("no reason word in rule text")

        freeze = _FREEZE in text

        if _STOP_TRUE in text:
            stop = True
        elif _STOP_FALSE in text:
            stop = False
        else:
            raise CompilationError("no stop word in rule text")

        return {"decision": decision, "reason": reason, "freeze": freeze, "stop": stop}

    # -- condition -------------------------------------------------------------

    def _compile_condition(self, text: str) -> dict[str, Any]:
        leaves = self._find_leaves(text)
        if not leaves:
            raise CompilationError("no condition found in rule text")
        return self._group(leaves, text)

    def _find_leaves(self, text: str) -> list[_Leaf]:
        """Find every condition leaf in the text.

        Phrases are tried in order of specificity, so the most specific wording
        claims its span first and a looser wording cannot steal it.

        A rule may mention the same keyword more than once - "either the amount
        is 500 Taka or more or the amount is 100 Taka or less" - so a phrase
        claims every span it matches, not just the first.
        """
        leaves: list[_Leaf] = []
        claimed: list[tuple[int, int]] = []

        def overlaps(start: int, end: int) -> bool:
            return any(start < c_end and c_start < end for c_start, c_end in claimed)

        for phrase in sorted(PHRASES, key=lambda p: -p.weight):
            for match in re.finditer(phrase.pattern, text):
                start, end = match.span()
                if overlaps(start, end):
                    continue
                leaf = self._make_leaf(phrase, match, text)
                if leaf is None:
                    continue
                leaves.append(leaf)
                claimed.append((start, end))

        leaves.sort(key=lambda leaf: leaf.start)
        return leaves

    def _make_leaf(
        self, phrase: Phrase, match: re.Match[str], text: str
    ) -> Optional[_Leaf]:
        """Turn a matched phrase into a leaf."""
        groups = match.groupdict()
        raw_groups = match.groups()

        # A phrase that captures a number.
        if "n" in groups and groups["n"] is not None:
            number = int(groups["n"])
            op = phrase.op or self._find_boundary(text, match.start(), match.end())
            if op is None:
                op = "eq"
            return _Leaf(phrase.keyword, op, number, match.start(), match.end())

        # A phrase that captures an enum value or a quoted text value.
        value = None
        for group in raw_groups:
            if group is not None:
                value = group
                break

        if value is None:
            # A boolean fact: true, or false when the desk negated it. Its
            # operator is always eq - a numeric boundary never applies to it.
            if phrase.negated:
                return _Leaf(phrase.keyword, "eq", False, match.start(), match.end())
            return _Leaf(phrase.keyword, "eq", True, match.start(), match.end())

        resolved = self._resolve_value(phrase.keyword, value)
        if resolved is None:
            return None
        op = phrase.op or self._find_boundary(text, match.start(), match.end(), "eq")
        return _Leaf(phrase.keyword, op or "eq", resolved, match.start(), match.end())

    def _resolve_value(self, keyword: str, raw: str) -> Optional[Any]:
        """Resolve the value the desk said into the published value."""
        cleaned = raw.strip()
        if not cleaned:
            return None

        aliases = _ENUM_ALIASES.get(keyword)
        if aliases is not None:
            folded = cleaned.lower()
            for alias, value in aliases.items():
                if folded == alias or folded.startswith(alias + " "):
                    return value
            for value in _ENUM_VALUES.get(keyword, ()):
                if folded == value.lower():
                    return value
            # An enum keyword with a value we cannot resolve: skip the leaf
            # rather than compile something wrong.
            return None

        # An open text value: quoted, so it is taken exactly as written.
        return cleaned

    # -- readers ---------------------------------------------------------------

    def _find_boundary(
        self, text: str, start: int, end: int, default: Optional[str] = None
    ) -> Optional[str]:
        """The boundary phrase that applies to the leaf at this span.

        The boundary word sits right next to the number it governs, either
        before it ("at least 50000 Taka") or after it ("50000 Taka or more").
        Only the leaf's own span and the words immediately around it are
        searched, so a neighbouring leaf's boundary is never picked up.
        """
        window = text[max(0, start - 30):end + 18]
        best: Optional[tuple[int, str]] = None
        for pattern, op in _BOUNDARY_PATTERNS:
            for match in re.finditer(pattern, window):
                if best is None or match.start() < best[0]:
                    best = (match.start(), op)
        return best[1] if best else default

    # -- grouping --------------------------------------------------------------

    def _group(self, leaves: list[_Leaf], text: str) -> dict[str, Any]:
        """Group the leaves into an all / any tree using the desk's wording.

        The desk never says a bare "A and B or C" (Rule Language §1.7); it uses
        "both ... and ...", "either ... or ...", "all of these: ...", "any one of
        these: ...", or a spoken list ("three things: ..."). This reads the
        grouping words that sit between the leaves.

        "either ... or ..." opens a group that scopes over the leaves it
        covers, so "and on top of both of those either A or B" is
        `all[first, second, any[A, B]]` and not a flat list.
        """
        if len(leaves) == 1:
            return self._leaf_to_condition(leaves[0])

        segments = self._read_segments(leaves, text)
        return self._build_tree(segments)

    def _read_segments(self, leaves: list[_Leaf], text: str) -> list[dict[str, Any]]:
        """Split the leaves into segments, each with the wording that joins it.

        A segment is either a single leaf or a group the desk opened with
        "either ... or ..." / "any one of these: ...".

        The wording before the first leaf matters too: "either A or B" puts
        its "either" in front of A, so the group opens there.
        """
        segments: list[dict[str, Any]] = []
        pending_group: Optional[dict[str, Any]] = None

        for index, leaf in enumerate(leaves):
            if index == 0:
                lead = self._strip_boundaries(text[:leaf.start])
                if self._opens_group(lead):
                    pending_group = {"kind": "group", "leaves": [leaf]}
                    segments.append(pending_group)
                else:
                    segments.append({"kind": "leaf", "leaf": leaf})
                continue

            gap = text[leaves[index - 1].end:leaf.start]
            cleaned = self._strip_boundaries(gap)

            if pending_group is None and self._opens_group(cleaned):
                # "either" / "any one of these" opens a group covering the
                # leaves that follow, until the group is closed.
                pending_group = {"kind": "group", "leaves": [leaf]}
                segments.append(pending_group)
                continue

            if pending_group is not None:
                pending_group["leaves"].append(leaf)
                if self._closes_group(cleaned):
                    # "either A or B, and C": the "or" joined inside the group
                    # and the group is closed by the "and" that follows.
                    pending_group = None
                    segments.append({"kind": "leaf", "leaf": leaf})
                continue

            segments.append({
                "kind": "leaf",
                "leaf": leaf,
                "joiner": self._joiner_word(cleaned),
            })

        return segments

    def _strip_boundaries(self, gap: str) -> str:
        """Remove the boundary phrase a previous leaf left behind."""
        cleaned = gap
        for pattern, _ in _BOUNDARY_PATTERNS:
            cleaned = re.sub(pattern, " ", cleaned)
        return cleaned

    def _opens_group(self, cleaned: str) -> bool:
        """Does the wording open a group over the leaves that follow?"""
        return "either" in cleaned or "any one of these" in cleaned

    def _closes_group(self, cleaned: str) -> bool:
        """Does the wording close an open group?

        "either A or B, and C" closes the group after B: the "or" inside the
        group joined A and B, and the "and" that follows joins the closed group
        to what comes next.
        """
        if "and" not in cleaned and "both" not in cleaned:
            return False
        or_at = cleaned.find("or ")
        and_at = cleaned.find("and")
        if or_at < 0:
            return True
        if and_at < 0:
            return False
        return or_at < and_at

    def _joiner_word(self, cleaned: str) -> str:
        """The word that joins this leaf to the previous one: "and" or "or".

        The desk's disjunction words ("either", "or", "any one of") mark an
        alternative; its conjunction words ("and", "both", "all of") mark a
        requirement. When a gap holds both, the one that comes first decides,
        because "either A or B" is how the desk opens a choice.
        """
        any_at = min(
            (cleaned.find(word) for word in ("either", "or ", "any one of")
             if cleaned.find(word) >= 0),
            default=-1,
        )
        all_at = min(
            (cleaned.find(word) for word in ("and", "both ", "all of")
             if cleaned.find(word) >= 0),
            default=-1,
        )

        if any_at < 0:
            return "and"
        if all_at < 0:
            return "or"
        return "or" if any_at < all_at else "and"

    def _build_tree(self, segments: list[dict[str, Any]]) -> dict[str, Any]:
        """Build the condition tree from the segments."""
        conditions: list[dict[str, Any]] = []
        for segment in segments:
            if segment["kind"] == "group":
                group_leaves = segment["leaves"]
                if len(group_leaves) == 1:
                    conditions.append(self._leaf_to_condition(group_leaves[0]))
                else:
                    conditions.append(
                        {"any": [self._leaf_to_condition(l) for l in group_leaves]}
                    )
            else:
                conditions.append(self._leaf_to_condition(segment["leaf"]))

        if len(conditions) == 1:
            return conditions[0]
        # A level where the desk said "or" between the parts is a disjunction.
        joiners = [segment.get("joiner", "and") for segment in segments]
        if "or" in joiners:
            return {"any": conditions}
        return {"all": conditions}

    def _leaf_to_condition(self, leaf: _Leaf) -> dict[str, Any]:
        return {"fact": leaf.keyword, "op": leaf.op, "value": leaf.value}


# ---------------------------------------------------------------------------
# Ruleset compilation
# ---------------------------------------------------------------------------


class RulesetCompiler:
    """Compiles a whole ruleset, or fails as a unit (Rule Language §1.8)."""

    def __init__(self) -> None:
        self._rule_compiler = RuleCompiler()

    def compile_ruleset(
        self, ruleset: Any
    ) -> tuple[list[CompiledRule], set[str], set[str], list[str]]:
        """Compile every rule of a ruleset.

        Returns the compiled rules, the set of keywords the rules read, the
        subset of those that the response's `facts` object must carry, and
        those reported keywords in the order the live ruleset reads them.

        Problem Statement §8.2: the `facts` object carries "every feature and
        every built-in fact that an enabled rule of the live ruleset reads".
        Event fields are read by rules but are not echoed back, so they are
        kept apart.

        Raises CompilationError if any rule cannot be compiled.
        """
        compiled: list[CompiledRule] = []
        keywords: set[str] = set()
        for rule in ruleset.rules:
            if not rule.enabled:
                # A disabled rule is skipped completely, so it reads no facts.
                continue
            compiled_rule = self._rule_compiler.compile(rule)
            keywords |= collect_keywords(compiled_rule.when)
            compiled.append(compiled_rule)
        # Rule Language §1.2: lower priority is evaluated first, and ties are
        # broken by id in ascending code-point order.
        compiled.sort(key=lambda rule: (rule.priority, rule.id))

        # The facts are read in the order the rules read them: the rules in
        # evaluation order, each rule's conditions in the order written.
        # Event fields are read by the rules but are not echoed back, so
        # they are kept out of the reported order.
        ordered: list[str] = []
        for compiled_rule in compiled:
            for keyword in collect_keywords_in_order(compiled_rule.when):
                if keyword.startswith("event."):
                    continue
                if keyword not in ordered:
                    ordered.append(keyword)

        reported = {keyword for keyword in keywords if not keyword.startswith("event.")}
        return compiled, keywords, reported, ordered


def collect_keywords(condition: Any) -> set[str]:
    """Every keyword a condition tree reads."""
    found: set[str] = set()
    for keyword in collect_keywords_in_order(condition):
        found.add(keyword)
    return found


def collect_keywords_in_order(condition: Any) -> list[str]:
    """Every keyword a condition tree reads, in the order it reads them.

    The order follows the shape of the rule text: the conditions of a rule in
    the order they are written, and within a condition the branches in the
    order they are written. Rules are visited in evaluation order
    (`(priority, id)`), so the order of the whole set is the order in which
    the live ruleset first reads each fact.
    """
    ordered: list[str] = []

    def walk(node: Any) -> None:
        if not isinstance(node, dict):
            return
        fact = node.get("fact")
        if isinstance(fact, str) and fact not in ordered:
            ordered.append(fact)
        for key in ("all", "any"):
            for child in node.get(key, []) or []:
                walk(child)
        if "not" in node:
            walk(node["not"])

    walk(condition)
    return ordered
