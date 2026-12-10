"""Evaluate a compiled condition against a fact context (Rule Language §1.3–1.5).

Every condition is exactly true or false. There is no third value and nothing
ever raises an error (Rule Language §1.3). The operators are strict about types:
a fact of the wrong type makes the leaf false, and a surrounding `not` turns
that false into true, which is intended.
"""

from __future__ import annotations

import unicodedata
from typing import Any, Mapping, Optional

_MISSING = object()


class FactContext:
    """The facts a rule may read for one event.

    Values are looked up by keyword. A keyword the live ruleset does not read
    is never computed, and any keyword that is not in the table reads as
    missing.
    """

    def __init__(self, values: Mapping[str, Any]) -> None:
        self._values = dict(values)

    def get(self, keyword: str) -> Any:
        """The value of a keyword, or the missing sentinel."""
        if keyword not in self._values:
            return _MISSING
        return self._values[keyword]

    def as_dict(self) -> dict[str, Any]:
        """The facts to report in the response, with missing values as null."""
        return {
            keyword: (None if value is _MISSING else value)
            for keyword, value in self._values.items()
        }


#: Public alias so callers can test for a missing value.
MISSING = _MISSING


def is_missing(value: Any) -> bool:
    return value is _MISSING or value is None


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------


def _normalise_text(text: str) -> str:
    return unicodedata.normalize("NFC", text).lower()


def _same_type(fact: Any, value: Any) -> bool:
    """JSON type equality, with booleans kept apart from numbers."""
    if isinstance(fact, bool) or isinstance(value, bool):
        return isinstance(fact, bool) and isinstance(value, bool)
    if isinstance(fact, int) and isinstance(value, int):
        return True
    if isinstance(fact, str) and isinstance(value, str):
        return True
    if isinstance(fact, list) and isinstance(value, list):
        return True
    return False


def _element_equals(fact: Any, element: Any) -> bool:
    """Equality used inside `in` / `not_in`: types must match exactly."""
    if not _same_type(fact, element):
        return False
    if isinstance(fact, str):
        return fact == element
    if isinstance(fact, bool):
        return fact is element
    if isinstance(fact, int):
        return fact == element
    if isinstance(fact, list):
        return fact == element
    return False


def evaluate(condition: Any, facts: FactContext) -> bool:
    """Evaluate a compiled condition tree."""
    if not isinstance(condition, dict):
        return False

    if "all" in condition:
        children = condition.get("all") or []
        return all(evaluate(child, facts) for child in children)

    if "any" in condition:
        children = condition.get("any") or []
        return any(evaluate(child, facts) for child in children)

    if "not" in condition:
        return not evaluate(condition["not"], facts)

    if "fact" in condition:
        return _evaluate_leaf(condition, facts)

    return False


def _evaluate_leaf(condition: Mapping[str, Any], facts: FactContext) -> bool:
    keyword = condition.get("fact")
    op = condition.get("op")
    value = condition.get("value")

    if not isinstance(keyword, str) or not isinstance(op, str):
        return False

    fact = facts.get(keyword)

    if op == "is_missing":
        return is_missing(fact)

    # For every other operator the leaf is false if the fact is missing, null,
    # or of a type the operator or the value does not accept.
    if is_missing(fact):
        return False

    if op in ("eq", "neq"):
        if not _same_type(fact, value):
            return False
        equal = _element_equals(fact, value)
        return equal if op == "eq" else not equal

    if op in ("gt", "gte", "lt", "lte"):
        if isinstance(fact, bool) or not isinstance(fact, int):
            return False
        if isinstance(value, bool) or not isinstance(value, int):
            return False
        if op == "gt":
            return fact > value
        if op == "gte":
            return fact >= value
        if op == "lt":
            return fact < value
        return fact <= value

    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        found = any(_element_equals(fact, element) for element in value)
        return found if op == "in" else not found

    if op == "contains_any":
        if not isinstance(value, list):
            return False
        if not isinstance(fact, str):
            return False
        haystack = _normalise_text(fact)
        for element in value:
            if not isinstance(element, str):
                continue
            if _normalise_text(element) in haystack:
                return True
        return False

    return False


def referenced_keywords(condition: Any) -> set[str]:
    """Every keyword a condition tree reads."""
    found: set[str] = set()
    if isinstance(condition, dict):
        if isinstance(condition.get("fact"), str):
            found.add(condition["fact"])
        for key in ("all", "any"):
            for child in condition.get(key) or []:
                found |= referenced_keywords(child)
        if "not" in condition:
            found |= referenced_keywords(condition["not"])
    return found
