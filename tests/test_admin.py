"""Operator changes require a deliberate choice of the existing database."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from evoagent.auth import AuthManager
from evoagent.store import TaskStore


class OperatorCLI(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "test.db"
        self.enterContext(patch("evoagent.admin.os", environ={"EVOAGENT_DB_PATH": str(self.path)}))

    def command(self, action, *args):
        from evoagent.admin import main

        with redirect_stdout(StringIO()) as out:
            main([action, "--tenant", "team", *args])
        self.assertNotIn("sample-pass", out.getvalue())
        return json.loads(out.getvalue())

    def test_provision_existing_database_without_echoing_credentials(self):
        db = TaskStore(str(self.path))
        member = ["member", "--username", "dana", "--role", "developer"]
        with patch("getpass.getpass", return_value="sample-pass-fixture") as prompt:
            self.command(*member)
            self.assertEqual(prompt.call_count, 2)
            self.command(*member, "--existing")
            self.assertEqual(prompt.call_count, 2)
        self.command("grant-repository", "--repository", "test/project", "--allow-repair")
        self.command("bind-installation", "--id", "907", "--account", "test")
        self.assertTrue(db.repository_allowed("team", "test/project", True))
        self.assertFalse(db.repository_allowed("team", "test/other"))
        self.assertEqual(db.installation_tenant(907), "team")
        self.assertEqual(AuthManager(db, "demo").login("dana", "sample-pass-fixture")["role"], "developer")
        self.assertNotIn("sample-pass", str(db.list_audit("team")))

    def test_operator_errors_leave_no_partial_state(self):
        with self.assertRaisesRegex(SystemExit, "migrate"):
            self.command("grant-repository", "--repository", "test/project")
        self.assertFalse(self.path.exists())
        db = TaskStore(str(self.path))
        with patch("getpass.getpass", side_effect=["first-demo", "second-demo"]), self.assertRaises(SystemExit):
            self.command("member", "--username", "dana", "--role", "admin")
        self.assertIsNone(db.get_user("dana"))
        for command in (["grant-repository", "--repository", "../bad"],
                        ["bind-installation", "--id", "0", "--account", "org"],
                        ["member", "--username", "nobody", "--role", "admin", "--existing"]):
            with self.subTest(command=command), self.assertRaises(SystemExit):
                self.command(*command)
        self.assertEqual(db.list_audit("team"), [])
