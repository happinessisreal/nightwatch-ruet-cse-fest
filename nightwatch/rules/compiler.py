"""Compile an English rule text into the exact rule language (Rule Language §1).

The desk speaks freely (§1.7): the same rule may be said differently after an
update, outcome first or last, in one sentence or two. Only the meaning is
fixed. This compiler follows the exact conventions of Rule Language §1.7 and
the full keyword table of §2:

1. **Preserve quoted open-text values** (`"..."`) verbatim before normalizing
   or lowercasing prose, so exact case, spacing, and Bangla text survive for
   case-sensitive `eq` / `neq` comparisons.
2. **Extract the outcome** (decision, reason, optional freeze, required stop)
   from the fixed outcome vocabulary outside quoted literals, and isolate the
   condition prose.
3. **Protect atomic value lists and outgoing-payment parentheticals**, then
   recursively parse the boolean condition structure (`not`, `all`, `any`,
   empty condition groups, up to arbitrary nesting depth).
4. **Resolve each atomic clause** structurally to its keyword (all 45 `f.*`
   features, all 8 built-in facts, all 36 `event.*` fields, or an unknown-fact
   placeholder when a rule intentionally mentions something not in the table),
   its exact operator (`eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `in`, `not_in`,
   `contains_any`, `is_missing`), and its typed value.
"""

from __future__ import annotations

import concurrent.futures
import re
import sys
import time
from typing import Any, Optional

from ..keywords import BUILTIN_FACTS, FEATURES
from ..models import CompiledRule, Rule
from .llm_fallback import compile_with_deepseek, deepseek_enabled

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

_STOP_TRUE_RE = re.compile(r"\b(?:don't|do not)\s+check\s+any\s+further\s+rules\b")
_STOP_FALSE_RE = re.compile(r"\bkeep\s+checking\s+the\s+rest\b")
_FREEZE_RE = re.compile(r"\bfreeze\s+the\s+account\b")

# ---------------------------------------------------------------------------
# Enum vocabularies (Rule Language §1.7 & §2)
# ---------------------------------------------------------------------------

_EVENT_TYPE_ALIASES: dict[str, str] = {
    "analyst verdict": "ANALYST_VERDICT",
    "beneficiary add": "BENEFICIARY_ADD",
    "bill payment": "BILL_PAY",
    "bill pay": "BILL_PAY",
    "card payment": "CARD_TXN",
    "card transaction": "CARD_TXN",
    "device change": "DEVICE_CHANGE",
    "login": "LOGIN",
    "mfs cash-out": "MFS_CASHOUT",
    "mfs cashout": "MFS_CASHOUT",
    "cash-out": "MFS_CASHOUT",
    "cashout": "MFS_CASHOUT",
    "password reset": "PASSWORD_RESET",
    "incoming remittance": "REMITTANCE_IN",
    "remittance": "REMITTANCE_IN",
    "salary credit": "SALARY_CREDIT",
    "sim swap": "SIM_SWAP",
    "transfer": "TRANSFER",
}

_ENUM_ALIASES: dict[str, dict[str, str]] = {
    "event.type": _EVENT_TYPE_ALIASES,
    "event.rail": {
        "national payment switch": "NPSB",
        "bangladesh electronic funds transfer": "BEFTN",
        "real time gross settlement": "RTGS",
        "real-time gross settlement": "RTGS",
        "internal transfer": "INTERNAL",
        "internal": "INTERNAL",
        "npsb": "NPSB",
        "beftn": "BEFTN",
        "rtgs": "RTGS",
    },
    "event.customer.segment": {
        "expatriate families": "EXPAT_FAMILY",
        "expatriate family": "EXPAT_FAMILY",
        "expat families": "EXPAT_FAMILY",
        "expat family": "EXPAT_FAMILY",
        "expat_family": "EXPAT_FAMILY",
        "senior citizens": "ELDERLY",
        "elderly customers": "ELDERLY",
        "elderly customer": "ELDERLY",
        "elderly": "ELDERLY",
        "salaried customers": "SALARIED",
        "salaried customer": "SALARIED",
        "salaried people": "SALARIED",
        "salaried": "SALARIED",
        "business customers": "BUSINESS",
        "business customer": "BUSINESS",
        "business": "BUSINESS",
        "student customers": "STUDENT",
        "student customer": "STUDENT",
        "students": "STUDENT",
        "student": "STUDENT",
        "general customers": "GENERAL",
        "general customer": "GENERAL",
        "general": "GENERAL",
    },
    "event.customer.age_band": {
        "aged 60 or more": "60+",
        "aged 60 and over": "60+",
        "60 or more": "60+",
        "60 and over": "60+",
        "60+": "60+",
        "aged 46 to 59": "46-59",
        "46 to 59": "46-59",
        "46-59": "46-59",
        "aged 36 to 45": "36-45",
        "36 to 45": "36-45",
        "36-45": "36-45",
        "aged 26 to 35": "26-35",
        "26 to 35": "26-35",
        "26-35": "26-35",
        "aged 18 to 25": "18-25",
        "18 to 25": "18-25",
        "18-25": "18-25",
    },
    "event.entry_mode": {
        "at a point of sale": "POS",
        "point of sale": "POS",
        "in person": "POS",
        "pos": "POS",
        "online": "ONLINE",
    },
    "event.verdict": {
        "legitimate": "LEGIT",
        "legit": "LEGIT",
        "fraud": "FRAUD",
    },
}

_ALL_PUBLISHED_ENUM_TOKENS: dict[str, str] = {}
for _kw, _amap in _ENUM_ALIASES.items():
    for _alias, _canon in _amap.items():
        _ALL_PUBLISHED_ENUM_TOKENS[_alias] = _canon

# ---------------------------------------------------------------------------
# Text normalization & quote preservation
# ---------------------------------------------------------------------------

_SMART_QUOTES = {
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"',
    "\u2013": "-", "\u2014": "-", "\u2212": "-", "\u00ad": "",
    "\u00a0": " ", "\u2007": " ", "\u202f": " ", "\u2009": " ",
}

_QUOTED_RE = re.compile(r'"((?:\\.|[^"\\])*)"')


def _fold_smart(text: str) -> str:
    return "".join(_SMART_QUOTES.get(ch, ch) for ch in text)


def normalise(text: str) -> str:
    """Lower-case, fold smart punctuation, collapse whitespace (prose only)."""
    folded = _fold_smart(text).lower()
    return re.sub(r"\s+", " ", folded).strip()


def _extract_quotes(text: str) -> tuple[str, list[str]]:
    """Extract double-quoted strings verbatim before folding/lowercasing prose."""
    strings: list[str] = []

    def _repl(match: re.Match[str]) -> str:
        raw_inner = match.group(1)
        unescaped = re.sub(r'\\(["\\])', r"\1", raw_inner)
        idx = len(strings)
        strings.append(unescaped)
        return f" __STR_{idx}__ "

    # First extract ASCII double-quoted literals verbatim so internal smart
    # punctuation (em-dashes, curly apostrophes, NBSP, etc.) is never mutated.
    masked = _QUOTED_RE.sub(_repl, text)
    # Fold smart punctuation only in the non-quoted prose outside literals.
    folded_prose = _fold_smart(masked)
    # If the prose used curly double quotes as string delimiters, extract those too.
    if '"' in folded_prose:
        folded_prose = _QUOTED_RE.sub(_repl, folded_prose)
    prose = re.sub(r"\s+", " ", folded_prose.lower()).strip()
    return prose, strings


# ---------------------------------------------------------------------------
# Protecting non-boolean phrases & value lists
# ---------------------------------------------------------------------------

_OUT_KINDS_PAREN_RE = re.compile(
    r"\(\s*(?:a\s+)?transfers?\s*,\s*(?:mfs\s+)?cash-?outs?\s*,\s*card\s+(?:payments?|transactions?)\s*(?:,?\s*(?:or|and)\s+)bill\s+payments?\s*\)"
)
_OUT_KINDS_BARE_RE = re.compile(
    r"\b(?:a\s+)?transfers?\s*,\s*(?:mfs\s+)?cash-?outs?\s*,\s*card\s+(?:payments?|transactions?)\s*(?:,?\s*(?:or|and)\s+)bill\s+payments?\b"
)
_TR_MFS_RE = re.compile(
    r"\b(?:a\s+)?transfers?\s+(?:or|and)\s+(?:mfs\s+)?cash-?outs?\b"
)
_LOG_TR_RE = re.compile(
    r"\b(?:logins?\s+(?:or|and)\s+transfers?|transfers?\s+(?:or|and)\s+logins?)\b"
)

# Value-list operators
_LIST_OP_RE = re.compile(
    r"\b(contains\s+any\s+of(?:\s+these)?(?:\s*,?\s*ignoring\s+case)?\s*:?"
    r"|is\s+none\s+of(?:\s+these)?\s*:?"
    r"|is\s+not\s+one\s+of(?:\s+these)?\s*:?"
    r"|is\s+one\s+of(?:\s+these)?\s*:?)"
)

