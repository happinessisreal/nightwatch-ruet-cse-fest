"""The golden night: Night 0 must be answered exactly as recorded.

`problem_set/Night_Watch_Night_0.json` lists every delivery in the order the
grader sends it, with the exact expected status and body. It is not the test
set - the hidden nights use other accounts, rulesets and thresholds - but it
shows the format and the way the desk speaks.
"""

from __future__ import annotations

import unittest

from nightwatch.cli import replay
from nightwatch.engine import NightWatchEngine

from . import fixtures


class TestNight0(unittest.TestCase):
    """Every delivery of Night 0, answered exactly as recorded."""

    def setUp(self) -> None:
        self.night = fixtures.night_0()

    def test_every_delivery_matches(self) -> None:
        passed, failed, failures = replay(self.night)
        self.assertEqual(failed, 0, "\n".join(failures))
        self.assertEqual(passed, len(self.night["deliveries"]))

    def test_the_transfer_is_held_by_r_ato_03(self) -> None:
        """The one money event of the night."""
        engine = NightWatchEngine()
        for delivery in self.night["deliveries"]:
            status, body = engine.handle(delivery["event"])
            if delivery["event"]["seq"] == 6:
                self.assertEqual(status, 200)
                self.assertEqual(body["decision"], "HOLD")
                self.assertEqual(body["reason_codes"], ["ACCOUNT_TAKEOVER"])
                self.assertEqual(body["matched_rules"], ["R-ATO-03"])
                self.assertEqual(body["actions"], [])
                self.assertEqual(body["balance_after"], 65000)
                self.assertEqual(
                    body["facts"],
                    {
                        "counterparty.is_new": True,
                        "f.failed_logins_45m": 2,
                        "f.mins_since_sim_swap": 15,
                        "f.out_count_10m": 0,
                    },
                )
                self.assertEqual(
                    body["explanation"],
                    "HOLD by R-ATO-03 (ACCOUNT_TAKEOVER); facts: "
                    "f.mins_since_sim_swap=15, counterparty.is_new=true, "
                    "f.out_count_10m=0, f.failed_logins_45m=2.",
                )

    def test_the_non_money_events_are_plain_acks(self) -> None:
        engine = NightWatchEngine()
        for delivery in self.night["deliveries"]:
            status, body = engine.handle(delivery["event"])
            if delivery["event"]["seq"] != 6:
                self.assertEqual(status, 200)
                self.assertEqual(
                    body,
                    {
                        "decision": "ACK",
                        "reason_codes": ["NONE"],
                        "matched_rules": [],
                        "actions": [],
                    },
                )

    def test_the_wave_order_is_honoured(self) -> None:
        """The night declares an out-of-order wave: seq 4 before seq 3."""
        waves = self.night["waves"]
        self.assertEqual(waves[0]["kind"], "ooo")
        self.assertEqual(waves[0]["order"], [4, 3])

        ooo = [
            delivery["event"]["seq"]
            for delivery in self.night["deliveries"]
            if delivery["wave"] == "ooo"
        ]
        self.assertEqual(ooo, [3, 4])

    def test_the_failed_login_feature_sees_the_out_of_order_login(self) -> None:
        """The seq 3 login arrived after the seq 4 SIM swap, but the feature
        still counts it, because the window is on the event time."""
        engine = NightWatchEngine()
        for delivery in self.night["deliveries"]:
            engine.handle(delivery["event"])
        state = engine.session("S-014")
        self.assertEqual(len(state.history), 7)
        self.assertEqual([entry.seq for entry in state.sorted_history()], [1, 2, 3, 4, 5, 6, 7])


class TestNight0Facts(unittest.TestCase):
    """The rules of P-03 compile to the rules the Rule Language documents."""

    def test_the_r1_ruleset_has_one_rule(self) -> None:
        self.assertEqual(len(fixtures.RULESET_R1["rules"]), 1)
        self.assertEqual(fixtures.RULESET_R1["rules"][0]["id"], "R-ATO-02")

    def test_the_r2_ruleset_has_two_rules(self) -> None:
        self.assertEqual(len(fixtures.RULESET_R2["rules"]), 2)
        self.assertEqual(
            [rule["id"] for rule in fixtures.RULESET_R2["rules"]],
            ["R-ATO-02", "R-ATO-03"],
        )


if __name__ == "__main__":
    unittest.main()
