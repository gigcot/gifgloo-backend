import datetime as dt
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch


def load(name):
    path = Path(__file__).resolve().parents[1] / "diagnostics" / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


r2 = load("r2")
collect = load("collect")
fastapi = load("fastapi_file")


def record(day):
    return {"schema": 1, "day_utc": day.isoformat(), "sampled_utc_epoch": 1,
            "root_bytes": {"total": 8, "available": 4}, "root_inodes": {"total": 6, "available": 3},
            "events": {name: collect.events([], "ok") for name in r2.NAMES}}


class DiagnosticsTests(unittest.TestCase):
    def test_schema_compatibility_and_bounds(self):
        value = record(dt.date(2024, 1, 1))
        self.assertEqual(json.loads(r2.payload(value)), value)
        value["events"]["app_file_error"] = collect.events([], "limited")
        value["host_cpu_busy_percent_1s"] = 12.2
        self.assertEqual(json.loads(r2.payload(value)), value)
        with self.assertRaises(ValueError):
            r2.payload(dict(value, raw_log="sample"))
        with self.assertRaises(ValueError):
            r2.payload(dict(value, host_cpu_busy_percent_1s=150))
        with self.assertRaises(ValueError):
            r2.payload(dict(value, events=dict(value["events"], backend_error=collect.events([1], "ok"))))

    def test_app_log_rotations_emit_only_counts_and_times(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "app.log"
            stamp = dt.datetime(2024, 5, 1, 11, 23)
            begin = int(stamp.timestamp())
            line = stamp.strftime("%Y-%m-%d %H:%M:%S,000 ERROR app synthetic message\n")
            base.write_text(line + "traceback details\n")
            base.with_suffix(".log.1").write_text(line)
            with patch.object(fastapi, "BASE", str(base)):
                self.assertEqual(fastapi.tally(begin, begin + 60), collect.events([begin, begin], "ok"))
                self.assertEqual(fastapi.tally(begin - 60, begin), collect.events([], "ok"))
                with patch.object(fastapi, "MAX_EVENTS", 1):
                    self.assertEqual(fastapi.tally(begin, begin + 60), collect.events([begin], "limited"))

    def test_collector_drops_extra_fields_and_raw_docker_errors(self):
        extra = dict(collect.events([11], "ok"), raw_log="synthetic")
        with patch.object(collect, "bounded_read", return_value=(json.dumps(extra).encode(), "ok")):
            self.assertEqual(collect.app_file_errors(10, 20), collect.events([11], "ok"))
        with patch.object(collect, "bounded_read", return_value=(b"docker error", "unavailable")):
            self.assertEqual(collect.app_file_errors(10, 20), collect.events([], "unavailable"))

    def test_prune_checks_age_prefix_schema_ownership_and_pinned_incident(self):
        today = dt.datetime.now(dt.timezone.utc).date()
        yesterday = today - dt.timedelta(days=1)
        old = today - dt.timedelta(days=46)
        edge = today - dt.timedelta(days=45)
        unowned = old - dt.timedelta(days=1)
        malformed = old - dt.timedelta(days=2)
        key = lambda day: r2.PREFIX + day.isoformat() + ".json"
        sample = b"synthetic fixture"
        data = {}
        for day in (yesterday, old, edge, unowned, malformed):
            raw = r2.payload(record(day)) if day != malformed else b"{}"
            owner = r2.OWNER if day != unowned else "different-owner"
            data[key(day)] = (raw, owner)
        near_match = r2.PREFIX + "incident-other.json"
        data[r2.INCIDENT_KEY] = (sample, r2.INCIDENT_OWNER)
        data[near_match] = (sample, r2.INCIDENT_OWNER)
        data["outside/" + old.isoformat() + ".json"] = data[key(old)]

        def response(Bucket, Key):
            raw, owner = data[Key]
            return {"ContentLength": len(raw), "Body": io.BytesIO(raw), "ETag": Key,
                    "Metadata": {"archive-owner": owner, "sha256": hashlib.sha256(raw).hexdigest()}}

        client = Mock()
        client.get_object.side_effect = response
        client.get_paginator.return_value.paginate.return_value = [
            {"Contents": [{"Key": k, "ETag": k} for k in data]}]
        cutoff_day = old - dt.timedelta(days=1)
        with patch.object(r2, "INCIDENT_DAY", cutoff_day):
            r2.prune(client, "private", yesterday)
            self.assertEqual([c.kwargs["Key"] for c in client.delete_object.call_args_list], [key(old)])
            client.delete_object.reset_mock()
            with patch.object(r2, "INCIDENT_DIGEST", hashlib.sha256(sample).hexdigest()):
                r2.prune(client, "private", yesterday)
            deleted = {c.kwargs["Key"] for c in client.delete_object.call_args_list}
            self.assertEqual(deleted, {key(old), r2.INCIDENT_KEY})
            client.delete_object.reset_mock()
            data[key(yesterday)] = (b"{}", "different-owner")
            with self.assertRaises(ValueError):
                r2.prune(client, "private", yesterday)
            client.delete_object.assert_not_called()
