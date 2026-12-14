"""Read-only paired capture of the guard and operator ARM inventory paths."""

import argparse
import hashlib
import json
import re
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import check_catalog_coverage as guard
import refresh_region_once as operator
from region_catalog import discover_public_regions, is_vm_sku_for_region


def now():
    return datetime.now(timezone.utc).isoformat()


def safe_url(url):
    parsed = urllib.parse.urlsplit(url)
    path = re.sub(r"/subscriptions/[^/]+", "/subscriptions/{subscription}", parsed.path)
    query = {}
    for key, value in urllib.parse.parse_qsl(parsed.query):
        query[key] = (value if key in {"api-version", "$filter"} else
                      "sha256:" + hashlib.sha256(value.encode()).hexdigest())
    return {"host": parsed.netloc, "path": path, "query": query}


def sku_record(sku):
    # ARM SKU specifications are public; omit any unexpected subscription fields.
    return {key: sku[key] for key in (
        "name", "resourceType", "family", "size", "tier", "locations", "locationInfo", "capabilities"
    ) if key in sku}


def reconciliation_telemetry(region):
    workspace = operator.az_json(
        "monitor", "log-analytics", "workspace", "show",
        "--resource-group", operator.RESOURCE_GROUP, "--workspace-name", operator.WORKSPACE)
    query = (
        "AppTraces | where TimeGenerated > ago(3h) "
        f"| where AppRoleName == '{operator.FUNCTION_APP}' "
        "| extend p=parse_json(Message) "
        "| where p.event_type in ('sku_catalog_reconciliation', "
        "'sku_reconciliation_selection', 'sku_reconciliation_refresh_run', 'sku_refresh_region') "
        f"| where tostring(p.region) == '{region}' or "
        "p.event_type in ('sku_reconciliation_selection', 'sku_reconciliation_refresh_run') "
        "| project TimeGenerated, eventType=tostring(p.event_type), region=tostring(p.region), "
        "status=tostring(p.status), missingSkuCount=toint(p.missingSkuCount), "
        "missingSkuSample=p.missingSkuSample, refreshTargets=toint(p.refreshTargets), "
        "totalSkus=toint(p.totalSkus), updatedSkus=toint(p.updatedSkus), "
        "regionsRequested=toint(p.regionsRequested), regionsCompleted=toint(p.regionsCompleted), "
        "regionsOk=toint(p.regionsOk), regionsFailed=p.regionsFailed, "
        "regionsUnpriced=p.regionsUnpriced, regionsMissing=p.regionsMissing, "
        "regionsEmpty=p.regionsEmpty, reconciliationErrors=p.reconciliationErrors "
        "| top 50 by TimeGenerated desc"
    )
    return operator.az_json(
        "monitor", "log-analytics", "query", "--workspace", workspace["customerId"],
        "--analytics-query", query, "--timespan", "PT3H")


def capture(region, subscription, token, caller):
    result = {"region": region, "caller": caller, "startedAt": now(), "pages": []}

    def observe(url, response, data):
        rows = data["value"]
        result["pages"].append({
            "request": safe_url(url),
            "nextLink": safe_url(data["nextLink"]) if data.get("nextLink") else None,
            "responseIds": {key: response.headers[key] for key in (
                "x-ms-request-id", "x-ms-correlation-request-id", "x-ms-routing-request-id", "Date"
            ) if key in response.headers},
            "rowCount": len(rows),
            "regionalVmCount": sum(is_vm_sku_for_region(row, region) for row in rows),
            "bodySha256": hashlib.sha256(response.content).hexdigest(),
            "disputedFamilyRecords": [
                sku_record(row) for row in rows
                if re.fullmatch(r"Standard_L\d+(?:as|ias)_v5", row.get("name", ""))
            ],
        })

    try:
        if caller == "operator":
            result["coverage"] = operator.snapshot(
                region, subscription, token, page_observer=observe)
        else:
            catalog = guard.fetch_served_catalog(region)
            mismatches = []
            names = guard.fetch_enumerated_skus(
                region, subscription, token, diagnostics=mismatches, page_observer=observe)
            result["coverage"] = guard.coverage_evidence(region, catalog, names)
            result["coverage"]["sourceLocationMismatches"] = mismatches
        result["completedAt"] = now()
        return result
    except Exception as exc:
        result["errorType"] = type(exc).__name__
        result["completedAt"] = now()
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", required=True)
    parser.add_argument("--output", default="regional-refresh-evidence.json")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z][a-z0-9]{1,39}", args.region):
        parser.error("Region must be a public Azure region slug.")
    token, subscription = guard.get_arm_token(), guard.get_subscription_id()
    if not token or not subscription:
        raise RuntimeError("Azure credentials are unavailable.")
    report = {
        "region": args.region, "startedAt": now(), "readOnly": True,
        "sameTokenAndSubscriptionForAllCaptures": True,
        "subscriptionMatchesCliDefault": subscription == guard._run_az(
            ["account", "show", "--query", "id", "-o", "tsv"]),
        "captures": [],
    }

    def save():
        Path(args.output).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    try:
        # Parallel observations eliminate minutes of publication drift between callers.
        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(capture, args.region, subscription, token, caller)
                     for caller in ("guard", "operator")]
            report["captures"].extend(call.result() for call in calls)
        save()
        regions = discover_public_regions(subscription, token)
        report["discovery"] = {"completedAt": now(), "regionCount": len(regions)}
        if not any(row["name"] == args.region and row["lifecycle"] == "active" for row in regions):
            raise RuntimeError("Target is absent from the independently discovered active regions.")
        # Reproduce all-regions setup, retaining identical credentials and request code.
        report["captures"].append(capture(args.region, subscription, token, "guard-after-discovery"))
        save()
        report["recentTelemetry"] = reconciliation_telemetry(args.region)
        save()
        failed = any("errorType" in row for row in report["captures"])
        print(json.dumps({
            "readOnly": True, "subscriptionMatchesCliDefault": report["subscriptionMatchesCliDefault"],
            "captures": [{
                "caller": row["caller"], "pages": len(row["pages"]),
                "coverage": row.get("coverage"), "errorType": row.get("errorType")
            } for row in report["captures"]]
        }, indent=2))
        if failed:
            raise RuntimeError("One or more paired inventory captures failed; inspect retained evidence.")
        return 0
    except Exception as exc:
        report["errorType"] = type(exc).__name__
        raise
    finally:
        report["completedAt"] = now()
        save()


if __name__ == "__main__":
    raise SystemExit(main())
