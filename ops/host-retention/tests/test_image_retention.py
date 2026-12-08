from contextlib import redirect_stdout
from datetime import datetime, timezone
import importlib.util
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


src = Path(__file__).resolve().parents[1] / "images" / "observe-backend-images.py"
spec = importlib.util.spec_from_file_location("observer", src)
observer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(observer)
policy = observer.policy


def release(number):
    return f"{policy.REPOSITORY}:{number:040x}"


def image_id(number):
    return f"sha256:{number:064x}"


def snapshot(number, started="2024-01-01T00:00:00.123456789Z"):
    return {"id": f"container-{number}", "ref": release(number), "image": image_id(number),
            "started": started}


class ImageRetentionTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        self.state = self.directory / "releases.json"
        silence = redirect_stdout(io.StringIO())
        silence.__enter__()
        self.addCleanup(silence.__exit__, None, None, None)
        self.active = snapshot(5)
        observer.record(self.state, self.active, release(4), image_id(4))
        self.boot = int(datetime(2024, 1, 8, tzinfo=timezone.utc).timestamp())

    def cleanup(self, active, mode="apply"):
        args = ["observer", "--state-dir", str(self.directory), mode]
        with patch.object(sys, "argv", args), patch.object(observer, "live", return_value=active), \
                patch.object(observer, "boot_epoch", return_value=self.boot), patch.object(policy, "run") as run:
            observer.main()
            return run.called

    def test_host_reboot_reuses_verified_rollback(self):
        restarted = snapshot(5, "2024-01-08T00:00:11.987654321Z")
        refs = {release(n): (image_id(n), None) for n in (4, 5)}
        with patch.object(policy, "image_info", side_effect=refs.__getitem__):
            self.assertTrue(self.cleanup(restarted, "preview"))
            self.assertEqual(observer.read_record(self.state)["active"], self.active)
            self.assertTrue(self.cleanup(restarted))
        saved = observer.read_record(self.state)
        self.assertEqual(saved["active"], restarted)
        self.assertEqual((saved["previous"], saved["previous_id"]), (release(4), image_id(4)))

    def test_unknown_transitions_keep_images(self):
        for sample in (None, snapshot(6), dict(self.active, id="replacement"),
                       snapshot(5, "2024-01-03T00:00:00Z")):
            with self.subTest(sample=sample):
                self.assertFalse(self.cleanup(sample))
        rebooted = snapshot(5, "2024-01-08T00:00:11Z")
        refs = {release(n): (image_id(n), None) for n in (4, 5)}
        refs[release(4)] = (image_id(1), None)
        with patch.object(policy, "image_info", side_effect=refs.__getitem__):
            self.assertFalse(self.cleanup(rebooted))
        self.assertEqual(observer.read_record(self.state)["active"], self.active)

    def test_observed_release_and_same_release_restart(self):
        b = snapshot(6)
        c = dict(b, id="replacement")
        refs = {release(n): (image_id(n), None) for n in (5, 6)}
        with patch.object(policy, "image_info", side_effect=refs.__getitem__), \
                patch.object(observer, "live", side_effect=[b, c]):
            observer.consume(["die\tcontainer-5\trenamed-old\n",
                              "start\tcontainer-6\tgifgloo-backend\n",
                              "die\tcontainer-6\tgifgloo-backend\n",
                              "start\treplacement\tgifgloo-backend\n"], self.directory, self.active)
        saved = observer.read_record(self.state)
        self.assertEqual((saved["active"], saved["previous"]), (c, release(5)))

    def test_only_older_unused_release_tags_are_removed(self):
        refs = {release(n): (image_id(n), f"2024-01-{n:02}T00:00:00Z") for n in range(1, 7)}
        refs[release(7)] = refs[release(4)]  # Another tag for the rollback image.
        refs[f"{policy.REPOSITORY}:latest"] = refs[release(2)]
        refs["other/repo:unrelated"] = refs[release(2)]
        removed = []

        def docker(*cmd):
            if cmd[:2] == ("ps", "-q"):
                return self.active["id"]
            if cmd[:2] == ("container", "inspect"):
                return f"{release(5)} {image_id(5)}"
            if cmd[:2] == ("image", "inspect"):
                return " ".join(refs[cmd[-1]])
            if cmd[:2] == ("image", "ls"):
                return "\n".join(f"{ref} {info[0]}" for ref, info in refs.items())
            if cmd[:2] == ("ps", "-aq"):
                return "stopped" if cmd[-1] == f"ancestor={image_id(3)}" else ""
            if cmd[:3] == ("image", "rm", "--no-prune"):
                removed.append(cmd[-1])
                return ""
            self.fail(f"unexpected docker call: {cmd}")

        with patch.object(policy, "docker", docker):
            policy.run("apply", observer.read_record(self.state), still_active=lambda: False)
            self.assertEqual(removed, [])
            policy.run("apply", observer.read_record(self.state), still_active=lambda: True)
        self.assertEqual(removed, [release(1), release(2)])
