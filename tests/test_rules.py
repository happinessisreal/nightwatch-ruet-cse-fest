"""The rule compiler: turning the desk's English into the exact rule language."""

from __future__ import annotations

import unittest

from nightwatch.models import Rule
from nightwatch.rules.compiler import CompilationError, RuleCompiler, RulesetCompiler, collect_keywords

from . import fixtures


class TestKnownPhrasings(unittest.TestCase):
    """The two wordings of R-ATO-02 and the wording of R-ATO-03.

    Rule Language §1.7 gives the exact rule the two rules of R-2 compile to.
    """

    def setUp(self) -> None:
        self.compiler = RuleCompiler()

    def compile_text(self, rule: dict) -> "object":
        return self.compiler.compile(
            Rule(rule["id"], rule["priority"], rule["enabled"], rule["text"])
        )

    def test_r1_compiles_to_the_documented_condition(self) -> None:
        compiled = self.compile_text(fixtures.RULE_R1)
        self.assertEqual(compiled.then_decision, "DECLINE")
        self.assertEqual(compiled.then_reason, "ACCOUNT_TAKEOVER")
        self.assertTrue(compiled.then_freeze)
        self.assertTrue(compiled.stop)

        when = compiled.when
        self.assertEqual(when["all"][0], {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60})
        self.assertEqual(when["all"][1], {"fact": "counterparty.is_new", "op": "eq", "value": True})
        self.assertEqual(
            when["all"][2],
            {
                "any": [
                    {"fact": "event.amount", "op": "gte", "value": 50000},
                    {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                ]
            },
        )

    def test_r2_compiles_to_the_documented_condition(self) -> None:
        compiled = self.compile_text(fixtures.RULE_R2)
        self.assertEqual(compiled.then_decision, "DECLINE")
        self.assertEqual(compiled.then_reason, "ACCOUNT_TAKEOVER")
        self.assertTrue(compiled.then_freeze)
        self.assertTrue(compiled.stop)

        when = compiled.when
        self.assertEqual(when["all"][0], {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60})
        self.assertEqual(when["all"][1], {"fact": "counterparty.is_new", "op": "eq", "value": True})
        self.assertEqual(
            when["all"][2],
            {
                "any": [
                    {"fact": "event.amount", "op": "gte", "value": 50000},
                    {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                ]
            },
        )

    def test_r3_compiles_to_the_documented_condition(self) -> None:
        compiled = self.compile_text(fixtures.RULE_R3)
        self.assertEqual(compiled.then_decision, "HOLD")
        self.assertEqual(compiled.then_reason, "ACCOUNT_TAKEOVER")
        self.assertFalse(compiled.then_freeze)
        self.assertFalse(compiled.stop)

        self.assertEqual(
            compiled.when,
            {
                "all": [
                    {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                ]
            },
        )

    def test_the_two_wordings_of_r_ato_02_mean_the_same_thing(self) -> None:
        """The desk rewrites a rule between rulesets; the meaning must not move."""
        first = self.compile_text(fixtures.RULE_R1)
        second = self.compile_text(fixtures.RULE_R2)
        self.assertEqual(first.when, second.when)
        self.assertEqual(first.then_decision, second.then_decision)
        self.assertEqual(first.then_reason, second.then_reason)
        self.assertEqual(first.then_freeze, second.then_freeze)
        self.assertEqual(first.stop, second.stop)


class TestOutcomeVocabulary(unittest.TestCase):
    """The outcome words are fixed (Rule Language §1.7)."""

    def setUp(self) -> None:
        self.compiler = RuleCompiler()

    def compile_text(self, text: str) -> "object":
        return self.compiler.compile(Rule("R-1", 10, True, text))

    def test_hold_for_the_analysts(self) -> None:
        compiled = self.compile_text(
            "If the amount is 100 Taka or more, hold it for the analysts as card testing, "
            "and keep checking the rest."
        )
        self.assertEqual(compiled.then_decision, "HOLD")
        self.assertEqual(compiled.then_reason, "CARD_TESTING")
        self.assertFalse(compiled.then_freeze)
        self.assertFalse(compiled.stop)

    def test_approve_with_no_fraud_reason(self) -> None:
        compiled = self.compile_text(
            "If the amount is 100 Taka or more, approve it with no fraud reason, "
            "and keep checking the rest."
        )
        self.assertEqual(compiled.then_decision, "APPROVE")
        self.assertEqual(compiled.then_reason, "NONE")
        self.assertFalse(compiled.stop)

    def test_mule_activity(self) -> None:
        compiled = self.compile_text(
            "If the amount is 100 Taka or more, decline it as mule activity, "
            "and don't check any further rules."
        )
        self.assertEqual(compiled.then_decision, "DECLINE")
        self.assertEqual(compiled.then_reason, "MULE_ACTIVITY")
        self.assertTrue(compiled.stop)

    def test_social_engineering_scam(self) -> None:
        compiled = self.compile_text(
            "If the amount is 100 Taka or more, decline it as a social engineering scam, "
            "and don't check any further rules."
        )
        self.assertEqual(compiled.then_reason, "SOCIAL_ENGINEERING_SCAM")

    def test_dormant_reactivation(self) -> None:
        compiled = self.compile_text(
            "If the amount is 100 Taka or more, decline it as a dormant reactivation, "
            "and don't check any further rules."
        )
        self.assertEqual(compiled.then_reason, "DORMANT_REACTIVATION")

    def test_freeze_is_only_said_on_a_decline(self) -> None:
        compiled = self.compile_text(
            "If the amount is 100 Taka or more, decline it as card testing and freeze the "
            "account, and don't check any further rules."
        )
        self.assertTrue(compiled.then_freeze)

    def test_a_missing_stop_word_is_a_compilation_failure(self) -> None:
        with self.assertRaises(CompilationError):
            self.compile_text(
                "If the amount is 100 Taka or more, decline it as card testing."
            )

    def test_a_missing_decision_word_is_a_compilation_failure(self) -> None:
        with self.assertRaises(CompilationError):
            self.compile_text(
                "If the amount is 100 Taka or more, and keep checking the rest."
            )


class TestCurrentEventIncluded(unittest.TestCase):
    """f.out_sum_30m vs f.out_sum_30m_inc differ only by "this one counts too"."""

    OUT = (
        "the total amount of outgoing payments (transfers, MFS cash-outs, card payments "
        "or bill payments) from the same account in the 30 minutes before this one{inc}"
    )

    def fact_for(self, inc: str) -> str:
        text = (
            "If " + self.OUT.format(inc=inc) + " is more than 100000, hold it for the "
            "analysts as mule activity, and keep checking the rest."
        )
        return RuleCompiler().compile(Rule("R", 1, True, text)).when["fact"]

    def test_inclusive_wordings(self) -> None:
        for inc in (
            ", including this one,",
            ", counting this one too,",
            ", this one included,",
            ", the current event also counts,",
            ", the current event also counts if it qualifies,",
            ", counting the current one as well,",
            ", this one too,",
            ", plus this one,",
            ", this one counts too,",
            ", current event also counts,",
        ):
            with self.subTest(inc=inc):
                self.assertEqual(self.fact_for(inc), "f.out_sum_30m_inc")

    def test_exclusive_wordings(self) -> None:
        for inc in (
            "",
            ", not counting this one,",
            ", not including this one,",
            ", without this one,",
            ", without counting this one,",
            ", this one does not count,",
            ", the current event doesn't count,",
            ", this one excluded,",
        ):
            with self.subTest(inc=inc):
                self.assertEqual(self.fact_for(inc), "f.out_sum_30m")

    def test_unknown_device_risk_score_is_not_device_id(self) -> None:
        text = (
            "If the device risk score is missing or null, hold it for the analysts "
            "as card testing, and keep checking the rest."
        )
        when = RuleCompiler().compile(Rule("R", 1, True, text)).when
        self.assertTrue(when["fact"].startswith("unknown."), when)
        self.assertEqual(when["op"], "is_missing")


class TestBoundaryWording(unittest.TestCase):
    """The boundary words of Rule Language §1.7."""

    def setUp(self) -> None:
        self.compiler = RuleCompiler()

    def compile_when(self, condition: str) -> dict:
        text = (
            f"If {condition}, decline it as card testing, "
            "and don't check any further rules."
        )
        return self.compiler.compile(Rule("R-1", 10, True, text)).when

    def test_or_more_is_gte(self) -> None:
        when = self.compile_when("the amount is 500 Taka or more")
        self.assertEqual(when, {"fact": "event.amount", "op": "gte", "value": 500})

    def test_at_least_is_gte(self) -> None:
        when = self.compile_when("the amount is at least 500 Taka")
        self.assertEqual(when, {"fact": "event.amount", "op": "gte", "value": 500})

    def test_or_less_is_lte(self) -> None:
        when = self.compile_when("the amount is 500 Taka or less")
        self.assertEqual(when, {"fact": "event.amount", "op": "lte", "value": 500})

    def test_no_more_than_is_lte(self) -> None:
        when = self.compile_when("the amount is no more than 500 Taka")
        self.assertEqual(when, {"fact": "event.amount", "op": "lte", "value": 500})

    def test_more_than_is_gt(self) -> None:
        when = self.compile_when("the amount is more than 500 Taka")
        self.assertEqual(when, {"fact": "event.amount", "op": "gt", "value": 500})

    def test_less_than_is_lt(self) -> None:
        when = self.compile_when("the amount is less than 500 Taka")
        self.assertEqual(when, {"fact": "event.amount", "op": "lt", "value": 500})

    def test_a_negative_number_is_kept(self) -> None:
        when = self.compile_when("the amount is -5 Taka or more")
        self.assertEqual(when, {"fact": "event.amount", "op": "gte", "value": -5})


class TestGrouping(unittest.TestCase):
    """The grouping words of Rule Language §1.7."""

    def setUp(self) -> None:
        self.compiler = RuleCompiler()

    def compile_when(self, condition: str) -> dict:
        text = (
            f"If {condition}, decline it as card testing, "
            "and don't check any further rules."
        )
        return self.compiler.compile(Rule("R-1", 10, True, text)).when

    def test_both_and_is_a_conjunction(self) -> None:
        when = self.compile_when(
            "both the amount is 500 Taka or more and the geo is \"Dhaka\""
        )
        self.assertIn("all", when)
        self.assertEqual(len(when["all"]), 2)

    def test_either_or_is_a_disjunction(self) -> None:
        when = self.compile_when(
            "either the amount is 500 Taka or more or the amount is 100 Taka or less"
        )
        self.assertIn("any", when)
        self.assertEqual(len(when["any"]), 2)

    def test_three_things_is_a_conjunction(self) -> None:
        when = self.compile_when(
            "three things come together: the amount is 500 Taka or more, "
            "the geo is \"Dhaka\", and the amount is 100 Taka or less"
        )
        self.assertIn("all", when)
        self.assertEqual(len(when["all"]), 3)

    def test_a_disjunction_inside_a_conjunction(self) -> None:
        """`all[..., any[...]]` - the shape the desk's R-ATO-02 uses."""
        when = self.compile_when(
            "the amount is 500 Taka or more, and either the amount is 100 Taka or less "
            "or the amount is 20 Taka or less"
        )
        self.assertIn("all", when)
        self.assertIn("any", when["all"][1])


class TestRulesetCompiler(unittest.TestCase):
    """Compiling a whole ruleset (Rule Language §1.8)."""

    def test_a_disabled_rule_reads_no_facts(self) -> None:
        from nightwatch.models import Ruleset

        ruleset = Ruleset(
            version="R-1",
            default_decision="APPROVE",
            default_reason="NONE",
            rules=[Rule("R-1", 10, False, "If the amount is 500 Taka or more, "
                                               "decline it as card testing, "
                                               "and don't check any further rules.")],
        )
        compiled, keywords, reported, _ordered = RulesetCompiler().compile_ruleset(ruleset)
        self.assertEqual(compiled, [])
        self.assertEqual(keywords, set())
        self.assertEqual(reported, set())

    def test_event_fields_are_not_echoed_in_facts(self) -> None:
        """Problem Statement §8.2: the facts object carries features and
        built-in facts, not the event's own fields."""
        from nightwatch.models import Ruleset

        ruleset = Ruleset(
            version="R-1",
            default_decision="APPROVE",
            default_reason="NONE",
            rules=[Rule("R-1", 10, True, "If the amount is 500 Taka or more, "
                                         "decline it as card testing, "
                                         "and don't check any further rules.")],
        )
        _, keywords, reported, _ordered = RulesetCompiler().compile_ruleset(ruleset)
        self.assertIn("event.amount", keywords)
        self.assertNotIn("event.amount", reported)
        self.assertEqual(reported, set())

    def test_a_feature_is_reported(self) -> None:
        from nightwatch.models import Ruleset

        ruleset = Ruleset(
            version="R-1",
            default_decision="APPROVE",
            default_reason="NONE",
            rules=[Rule("R-1", 10, True, fixtures.RULE_R3["text"])],
        )
        _, keywords, reported, _ordered = RulesetCompiler().compile_ruleset(ruleset)
        self.assertIn("f.failed_logins_45m", keywords)
        self.assertIn("f.failed_logins_45m", reported)


class TestCollectKeywords(unittest.TestCase):
    """Every keyword a condition tree reads."""

    def test_a_nested_tree(self) -> None:
        tree = {
            "all": [
                {"fact": "a", "op": "eq", "value": 1},
                {"any": [{"fact": "b", "op": "eq", "value": 2}, {"fact": "c", "op": "eq", "value": 3}]},
                {"not": {"fact": "d", "op": "eq", "value": 4}},
            ]
        }
        self.assertEqual(collect_keywords(tree), {"a", "b", "c", "d"})


class TestSkipBrokenRule(unittest.TestCase):
    """One unreadable rule is skipped; the rest of the ruleset still compiles."""

    def test_bad_rule_never_matches_and_good_rule_survives(self) -> None:
        from nightwatch.models import Ruleset

        good = Rule(
            "R-GOOD", 20, True,
            "If the amount is 100 Taka or more, hold it as card testing, and keep checking the rest.",
        )
        bad = Rule("R-BAD", 10, True, "unparseable nonsense without outcome")
        ruleset = Ruleset("R", "APPROVE", "NONE", [bad, good])
        compiled, _, _, _ = RulesetCompiler().compile_ruleset(ruleset)
        self.assertEqual([r.id for r in compiled], ["R-BAD", "R-GOOD"])
        self.assertEqual(compiled[0].when, {"any": []})
        self.assertEqual(compiled[1].then_decision, "HOLD")


class TestHomeCityNegation(unittest.TestCase):
    """'not made in the customer's home city' must compile to geo_is_home == false."""

    def setUp(self) -> None:
        self.compiler = RuleCompiler()

    def when(self, condition: str) -> dict:
        text = f"If {condition}, hold it as an account takeover and keep checking the rest."
        return self.compiler.compile(Rule("R", 1, True, text)).when

    def test_negative_wordings(self) -> None:
        expected = {"fact": "txn.geo_is_home", "op": "eq", "value": False}
        for condition in (
            "the event was not made in the customer's home city",
            "the payment wasn't made in the customer's home city",
            "the transfer was made outside the customer's home city",
            "the place is not the customer's home city",
        ):
            with self.subTest(condition=condition):
                self.assertEqual(self.when(condition), expected)

    def test_positive_wording_unchanged(self) -> None:
        self.assertEqual(
            self.when("the event was made in the customer's home city"),
            {"fact": "txn.geo_is_home", "op": "eq", "value": True},
        )


if __name__ == "__main__":
    unittest.main()