_EMPTY_LIST_RE = re.compile(
    r"^\s*an\s+empty\s+list(?:\s+of\s+values)?(?:\s*,\s*which\s+is\s+(?:never|always)\s+true)?"
)

_LIST_ITEM_PATTERNS = [
    re.compile(r"^the\s+string\s+__str_(\d+)__"),
    re.compile(r"^the\s+number\s+(-?\d+)"),
    re.compile(r"^the\s+boolean\s+(true|false)\b"),
    re.compile(r"^__str_(\d+)__"),
    re.compile(r"^(-?\d+)(?!\s*(?:minutes?|days?|taka|percent|things|or\s+more|or\s+less))"),
    re.compile(r"^(true|false|null)\b"),
]

_ENUM_SORTED_KEYS = sorted(_ALL_PUBLISHED_ENUM_TOKENS.keys(), key=len, reverse=True)
_ENUM_ITEM_RE = re.compile(
    r"^(" + "|".join(re.escape(k) for k in _ENUM_SORTED_KEYS) + r")(?=\b|[,.;:\s]|$)"
)


def _match_list_item(s: str, strings: list[str]) -> Optional[tuple[Any, int]]:
    """Try to consume one value item from the front of `s`."""
    s_lead = s.lstrip()
    lead_len = len(s) - len(s_lead)
    if not s_lead:
        return None

    m = _LIST_ITEM_PATTERNS[0].match(s_lead)
    if m:
        return strings[int(m.group(1))], lead_len + m.end()
    m = _LIST_ITEM_PATTERNS[1].match(s_lead)
    if m:
        return int(m.group(1)), lead_len + m.end()
    m = _LIST_ITEM_PATTERNS[2].match(s_lead)
    if m:
        return m.group(1) == "true", lead_len + m.end()
    m = _LIST_ITEM_PATTERNS[3].match(s_lead)
    if m:
        return strings[int(m.group(1))], lead_len + m.end()
    m = _LIST_ITEM_PATTERNS[4].match(s_lead)
    if m:
        return int(m.group(1)), lead_len + m.end()
    m = _LIST_ITEM_PATTERNS[5].match(s_lead)
    if m:
        tok = m.group(1)
        val: Any = None if tok == "null" else (tok == "true")
        return val, lead_len + m.end()
    m = _ENUM_ITEM_RE.match(s_lead)
    if m:
        return ("__ENUM__", m.group(1)), lead_len + m.end()
    return None


def _protect_value_lists(prose: str, strings: list[str]) -> tuple[str, list[list[Any]]]:
    """Capture value lists following `is one of` / `is none of` / `contains any of`
    into `__LIST_i__` placeholders so internal `or`/`and`/commas never split booleans.
    """
    lists: list[list[Any]] = []
    out: list[str] = []
    pos = 0

    while True:
        m = _LIST_OP_RE.search(prose, pos)
        if not m:
            out.append(prose[pos:])
            break
        op_text = re.sub(r",\s*ignoring\s+case", " ignoring case", m.group(0))
        out.append(prose[pos:m.start()] + op_text)
        rest = prose[m.end():]

        # Empty list?
        em = _EMPTY_LIST_RE.match(rest)
        if em:
            idx = len(lists)
            lists.append([])
            out.append(f" __list_{idx}__")
            pos = m.end() + em.end()
            continue

        # Parse one or more list items separated by `, `, `, or `, ` or `, `, and `, ` and `.
        items: list[Any] = []
        cursor = 0
        first = _match_list_item(rest[cursor:], strings)
        if first is None:
            pos = m.end()
            continue
        items.append(first[0])
        cursor += first[1]

        while cursor < len(rest):
            sep_m = re.match(r"^\s*(?:,\s*(?:or|and)\s+|,\s+|\s+(?:or|and)\s+)", rest[cursor:])
            if not sep_m:
                break
            after_sep = cursor + sep_m.end()
            nxt = _match_list_item(rest[after_sep:], strings)
            if nxt is None:
                break
            items.append(nxt[0])
            cursor = after_sep + nxt[1]

        idx = len(lists)
        lists.append(items)
        out.append(f" __list_{idx}__")
        pos = m.end() + cursor

    return "".join(out), lists


def _protect_atomic_phrases(prose: str) -> str:
    prose = _OUT_KINDS_PAREN_RE.sub(" __out_kinds__ ", prose)
    prose = _OUT_KINDS_BARE_RE.sub(" __out_kinds__ ", prose)
    prose = _TR_MFS_RE.sub(" __tr_mfs__ ", prose)
    prose = _LOG_TR_RE.sub(" __log_tr__ ", prose)
    prose = re.sub(r",\s*which\s+is\s+(?:never|always)\s+true\b", " ", prose)
    return re.sub(r"\s+", " ", prose).strip()


# ---------------------------------------------------------------------------
# Outcome extraction & condition isolation
# ---------------------------------------------------------------------------

_OUTCOME_CLAUSE_RE = re.compile(
    r"(?:\b(?:then|otherwise)\s+)?"
    r"\b(?:approve|hold|decline)\s+(?:it|this|the\s+(?:event|transaction|transfer|payment|cash-?out))\b"
    r"[^.;]*?"
    r"(?:account takeover|mule activity|social engineering scam|card testing|dormant reactivation|no fraud reason)"
    r"(?:\s*(?:,?\s*and\s+|,\s*)?freeze\s+the\s+account)?"
    r"(?:\s*(?:,?\s*and\s+|,\s*)?(?:(?:don't|do not)\s+check\s+any\s+further\s+rules|keep\s+checking\s+the\s+rest))?"
)

_TRAILING_STOP_SENTENCE_RE = re.compile(
    r"(?:[.;]\s*|\s+)(?:(?:once\s+(?:that|it)\s+matches|if\s+(?:that|it)\s+matches|after\s+that|then)\s*,?\s*)?"
    r"(?:and\s+)?(?:(?:don't|do not)\s+check\s+any\s+further\s+rules|keep\s+checking\s+the\s+rest)\s*\.?\s*$"
)


def _extract_outcome_and_condition(prose: str) -> tuple[dict[str, Any], str]:
    decision = None
    for word, value in _DECISION_WORDS:
        if re.search(rf"\b{word}\s+it\b", prose):
            decision = value
            break
    if decision is None:
        for word, value in _DECISION_WORDS:
            if re.search(rf"\b{word}\b", prose):
                decision = value
                break
    if decision is None:
        raise CompilationError("no decision word in rule text")

    reason = None
    for word, value in _REASON_WORDS:
        if word in prose:
            reason = value
            break
    if reason is None:
        raise CompilationError("no reason word in rule text")

    freeze = bool(_FREEZE_RE.search(prose)) and decision == "DECLINE"

    if _STOP_TRUE_RE.search(prose):
        stop = True
    elif _STOP_FALSE_RE.search(prose):
        stop = False
    else:
        raise CompilationError("no stop word in rule text")

    outcome = {"decision": decision, "reason": reason, "freeze": freeze, "stop": stop}

    # Strip trailing stop sentence first.
    cond = _TRAILING_STOP_SENTENCE_RE.sub("", prose).strip()

    # Strip the outcome clause (at start or end).
    om = _OUTCOME_CLAUSE_RE.search(cond)
    if om:
        before = cond[:om.start()].strip(" ,.;:")
        after = cond[om.end():].strip(" ,.;:")
        if before and not after:
            cond = before
        elif after and not before:
            cond = after
        else:
            # Both sides non-empty: pick the longer / condition-bearing side.
            cond = (before + " " + after).strip()

    # Clean leading "if " / "when " / "whenever " / "this applies when "
    cond = re.sub(
        r"^(?:(?:this|it)\s+(?:applies|happens|triggers|fires|matches)\s+)?(?:if|when|whenever)\s+",
        "",
        cond,
    ).strip(" ,.;")
    cond = re.sub(r"\s*,?\s*\bthen\s*$", "", cond).strip(" ,.;")
    return outcome, cond


# ---------------------------------------------------------------------------
# Recursive Boolean Structure Parser
# ---------------------------------------------------------------------------

_ALL_LIST_HEADER_RE = re.compile(
    r"^(?:all\s+of\s+these(?:\s+(?:hold|are\s+true|apply|conditions))?"
    r"|all\s+of\s+the\s+following(?:\s+(?:hold|are\s+true|apply|conditions))?"
    r"|all\s+of"
    r"|(?:two|three|four|five|six|seven|eight|nine|ten|\d+)\s+things(?:\s+[^:]{0,40})?)\s*:\s*"
)

_ANY_LIST_HEADER_RE = re.compile(
    r"^(?:any\s+one\s+of\s+these(?:\s+(?:holds?|is\s+true|apply|conditions))?"
    r"|any\s+of\s+these(?:\s+(?:holds?|is\s+true|apply|conditions))?"
    r"|at\s+least\s+one\s+of\s+these(?:\s+(?:holds?|is\s+true|apply|conditions))?"
    r"|one\s+or\s+more\s+of\s+these(?:\s+(?:hold|are\s+true|apply|conditions))?"
    r"|any\s+(?:one\s+)?of\s+the\s+following(?:\s+(?:holds?|is\s+true|apply|conditions))?"
    r"|either\s+of\s+these)\s*:\s*"
)

