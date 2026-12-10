import json
import re

from nightwatch.models import Rule
from nightwatch.rules.compiler import PHRASES, normalise

night = json.load(open("problem_set/Night_Watch_Night_0.json", encoding="utf-8"))

for delivery in night["deliveries"]:
    event = delivery["event"]
    rules = (event.get("config") or {}).get("rules") or event.get("rules") or {}
    for rule in rules.get("rules", []):
        text = normalise(rule["text"])
        print("===", rule["id"])
        found = []
        claimed = []
        for phrase in sorted(PHRASES, key=lambda p: -p.weight):
            for match in re.finditer(phrase.pattern, text):
                s, e = match.span()
                if any(s < ce and cs < e for cs, ce in claimed):
                    continue
                found.append((s, e, phrase.keyword, match.group(0)))
                claimed.append((s, e))
                break
        found.sort()
        for i, (s, e, kw, g) in enumerate(found):
            print(f"   {kw:28} @ {s:4}  {g[:70]!r}")
            if i + 1 < len(found):
                gap = text[e:found[i + 1][0]]
                print(f"       GAP -> {gap!r}")
