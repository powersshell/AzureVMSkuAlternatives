import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import investigate_catalog_inventory as inventory
import region_catalog


class PairedInventoryTests(unittest.TestCase):
    def test_request_evidence_redacts_subscription_and_opaque_continuation(self):
        result = inventory.safe_url(
            "https://management.azure.com/subscriptions/private-id/providers/Microsoft.Compute/skus"
            "?api-version=2021-07-01&$filter=location%20eq%20%27canadacentral%27&$skiptoken=opaque"
        )
        self.assertNotIn("private-id", json.dumps(result))
        self.assertNotIn("opaque", json.dumps(result))
        self.assertEqual(result["query"]["$filter"], "location eq 'canadacentral'")
        self.assertTrue(result["query"]["$skiptoken"].startswith("sha256:"))

    def test_both_callers_retain_exact_pages_and_public_disputed_records(self):
        second = ("https://management.azure.com/subscriptions/sub/providers/Microsoft.Compute/skus"
                  "?api-version=2021-07-01&$skiptoken=continuation")
        disputed = {
            "name": "Standard_L96as_v5", "resourceType": "virtualMachines",
            "locations": ["canadacentral"], "capabilities": [{"name": "vCPUs", "value": "96"}],
            "unexpectedSubscriptionId": "must-not-retain",
        }
        pages = [
            {"value": [{"name": "Standard_D2s_v5", "resourceType": "virtualMachines",
                        "locations": ["canadacentral"]}], "nextLink": second},
            {"value": [disputed]},
        ]
        responses = []
        for page in pages:
            response = Mock(ok=True, status_code=200, headers={"x-ms-request-id": "request-id"})
            response.json.return_value = page
            response.content = json.dumps(page).encode()
            responses.append(response)
        for caller in ("guard", "operator"):
            with self.subTest(caller=caller), \
                    patch.object(region_catalog.requests, "get", side_effect=responses), \
                    patch.object(inventory.guard, "fetch_served_catalog", return_value={
                        "skus": [{"name": "Standard_D2s_v5"}]
                    }), \
                    patch.object(inventory.operator, "fetch_served_catalog", return_value={
                        "skus": [{"name": "Standard_D2s_v5"}]
                    }):
                result = inventory.capture("canadacentral", "sub", "secret-token", caller)
            self.assertNotIn("errorType", result)
            self.assertEqual(result["coverage"]["missing"], ["Standard_L96as_v5"])
            self.assertEqual(len(result["pages"]), 2)
            self.assertEqual(result["pages"][1]["regionalVmCount"], 1)
            self.assertEqual(result["pages"][1]["responseIds"]["x-ms-request-id"], "request-id")
            self.assertEqual(result["pages"][1]["disputedFamilyRecords"][0]["locations"],
                             ["canadacentral"])
            self.assertNotIn("must-not-retain", json.dumps(result))
            self.assertNotIn("secret-token", json.dumps(result))
            self.assertNotIn("continuation", json.dumps(result))

    def test_capture_error_is_not_presented_as_complete_inventory(self):
        with patch.object(inventory.guard, "fetch_served_catalog", side_effect=TimeoutError()):
            result = inventory.capture("canadacentral", "sub", "secret", "guard")
        self.assertEqual(result["errorType"], "TimeoutError")
        self.assertNotIn("coverage", result)

    def test_paired_and_post_discovery_calls_reuse_exact_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "evidence.json"
            with patch("sys.argv", ["investigate", "--region", "canadacentral",
                                    "--output", str(output)]), \
                    patch.object(inventory.guard, "get_arm_token", return_value="secret"), \
                    patch.object(inventory.guard, "get_subscription_id", return_value="sub"), \
                    patch.object(inventory.guard, "_run_az", return_value="sub"), \
                    patch.object(inventory, "discover_public_regions",
                                 return_value=[{"name": "canadacentral", "lifecycle": "active"}]), \
                    patch.object(inventory, "reconciliation_telemetry", return_value=[]), \
                    patch.object(inventory, "capture", side_effect=lambda region, sub, token, caller: {
                        "caller": caller, "pages": [], "coverage": {"missing": []}
                    }) as capture:
                self.assertEqual(inventory.main(), 0)
            self.assertEqual(capture.call_count, 3)
            for call in capture.call_args_list:
                self.assertEqual(call.args[:3], ("canadacentral", "sub", "secret"))
            evidence = json.loads(output.read_text())
            self.assertTrue(evidence["readOnly"])
            self.assertTrue(evidence["subscriptionMatchesCliDefault"])
            self.assertEqual(evidence["captures"][-1]["caller"], "guard-after-discovery")


if __name__ == "__main__":
    unittest.main()