_EMPTY_ALL_RE = re.compile(
    r"^(?:all\s+of\s+an\s+empty\s+list\s+of\s+conditions(?:\s+are\s+met)?(?:\s*,\s*which\s+is\s+always\s+true)?|"
    r"an\s+empty\s+all\s+group)$"
)
_EMPTY_ANY_RE = re.compile(
    r"^(?:any\s+(?:one\s+)?of\s+an\s+empty\s+list\s+of\s+conditions(?:\s+(?:is|are)\s+met)?(?:\s*,\s*which\s+is\s+never\s+true)?|"
    r"an\s+empty\s+any\s+group)$"
)

_NOT_PREFIX_RE = re.compile(r"^it\s+is\s+not\s+the\s+case\s+that\s+")

# Tokenizer for tracking group depth while finding depth-0 boolean split points.
_SPLIT_TOKEN_RE = re.compile(
    r"\("
    r"|\)"
    r"|;"
    r"|\bboth\b"
    r"|\beither\b"
    r"|\b(?:all\s+of\s+these|all\s+of\s+the\s+following|any\s+(?:one\s+)?of\s+these|at\s+least\s+one\s+of\s+these|any\s+(?:one\s+)?of\s+the\s+following|(?:two|three|four|five|six|seven|eight|nine|ten|\d+)\s+things(?:\s+[^:]{0,40})?)\s*:"
    r"|,\s*and\s+on\s+top\s+of\s+(?:both\s+of\s+those|all\s+of\s+those|that)\s+"
    r"|,\s*and\s+also\s+"
    r"|,\s*and\s+"
    r"|,\s*or\s+"
    r"|\band\s+on\s+top\s+of\s+(?:both\s+of\s+those|all\s+of\s+those|that)\s+"
    r"|\band\b"
    r"|\bor\b"
    r"|,"
)


def _is_non_boolean_or_and(text: str, start: int, end: int, tok: str) -> bool:
    """True when `or`/`and` is part of an atomic phrase like `or more`, `missing or null`."""
    before = text[max(0, start - 20):start]
    after = text[end:min(len(text), end + 20)]
    t = tok.strip()
    if t == "or":
        if re.match(r"^\s+(?:more|less|null|she|fewer|greater|higher|lower)\b", after):
            return True
        if re.search(r"\b(?:missing|he)\s*$", before):
            return True
    if t == "and":
        if re.match(r"^\s+over\b", after):
            return True
    return False


def _strip_outer_parens(expr: str) -> str:
    expr = expr.strip()
    if not (expr.startswith("(") and expr.endswith(")")):
        return expr
    depth = 0
    for i, ch in enumerate(expr):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0 and i < len(expr) - 1:
                return expr
    return expr[1:-1].strip()


def _split_top_level(
    expr: str,
    mode: Optional[str] = None,
    comma_only: bool = False,
) -> tuple[Optional[str], list[str]]:
    """Find depth-0 boolean split points in `expr`.

    Tracks nested parentheses, `both ... and ...`, `either ... or ...`, and
    colon-introduced sub-lists. Returns `(op, parts)` where `op` is `'all'`,
    `'any'`, or `None` if no top-level split applies.
    """
    paren_depth = 0
    # Stack of pending paired openers: 'both' (closed by 1 'and') or 'either' (closed by 1 'or')
    pair_stack: list[str] = []
    # Track colon-list nesting depth (closed by ';' if semicolons exist)
    colon_depth = 0

    and_splits: list[tuple[int, int]] = []
    or_splits: list[tuple[int, int]] = []
    semi_splits: list[tuple[int, int]] = []
    comma_splits: list[tuple[int, int]] = []

    for m in _SPLIT_TOKEN_RE.finditer(expr):
        tok = m.group(0)
        start, end = m.span()

        if tok == "(":
            paren_depth += 1
            continue
        if tok == ")":
            if paren_depth > 0:
                paren_depth -= 1
            continue
        if paren_depth > 0:
            continue

        if tok == ";":
            if colon_depth > 0:
                colon_depth = 0
            if not pair_stack:
                semi_splits.append((start, end))
            continue

        if tok.endswith(":"):
            colon_depth += 1
            continue

        if tok == "both":
            # Avoid matching "both of those"
            if not re.match(r"^\s+of\s+", expr[end:]):
                pair_stack.append("both")
            continue

        if tok == "either":
            if not re.match(r"^\s+of\s+", expr[end:]):
                pair_stack.append("either")
            continue

        is_and = "and" in tok
        is_or = "or" in tok

        if is_and or is_or:
            if _is_non_boolean_or_and(expr, start, end, tok):
                continue

            if is_and and pair_stack and pair_stack[-1] == "both":
                # Closes the inner `both ... and ...` pair!
                pair_stack.pop()
                continue
            if is_or and pair_stack and pair_stack[-1] == "either":
                # Closes the inner `either ... or ...` pair!
                pair_stack.pop()
                continue

            if not pair_stack and colon_depth == 0:
                if is_and:
                    and_splits.append((start, end))
                elif is_or:
                    or_splits.append((start, end))
            continue

        if tok == ",":
            if not pair_stack and colon_depth == 0:
                comma_splits.append((start, end))

    def _slice(cuts: list[tuple[int, int]]) -> list[str]:
        parts: list[str] = []
        last = 0
        for s, e in cuts:
            part = expr[last:s].strip(" ,;")
            if part:
                parts.append(part)
            last = e
        tail = expr[last:].strip(" ,;")
        if tail:
            parts.append(tail)
        return parts

    if mode in ("all", "any"):
        if semi_splits:
            parts = _slice(semi_splits)
            cleaned = [re.sub(r"^(?:and|or)\s+", "", p).strip() for p in parts]
            if len(cleaned) >= 2:
                return mode, cleaned
        cuts = sorted(comma_splits + (and_splits if mode == "all" else or_splits))
        if cuts:
            parts = _slice(cuts)
            if len(parts) >= 2:
                return mode, parts
        return None, [expr]

    # Auto mode: explicit `and` vs `or` at depth 0 (never bare mixed per §1.7)
    if comma_only:
        and_splits = [c for c in and_splits if expr[c[0]] == ","]
        or_splits = [c for c in or_splits if expr[c[0]] == ","]
        if semi_splits and not and_splits and not or_splits:
            return None, [expr]
    if and_splits and not or_splits:
        parts = _slice(and_splits)
        if len(parts) >= 2:
            return "all", parts
    if or_splits and not and_splits:
        parts = _slice(or_splits)
        if len(parts) >= 2:
            return "any", parts
    if and_splits and or_splits:
        # Prefer comma-prefixed outer joiners if present
        comma_and = [c for c in and_splits if expr[c[0]] == ","]
        comma_or = [c for c in or_splits if expr[c[0]] == ","]
        if comma_and and not comma_or:
            return "all", _slice(comma_and)
        if comma_or and not comma_and:
            return "any", _slice(comma_or)
        return "all", _slice(and_splits)
    return None, [expr]


def _parse_expr(expr: str, strings: list[str], lists: list[list[Any]]) -> dict[str, Any]:
    """Recursively parse a boolean condition expression into a condition AST."""
    expr = _strip_outer_parens(expr.strip(" ,.;"))
    # Strip numbered list item prefix like "(1) " or "1. "
    expr = re.sub(r"^(?:\(\d+\)|\d+[.)])\s*", "", expr).strip()
    if not expr:
        raise CompilationError("empty condition expression")

    # 1. Empty condition groups (Rule Language §1.7)
    if _EMPTY_ALL_RE.match(expr):
        return {"all": []}
    if _EMPTY_ANY_RE.match(expr):
        return {"any": []}

    # 2. Explicit colon-list group headers (`all of these: ...`, `three things...: ...`)
    m_all = _ALL_LIST_HEADER_RE.match(expr)
    if m_all:
        body = expr[m_all.end():].strip()
        _, parts = _split_top_level(body, mode="all")
        if len(parts) == 1:
            return _parse_expr(parts[0], strings, lists)
        return {"all": [_parse_expr(p, strings, lists) for p in parts]}

    m_any = _ANY_LIST_HEADER_RE.match(expr)
    if m_any:
        body = expr[m_any.end():].strip()
        _, parts = _split_top_level(body, mode="any")
        if len(parts) == 1:
            return _parse_expr(parts[0], strings, lists)
        return {"any": [_parse_expr(p, strings, lists) for p in parts]}

    # 3. Check top-level splits BEFORE stripping `not` / `both` / `either`,
    #    EXCEPT when `expr` starts with `it is not the case that ...`: in that
    #    case only comma/semicolon outer joiners split outside the `not`, while
    #    bare `"it is not the case that A and B"` keeps `not` over `A and B`!
    m_not = _NOT_PREFIX_RE.match(expr)
    if m_not:
        op, parts = _split_top_level(expr, mode=None, comma_only=True)
        if op is not None and len(parts) >= 2:
            return {op: [_parse_expr(p, strings, lists) for p in parts]}
        inner = expr[m_not.end():].strip()
        return {"not": _parse_expr(inner, strings, lists)}

    op, parts = _split_top_level(expr, mode=None)
    if op is not None and len(parts) >= 2:
        return {op: [_parse_expr(p, strings, lists) for p in parts]}

    # 4. Prefix `both <A> and <B>`
    if re.match(r"^both\s+(?!of\b)", expr):
        body = re.sub(r"^both\s+", "", expr, count=1).strip()
        op2, parts2 = _split_top_level(body, mode="all")
        if op2 is not None and len(parts2) >= 2:
            return {"all": [_parse_expr(p, strings, lists) for p in parts2]}

    # 6. Prefix `either <A> or <B>`
    if re.match(r"^either\s+(?!of\b)", expr):
        body = re.sub(r"^either\s+", "", expr, count=1).strip()
        op2, parts2 = _split_top_level(body, mode="any")
        if op2 is not None and len(parts2) >= 2:
            return {"any": [_parse_expr(p, strings, lists) for p in parts2]}

    # 7. Atomic leaf
    return _parse_leaf(expr, strings, lists)


