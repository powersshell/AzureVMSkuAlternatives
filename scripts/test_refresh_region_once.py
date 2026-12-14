import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import refresh_region_once as refresh


class RegionalRefreshTests(unittest.TestCase):
    def test_write_once_then_verify_independent_inventory(self):
        self.check_write()

    def test_timeout_preserves_uncertain_attempt_without_replay(self):
        self.check_write(TimeoutError("response timed out"))

    def check_write(self, error=None):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "evidence.json"
            responses = [
                {"properties": {"state": "Running"}},
                {"properties": {"availabilityState": "Available"}},
                {"customerId": "workspace"},
                [{"status": "ok"}],
                {"functionKeys": {"default": "test-key"}},
            ]
            snapshots = [{"missing": ["new"]}, {"missing": [], "enumeratedCount": 2}]
            with patch("sys.argv", ["refresh", "--region", "swedencentral", "--refresh",
                                    "--output", str(path)]), \
                    patch.object(refresh, "get_arm_token", return_value="token"), \
                    patch.object(refresh, "get_subscription_id", return_value="subscription"), \
                    patch.object(refresh, "az_json", side_effect=responses), \
                    patch.object(refresh, "snapshot", side_effect=snapshots) as snapshot, \
                    patch.object(refresh, "fetch_json", return_value={
                        "regions": [{"name": "swedencentral", "dataStatus": "ready"}]
                    }), \
                    patch.object(refresh.urllib.request, "urlopen", side_effect=error) as post, \
                    patch.object(refresh.json, "load", return_value={"status": "success"}):
                if error:
                    with self.assertRaises(TimeoutError):
                        refresh.main()
                else:
                    self.assertEqual(refresh.main(), 0)
                post.assert_called_once()
                self.assertEqual(post.call_args.args[0].method, "POST")
                self.assertEqual(snapshot.call_count, 1 if error else 2)
            evidence = json.loads(path.read_text())
            self.assertTrue(evidence["refreshAttempted"])
            self.assertNotIn("test-key", path.read_text())
            if error:
                self.assertEqual(evidence["errorType"], "TimeoutError")
                self.assertNotIn("after", evidence)
            else:
                self.assertEqual(evidence["after"]["missing"], [])

    def run_refresh(self, missing, telemetry):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "evidence.json"
        responses = [
            {"properties": {"state": "Running"}},
            {"properties": {"availabilityState": "Available"}},
            {"customerId": "workspace"},
            telemetry,
        ]
        with patch("sys.argv", ["refresh", "--region", "swedencentral", "--refresh",
                                "--output", str(path)]), \
                patch.object(refresh, "get_arm_token", return_value="token"), \
                patch.object(refresh, "get_subscription_id", return_value="subscription"), \
                patch.object(refresh, "az_json", side_effect=responses) as az, \
                patch.object(refresh, "snapshot", return_value={"missing": missing}), \
                patch.object(refresh, "fetch_json", return_value={
                    "regions": [{"name": "swedencentral", "dataStatus": "ready"}]
                }), \
                patch.object(refresh.urllib.request, "urlopen") as post:
            if telemetry:
                self.assertEqual(refresh.main(), 0)
            else:
                with self.assertRaisesRegex(RuntimeError, "evidence is unavailable"):
                    refresh.main()
            post.assert_not_called()
            self.assertEqual(az.call_count, 4)
        return json.loads(path.read_text())

    def test_complete_catalog_does_not_read_keys_or_refresh(self):
        evidence = self.run_refresh([], [{"status": "ok"}])
        self.assertNotIn("refreshAttempted", evidence)

    def test_missing_telemetry_preserves_evidence_and_blocks_write(self):
        evidence = self.run_refresh(["new"], [])
        self.assertEqual(evidence["before"]["missing"], ["new"])
        self.assertEqual(evidence["errorType"], "RuntimeError")


if __name__ == "__main__":
    unittest.main()
