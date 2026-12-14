import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import refresh_region_once as refresh


def public_response(url):
    if url.endswith("/health"):
        return {"status": "healthy"}
    return {"regions": [{"name": "swedencentral", "dataStatus": "ready"}]}


class RegionalRefreshTests(unittest.TestCase):
    def test_write_once_then_verify_independent_inventory(self):
        self.check_write()

    def test_timeout_preserves_uncertain_attempt_without_replay(self):
        self.check_write(TimeoutError("response timed out"))

    def test_unknown_resource_health_requires_positive_runtime_health(self):
        self.check_write(resource_health="Unknown")

    def test_unavailable_resource_blocks_write_even_with_healthy_runtime(self):
        self.check_write(resource_health="Unavailable")

    def test_unhealthy_runtime_blocks_write_even_with_available_resource(self):
        self.check_write(service_health="unhealthy")

    def check_write(self, error=None, resource_health="Available", service_health="healthy"):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "evidence.json"
            responses = [
                {"properties": {"state": "Running"}},
                {"properties": {"availabilityState": resource_health}},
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
                    patch.object(refresh, "fetch_json", side_effect=lambda url: (
                        {"status": service_health} if url.endswith("/health")
                        else public_response(url)
                    )), \
                    patch.object(refresh.urllib.request, "urlopen", side_effect=error) as post, \
                    patch.object(refresh.json, "load", return_value={"status": "success"}):
                blocked = resource_health == "Unavailable" or service_health != "healthy"
                if blocked:
                    with self.assertRaisesRegex(RuntimeError, "health does not permit"):
                        refresh.main()
                elif error:
                    with self.assertRaises(TimeoutError):
                        refresh.main()
                else:
                    self.assertEqual(refresh.main(), 0)
                if blocked:
                    post.assert_not_called()
                else:
                    post.assert_called_once()
                    self.assertEqual(post.call_args.args[0].method, "POST")
                self.assertEqual(snapshot.call_count, 1 if error or blocked else 2)
            evidence = json.loads(path.read_text())
            self.assertNotIn("test-key", path.read_text())
            if blocked:
                self.assertNotIn("refreshAttempted", evidence)
                self.assertNotIn("after", evidence)
            elif error:
                self.assertTrue(evidence["refreshAttempted"])
                self.assertEqual(evidence["errorType"], "TimeoutError")
                self.assertNotIn("after", evidence)
            else:
                self.assertTrue(evidence["refreshAttempted"])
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
                patch.object(refresh, "fetch_json", side_effect=public_response), \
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