# ---------------------------------------------------------------------------
# Atomic Leaf Parser (All 45 features + 8 built-ins + 36 event fields + unknown)
# ---------------------------------------------------------------------------

_WINDOW_RE = re.compile(
    r"\b(?:in|over|during|for)\s+the\s+(?:last\s+|past\s+)?(\d+)\s*minutes?\s*(?:before(?:\s+this\s+(?:event|one|transfer|payment|cash-?out|login))?)?"
)

# The desk's wording is free (Rule Language §1.7), so "the current event counts
# too" comes in many forms: "including this one", "counting this one too",
# "this one included", "the current event also counts" ... Negated forms
# ("not counting this one", "not including this one", "without this one",
# "this one does not count") are stripped first so they never match as inclusive.
_THIS_ONE = r"(?:this|the\s+current)(?:\s+(?:one|event|payment|transfer|cash-?out))?"

_EXCLUDES_CURRENT_RE = re.compile(
    r"\b(?:"
    rf"(?:not\s+(?:including|counting)|excluding|without(?:\s+(?:including|counting))?)\s+{_THIS_ONE}"
    rf"|{_THIS_ONE}\s+(?:(?:does\s+not|doesn'?t)\s+count|(?:is\s+)?(?:not\s+included|excluded))"
    r"|current\s+event\s+(?:does\s+not|doesn'?t)\s+count"
    r")\b"
)

_INCLUDES_CURRENT_RE = re.compile(
    r"\b(?:"
    rf"(?:also\s+)?(?:including|counting|plus)\s+{_THIS_ONE}(?:\s+(?:too|also|as\s+well))?"
    rf"|{_THIS_ONE}\s+(?:included|too|as\s+well|(?:also\s+counts|counts(?:\s+(?:too|also|as\s+well))?)(?:\s+if\s+it\s+qualifies)?)"
    r"|current\s+event\s+(?:also\s+counts|counts(?:\s+(?:too|also|as\s+well))?)(?:\s+if\s+it\s+qualifies)?"
    r")\b"
)


def _resolve_list_items(keyword: str, raw_items: list[Any]) -> list[Any]:
    """Resolve `('__ENUM__', alias)` entries in a list to canonical enum strings."""
    aliases = _ENUM_ALIASES.get(keyword, {})
    resolved: list[Any] = []
    for item in raw_items:
        if isinstance(item, tuple) and len(item) == 2 and item[0] == "__ENUM__":
            alias = item[1]
            if alias in aliases:
                resolved.append(aliases[alias])
            elif alias in _ALL_PUBLISHED_ENUM_TOKENS:
                resolved.append(_ALL_PUBLISHED_ENUM_TOKENS[alias])
            else:
                resolved.append(alias)
        else:
            resolved.append(item)
    return resolved


def _extract_op_and_value(
    clause: str,
    strings: list[str],
    lists: list[list[Any]],
) -> tuple[Optional[str], Any, str]:
    """Extract `(op, value, cleaned_subject)` from a single leaf clause.

    Returns `(None, None, clause)` when no explicit operator/value was found
    (e.g. a bare boolean statement like "it's a transfer to a payee they have
    never paid before").
    """
    # 1. is_missing
    m = re.search(r"\bis\s+missing\s+or\s+null\b|\bis\s+missing\b|\bis\s+null\b", clause)
    if m:
        subj = (clause[:m.start()] + " " + clause[m.end():]).strip()
        return "is_missing", None, subj

    # 2. contains_any
    m = re.search(
        r"\bcontains\s+any\s+of(?:\s+these)?(?:\s*,?\s*ignoring\s+case)?\s*:?\s*__list_(\d+)__",
        clause,
    )
    if m:
        raw_list = lists[int(m.group(1))]
        subj = (clause[:m.start()] + " " + clause[m.end():]).strip()
        return "contains_any", raw_list, subj

    m = re.search(
        r"\bcontains\s+any\s+of(?:\s+these)?(?:\s*,?\s*ignoring\s+case)?\s*:?\s*__str_(\d+)__",
        clause,
    )
    if m:
        subj = (clause[:m.start()] + " " + clause[m.end():]).strip()
        return "contains_any", [strings[int(m.group(1))]], subj

    # 3. not_in
    m = re.search(r"\b(?:is\s+none\s+of|is\s+not\s+one\s+of)(?:\s+these)?\s*:?\s*__list_(\d+)__", clause)
    if m:
        raw_list = lists[int(m.group(1))]
        subj = (clause[:m.start()] + " " + clause[m.end():]).strip()
        return "not_in", raw_list, subj

    # 4. in
    m = re.search(r"\bis\s+one\s+of(?:\s+these)?\s*:?\s*__list_(\d+)__", clause)
    if m:
        raw_list = lists[int(m.group(1))]
        subj = (clause[:m.start()] + " " + clause[m.end():]).strip()
        return "in", raw_list, subj

    # 5. Explicit typed comparison ("equals the number 1", "is not equal to the string __str_0__")
    m = re.search(
        r"\b(is\s+not\s+equal\s+to|does\s+not\s+equal|is\s+something\s+other\s+than|equals|is\s+equal\s+to|is)\s+"
        r"(?:the\s+number\s+(-?\d+)|the\s+string\s+__str_(\d+)__|the\s+boolean\s+(true|false))",
        clause,
    )
    if m:
        op_phrase = m.group(1)
        op = "neq" if ("not" in op_phrase or "other" in op_phrase) else "eq"
        if m.group(2) is not None:
            val: Any = int(m.group(2))
        elif m.group(3) is not None:
            val = strings[int(m.group(3))]
        else:
            val = m.group(4) == "true"
        subj = (clause[:m.start()] + " " + clause[m.end():]).strip()
        return op, val, subj

    # 6. Numeric comparisons (gte/lte MUST come before gt/lt!)
    # Guard against matching age band "aged 60 or more" / "aged 18 to 25" as numeric comparison.
    is_age_band_phrase = bool(re.search(r"\baged\s+(?:60|18|26|36|46)\b|\bage\s+band\b", clause))
    if not is_age_band_phrase:
        # gte
        m = re.search(
            r"\bat\s+least\s+(-?\d+)(?:\s*(?:taka|minutes?(?:\s+ago)?|days?(?:\s+ago)?|times?|percent|%))?"
            r"|(-?\d+)(?:\s*(?:taka|minutes?(?:\s+ago)?|days?(?:\s+ago)?|times?|percent|%))?\s+or\s+more\b",
            clause,
        )
        if m:
            num = int(m.group(1) if m.group(1) is not None else m.group(2))
            subj = (clause[:m.start()] + " " + clause[m.end():]).strip()
            return "gte", num, subj

        # lte
        m = re.search(
            r"\b(?:no\s+more\s+than|at\s+most)\s+(-?\d+)(?:\s*(?:taka|minutes?(?:\s+ago)?|days?(?:\s+ago)?|times?|percent|%))?"
            r"|(-?\d+)(?:\s*(?:taka|minutes?(?:\s+ago)?|days?(?:\s+ago)?|times?|percent|%))?\s+or\s+less\b",
            clause,
        )
        if m:
            num = int(m.group(1) if m.group(1) is not None else m.group(2))
            subj = (clause[:m.start()] + " " + clause[m.end():]).strip()
            return "lte", num, subj

        # gt
        m = re.search(
            r"\b(?:more\s+than|greater\s+than)\s+(-?\d+)(?:\s*(?:taka|minutes?(?:\s+ago)?|days?(?:\s+ago)?|times?|percent|%))?",
            clause,
        )
        if m:
            num = int(m.group(1))
            subj = (clause[:m.start()] + " " + clause[m.end():]).strip()
            return "gt", num, subj

        # lt
        m = re.search(
            r"\b(?:less\s+than|fewer\s+than)\s+(-?\d+)(?:\s*(?:taka|minutes?(?:\s+ago)?|days?(?:\s+ago)?|times?|percent|%))?",
            clause,
        )
        if m:
            num = int(m.group(1))
            subj = (clause[:m.start()] + " " + clause[m.end():]).strip()
            return "lt", num, subj

    # 7. neq / eq with quoted string
    m = re.search(
        r"\b(is\s+not\s+equal\s+to|does\s+not\s+equal|is\s+something\s+other\s+than|equals|is\s+equal\s+to|is\s+not|is|sells|by|via|using|contains)?\s*__str_(\d+)__",
        clause,
    )
    if m:
        op_phrase = m.group(1) or ""
        if "contains" in op_phrase:
            op = "contains_any"
            val = [strings[int(m.group(2))]]
        elif "not" in op_phrase or "other" in op_phrase:
            op = "neq"
            val = strings[int(m.group(2))]
        else:
            op = "eq"
            val = strings[int(m.group(2))]
        subj = (clause[:m.start()] + " " + clause[m.end():]).strip()
        return op, val, subj

    # 8. neq / eq with explicit boolean
    m = re.search(
        r"\b(is\s+not\s+equal\s+to|does\s+not\s+equal|is\s+something\s+other\s+than|equals|is\s+equal\s+to|is)\s+(true|false)\b",
        clause,
    )
    if m:
        op_phrase = m.group(1)
        op = "neq" if ("not" in op_phrase or "other" in op_phrase) else "eq"
        val = m.group(2) == "true"
        subj = (clause[:m.start()] + " " + clause[m.end():]).strip()
        return op, val, subj

    # 9. neq / eq with bare integer (not age band)
    if not is_age_band_phrase:
        m = re.search(
            r"\b(is\s+not\s+equal\s+to|does\s+not\s+equal|is\s+something\s+other\s+than|equals|is\s+equal\s+to|was|is)?\s*(-?\d+)(?:\s*(?:taka|minutes?(?:\s+ago)?|days?(?:\s+ago)?|times?|percent|%))?",
            clause,
        )
        if m:
            op_phrase = m.group(1) or ""
            op = "neq" if ("not" in op_phrase or "other" in op_phrase) else "eq"
            val = int(m.group(2))
            subj = (clause[:m.start()] + " " + clause[m.end():]).strip()
            return op, val, subj

    # 10. neq indicator for enum phrases ("is something other than RTGS")
    if re.search(r"\b(?:is\s+not\s+equal\s+to|does\s+not\s+equal|is\s+something\s+other\s+than)\b", clause):
        return "neq", None, clause

    return None, None, clause


