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
    features_list = ", ".join(sorted(FEATURES.keys()))
    builtins_list = ", ".join(BUILTIN_FACTS)
    events_list = ", ".join(EVENT_FIELDS)
    return (
        "You translate Byte City Bank natural-English fraud rules into exact JSON ASTs.\n"
        "Return ONLY a JSON object with this exact shape:\n"
        '{"when": <condition>, "then": {"decision": "APPROVE"|"HOLD"|"DECLINE", '
        '"reason": "ACCOUNT_TAKEOVER"|"MULE_ACTIVITY"|"SOCIAL_ENGINEERING_SCAM"|'
        '"CARD_TESTING"|"DORMANT_REACTIVATION"|"NONE", "freeze": true|false}, "stop": true|false}\n'
        "Condition forms:\n"
        '- {"fact": "<keyword>", "op": "<op>", "value": <value>}\n'
        '- {"all": [<condition>, ...]}\n'
        '- {"any": [<condition>, ...]}\n'
        '- {"not": <condition>}\n'
        "Operators: eq, neq, gt, gte, lt, lte, in, not_in, contains_any, is_missing.\n"
        "Preserve exact case/spacing inside quoted strings. Keep numbers as JSON integers.\n"
        "freeze is true ONLY if 'freeze the account' is said on a DECLINE rule; otherwise false.\n"
        "stop is true if 'don't check any further rules', false if 'keep checking the rest'.\n"
        "If a rule mentions a fact or window not in the keyword table, use 'unknown.<name>'.\n"
        f"Built-in facts: {builtins_list}\n"
        f"Features: {features_list}\n"
        f"Event fields: {events_list}\n"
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


def compile_with_deepseek(rule: Rule) -> Optional[CompiledRule]:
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
