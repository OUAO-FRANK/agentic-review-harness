import io
import os
import sys
import unittest
from unittest.mock import patch

from diffledger.evaluation.experiments import (
    SKILL_PROTECTED_METRICS,
    SkillEvolutionExperimentSuite,
)
from evoagent.config import Settings
from scripts import run_skill_evolution_experiment as experiment

LIMITS = {
    "EVOAGENT_EVALUATION_MIN_PUBLIC_PRS": "400",
    "EVOAGENT_EVALUATION_MIN_F1_IMPROVEMENT": "0.03",
    "EVOAGENT_EVALUATION_MIN_HIGH_RISK_IMPROVEMENT": "0.05",
}


class ExperimentConfigTests(unittest.TestCase):
    def test_offline_and_retired_options_do_not_affect_server_startup(self):
        retired = ["ALERT_WEBHOOK_URL", "ALERT_SMTP_HOST", "ALERT_EMAIL_TO", "CONTINUOUS_EVAL_SECONDS"]
        keys = [*LIMITS, *("EVOAGENT_" + name for name in retired)]
        settings = Settings.from_env(dict.fromkeys(keys, "invalid"))
        self.assertEqual({}, settings.review_configuration())
        for key in keys:
            self.assertFalse(hasattr(settings, key.removeprefix("EVOAGENT_").lower()))

    def options(self, env, *flags, dotenv=""):
        command = ["experiment", "unused.jsonl", "--base-url", "https://example.invalid",
                   "--api-key", "fixture", "--model", "fixture", *flags]
        with (patch.object(sys, "argv", command), patch.object(os, "environ", env),
              patch("builtins.open", side_effect=lambda *a, **kw: io.StringIO(dotenv)),
              patch.object(experiment, "JsonChatClient"),
              patch.object(experiment, "SkillEvolutionExperimentSuite", side_effect=StopIteration) as suite,
              self.assertRaises(StopIteration)):
            experiment.main()
        return suite.call_args.kwargs

    def test_defaults_environment_and_command_line_in_order(self):
        defaults = self.options({})
        self.assertEqual(300, defaults["minimum_real_cases"])
        self.assertEqual(.01, defaults["min_validation_f1_improvement"])
        self.assertIsNone(defaults["min_high_risk_improvement"])
        configured = self.options(LIMITS)
        self.assertEqual(400, configured["minimum_real_cases"])
        self.assertEqual(.03, configured["min_validation_f1_improvement"])
        self.assertEqual(.05, configured["min_high_risk_improvement"])
        explicit = self.options(dict.fromkeys(LIMITS, "invalid"), "--minimum-real-cases", "350",
                                "--minimum-validation-f1-improvement", ".04",
                                "--minimum-high-risk-improvement", ".06")
        self.assertEqual(350, explicit["minimum_real_cases"])
        self.assertEqual(.04, explicit["min_validation_f1_improvement"])
        self.assertEqual(.06, explicit["min_high_risk_improvement"])

    def test_process_values_override_file_defaults_without_mutation(self):
        env = {"EVOAGENT_EVALUATION_MIN_PUBLIC_PRS": "350"}
        configured = self.options(env, dotenv="\n".join(f"{k}={v}" for k, v in LIMITS.items()))
        self.assertEqual(350, configured["minimum_real_cases"])
        self.assertEqual(.05, configured["min_high_risk_improvement"])
        self.assertEqual(1, len(env))

    def test_invalid_limits_fail_before_inference(self):
        for key, value in zip(LIMITS, ("299", "nan", "1.1"), strict=True):
            with self.subTest(key=key), patch.object(sys, "stderr", io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    self.options({key: value})
                self.assertEqual(2, error.exception.code)

    def test_high_risk_recall_threshold_is_inclusive_and_independent_of_f1(self):
        suite = SkillEvolutionExperimentSuite(None, **self.options(LIMITS))
        before = {"metrics": dict.fromkeys(SKILL_PROTECTED_METRICS, .80)}
        for f1, high_risk, passed in ((.84, .84, False), (.82, .86, False), (.83, .85, True)):
            with self.subTest(f1=f1, high_risk=high_risk):
                after = {"metrics": dict(before["metrics"], f1=f1, high_risk_recall=high_risk)}
                self.assertEqual(passed, suite._validation_gate(before, after)["passed"])