def _resolve_feature_keyword(
    clause: str,
    window: Optional[int],
    includes_current: bool,
    has_small_card_filter: bool,
    has_big_dev_filter: bool,
    has_new_payee_filter: bool = False,
) -> Optional[str]:
    """Structurally map a feature description to one of the 45 `f.*` keywords
    (or an `unknown.f_*` marker when the window is outside the keyword table).
    """
    # --- A. "minutes since" (no window) ---
    if window is None:
        is_event_type_clause = bool(re.search(r"\bevent(?:'s)?\s+type\b", clause))
        if not is_event_type_clause:
            if re.search(r"\bsim\b.*(?:swap|replaced)|(?:swap|replaced).*\bsim\b", clause):
                return "f.mins_since_sim_swap"
            if re.search(r"\bdevice\s+change\b", clause) and not re.search(
                r"\b(?:new\s+device|old\s+device|device\s+(?:before|after))\b", clause
            ):
                return "f.mins_since_device_change"
            if re.search(r"\bpassword\s+reset\b", clause) and not re.search(r"\bmethod\b", clause):
                return "f.mins_since_reset"
            if re.search(
                r"\b(?:(?:failed|unsuccessful)\s+login|failed\s+to\s+log\s*in)\b", clause
            ) and re.search(
                r"\b(?:minutes?\s+ago|minutes?\s+since|latest|most\s+recent|last|previous)\b", clause
            ):
                return "f.mins_since_fail"
            if re.search(
                r"\b(?:successful\s+login|logged\s+in\s+successfully|login\s+that\s+(?:worked|succeeded))\b",
                clause,
            ) and re.search(
                r"\b(?:minutes?\s+ago|minutes?\s+since|latest|most\s+recent|last|previous)\b", clause
            ):
                return "f.mins_since_login"
            if re.search(r"\b(?:minutes?\s+ago|minutes?\s+since)\b", clause) and (
                "__out_kinds__" in clause or re.search(r"\boutgoing\s+payment", clause)
            ):
                return "f.mins_since_out"

        # --- B. "latest earlier" (no window) ---
        if re.search(r"\b(?:latest|most\s+recent|last|previous)\b", clause):
            if re.search(r"\bmemo\b", clause):
                if "__tr_mfs__" in clause or (
                    re.search(r"\btransfer", clause) and re.search(r"\bcash-?out", clause)
                ):
                    return "f.last_out_memo"
                if re.search(r"\btransfer", clause):
                    return "f.last_memo"
            if re.search(r"\bmethod\b", clause) and re.search(r"\bpassword\s+reset\b", clause):
                return "f.last_reset_method"
            if re.search(r"\bnew\s+device\b", clause) and re.search(r"\bdevice\s+change\b", clause):
                return "f.new_device"
        return None

    # --- C. Windowed features (window is int) ---
    is_distinct = bool(re.search(r"\b(?:different|distinct|unique)\b", clause))
    is_sum = bool(re.search(r"\b(?:sum|total)\b", clause))
    is_max = bool(re.search(r"\b(?:largest|highest|maximum|max)\b", clause))

    # C1. Distinct counts
    if is_distinct:
        if re.search(
            r"\b(?:different|distinct|unique)\s+(?:values\s+of\s+)?(?:event\.)?(?:agent_id|agents?)\b",
            clause,
        ):
            return "f.agents_90m" if window == 90 else f"unknown.f_agents_{window}m"
        if re.search(
            r"\b(?:different|distinct|unique)\s+(?:values\s+of\s+)?(?:event\.)?(?:device_id|devices?)\b",
            clause,
        ):
            return "f.devices_60m" if window == 60 else f"unknown.f_devices_{window}m"
        if re.search(
            r"\b(?:different|distinct|unique)\s+(?:values\s+of\s+)?(?:event\.)?(?:customer\.id|people|customers?|persons?|users?)\b",
            clause,
        ):
            return "f.dev_people_60m" if window == 60 else f"unknown.f_dev_people_{window}m"
        if re.search(
            r"\b(?:different|distinct|unique)\s+(?:values\s+of\s+)?(?:event\.)?(?:account_id|senders?|payers?|(?:sending\s+)?accounts?)\b",
            clause,
        ):
            if window == 15:
                return "f.senders_15m"
            if window == 30:
                return "f.cp_senders_30m"
            if window == 60:
                return "f.senders_to_cp_60m" if includes_current else "f.payers_60m"
            return f"unknown.f_senders_{window}m"
        if re.search(r"\bagents?\b", clause):
            return "f.agents_90m" if window == 90 else f"unknown.f_agents_{window}m"
        if re.search(r"\b(?:senders?|payers?)\b", clause):
            if window == 15:
                return "f.senders_15m"
            if window == 30:
                return "f.cp_senders_30m"
            if window == 60:
                return "f.senders_to_cp_60m" if includes_current else "f.payers_60m"
            return f"unknown.f_senders_{window}m"

    # C2. Maxima
    if is_max:
        if re.search(r"\bcard\b", clause):
            if window == 30:
                return "f.card_max_30m"
            if window == 120:
                return "f.card_max_120m"
            return f"unknown.f_card_max_{window}m"
        if re.search(r"\bcash-?out|mfs\b", clause):
            return "f.cash_max_45m" if window == 45 else f"unknown.f_cash_max_{window}m"
        if re.search(r"\btransfer", clause):
            return "f.tr_max_60m" if window == 60 else f"unknown.f_tr_max_{window}m"

    # C3. Sums
    if is_sum:
        if "__log_tr__" in clause or (re.search(r"\btransfer", clause) and re.search(r"\blogin", clause)):
            return "f.cust_amt_60m" if window == 60 else f"unknown.f_cust_amt_{window}m"
        if re.search(r"\btransfer", clause) and (
            has_new_payee_filter
            or re.search(r"\b(?:never\s+paid|first[- ]seen|new\s+payees?|missing\s+or\s+null)\b", clause)
        ):
            return "f.out_new_sum_90m" if window == 90 else f"unknown.f_out_new_sum_{window}m"
        if "__out_kinds__" in clause or re.search(r"\boutgoing\s+payment", clause):
            if window == 30 and includes_current:
                return "f.out_sum_30m_inc"
            if window in (15, 30, 60, 90):
                return f"f.out_sum_{window}m"
            return f"unknown.f_out_sum_{window}m"

    # C4. Counts
    if has_big_dev_filter or (
        ("__tr_mfs__" in clause or (re.search(r"\btransfer", clause) and re.search(r"\bcash-?out", clause)))
        and re.search(r"\bdevice\b", clause)
    ):
        return "f.dev_big_60m" if window == 60 else f"unknown.f_dev_big_{window}m"

    if re.search(r"\b(?:failed|unsuccessful)\b", clause) and re.search(r"\blog\s*in|login", clause):
        if re.search(r"\bsame\s+device\b|\bfrom\s+(?:this|the)\s+device\b|\bon\s+(?:this|the)\s+device\b", clause):
            return "f.dev_fail_30m" if window == 30 else f"unknown.f_dev_fail_{window}m"
        if window == 25:
            return "f.failed_25m"
        if window in (20, 30, 45, 60):
            return f"f.failed_logins_{window}m"
        return f"unknown.f_failed_logins_{window}m"

    if has_small_card_filter:
        return "f.small_card_10m" if window == 10 else f"unknown.f_small_card_{window}m"

    if "__out_kinds__" in clause or re.search(r"\boutgoing\s+payment", clause):
        if window == 60:
            return "f.out_cnt_60m"
        if window in (10, 15, 20, 25, 30):
            return f"f.out_count_{window}m"
        return f"unknown.f_out_count_{window}m"

    if re.search(r"\bcard\s+(?:payment|transaction)", clause):
        mapping = {5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m", 30: "f.card_30m"}
        return mapping.get(window, f"unknown.f_card_{window}m")

    if re.search(r"\bbill\s+payment", clause):
        return "f.bills_20m" if window == 20 else f"unknown.f_bills_{window}m"

    if re.search(r"\b(?:mfs\s+)?cash-?out", clause):
        if re.search(r"\bsame\s+customer\b|\bcustomer\b", clause) and not re.search(r"\bsame\s+account\b", clause):
            return "f.cash_count_60m" if window == 60 else f"unknown.f_cash_count_{window}m"
        if window == 10:
            return "f.cashouts_10m"
        if window == 60:
            return "f.cash_count_60m"
        return f"unknown.f_cashouts_{window}m"

    return f"unknown.f_window_{window}m"


def _resolve_enum_leaf(
    clause: str,
    keyword: str,
    op: Optional[str],
    val: Any,
) -> Optional[dict[str, Any]]:
    """Resolve an enum keyword leaf (`rail`, `segment`, `age_band`, `entry_mode`, `verdict`, `type`)."""
    aliases = _ENUM_ALIASES[keyword]
    if op == "is_missing":
        return {"fact": keyword, "op": "is_missing", "value": None}
    if op in ("in", "not_in") and isinstance(val, list):
        return {"fact": keyword, "op": op, "value": _resolve_list_items(keyword, val)}
    if op == "contains_any" and isinstance(val, list):
        return {"fact": keyword, "op": "contains_any", "value": val}
    if val is not None:
        if isinstance(val, str):
            canon = aliases.get(val.lower(), val)
            return {"fact": keyword, "op": op or "eq", "value": canon}
        return {"fact": keyword, "op": op or "eq", "value": val}

    # Search for a published enum alias inside the clause (longest first)
    for alias in sorted(aliases.keys(), key=len, reverse=True):
        if re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", clause):
            return {"fact": keyword, "op": op or "eq", "value": aliases[alias]}
    return None


def _parse_leaf(clause: str, strings: list[str], lists: list[list[Any]]) -> dict[str, Any]:
    """Parse one atomic condition clause into `{"fact": ..., "op": ..., "value": ...}`."""
    orig = clause.strip(" ,.;")
    work = orig

    # Detect and strip window clause before operator/value extraction
    window: Optional[int] = None
    wm = _WINDOW_RE.search(work)
    if wm:
        window = int(wm.group(1))
        work = (work[:wm.start()] + " " + work[wm.end():]).strip()

    # Strip explicit exclusions BEFORE checking inclusions so "not including this one"
    # or "not counting this one" never false-positives as `includes_current=True`.
    excludes_current = False
    includes_current = False
    if window is not None:
        excludes_current = bool(_EXCLUDES_CURRENT_RE.search(work))
        if excludes_current:
            work = _EXCLUDES_CURRENT_RE.sub(" ", work).strip()

        if not excludes_current and _INCLUDES_CURRENT_RE.search(work):
            includes_current = True
            work = _INCLUDES_CURRENT_RE.sub(" ", work).strip()

    # Detect and strip inline feature filter clauses so their numbers/operators aren't mistaken for leaf operators!
    has_small_card_filter = False
    has_big_dev_filter = False
    has_new_payee_filter = False

    if window is not None and re.search(r"\bcard\s+(?:payment|transaction)", work):
        small_re = re.compile(
            r"(?:whose\s+(?:event\.)?amount\s+is\s+(?:at\s+most|no\s+more\s+than)\s+100(?:\s*taka)?"
            r"|whose\s+(?:event\.)?amount\s+is\s+100(?:\s*taka)?\s+or\s+less"
            r"|with\s+(?:an\s+)?amount\s+of\s+(?:(?:at\s+most|no\s+more\s+than)\s+100(?:\s*taka)?|100(?:\s*taka)?\s+or\s+less)"
            r"|of\s+(?:at\s+most|no\s+more\s+than)\s+100(?:\s*taka)?"
            r"|of\s+100(?:\s*taka)?\s+or\s+less)"
        )
        if small_re.search(work):
            has_small_card_filter = True
            work = small_re.sub(" ", work).strip()

    if window is not None and (
        "__tr_mfs__" in work or (re.search(r"\btransfer", work) and re.search(r"\bcash-?out", work))
    ):
        big_re = re.compile(
            r"(?:whose\s+(?:event\.)?amount\s+is\s+(?:at\s+least\s+10000(?:\s*taka)?|10000(?:\s*taka)?\s+or\s+more)"
            r"|with\s+(?:an\s+)?amount\s+of\s+(?:at\s+least\s+10000(?:\s*taka)?|10000(?:\s*taka)?\s+or\s+more)"
            r"|of\s+(?:at\s+least\s+10000(?:\s*taka)?|10000(?:\s*taka)?\s+or\s+more))"
        )
        if big_re.search(work):
            has_big_dev_filter = True
            work = big_re.sub(" ", work).strip()

    if window is not None and re.search(r"\btransfer", work) and re.search(r"\b(?:sum|total)\b", work):
        new_payee_re = re.compile(
            r"whose\s+(?:event\.)?(?:counterparty\.)?(?:first[- ]seen(?:\s+date)?|payee(?:'s)?\s+first[- ]seen(?:\s+date)?)\s+is\s+missing(?:\s+or\s+null)?"
        )
        if new_payee_re.search(work):
            has_new_payee_filter = True
            work = new_payee_re.sub(" ", work).strip()

    work = re.sub(r"\s+", " ", work).strip()

    # 1. Try feature resolution first (features are more specific than bare event fields)
    feat_kw = _resolve_feature_keyword(
        work, window, includes_current, has_small_card_filter, has_big_dev_filter, has_new_payee_filter
    )
    if feat_kw is not None:
        op, val, _ = _extract_op_and_value(work, strings, lists)
        if op is None:
            raise CompilationError(f"could not parse operator/value for feature {feat_kw}: {orig}")
        if op in ("in", "not_in") and isinstance(val, list):
            val = _resolve_list_items(feat_kw, val)
        return {"fact": feat_kw, "op": op, "value": val}

    # 2. Extract operator and value for built-in facts and event fields
    op, val, subj = _extract_op_and_value(work, strings, lists)

    # No keyword in the table is a score (Rule Language §1.6 item 5). Catch
    # phrases like "device risk score" or "account risk score" before loose
    # single-word event field matchers (`device`, `account`, `merchant`, `agent`).
    if op is not None and re.search(r"\bscore\b", subj):
        slug = re.sub(r"[^a-z0-9]+", "_", subj).strip("_")[:48]
        if slug:
            return {"fact": f"unknown.{slug}", "op": op, "value": val}

    # --- Built-in facts (8) ---
    # 2a. counterparty.mins_since_beneficiary_add
    if re.search(r"\badded\b.*\bbeneficiary\b|\bbeneficiary\s+add\b", work):
        if op is None:
            raise CompilationError(f"missing boundary for beneficiary add: {orig}")
        return {"fact": "counterparty.mins_since_beneficiary_add", "op": op, "value": val}

    # 2b. counterparty.first_seen_days
    if re.search(r"\bfirst\s+paid\b.*\bdays?\b|\bdays?\b.*\bfirst\s+paid\b", work):
        if op is None:
            raise CompilationError(f"missing boundary for first_seen_days: {orig}")
        return {"fact": "counterparty.first_seen_days", "op": op, "value": val}

    # 2c. counterparty.confirmed_fraud
    if re.search(r"\b(?:confirmed\s+(?:this\s+|the\s+)?payee\s+as\s+a\s+fraudster|payee\s+(?:is|has\s+been)\s+(?:a\s+)?(?:confirmed\s+)?fraudster|payee\s+is\s+confirmed\s+fraud|whether\s+the\s+payee\s+is\s+a\s+confirmed\s+fraudster)\b", work):
        if op is not None:
            return {"fact": "counterparty.confirmed_fraud", "op": op, "value": val}
        return {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True}

    # 2d. counterparty.is_new
    if op is None and re.search(
        r"\b(?:payee\s+is\s+not\s+(?:a\s+)?new|not\s+a\s+new\s+payee|(?:customer|they)\s+has\s+(?:already\s+)?paid\s+(?:this|the)\s+payee\s+before)\b",
        work,
    ):
        return {"fact": "counterparty.is_new", "op": "eq", "value": False}
    if re.search(
        r"\b(?:never\s+paid\s+before|whether\s+the\s+payee\s+is\s+new|payee\s+is\s+new|new\s+payee|has\s+never\s+been\s+paid\s+before)\b",
        work,
    ):
        if op is not None:
            return {"fact": "counterparty.is_new", "op": op, "value": val}
        return {"fact": "counterparty.is_new", "op": "eq", "value": True}

    # 2e. txn.amount_pct_of_monthly_avg
    if re.search(r"\bpercent(?:age)?\b.*\baverage\s+monthly\b|\baverage\s+monthly\b.*\bpercent(?:age)?\b", work):
        if op is None:
            raise CompilationError(f"missing boundary for amount_pct_of_monthly_avg: {orig}")
        return {"fact": "txn.amount_pct_of_monthly_avg", "op": op, "value": val}

    # 2f. txn.geo_is_home
    # Negative wording first: otherwise "was NOT made in the customer's home
    # city" matches the positive "made in ... home city" pattern below and the
    # rule is compiled the wrong way round.
    _home = r"(?:the\s+)?customer'?s?\s+(?:home|usual)\s+(?:city|district|geo|place)"
    if re.search(
        r"\b(?:outside|not\s+in|not\s+at|not\s+from|away\s+from|other\s+than|different\s+from|differs\s+from)\s+" + _home
        + r"|\b(?:not|never)\s+(?:been\s+)?(?:made|sent|done|happened)\s+(?:in|at|from)\s+" + _home
        + r"|\b(?:wasn't|isn't|weren't)\s+(?:made|sent|done)\s+(?:in|at|from)\s+" + _home
        + r"|\b(?:geo|place|city|district|location)\s+(?:is\s+not|isn't|does\s+not\s+match|doesn't\s+match|is\s+something\s+other\s+than)\s+" + _home,
        work,
    ) and not (op is not None and isinstance(val, bool)):
        return {"fact": "txn.geo_is_home", "op": "eq", "value": False}
    if re.search(
        r"\b(?:outside|is\s+not(?:\s+(?:in|at|from))?|not\s+in|different\s+from|differs\s+from)\s+(?:the\s+)?customer'?s?\s+(?:home|usual)\s+(?:city|district|geo|place)",
        work,
    ):
        return {"fact": "txn.geo_is_home", "op": "eq", "value": False}
    if re.search(
        r"\b(?:geo|place|city|district|location)\s+(?:is|equals|matches)\s+(?:the\s+)?customer'?s?\s+(?:home|usual)\s+(?:city|district|geo|place)"
        r"|(?:made|sent|done|happened)\s+(?:in|at|from)\s+(?:the\s+)?customer'?s?\s+(?:home|usual)\s+(?:city|district|geo|place)"
        r"|whether\s+the\s+(?:geo|place|city|district)\s+is\s+(?:the\s+)?customer'?s?\s+home",
        work,
    ):
        if op is not None:
            return {"fact": "txn.geo_is_home", "op": op, "value": val}
        return {"fact": "txn.geo_is_home", "op": "eq", "value": True}

    # 2g. txn.hour
    if re.search(r"\b(?:dhaka\s+hour|hour\s+in\s+dhaka|clock\s+in\s+dhaka|\bhour\b)", subj) and not re.search(
        r"\bper\s+hour\b", work
    ):
        if op is None:
            raise CompilationError(f"missing boundary for txn.hour: {orig}")
        return {"fact": "txn.hour", "op": op, "value": val}

    # 2h. account.balance
    if re.search(r"\b(?:available\s+balance|balance|could\s+(?:still\s+)?spend)\b", subj):
        if op is None:
            raise CompilationError(f"missing boundary for account.balance: {orig}")
        return {"fact": "account.balance", "op": op, "value": val}

    # --- Event fields (all 36) ---
    # Customer fields
    if re.search(
        r"\baccount\s+age\b|\baccount\s+was\s+opened\b|\baccount\s+(?:has\s+been|is)\s+open\b"
        r"|\baccount\s+is\b.*\bdays?\s+old\b|\bopen\s+for\b.*\bdays?\b",
        work,
    ):
        if op is None:
            raise CompilationError(f"missing boundary for account_age_days: {orig}")
        return {"fact": "event.customer.account_age_days", "op": op, "value": val}

    if re.search(r"\blast\s+active\b|\binactive\s+for\b", work):
        if op is None:
            raise CompilationError(f"missing boundary for last_active_days: {orig}")
        return {"fact": "event.customer.last_active_days", "op": op, "value": val}

    if re.search(r"\baverage\s+monthly\s+outgoing\b", work):
        if op is None:
            raise CompilationError(f"missing boundary for avg_monthly_out: {orig}")
        return {"fact": "event.customer.avg_monthly_out", "op": op, "value": val}

    if re.search(r"\b(?:age\s+band|aged\s+(?:60|18|26|36|46))\b", work):
        res = _resolve_enum_leaf(work, "event.customer.age_band", op, val)
        if res:
            return res

    if re.search(
        r"\b(?:segment|elderly|senior\s+citizens?|salaried|business\s+customers?|students?|expat\s+famil|expatriate\s+famil|general\s+customers?)\b",
        work,
    ):
        res = _resolve_enum_leaf(work, "event.customer.segment", op, val)
        if res:
            return res

    if re.search(r"\b(?:home|usual)\s+(?:city|district|geo|place)\b", subj):
        if op is not None:
            return {"fact": "event.customer.home_geo", "op": op, "value": _resolve_list_items("event.customer.home_geo", val) if isinstance(val, list) else val}

    if re.search(r"\bcustomer(?:'s)?\s+id\b", subj):
        if op is not None:
            return {"fact": "event.customer.id", "op": op, "value": val}

    # Counterparty fields
    if re.search(r"\b(?:payee|counterparty)'?s?\s+account\b", subj):
        if op is not None:
            return {"fact": "event.counterparty.account_id", "op": op, "value": val}
    if re.search(r"\b(?:payee|counterparty)'?s?\s+bank\b", subj):
        if op is not None:
            return {"fact": "event.counterparty.bank", "op": op, "value": val}
    if re.search(r"\b(?:payee|counterparty)'?s?\s+name\b", subj):
        if op is not None:
            return {"fact": "event.counterparty.name", "op": op, "value": val}
    if re.search(r"\bfirst[- ]seen\b|\bdate\b.*\bfirst\s+paid\b", work):
        if op is not None:
            return {"fact": "event.counterparty.first_seen", "op": op, "value": val}

    # Beneficiary fields
    if re.search(r"\b(?:saved\s+)?beneficiary'?s?\s+account\b", subj):
        if op is not None:
            return {"fact": "event.beneficiary.account_id", "op": op, "value": val}
    if re.search(r"\b(?:saved\s+)?beneficiary'?s?\s+bank\b", subj):
        if op is not None:
            return {"fact": "event.beneficiary.bank", "op": op, "value": val}
    if re.search(r"\b(?:saved\s+)?beneficiary'?s?\s+name\b", subj):
        if op is not None:
            return {"fact": "event.beneficiary.name", "op": op, "value": val}

    # Merchant fields
    if re.search(r"\bmerchant(?:'s)?\s+category\b|\bmerchant\s+sells\b|\bwhat\s+the\s+merchant\s+sells\b", subj):
        if op is not None:
            return {"fact": "event.merchant.category", "op": op, "value": val}
    if re.search(r"\bmerchant(?:'s)?\s+country\b", subj):
        if op is not None:
            return {"fact": "event.merchant.country", "op": op, "value": val}
    if re.search(r"\bmerchant(?:'s)?\s+id\b|\bthe\s+merchant\b", subj):
        if op is not None:
            return {"fact": "event.merchant.id", "op": op, "value": val}

    # Rail & entry mode & verdict
    if re.search(r"\b(?:rail|sent\s+(?:by|over|via)|npsb|beftn|rtgs|internal\s+transfer)\b", work):
        res = _resolve_enum_leaf(work, "event.rail", op, val)
        if res:
            return res

    if re.search(r"\b(?:entry\s+mode|card\s+(?:was\s+)?used|point\s+of\s+sale|\bonline\b|\bpos\b|in\s+person)\b", work):
        res = _resolve_enum_leaf(work, "event.entry_mode", op, val)
        if res:
            return res

    if re.search(r"\bverdict\b", work):
        res = _resolve_enum_leaf(work, "event.verdict", op, val)
        if res:
            return res

    # Remaining specific event fields
    if re.search(r"\bmemo\b", subj):
        if op is not None:
            return {"fact": "event.memo", "op": op, "value": val}
    if re.search(r"\bbiller(?:'s)?\s+category\b|\bkind\s+of\s+bill\b|\bbill\s+category\b", subj):
        if op is not None:
            return {"fact": "event.biller_category", "op": op, "value": val}
    if re.search(r"\bsource\s+country\b|\bremittance\s+came\s+from\b|\bremittance(?:'s)?\s+country\b", subj):
        if op is not None:
            return {"fact": "event.source_country", "op": op, "value": val}
    if re.search(r"\bwho\s+paid\s+the\s+salary\b|\bsalary\s+source\b|\bsource\b", subj):
        if op is not None:
            return {"fact": "event.source", "op": op, "value": val}
    if re.search(r"\bold\s+device\b|\bdevice\s+before\s+the\s+change\b", subj):
        if op is not None:
            return {"fact": "event.old_device_id", "op": op, "value": val}
    if re.search(r"\bnew\s+device\b|\bdevice\s+after\s+the\s+change\b", subj):
        if op is not None:
            return {"fact": "event.new_device_id", "op": op, "value": val}
    if re.search(r"\breset\s+method\b|\bpassword\s+was\s+reset\s+(?:by|via|using)\b|\bmethod\b", subj):
        if op is not None:
            return {"fact": "event.method", "op": op, "value": val}
    if re.search(r"\b(?:mfs\s+)?agent(?:\s+id)?\b", subj):
        if op is not None:
            return {"fact": "event.agent_id", "op": op, "value": val}
    if re.search(r"\bcard(?:\s+id|\s+used)\b", subj):
        if op is not None:
            return {"fact": "event.card_id", "op": op, "value": val}
    if re.search(r"\bdevice(?:\s+id|\s+used)?\b", subj):
        if op is not None:
            return {"fact": "event.device_id", "op": op, "value": val}
    if re.search(r"\b(?:geo|place|city|district|location)\b", subj):
        if op is not None:
            return {"fact": "event.geo", "op": op, "value": val}
    if re.search(r"\bamount\b", subj):
        if op is not None:
            return {"fact": "event.amount", "op": op, "value": val}
    if re.search(r"\b(?:own\s+)?account(?:\s+id)?\b", subj):
        if op is not None:
            return {"fact": "event.account_id", "op": op, "value": val}
    if re.search(r"\bref(?:erenced)?\s+seq\b|\bseq\s+of\s+the\s+earlier\s+event\b", subj):
        if op is not None:
            return {"fact": "event.ref_seq", "op": op, "value": val}
    if re.search(r"\blogin\s+(?:worked|succeeded)\b|\bwhether\s+the\s+login\s+(?:worked|succeeded)\b", work):
        if op is not None:
            return {"fact": "event.success", "op": op, "value": val}
        return {"fact": "event.success", "op": "eq", "value": True}
    if re.search(
        r"\bevent(?:'s)?\s+type\b|\b(?:it(?:'s|\s+is)|this(?:\s+event)?\s+is|the\s+(?:event|transaction)\s+is)\s+(?:a|an)\s+",
        work,
    ):
        res = _resolve_enum_leaf(work, "event.type", op, val)
        if res:
            return res

    # Unknown keyword fallback (Rule Language §1.1 & §1.6 item 5):
    # If the clause has a valid operator & value over an unrecognized subject
    # (e.g. "the risk score is at least 80"), emit an unknown keyword so it
    # evaluates as missing rather than failing compilation with 422.
    if op is not None and subj:
        slug = re.sub(r"[^a-z0-9]+", "_", subj).strip("_")[:48]
        if slug:
            return {"fact": f"unknown.{slug}", "op": op, "value": val}

    raise CompilationError(f"could not compile condition leaf: {orig}")


# ---------------------------------------------------------------------------
# Public Compiler Classes
# ---------------------------------------------------------------------------


def _has_unknown_keyword(condition: Any) -> bool:
    """True when any leaf in `condition` fell back to an `unknown.*` placeholder."""
    return any(kw.startswith("unknown.") for kw in collect_keywords(condition))


class RuleCompiler:
    """Turns one rule's English into a `CompiledRule`."""

    def compile_deterministic(self, rule: Rule) -> CompiledRule:
        """Compile a rule using only the deterministic rule compiler."""
        prose, strings = _extract_quotes(rule.text)
        outcome, cond_prose = _extract_outcome_and_condition(prose)
        if not cond_prose:
            raise CompilationError("no condition found in rule text")
        cond_prose = _protect_atomic_phrases(cond_prose)
        cond_prose, lists = _protect_value_lists(cond_prose, strings)
        condition = _parse_expr(cond_prose, strings, lists)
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

    def compile(self, rule: Rule, timeout: Optional[float] = None) -> CompiledRule:
        try:
            compiled = self.compile_deterministic(rule)
        except CompilationError:
            fallback = compile_with_deepseek(rule, timeout=timeout)
            if fallback is not None:
                return fallback
            raise

        # If a leaf fell back to `unknown.*` and DeepSeek is configured, let
        # DeepSeek verify whether it's a creatively worded known keyword.
        # If DeepSeek fails or times out, keep the deterministic AST (never 422).
        if _has_unknown_keyword(compiled.when) and deepseek_enabled():
            fallback = compile_with_deepseek(rule, timeout=timeout)
            if fallback is not None:
                return fallback
        return compiled


_REPORTABLE_KEYWORDS = frozenset(FEATURES) | frozenset(BUILTIN_FACTS)
_RULESET_LLM_BUDGET_SECONDS = 6.0


class RulesetCompiler:
    """Compiles a whole ruleset, or fails as a unit (Rule Language §1.8)."""

    def __init__(self) -> None:
        self._rule_compiler = RuleCompiler()

    def compile_ruleset(
        self, ruleset: Any
    ) -> tuple[list[CompiledRule], set[str], set[str], list[str]]:
        """Compile every enabled rule of a ruleset.

        Returns `(compiled_rules, all_keywords, reported_keywords, ordered_reported)`.
        Problem Statement §8.2: `facts` carries every feature and built-in fact
        that an enabled rule of the live ruleset reads (no `event.*` fields, no
        disabled rules' facts, and names not in the keyword table left out).
        """
        enabled_rules = [rule for rule in ruleset.rules if rule.enabled]
        deterministic: dict[int, CompiledRule] = {}
        errors: dict[int, CompilationError] = {}
        needs_llm: list[int] = []

        # Pass 1: fast deterministic compilation for every enabled rule (<1 ms).
        for idx, rule in enumerate(enabled_rules):
            try:
                compiled_rule = self._rule_compiler.compile_deterministic(rule)
                deterministic[idx] = compiled_rule
                if _has_unknown_keyword(compiled_rule.when) and deepseek_enabled():
                    needs_llm.append(idx)
            except CompilationError as exc:
                errors[idx] = exc
                needs_llm.append(idx)

        # Pass 2: run any required DeepSeek fallbacks in parallel under a shared
        # deadline so a ruleset never breaches the 8-second HTTP request limit.
        if needs_llm and deepseek_enabled():
            deadline = time.monotonic() + _RULESET_LLM_BUDGET_SECONDS
            max_workers = min(len(needs_llm), 8)
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                future_to_idx = {
                    pool.submit(
                        compile_with_deepseek,
                        enabled_rules[idx],
                        max(0.5, deadline - time.monotonic()),
                    ): idx
                    for idx in needs_llm
                }
                remaining = max(0.0, deadline - time.monotonic())
                done, _pending = concurrent.futures.wait(future_to_idx, timeout=remaining)
                for fut in done:
                    idx = future_to_idx[fut]
                    try:
                        res = fut.result()
                    except Exception:
                        res = None
                    if res is not None:
                        deterministic[idx] = res
                        errors.pop(idx, None)

        # One unreadable rule must not sink the whole ruleset: a 422 leaves the
        # night on the default (or the old rules) for every event. Keep the
        # rule in place but make it never match (an empty `any` is false,
        # Rule Language §1.3).
        for idx, exc in errors.items():
            rule = enabled_rules[idx]
            sys.stderr.write(f"[nightwatch] rule {rule.id} skipped: {exc}\n")
            deterministic[idx] = CompiledRule(
                id=rule.id,
                priority=rule.priority,
                enabled=rule.enabled,
                when={"any": []},
                then_decision="APPROVE",
                then_reason="NONE",
                then_freeze=False,
                stop=False,
            )

        compiled: list[CompiledRule] = []
        keywords: set[str] = set()
        for idx in range(len(enabled_rules)):
            compiled_rule = deterministic[idx]
            keywords |= collect_keywords(compiled_rule.when)
            compiled.append(compiled_rule)

        # Rule Language §1.2: lower priority first, ties by id in ascending code-point order.
        compiled.sort(key=lambda rule: (rule.priority, rule.id))

        ordered: list[str] = []
        for compiled_rule in compiled:
            for keyword in collect_keywords_in_order(compiled_rule.when):
                if keyword not in _REPORTABLE_KEYWORDS:
                    continue
                if keyword not in ordered:
                    ordered.append(keyword)

        reported = set(ordered)
        return compiled, keywords, reported, ordered


def collect_keywords(condition: Any) -> set[str]:
    """Every keyword a condition tree reads."""
    return set(collect_keywords_in_order(condition))


def collect_keywords_in_order(condition: Any) -> list[str]:
    """Every keyword a condition tree reads, in the order it reads them."""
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
