"""Optional DeepSeek API fallback for rule texts that the deterministic compiler
cannot parse (std-lib only, opt-in via ``DEEPSEEK_API_KEY``).

Design invariants:
- Never runs on the hot path: only called when ``RuleCompiler`` raises
  ``CompilationError`` AND ``DEEPSEEK_API_KEY`` is set in the environment.
- Hard network timeout (default 5.0 s) so a single ``/decide`` request never
  breaches the 8-second contest limit (Problem Statement §12).
- Thread-safe in-memory cache keyed by exact ``rule.text``.
- Strict AST schema validation before accepting any LLM output.
"""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from typing import Any, Mapping, Optional

from ..keywords import BUILTIN_FACTS, EVENT_FIELDS, FEATURES
from ..models import FRAUD_REASONS, CompiledRule, Rule

_DEFAULT_URL = "https://api.deepseek.com/chat/completions"
_DEFAULT_MODEL = "deepseek-chat"
_DEFAULT_TIMEOUT = 5.0

_VALID_DECISIONS = frozenset({"APPROVE", "HOLD", "DECLINE"})
_VALID_REASONS = frozenset(FRAUD_REASONS)
_VALID_OPS = frozenset({
    "eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing",
})

_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, dict[str, Any]] = {}


def _build_system_prompt() -> str:
    feature_lines = []
    for name in sorted(FEATURES):
        f = FEATURES[name]
        types = "/".join(sorted(f.event_types))
        win = f"{f.window}m" if f.window is not None else "no-window"
        inc = ",incl-curr" if f.includes_current else ""
        extra = ""
        if f.amount_min is not None:
            extra += f",amt>={f.amount_min}"
        if f.amount_max is not None:
            extra += f",amt<={f.amount_max}"
        if f.value_key:
            extra += f",val={f.value_key}"
        feature_lines.append(f"{name}({f.kind},{types},key={f.key},{win}{inc}{extra})")
    builtins_list = ", ".join(BUILTIN_FACTS)
    events_list = ", ".join(EVENT_FIELDS)
    return (
        "You translate Byte City Bank natural-English fraud rules into exact JSON ASTs.\n"
        "Return ONLY a JSON object:\n"
        '{"when": <condition>, "then": {"decision": "APPROVE"|"HOLD"|"DECLINE", '
        '"reason": "ACCOUNT_TAKEOVER"|"MULE_ACTIVITY"|"SOCIAL_ENGINEERING_SCAM"|'
        '"CARD_TESTING"|"DORMANT_REACTIVATION"|"NONE", "freeze": true|false}, "stop": true|false}\n'
        "Conditions: {\"fact\": kw, \"op\": op, \"value\": val} | {\"all\": [...]} | {\"any\": [...]} | {\"not\": cond}\n"
        "Operators: eq, neq, gt, gte, lt, lte, in, not_in, contains_any, is_missing.\n"
        "Exact published enums (UPPERCASE):\n"
        "- event.customer.segment: STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL\n"
        "- event.customer.age_band: 18-25, 26-35, 36-45, 46-59, 60+\n"
        "- event.rail: NPSB, BEFTN, RTGS, INTERNAL\n"
        "- event.entry_mode: ONLINE, POS\n"
        "- event.verdict: FRAUD, LEGIT\n"
        "- event.type: LOGIN, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET, BENEFICIARY_ADD, "
        "TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY, SALARY_CREDIT, REMITTANCE_IN, ANALYST_VERDICT\n"
        "Rules: preserve exact case/spacing inside quoted strings; numbers as ints; "
        "\"elderly\" maps to event.customer.segment=\"ELDERLY\" (\"aged 60 or more\" -> age_band=\"60+\"); "
        "do NOT add an extra event.type=\"TRANSFER\" leaf when counterparty.* already implies a transfer; "
        "freeze=true ONLY if 'freeze the account' is said on DECLINE; "
        "stop=true for 'don't check any further rules', false for 'keep checking the rest'; "
        "NEVER invent keyword names — use ONLY the exact keywords listed below, or 'unknown.<name>' for facts/windows not defined in the table.\n"
        f"Built-ins: {builtins_list}\n"
        f"Event fields: {events_list}\n"
        "Features: " + "; ".join(feature_lines) + "\n"
    )


