import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import check_catalog_coverage as coverage


class CoverageEvidenceTests(unittest.TestCase):
    def test_retains_every_missing_name_and_cache_timestamp(self):
        names = {f"Standard_D{i}s_v7" for i in range(20)}
        result = coverage.coverage_evidence(
            "eastus", {"pricesAsOf": "2026-12-14T02:00:00Z", "skus": []}, names
        )
        self.assertEqual(result["missing"], sorted(names))
        self.assertEqual(result["pricesAsOf"], "2026-12-14T02:00:00Z")
        self.assertEqual(result["servedCount"], 0)

    def test_failed_guard_writes_evidence_without_tolerating_missing_names(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "coverage.json"
            with patch("sys.argv", ["guard", "--all-regions", "--diagnostics", str(path)]), \
                    patch.object(coverage, "get_arm_token", return_value="token"), \
                    patch.object(coverage, "get_subscription_id", return_value="subscription"), \
                    patch.object(coverage, "discover_public_regions",
                                 return_value=[{"name": "eastus", "lifecycle": "active"}]), \
                    patch.object(coverage, "fetch_served_catalog",
                                 return_value={"skus": [{"name": "existing"}]}), \
                    patch.object(coverage, "fetch_enumerated_skus",
                                 return_value={"existing", "new"}):
                self.assertEqual(coverage.main(), 1)
            self.assertEqual(json.loads(path.read_text())["regions"][0]["missing"], ["new"])

    def test_fetch_error_retains_category_and_still_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "coverage.json"
            with patch("sys.argv", ["guard", "--all-regions", "--diagnostics", str(path)]), \
                    patch.object(coverage, "get_arm_token", return_value="token"), \
                    patch.object(coverage, "get_subscription_id", return_value="subscription"), \
                    patch.object(coverage, "discover_public_regions",
                                 return_value=[{"name": "eastus", "lifecycle": "active"}]), \
                    patch.object(coverage, "fetch_served_catalog", side_effect=TimeoutError()):
                self.assertEqual(coverage.main(), 1)
            self.assertEqual(json.loads(path.read_text())["regions"][0]["errorType"], "TimeoutError")


if __name__ == "__main__":
    unittest.main()
