import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1]


def helper(name):
    spec = importlib.util.spec_from_file_location(name, SOURCE / "host" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HostDefaultsTests(unittest.TestCase):
    def test_logrotate_keeps_hooks_and_other_stanzas(self):
        logs = helper("ubuntu-logs")
        before = ("/var/log/syslog\n{\n  weekly\n  postrotate\n    echo hook\n"
                  "  endscript\n}\n/var/log/mail.log {\n  daily\n}\n")
        after = logs.add_maxsize(before, "rsyslog")
        self.assertEqual(after.count("maxsize 32M"), 1)
        self.assertEqual(after.replace("    maxsize 32M\n", ""), before)
        self.assertEqual(logs.add_maxsize(after, "rsyslog"), after)
        with self.assertRaises(ValueError):
            logs.add_maxsize(before.replace("weekly", "size 5M"), "rsyslog")

    def test_docker_preserves_stricter_limits_and_unrelated_options(self):
        daemon = helper("docker-defaults")
        before = {"log-opts": {"max-size": "1m", "max-file": "2", "compress": "true"},
                  "live-restore": True}
        self.assertEqual(daemon.desired(before), {**before, "log-driver": "json-file"})
        with self.assertRaises(ValueError):
            daemon.desired({"log-driver": "syslog"})

    def test_docker_recovers_without_restarting_an_unchanged_daemon(self):
        daemon = helper("docker-defaults")
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            daemon.CONFIG = root / "daemon.json"
            daemon.HISTORY = root / "history"
            daemon.PENDING = root / "state" / "pending.json"
            daemon.CONFIG.write_text('{"labels":["custom"]}')
            daemon.CONFIG.chmod(0o640)
            def docker_command(*args):
                return "true" if args[0] == "info" else "container-id"
            with patch.object(daemon.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)), \
                 patch.object(daemon, "docker", side_effect=docker_command), patch.object(daemon, "ctl") as ctl:
                ctl.side_effect = [None, RuntimeError("simulated restart failure"), None]
                with self.assertRaises(RuntimeError):
                    daemon.configure()
                self.assertEqual(json.loads(daemon.CONFIG.read_text()), {"labels": ["custom"]})
                self.assertTrue(daemon.PENDING.exists())
                ctl.side_effect = None
                ctl.reset_mock()
                daemon.configure()
                self.assertEqual([call.args[0] for call in ctl.call_args_list], ["reload", "restart", "reload"])
                self.assertFalse(daemon.PENDING.exists())
                self.assertEqual(daemon.CONFIG.stat().st_mode & 0o777, 0o640)
                ctl.reset_mock()
                daemon.configure()
                ctl.assert_not_called()

    def test_prometheus_migration_requires_both_live_retention_limits(self):
        shell = 'source "$1"; has_retention_flags'
        for command, ok in [
            (["--storage.tsdb.retention.time=7d", "--storage.tsdb.retention.size=1GB"], True),
            (["--storage.tsdb.retention.time=7d"], False),
            (["--storage.tsdb.retention.time=7d", "--storage.tsdb.retention.size=2GB"], False),
        ]:
            for stdin in (command, {"services": {"prometheus": {"command": command}}}):
                result = subprocess.run(["bash", "-c", shell, "bash", str(SOURCE / "install.sh")],
                                        input=json.dumps(stdin), text=True, capture_output=True)
                self.assertEqual(result.returncode == 0, ok)


if __name__ == "__main__":
    unittest.main()
