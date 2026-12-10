"""Replay a night file and compare the answers with the expected ones.

    python -m nightwatch.cli problem_set/Night_Watch_Night_0.json
    python -m nightwatch.cli problem_set/Night_Watch_Night_0.json --verbose

The night file lists every delivery in the order the grader sends it, with the
wave it belongs to and the exact expected status and body. The replay harness
feeds the events to the engine in that order and checks the answers.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any, Mapping, Optional

from .engine import NightWatchEngine


def load_night(path: pathlib.Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def replay(night: Mapping[str, Any], verbose: bool = False) -> tuple[int, int, list[str]]:
    """Replay one night. Returns (passed, failed, failures)."""
    engine = NightWatchEngine()
    deliveries = night.get("deliveries") or []

    passed = 0
    failed = 0
    failures: list[str] = []

    for delivery in deliveries:
        event = delivery.get("event") or {}
        expected_status = delivery.get("status", 200)
        expected_body = delivery.get("body") or {}

        status, body = engine.handle(event)

        if status == expected_status and _bodies_match(body, expected_body):
            passed += 1
            if verbose:
                print(f"  seq {event.get('seq'):>3} {event.get('type'):<16} "
                      f"{status} {body.get('decision')}")
        else:
            failed += 1
            failures.append(
                f"seq {event.get('seq')} ({event.get('type')}): "
                f"expected {expected_status} {json.dumps(expected_body, sort_keys=True)}\n"
                f"      got {status} {json.dumps(body, sort_keys=True)}"
            )

    return passed, failed, failures


#: The fields the grader compares (Problem Statement §11).
_GRADED_FIELDS = ("decision", "reason_codes", "matched_rules", "actions", "balance_after")


def _bodies_match(actual: Mapping[str, Any], expected: Mapping[str, Any]) -> bool:
    """Compare the graded fields, and every value inside `facts`."""
    for field_name in _GRADED_FIELDS:
        if actual.get(field_name) != expected.get(field_name):
            return False

    expected_facts = expected.get("facts")
    if expected_facts is None:
        return True
    actual_facts = actual.get("facts") or {}
    for key, value in expected_facts.items():
        if actual_facts.get(key) != value:
            return False
    return True


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Replay a Night Watch night file.")
    parser.add_argument("night", type=pathlib.Path, help="path to a night JSON file")
    parser.add_argument("--verbose", "-v", action="store_true", help="print each delivery")
    args = parser.parse_args(argv)

    if not args.night.exists():
        print(f"no such night file: {args.night}", file=sys.stderr)
        return 2

    night = load_night(args.night)
    print(f"night {night.get('night')} (path {night.get('path')})")

    passed, failed, failures = replay(night, verbose=args.verbose)

    for failure in failures:
        print(f"FAIL {failure}")

    total = passed + failed
    print(f"{passed}/{total} deliveries match the expected answer")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
