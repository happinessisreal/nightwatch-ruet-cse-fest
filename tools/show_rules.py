import json

from nightwatch.models import Rule
from nightwatch.rules.compiler import RuleCompiler

night = json.load(open("problem_set/Night_Watch_Night_0.json", encoding="utf-8"))
compiler = RuleCompiler()

for delivery in night["deliveries"]:
    event = delivery["event"]
    rules = (event.get("config") or {}).get("rules") or event.get("rules") or {}
    for rule in rules.get("rules", []):
        compiled = compiler.compile(
            Rule(rule["id"], rule["priority"], rule["enabled"], rule["text"])
        )
        print("===", rule["id"], "priority", rule["priority"])
        print("   when:", json.dumps(compiled.when, sort_keys=True))
        print(
            f"   then: {compiled.then_decision} {compiled.then_reason} "
            f"freeze={compiled.then_freeze} stop={compiled.stop}"
        )
