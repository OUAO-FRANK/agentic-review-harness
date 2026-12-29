import os
import tempfile
import unittest
from unittest.mock import patch

from evoagent.config import load_dotenv


class DotenvTests(unittest.TestCase):
    def test_loads_valid_assignments_and_quoted_values(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            handle.write("# comment\n")
            handle.write("export EVOAGENT_LLM_PROVIDER=deepseek\n")
            handle.write('EVOAGENT_DEEPSEEK_API_KEY="test-key"\n')
            handle.write("invalid line\n")
            path = handle.name
        try:
            with patch.object(os, "environ", {}):
                load_dotenv([path])
                self.assertEqual("deepseek", os.environ["EVOAGENT_LLM_PROVIDER"])
                self.assertEqual("test-key", os.environ["EVOAGENT_DEEPSEEK_API_KEY"])
        finally:
            os.unlink(path)

    def test_process_environment_has_priority(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            handle.write("EVOAGENT_LLM_PROVIDER=deepseek\n")
            path = handle.name
        try:
            with patch.object(os, "environ", {"EVOAGENT_LLM_PROVIDER": "custom"}):
                load_dotenv([path])
                self.assertEqual("custom", os.environ["EVOAGENT_LLM_PROVIDER"])
        finally:
            os.unlink(path)

    def test_settings_load_local_defaults_only_when_requested_and_without_process_side_effects(self):
        import io
        from evoagent.config import Settings
        with patch.object(os, "environ", {}), patch("builtins.open", side_effect=lambda *a, **kw:
                                                      io.StringIO("EVOAGENT_PORT=9009")):
            self.assertEqual(Settings.from_env({}).port, 8080)
            self.assertEqual(Settings.from_env().port, 9009)
            self.assertNotIn("EVOAGENT_PORT", os.environ)

    def test_doctor_reads_only_the_supplied_mapping_without_mutating_the_environment(self):
        import io
        from diffledger.cli import main
        from evoagent.config import Settings

        isolated = Settings.from_env({"EVOAGENT_PORT": "9090", "EVOAGENT_GITHUB_CONTEXT": "true"})
        self.assertEqual(isolated.port, 9090)
        self.assertTrue(isolated.github_context)
        with patch.object(os.environ, "clear", side_effect=AssertionError("global mutation")):
            self.assertEqual(main(["doctor"], environ={}, stdout=io.StringIO()), 0)
