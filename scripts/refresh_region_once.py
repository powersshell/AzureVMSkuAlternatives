"""Preserve regional evidence, inspect refresh telemetry, then optionally refresh once."""

import argparse
import json
import re
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path

from check_catalog_coverage import (
    API_BASE, coverage_evidence, fetch_enumerated_skus, fetch_json,
    fetch_served_catalog, get_arm_token, get_subscription_id,
)

RESOURCE_GROUP = "rg-vmsku-alternatives"
FUNCTION_APP = "vmsku-api-func-cus"
WORKSPACE = "vmsku-alternatives-webapp-logs"


def az_json(*args):
    return json.loads(subprocess.check_output(
        ["az", *args, "--only-show-errors", "-o", "json"], text=True
    ))


def snapshot(region, subscription, token, page_observer=None):
    catalog = fetch_served_catalog(region)
    location_mismatches = []
    enumerated = fetch_enumerated_skus(
        region, subscription, token, diagnostics=location_mismatches,
        **({"page_observer": page_observer} if page_observer is not None else {}))
    result = coverage_evidence(region, catalog, enumerated)
    result["sourceLocationMismatches"] = location_mismatches
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", required=True)
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--output", default="regional-refresh-evidence.json")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z][a-z0-9]{1,39}", args.region):
        parser.error("Region must be a public Azure region slug.")

    report = {"region": args.region, "refreshRequested": args.refresh}

    def save():
        Path(args.output).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    try:
        token, subscription = get_arm_token(), get_subscription_id()
        if not token or not subscription:
            raise RuntimeError("Azure credentials are unavailable.")
        app_id = (f"/subscriptions/{subscription}/resourceGroups/{RESOURCE_GROUP}"
                  f"/providers/Microsoft.Web/sites/{FUNCTION_APP}")
        app = az_json("rest", "--method", "get", "--url",
                      f"https://management.azure.com{app_id}?api-version=2024-04-01")
        report["functionState"] = app["properties"]["state"]
        health = az_json("rest", "--method", "get", "--url",
                         f"https://management.azure.com{app_id}/providers/"
                         "Microsoft.ResourceHealth/availabilityStatuses/current?api-version=2024-02-01")
        report["resourceHealth"] = health.get("properties", {}).get("availabilityState")
        report["serviceHealth"] = fetch_json(f"{API_BASE}/health").get("status")
        report["before"] = snapshot(args.region, subscription, token)
        regions = fetch_json(f"{API_BASE}/regions")["regions"]
        status = next((r for r in regions if r["name"] == args.region), None)
        if status is None:
            raise RuntimeError("Region is not in the application's discovered public catalog.")
        report["refreshStatus"] = {key: status.get(key) for key in (
            "dataStatus", "skuCount", "lastRefreshAttempt", "lastSuccessfulRefresh", "dataStale"
        )}
        save()
        workspace = az_json("monitor", "log-analytics", "workspace", "show",
                            "--resource-group", RESOURCE_GROUP, "--workspace-name", WORKSPACE)
        query = (
            "AppTraces | where TimeGenerated > ago(2d) "
            f"| where AppRoleName == '{FUNCTION_APP}' "
            "| extend p=parse_json(Message) "
            f"| where tostring(p.region) == '{args.region}' "
            "| where p.event_type == 'sku_refresh_region' "
            "| project TimeGenerated, status=tostring(p.status), "
            "totalSkus=toint(p.totalSkus), updatedSkus=toint(p.updatedSkus), "
            "pricedPct=toreal(p.pricedPct), durationSec=toreal(p.durationSec) "
            "| top 10 by TimeGenerated desc"
        )
        report["refreshTelemetry"] = az_json(
            "monitor", "log-analytics", "query", "--workspace", workspace["customerId"],
            "--analytics-query", query, "--timespan", "P2D",
        )
        save()
        print(json.dumps(report, indent=2), flush=True)
        if not args.refresh:
            return 0
        if (report["functionState"] != "Running"
                or report["resourceHealth"] not in {"Available", "Unknown"}
                or report["serviceHealth"] != "healthy"):
            raise RuntimeError("Function health does not permit a refresh.")
        if status.get("dataStatus") != "ready" or not report["refreshTelemetry"]:
            raise RuntimeError("Healthy prior refresh evidence is unavailable; inspect before refreshing.")
        latest = report["refreshTelemetry"][0]
        if latest.get("status") != "ok":
            raise RuntimeError("Latest regional refresh failed; investigate ingestion before refreshing.")
        if not report["before"]["missing"]:
            print("No missing sizes; no refresh performed.")
            return 0
        keys = az_json("functionapp", "keys", "list", "--name", FUNCTION_APP,
                       "--resource-group", RESOURCE_GROUP)
        key = keys.get("functionKeys", {}).get("default")
        if not key:
            raise RuntimeError("Default function key is unavailable.")
        request = urllib.request.Request(
            f"{API_BASE}/refresh-region?region={urllib.parse.quote(args.region)}",
            data=b"", headers={"x-functions-key": key}, method="POST",
        )
        report["refreshAttempted"] = True
        save()
        # Never retry this write: a timeout does not mean the invocation stopped.
        with urllib.request.urlopen(request, timeout=600) as response:
            result = json.load(response)
        report["refreshResult"] = {
            "status": result.get("status"), "skusUpdated": result.get("skusUpdated"),
            "coverage": result.get("coverage"),
        }
        save()
        if result.get("status") != "success":
            raise RuntimeError("Targeted refresh did not report success.")
        report["after"] = snapshot(args.region, subscription, token)
        save()
        if report["after"]["missing"]:
            raise RuntimeError("Independent post-refresh inventory still has missing sizes.")
        print(f"Verified {args.region}: all {report['after']['enumeratedCount']} enumerated sizes served.")
        return 0
    except Exception as exc:
        report["errorType"] = type(exc).__name__
        save()
        raise


if __name__ == "__main__":
    raise SystemExit(main())