_SYSTEM_PROMPT = _build_system_prompt()


def validate_condition(node: Any, depth: int = 0) -> bool:
    """Strictly verify a condition AST before accepting LLM output."""
    if depth > 10 or not isinstance(node, Mapping):
        return False
    if "all" in node:
        children = node["all"]
        return isinstance(children, list) and all(validate_condition(c, depth + 1) for c in children)
    if "any" in node:
        children = node["any"]
        return isinstance(children, list) and all(validate_condition(c, depth + 1) for c in children)
    if "not" in node:
        return validate_condition(node["not"], depth + 1)
    if "fact" in node and "op" in node:
        fact = node.get("fact")
        op = node.get("op")
        if not isinstance(fact, str) or not fact:
            return False
        if op not in _VALID_OPS:
            return False
        if op != "is_missing" and "value" not in node:
            return False
        if op in ("gt", "gte", "lt", "lte"):
            val = node.get("value")
            if isinstance(val, bool) or not isinstance(val, int):
                return False
        if op in ("in", "not_in", "contains_any") and not isinstance(node.get("value"), list):
            return False
        return True
    return False


def parse_llm_payload(payload: Any, rule: Rule) -> Optional[CompiledRule]:
    """Validate and convert an LLM JSON response into a `CompiledRule`."""
    if not isinstance(payload, Mapping):
        return None
    when = payload.get("when")
    then = payload.get("then")
    stop = payload.get("stop")
    if not validate_condition(when):
        return None
    if not isinstance(then, Mapping):
        return None
    decision = then.get("decision")
    reason = then.get("reason")
    freeze = then.get("freeze", False)
    if decision not in _VALID_DECISIONS:
        return None
    if reason not in _VALID_REASONS:
        return None
    if not isinstance(freeze, bool) or not isinstance(stop, bool):
        return None
    if decision != "DECLINE":
        freeze = False
    return CompiledRule(
        id=rule.id,
        priority=rule.priority,
        enabled=rule.enabled,
        when=dict(when),
        then_decision=decision,
        then_reason=reason,
        then_freeze=freeze,
        stop=stop,
    )


def deepseek_enabled() -> bool:
    """True when the optional DeepSeek fallback compiler is configured."""
    return bool((os.environ.get("DEEPSEEK_API_KEY") or "").strip())


def compile_with_deepseek(
    rule: Rule,
    timeout: Optional[float] = None,
) -> Optional[CompiledRule]:
    """Fallback compiler via DeepSeek API. Returns None if disabled or failed."""
    api_key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    if not api_key:
        return None

    with _CACHE_LOCK:
        cached = _CACHE.get(rule.text)
    if cached is not None:
        return parse_llm_payload(cached, rule)

    url = (os.environ.get("DEEPSEEK_BASE_URL") or _DEFAULT_URL).strip()
    model = (os.environ.get("DEEPSEEK_MODEL") or _DEFAULT_MODEL).strip()
    if timeout is None:
        try:
            timeout = float(os.environ.get("DEEPSEEK_TIMEOUT") or _DEFAULT_TIMEOUT)
        except ValueError:
            timeout = _DEFAULT_TIMEOUT
    timeout = max(0.5, min(timeout, 6.0))

    req_body = json.dumps({
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": rule.text},
        ],
    }).encode("utf-8")

    request = urllib.request.Request(
        url,
        data=req_body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = json.loads(response.read().decode("utf-8"))
        content = raw["choices"][0]["message"]["content"]
        parsed = json.loads(content)
    except (
        urllib.error.URLError,
        urllib.error.HTTPError,
        TimeoutError,
        OSError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
    ):
        return None

    compiled = parse_llm_payload(parsed, rule)
    if compiled is not None:
        with _CACHE_LOCK:
            _CACHE[rule.text] = parsed
    return compiled
