# Azure VM SKU Alternatives - Web Application

A serverless web application for comparing Azure Virtual Machine SKUs based on comprehensive hardware specifications, capabilities, and pricing. Built with Azure Static Web Apps and Azure Functions.

## Architecture

- **Frontend**: HTML, CSS, JavaScript (hosted on Azure Static Web Apps)
- **Backend**: Azure Functions (Python v2 programming model) for API endpoints
- **Infrastructure**: Bicep templates for Infrastructure as Code (IaC)
- **Authentication**: Azure Managed Identity for secure Azure resource access
- **Monitoring**: Application Insights and Log Analytics

## Features

- 🔍 **Comprehensive VM Comparison**: Compare VMs across all capabilities (CPU, Memory, GPU, Storage, Network)
- ⚖️ **Customizable Weighting**: Adjust importance of different hardware aspects
- 💰 **Real-time Pricing**: Integration with Azure Retail Prices API
- 📊 **Similarity Scoring**: Intelligent weighted scoring algorithm
- 🌍 **Public-region Support**: Dynamically discovered public Azure regions, including restricted regions; Government and China remain outside this first implementation
- 💱 **Multi-currency**: Pricing in multiple currencies (USD, EUR, GBP, etc.)
- 📈 **Export Capability**: Export results to CSV
- 🎯 **Special Filters**: NVMe and GPU matching requirements
- 📱 **Responsive Design**: Modern, mobile-friendly UI

## Public region discovery and coverage

`GET /api/regions` is the shared public-cloud inventory for the main picker, Browse restoration, and availability-check picker. It unions physical ARM locations with Microsoft's published [public region inventory](https://learn.microsoft.com/en-us/azure/reliability/regions-list). It does not filter to the "recommended" category or require a region to have pricing. Internal ARM staging/EUAP locations and logical geographies are not public production regions. Published announced regions remain visible but disabled until they become active in ARM, the published inventory, or the region's live Compute VM SKU catalog. When ARM location visibility differs between identities, discovery verifies announced regions with a completely paginated Compute query and requires an actual VM SKU whose locations include that region. Such regions expose `computeVisible: true`; this is catalog availability, not a guarantee of subscription quota, capacity or deployability. Failed Compute probes fail discovery and preserve the last-known-good inventory.

The `vmskuregions` table stores a last-known-good inventory snapshot and separate per-region data status. Discovery runs at 03:00, 09:00, 15:00 and 21:00 UTC and bootstraps pending, failed, and empty regional caches. The daily 02:00 UTC refresh rediscovers the inventory and refreshes every active region. API deployments also request discovery/bootstrap. No region-specific code change or redeployment is needed when new regions appear in upstream sources.

An additional hourly timer at minute 30 reconciles newly published sizes in already-ready active regions, without refreshing on user reads. Each invocation checks at most eight regions using complete, location-filtered ARM Compute pagination and projected cache row keys, and stops after finding two regions needing refresh. Only missing non-Promo SKU names trigger the existing regional refresh pipeline (including complete pricing, enrichment, persistence checks and at most one delayed retry per targeted region); matching inventories do not fetch pricing. This is addition detection, not a replacement for the daily capability/pricing refresh or completeness guards.

Progress is durable in `vmskuregions` under partition `sku-reconciliation`: each region records `lastAttempt`, `error` and `missingSkuCount`. Oldest-attempt-first ordering rotates through every ready region, including after process restarts; failed checks also advance so one failing region cannot starve the rest. With N ready regions, an unchanged inventory normally takes `ceil(N/8)` hourly invocations per sweep; widespread additions can take `ceil(N/2)` because of the refresh cap. Upstream publication delays, failed invocations and retries can extend that latency. Empty/truncated ARM responses and cache-query failures are recorded, logged as `sku_catalog_reconciliation` events and fail the invocation, never treated as equal inventory. Metadata-check failures preserve ready data; failed targeted refreshes retain the existing failed-region/bootstrap semantics. Hourly reconciliation does not rediscover regions or scan/prune price history; the existing six-hour discovery/bootstrap and daily full refresh schedules remain unchanged.

Targeted-refresh summaries use `sku_reconciliation_refresh_run`, not `sku_refresh_run`, so a small hourly reconciliation cannot be mistaken for completion of a requested full refresh. Bounds apply to region counts, not ARM page counts or a hard wall-clock deadline; every regional ARM snapshot must finish pagination before comparison.

Live SKU enumeration, persisted refreshes, discovery probes and reconciliation use the shared `region_catalog.is_vm_sku_for_region(sku: dict, region: str) -> bool` predicate: only `resourceType == 'virtualMachines'`, with a nonempty name not ending in `_Promo`, and a `locations` array explicitly containing the target region (case-insensitive). Missing, malformed or off-region membership is not evidence that a size is offered there. This is checked across every page: ARM `nextLink` values remain opaque and are followed unchanged, but their contents are not trusted to retain the initial location filter. Existing pagination origin/cycle/completeness checks remain in force. A resulting empty inventory preserves existing cache rows and is treated as degraded/failed by the existing scheduled-refresh/reconciliation paths. The served-side inventory is queried directly from durable `vmskus` regional partitions with `select=['RowKey']`, never from an in-process or live-fallback serving cache.

The former acceptance of off-region records is locally reproduced and corrected; its connection to the December 14 eleven-size discrepancies remains unproven without raw source `locations` evidence for those names.

All scheduled writers (daily, discovery/bootstrap and hourly reconciliation) and `/refresh-region` share one distributed Table writer lease at `vmskuregions` partition `lease`, row `sku-cache-writer`. Atomic creation and ETag-conditional expired-lease takeover/release prevent overlapping writers from regressing SKU/pricing snapshots or catalog status. A busy timer invocation fails explicitly without publishing a successful refresh summary; manual requests return HTTP 409. Ordinary reads remain unlocked. The lease is released on normal completion/failure. Crash recovery expires it after two hours; that window deliberately exceeds the hard one-hour `functionTimeout` in `web-app\api\host.json`, so a timed-out writer cannot still be writing when another takes over. The code checks that file and the `AzureFunctionsJobHost__functionTimeout` override and refuses unbounded or greater-than-one-hour configurations. Do not extend the host timeout without redesigning the lease window. A crashed worker can therefore delay background progress for up to two hours; there is no premature timeout-based unlock or assumption that timers finish in 30 minutes.

Focused offline regressions live in `web-app\api\tests\test_unit.py` (`TestSkuCatalogReconciliation`, `TestSkuRefreshLease`, `TestPublicRegions`, and `TestTemporaryDisks.test_actual_refresh_persistence_round_trip`) and `web-app\api\tests\test_regions.py` (explicit regional membership, complete/error ARM pagination and bootstrap). Run from the repository root:

```powershell
python -m pytest web-app\api\tests\test_regions.py web-app\api\tests\test_unit.py::TestPublicRegions web-app\api\tests\test_unit.py::TestSkuCatalogReconciliation web-app\api\tests\test_unit.py::TestSkuRefreshLease web-app\api\tests\test_unit.py::TestTemporaryDisks::test_actual_refresh_persistence_round_trip -q
```

Inventory completeness is distinct from data availability. `/regions` includes `discoveredAt`, `stale` (over eight hours), `discoveryError`, lifecycle/restricted flags, `dataStatus` (`pending`, `ready`, `failed`, `empty`, `announced`), SKU/priced counts, refresh timestamps and `dataStale` (over 27 hours). Empty Compute responses are subscription observations, not proof that Azure offers no VMs in a region. Restrictions and missing prices do not hide regions. Discovery failures retain the previous snapshot, mark the error and fail the invocation; known regions can still refresh. Unexpected removals remain visible as `notSeen` and fail reconciliation rather than being silently deleted.

All Compute SKU pages must complete before any regional rows are written or pruned. Failed or empty Compute fetches preserve existing cache rows. Incomplete SKU transformation/persistence prevents a successful regional status. Successful regions can publish even when another region fails; a partial run is not reported as full coverage.

For rollout, deploy the API first. Its deployment starts discovery/bootstrap; production frontend deployments wait for `/regions` before publishing. PR previews do not wait for production API deployment: they still use the deployed API, so the region picker will show an explicit loading error until the new endpoint is available. PR workflows do not deploy the API or modify production data. Until regional backfill completes, newly listed regions explicitly show pending or failed data. The existing managed identity needs subscription Reader and Table Data Contributor permissions (including table creation); no new storage account is required.

Read-only proof and verification:

```powershell
python scripts\check_region_coverage.py --discover-only
python scripts\check_region_coverage.py
python scripts\check_catalog_coverage.py --all-regions
python scripts\check_temp_disk_metadata.py --all-regions
python -m pytest web-app\api\tests\test_regions.py -m unit -q
python -m pytest web-app\api\tests\test_unit.py -m unit -k "PublicRegions or TemporaryDisks" -q
node scripts\test_region_ui.js
```

The live guards need Azure public-cloud read credentials through the existing CLI/OIDC identity. Region reconciliation runs every six hours, independently of the application's stored inventory. The daily/post-API-deployment catalog guard checks every discovered active region against Compute, not a two-region sample. Missing, empty, failed, stale, and uninitialized data fail the guards instead of receiving a green completeness result. Review Actions failures alongside the existing Azure Monitor refresh alerts. Source publication delays still bound how quickly a new region can be discovered.

## Advanced Browse filtering

Browse keeps name/family, active-vCPU, memory, vendor and GPU-presence filters visible. Expand **Advanced filters** for architecture, processor generation/model, memory per active vCPU, threads per core, temporary storage/NVMe presence, data-disk/NIC limits, uncached IOPS/throughput, network bandwidth, Premium Storage, ephemeral OS disks, boot generations/controllers, accelerated networking, RDMA, security capabilities, mapped GPU specifications, zones, retirement/growth restrictions and a compute-price ceiling.

Different requirements are ANDed; options within one multi-select are ORed. Empty fields mean Any and numeric boundaries are inclusive. All new requirements and lifecycle exclusions are inactive initially. Field-level errors block matching, export and sharing rather than silently applying invalid ranges.

Categorical fields use searchable multi-select dropdowns: select several options without modifier keys, remove individual selections with their remove buttons, or use **Clear selections** to return to Any. This applies to architecture, processor generation/model, boot generation, remote disk controller, confidential computing type, GPU model/vendor/architecture and availability zones. Architecture always offers **x64** and **Arm64**; boot generation offers **Gen 1** and **Gen 2** (stored as `V1`/`V2` for existing links). Options absent from verified data are labeled **verification pending**, not unavailable in the region. Older API previews explain that legacy x64 values may be defaults; verification requires the reviewed API release and capability-cache refresh. Offering an option does not assert support.

Missing/invalid data is **Unknown**, not zero or No. Active requirements exclude unknown values unless **Include unknown values** is checked. Such matches are counted and marked unverified in their Specs disclosure and exports; known mismatches never pass. **Require available price** always rejects missing prices. Specs displays the capability values behind matching without adding permanent table columns.

The budget uses the numeric price behind the displayed OS, currency and purchase option, including Extra Discount where applicable (never for Savings Plan rates). Select hourly or monthly; monthly assumes 730 hours. Changing currency reinterprets the numeric ceiling in that currency, not an FX-converted budget. Compute prices exclude storage/networking; existing Windows pricing estimates and Spot's Linux-only behavior are unchanged.

Filters survive region/currency/tab changes. Data-dependent options absent from the current region remain selectable/removable rather than being silently discarded. Reset clears filters/unknown inclusion while retaining region and pricing. **Copy Browse link** includes versioned `browse` URL state for region, pricing, discount, sorting and filters. Ordinary visits start on Find alternatives; device-local `vmsku_browse_v1` settings are restored once when Browse is first selected and regions are available, without replacing an already selected region and its pricing context. Explicit Browse links select Browse before region loading finishes and take priority over device-local state, even for empty/reset filters. Selecting Find alternatives removes the Browse URL state, and loading/retrying regions never changes the selected tab. Pending restoration cannot overwrite a shared link with defaults. Pagination is not saved. Invalid links or blocked storage produce an explanation; browsing still works. Filter state is public in shared URLs: do not enter sensitive information into search. CSV/XLSX export the same filtered/sorted matches across all pages, with nullable capability columns; the Excel info sheet records requirements and unknown policy.

### Data contract and rollout

`/api/grid` adds `browseCapabilities` with `schemaVersion: 1`. Numbers/booleans can be null; lists distinguish unknown (`null`) from known empty (`[]`). Existing top-level fields and comparison behavior are retained. Authoritative parsing uses raw Compute SKU capabilities, the existing processor/GPU mappings, bandwidth enrichment and lifecycle catalogs:

| Browse fields | Source / units |
| --- | --- |
| `vCPUs`, `memoryGB`, `memoryPerVcpu`, `vCPUsPerCore` | `vCPUsAvailable` (or `vCPUs` when absent), `MemoryGB` (GiB), derived GiB/active vCPU, `vCPUsPerCore` |
| `architecture`, `hyperVGenerations`, `diskControllerTypes` | `CpuArchitectureType`, `HyperVGenerations`, `DiskControllerTypes`; boot generation is not processor generation or `_vN` hardware version |
| `hasTempDisk`, `nvme` | Existing resource-volume/local-NVMe capacity parsing; local temporary NVMe is not the remote NVMe controller |
| `maxDataDisks`, `maxNics`, `uncachedDiskIOPS`, `uncachedDiskMBps` | `MaxDataDiskCount`, `MaxNetworkInterfaces`, `UncachedDiskIOPS`, `UncachedDiskBytesPerSecond / 1,000,000`; VM-wide published limits |
| `premiumIO`, `ephemeralOSDisk`, `acceleratedNetworking`, `encryptionAtHost`, `rdmaEnabled` | Corresponding raw SKU support flags; absent flags remain null |
| `trustedLaunch`, `confidentialComputingType` | Known boot generations plus `TrustedLaunchDisabled` (Gen1-only is ineligible), raw confidential-computing type; size eligibility is not actual VM/OS/image eligibility |
| `cpuGeneration`, `cpuModels`, `cpuVendor` | Existing curated series-to-processor mapping, with definitive Arm architecture; multiple models are possibilities, not a guaranteed assigned host |
| `gpuCount`, `gpuAllocation`, `gpuMemoryGB`, GPU model/vendor/architecture | Raw reported count separately from existing verified full/fractional allocation and mapped VM-total memory (GB) |
| `networkBandwidthMbps` | Existing cached/static aggregate bandwidth enrichment, Mbps; not per NIC or guaranteed workload throughput |
| `availabilityZones`, lifecycle flags | Regional SKU metadata and current curated lifecycle annotations; not current capacity, quota, or subscription eligibility |

Cache refresh replaces the complete `browseCapabilitiesJson` snapshot even under Table Storage merge upserts, preventing old numeric/boolean properties from reviving missing values. `browseNetworkBandwidthKnown` masks stale network enrichment; `browseZonesKnown` identifies known empty zone lists. Legacy rows expose only defensible facts (for example positive numeric values or known temporary-disk presence); ambiguous old false/zero defaults remain unknown until a successful refresh.

**PR previews use the shared production API.** The UI explicitly reports unsupported contract/coverage and never fabricates missing support. Release the reviewed API and complete a successful cache refresh before expecting full filter coverage. Do not dispatch the Functions workflow on a feature branch: it targets production. A successful frontend preview is not proof the backend feature is live. CORS configuration remains platform-managed and unchanged.

Detailed local-disk count/capacity/IOPS, cached/burst remote storage, disk-type-specific limits, MANA/NetVSC, maintenance guarantees, nested virtualization, FPGA and RDMA topology/performance require separate authoritative enrichment and are deferred.

Offline checks (run at repository root):
```powershell
python -m pytest web-app\api\tests\test_browse_filters.py -m unit -q
node scripts\test_browse_filters_ui.js
node scripts\test_savings_plan_ui.js
node --check web-app\src\browse-filters.js
node --check web-app\src\app.js
```

## Generation migration planning

Source Gen and Target Gen are visible in the main comparison form, outside Advanced Options. They describe Hyper-V boot generations, not hardware `_vN` versions. Auto resolves only single-generation source sizes. Comparisons remain available for ambiguous sources, but their generation path and effort are unassessed until Source Gen is selected.

The website Target Gen dropdown offers Any Generation (default), Prefer Gen1, and Prefer Gen2. It is a preference, not a hard filter. Any removes generation ranking penalties, not factual migration warnings; Source Gen still determines the assessed path. Default comparisons may therefore reorder alternatives compared with the former same-generation preference, but scoring formulas and PAYG-based pricing logic are unchanged. Cards identify incompatible preferences separately from any alternate compatible path. The API, MCP and PowerShell still support `same` and retain their existing defaults.

Candidate guidance is a compact path/effort row, collapsed by default. Open Details for reasons, prerequisites and official references. Unsupported target preferences remain visible in the collapsed row. When backend assessment metadata is missing, cards omit the repeated empty panels; the shared migration guidance explains the limitation, existing risk badges remain visible, and exports still explicitly mark assessments as unassessed.

Every `/api/compare_vms` alternative has additive `migrationAssessment` metadata:

| Field | Meaning |
|---|---|
| `sourceGeneration`, `preferredTargetGeneration` | Resolved source and preferred target (1/2 or null) |
| `supportedCandidateGenerations`, `destinationGeneration` | Known supported generations and the assessed compatible destination; null destination means unassessed |
| `preferenceSupport` | `supported`, `unsupported`, `unknown`, or `not_requested` |
| `pathStatus` | `same_generation`, `generation_change`, or `unassessed` |
| `label`, `effort` | Visible path and planning category, not a duration or readiness guarantee |
| `reasons`, `checklist`, `guidanceUrls` | Independent risks, expandable prerequisites and official references |
| `eligibilityAssessed` | Always false: this app has SKU data, not the actual VM configuration |

Root `migrationEffort` retains its level/detail/guidanceUrl shape, but is now `Candidate-dependent` or `Unassessed`, not a hardware-version-only low-effort rating. Existing `migrationReadiness.bootGenerationChange` reflects the assessed compatible path, not an unsupported requested target. Comparison CSV/XLSX include assessment fields; source-independent Browse exports retain capability-only data.

The [supported Gen1 to Gen2 Trusted Launch upgrade](https://learn.microsoft.com/en-us/azure/virtual-machines/trusted-launch-existing-vm-gen-1) is conditional on size/OS/image, GPT/EFI readiness, security, backup and protection prerequisites. It requires Trusted Launch and does not change architecture. Test first, plan downtime, take a full backup/restore point, and understand that recovery to Gen1 requires that pre-upgrade backup. The pricing OS toggle is not an eligibility input. Gen2 to Gen1 must not be treated as an ordinary resize or an assumed supported in-place downgrade.

Offline checks:
```powershell
python -m pytest web-app\api\tests\test_unit.py -m unit -k BootGeneration -q
node scripts\test_generation_ui.js
pwsh -NoProfile -File scripts\Test-GenerationMigration.ps1
```

PR previews call the shared production API. New selectors can appear before backend assessment metadata is deployed; missing metadata is explained once in the shared guidance, not repeated as a panel on every card. A frontend-only deployment is not proof that the API or MCP feature is live. No pricing cache refresh is required for this computed generation metadata.

Local temporary-disk presence is separate cached capability data. Detection reads Compute's `MaxResourceVolumeMB` for SCSI and `NVMeDiskSizeInMiB` for local NVMe, with case-insensitive names and the legacy resource-disk alias supported. An explicit zero resource volume with zero or absent optional NVMe capacity means no local disk; incomplete/invalid data stays unknown unless a positive capacity proves presence. See the [official capability reference](https://learn.microsoft.com/en-us/azure/virtual-machines/enable-nvme-temp-faqs).

Cache refreshes persist `hasTempDisk` with `hasTempDiskKnown`; when the latter is false, readers return unknown regardless of a stale boolean retained by merge upserts. Known false is explicitly stored. Legacy cache rows without the marker still use an existing boolean or positive NVMe flag, otherwise unknown. `/grid` exposes nullable `hasTempDisk` for verification and API consumers. Deploy the API correction before refreshing regions: the existing full-region refresh workflow now compares every published disk flag with authoritative Compute capabilities using `scripts/check_temp_disk_metadata.py`. This restores the existing disk-loss warning and penalty without changing generation preferences or scoring weights.

## Savings plan pricing

Compare and Browse offer 1-year and 3-year compute savings plan pricing. `sp1YearHourly`, `sp1YearMonthly`, `sp3YearHourly`, and `sp3YearMonthly` are additive pricing fields; `Windows` suffixes hold estimated compute-plus-PAYG-license totals. Grid fields use `Linux`/`Windows` suffixes, and detailed differences use `sp1Year`/`sp3Year` with optional `Windows` suffixes. `/api/compare_regions` accepts `pricingModel=payg|sp1year|sp3year`; this affects regional cost sorting, not VM recommendations.

Rates come from nested `savingsPlan` entries on eligible Consumption meters using Retail Prices API `2023-01-01-preview`. Hourly precision is retained, monthly values are hourly times 730, and missing rates stay null/N/A. Windows estimates require matched Linux and Windows PAYG components. No extra Discount % is applied to savings plan rates, including export columns. Recommendation scores and their default order remain PAYG-based.

Monthly figures assume full eligible usage coverage under a fixed hourly commitment. Unused commitment expires; excess usage is PAYG. Software, storage, and networking are not covered by the compute savings benefit. This is public retail guidance, not bill prediction or commitment sizing; non-USD values are reference estimates.

### Cache and deployment

Deploy the API before expecting populated rates. The next successful regional cache refresh stores authoritative nullable savings fields in `savingsPlanPricing` JSON (avoiding stale values retained by merge upserts). `savingsPlanPricingStatus` is `not_refreshed` for old entries, `unavailable` for completed fetches without eligible rates, and `available` when a term has a rate. Incomplete pagination aborts persisted refreshes; coverage telemetry reports refreshed rows and each term's count. Existing USD cache entries show N/A until refreshed; there is no per-SKU backfill storm.

To refresh immediately after a successful API deployment, run **Actions > Refresh Pricing Cache > Run workflow** on `main`. This main-only workflow uses the existing Azure CI identity to invoke the full regional timer, preserving its enrichment and retry behavior. It waits for the `sku_refresh_run` Log Analytics event and fails if any requested region failed, remained unpriced, or did not complete. A successful trigger alone is not reported as a successful refresh. Avoid dispatching it while the daily 02:00 UTC timer is already running.

PR Static Web Apps previews call the existing production Functions URL. A frontend-only preview can show the new controls but cannot show cached savings rates until the matching API is deployed and refreshed. Do not treat a successful frontend workflow as proof the API feature is live.

Offline checks:
```powershell
python -m pytest web-app\api\tests\test_unit.py -m unit -k "SavingsPlanPricing or BuildGridRow"
node scripts\test_savings_plan_ui.js
python scripts\test_mcp_pricing.py
pwsh -NoProfile -File scripts\Test-SavingsPlanPricing.ps1
```

## Prerequisites

- **Azure Subscription**: Active Azure subscription
- **Azure CLI**: Version 2.40.0 or higher ([Install](https://aka.ms/installazurecli))
- **Node.js**: Version 18.x or higher (for local development)
- **PowerShell**: Version 7.0 or higher (for deployment scripts)
- **Git**: For version control and GitHub Actions

## Project Structure

```
web-app/
├── src/                      # Frontend application
│   ├── index.html           # Main HTML file
│   ├── styles.css           # Styling
│   ├── browse-filters.js    # Browse contract, filtering, controls and shared state
│   └── app.js               # Frontend logic
├── api/                      # Azure Functions API
│   ├── function_app.py      # Python v2 routes and cache/enrichment pipeline
│   ├── requirements.txt     # Python dependencies
│   ├── host.json            # Functions host configuration
│   └── local.settings.json  # Local development settings
├── infra/                    # Infrastructure as Code
│   ├── deploy.bicep         # Main deployment template
│   ├── main.bicep           # Core infrastructure
│   ├── modules/             # Bicep modules
│   │   └── role-assignment.bicep
│   ├── *.parameters.json    # Parameter files
│   ├── Deploy-Infrastructure.ps1   # Deployment script
│   └── Remove-Infrastructure.ps1   # Cleanup script
├── .github/
│   └── workflows/
│       └── azure-static-web-apps.yml  # CI/CD pipeline
├── staticwebapp.config.json  # Static Web App configuration
├── .gitignore
└── README.md
```

## Quick Start

### 1. Deploy Infrastructure

```powershell
# Navigate to the infrastructure directory
cd web-app/infra

# Login to Azure
az login

# Deploy the infrastructure
.\Deploy-Infrastructure.ps1 -Location "eastus2" -Sku "Free"
```

The script will:
- Create a resource group
- Deploy Azure Static Web App
- Configure Application Insights and Log Analytics
- Set up Managed Identity (Standard SKU)
- Assign necessary permissions
- Output deployment token for GitHub Actions

### 2. Configure GitHub Actions

1. Fork or clone this repository to your GitHub account
2. Add the following secrets to your GitHub repository:
   - `AZURE_STATIC_WEB_APPS_API_TOKEN`: Token from deployment output
   - `AZURE_SUBSCRIPTION_ID`: Your Azure subscription ID

To add secrets:
```
Repository → Settings → Secrets and variables → Actions → New repository secret
```

### 3. Deploy Application

Push your code to the `main` branch to trigger automatic deployment:

```bash
git add .
git commit -m "Initial deployment"
git push origin main
```

GitHub Actions will automatically build and deploy your application.

### 4. Access Your Application

After deployment completes, access your application at:
```
https://<your-static-web-app-name>.azurestaticapps.net
```

## Local Development

### Frontend Development

1. Open [src/index.html](src/index.html) in your browser
2. Use a local web server for better experience:

```bash
cd src
npx serve
```

### API Development

1. Install dependencies:
```bash
cd api
npm install
```

2. Configure local settings:
```bash
# Edit api/local.settings.json
{
  "Values": {
    "AZURE_SUBSCRIPTION_ID": "your-subscription-id"
  }
}
```

3. Start Azure Functions locally:
```bash
npm start
# or
func start
```

4. The API will be available at `http://localhost:7071/api/compare-vms`

## Testing

The test suite validates data quality, pricing consistency, and API contracts.

### Install test dependencies

```bash
cd api
pip install -r requirements-dev.txt
```

### Run unit tests (no network required)

```bash
cd api
python -m pytest tests/test_unit.py -m unit -v
```

Tests pure functions: pricing math, Windows RI surcharge, CPU vendor detection, capability extraction, similarity scoring, diff calculations.

### Run cache validation tests (requires Azure credentials)

```bash
cd api
python -m pytest tests/test_cache_validation.py -m cache -v
```

Validates all cached SKU data in Azure Table Storage: required fields, value ranges, pricing consistency (monthly ≈ hourly × 730), Windows ≥ Linux, RI < PAYG, Windows RI surcharge math, GPU field integrity, per-region coverage.

Requires either `AZURE_STORAGE_CONNECTION_STRING` env var or `DefaultAzureCredential`.

### Run API contract tests (requires live API)

```bash
cd api
python -m pytest tests/test_api_contract.py -m api -v
```

Calls the deployed API and validates response schemas, required fields, pricing data, and RI pricing variants. Set `API_BASE_URL` env var to test against a different endpoint.

### Run all tests

```bash
cd api
python -m pytest -v
```

## Configuration

### Static Web App SKU

- **Free**: Suitable for development and small-scale deployments
  - Managed identity not available
  - API requires anonymous access

- **Standard**: Recommended for production
  - Managed identity support
  - Custom domains
  - Enhanced performance

### Environment Variables

Configure these in your Static Web App settings:

- `AZURE_SUBSCRIPTION_ID`: Subscription ID for VM SKU queries

To set via Azure CLI:
```bash
az staticwebapp appsettings set \
  --name <static-web-app-name> \
  --resource-group <resource-group> \
  --setting-names AZURE_SUBSCRIPTION_ID="your-subscription-id"
```

## API Reference

### POST /api/compare_vms

Compare a VM SKU with alternatives in a region.

**Request Body:**
```json
{
  "skuName": "Standard_D4s_v3",
  "location": "eastus",
  "minSimilarityScore": 0,
  "maxResults": 50,
  "includeDownsizingOptions": true,
  "currencyCode": "USD",
  "weightCPU": 2.0,
  "weightMemory": 2.0,
  "weightGPU": 2.0,
  "weightStorage": 1.0,
  "weightNetwork": 1.0,
  "weightFeatures": 0.5,
  "requireNVMeMatch": false,
  "requireGPUMatch": false
}
```

> **Note:** `minSimilarityScore` is an optional floor (default `60`) and `maxResults`
> optionally caps **each group independently** (positive integer; omit for no cap).
> The web UI sends `minSimilarityScore: 0`, `maxResults: 50` and
> `includeDownsizingOptions: true`. It shows up to 50 per group, never filling
> qualified recommendations with undersized options. Ranking and tie-breakers
> are unchanged within each group.

**Intentional default behavior change:** `alternatives` now contains only candidates
with known, finite, positive effective vCPUs and RAM meeting both source minimums.
No custom minimums or legacy bypass are provided. Constraints (architecture/GPU/NVMe)
apply before full-pool capacity assessment, the existing similarity floor applies
before result caps, and lifecycle score penalties retain their existing semantics.

`capacityRequirements` has `schemaVersion: 1`, `state` (`assessed` or `unassessed`),
`vCPUs`, `memoryGB`, and `reasons`. Invalid source facts yield explicit unassessed
state, null invalid minimums, retained source details and no recommendations.
Raw ARM numeric capability strings are normalized; cached numeric strings,
booleans, zero, negative and nonfinite normalized facts cannot qualify.

Each result's `capacityAssessment` has `state` and `reasons`. `meets_minimums`
has no reasons. `below_minimums` includes each `below_minimum` reason's `resource`
(`vCPUs` or `memoryGB`), `required`, `actual`, `deficit` and `deficitPercent`
(unrounded). Other missing dimensions carry `unknown` reasons. Unknown-only
candidates are `unassessed`, counted but not returned as proven downsizing.

`capacitySummary` contains `meets_minimums`, `below_minimums`, and `unassessed`
groups, each with `assessedCandidates` (after request constraints, before floor),
`passingSimilarity` (before cap), and `returned`. Unassessed candidates do not
undergo ranking and have zero passing/returned counts. `totalMatches` equals
qualified `passingSimilarity`, not all similar sizes.

`includeDownsizingOptions` is a boolean, default **false**; invalid types return 400.
Only true adds `downsizingAlternatives` and `totalDownsizingMatches` (pre-cap,
above the floor). Both exposed collections receive bulk RI supplementation.
Clients must deliberately read the separate group; no matches, invalid facts or
local display filters never cause fallback to smaller recommendations.

The site retains source details when no recommendations exist and distinguishes
capacity exclusions, similarity exclusions, request constraints and local display
filters. Shared vendor/generation/lifecycle controls and price ordering apply to
each group separately. Comparison CSV/XLSX schema is unchanged and **excludes
downsizing options**, including when none of the recommendations are visible under
local filters. No qualified recommendations means exports are disabled.

Capacity qualification is not migration eligibility or a budget guard. CPU/cost
outliers, architecture/boot changes, GPU suitability and local-disk loss still
require assessment. Deploy this API contract **before** the frontend; a frontend
reaching an older API refuses legacy results with a feature-unavailable message.
Production deployment and live/CORS checks require separate release approval.

**Response:**
```json
{
  "targetSku": {
    "name": "Standard_D4s_v3",
    "vCPUs": 4,
    "memoryGB": 16,
    "pricing": {
      "hourlyPrice": 0.192,
      "monthlyPrice": 140.16,
      "currency": "USD"
    },
    "zones": "1, 2, 3"
  },
  "alternatives": [
    {
      "name": "Standard_D4as_v4",
      "similarityScore": 95.5,
      "capacityAssessment": {"state": "meets_minimums", "reasons": []},
      "vCPUs": 4,
      "memoryGB": 16,
      "pricing": {...},
      "zones": "1, 2, 3"
    }
  ],
  "totalMatches": 1,
  "capacityRequirements": {
    "schemaVersion": 1,
    "state": "assessed",
    "vCPUs": 4,
    "memoryGB": 16,
    "reasons": []
  },
  "capacitySummary": {
    "meets_minimums": {"assessedCandidates": 1, "passingSimilarity": 1, "returned": 1},
    "below_minimums": {"assessedCandidates": 1, "passingSimilarity": 1, "returned": 1},
    "unassessed": {"assessedCandidates": 0, "passingSimilarity": 0, "returned": 0}
  },
  "downsizingAlternatives": [
    {
      "name": "Standard_D2as_v5",
      "vCPUs": 2,
      "memoryGB": 8,
      "capacityAssessment": {
        "state": "below_minimums",
        "reasons": [
          {"code": "below_minimum", "resource": "vCPUs", "required": 4, "actual": 2, "deficit": 2, "deficitPercent": 50},
          {"code": "below_minimum", "resource": "memoryGB", "required": 16, "actual": 8, "deficit": 8, "deficitPercent": 50}
        ]
      }
    }
  ],
  "totalDownsizingMatches": 1
}
```

### Capacity regression checks

Run from the repository root with the existing Python/Node tooling (no npm test
script or additional UI framework):

```powershell
python -m pytest web-app\api\tests\test_unit.py -m unit -k Capacity -q
node scripts\test_capacity_ui.js
node scripts\test_generation_ui.js
node scripts\test_savings_plan_ui.js
python scripts\test_mcp_pricing.py
```

`tests/test_api_contract.py::TestCapacityContracts` provides post-deployment checks;
the unit suite also executes these same assertions against mocked real route
responses, without network access.

The controlled benchmark accepts the retained November 18 evidence folder
(`benchmark.py` plus the four `catalog-<region>.json` snapshots) as read-only input:

```powershell
python scripts\benchmark_capacity.py --evidence-dir <frozen-evidence-folder> --output <session-output.json>
python scripts\benchmark_capacity.py --routes-only --evidence-dir <frozen-evidence-folder> --output <session-route-output.json>
```

It uses the production capacity assessment and partition helpers, an independent
Decimal oracle, frozen score replay and real mocked comparison routes. The
snapshots are session evidence, not a live Azure inventory or committed dataset.
`scripts\check_recommendation_quality.py` checks the deployed capacity contract,
D14_v2 and constrained-vCPU cases in addition to existing ranking properties.

#### November 18 frozen-catalog result

The implemented assessment/partition path was evaluated across 5,331 region/SKU
entries (1,516 names), 7,115,640 source/candidate pairs and 31,986 ranking
configurations in East US 2, West Europe, Southeast Asia and Australia East.
All 117 representative mocked real-route responses passed default protection,
optional group, independent cap, ordering, count and no-match assertions.
These correlated configurations are not independent users or tested migrations.

- Undersized first choices: **3,591 before, zero after** among returned
  recommendations; all **28,395** already-fitting first choices were preserved.
- All **159,600** returned top-five recommendation slots met both minimums.
  In the **31,878** cases with at least five qualifying candidates, all five
  qualified in **31,878 after**, versus **16,862 before** (52.90%).
- **Six resource no-match configurations** remain: Australia East
  `Standard_M416ms_v2`, balanced/cost with Any/Gen1/Gen2 preferences. They return
  no recommendations, not undersized fallbacks. There are 31,980 protected
  first choices versus 31,986 baseline first choices.
- Qualified pool size: median **548**, p90 **1,194**, range **0–1,407**.
  Downsizing pool: median **778**, p90 **1,242**, range **0–1,406**, before caps.

Capacity-only qualification is not a general safety improvement in every dimension:

| First-choice characteristic | Baseline (31,986 choices) | Protected (31,980 choices) |
|---|---:|---:|
| Architecture change | 6,109 | 5,956 |
| Unsupported boot preference | 428 | 1,290 |
| Temporary-disk loss | 1,937 | 2,363 |
| Lifecycle warning | 8 | 8 |
| Non-burstable source to burstable | 16 | 16 |
| Source GPU missing | 21 | 75 |
| GPU profile-score shortfall | 344 | 213 |
| GPU VRAM shortfall | 370 | 233 |
| GPU metadata unassessed | 244 | 295 |
| More effective vCPUs than source | 722 | 1,909 |

Known-price first-choice median monthly USD rose from **$1,331.52** (31,922
priced choices) to **$1,401.60** (31,890). Across 31,890 paired priced choices,
the largest increase versus the baseline recommendation was **4,093.995%**;
the largest decrease was 87.107%, and the median change was zero. Maximum
first-choice CPU/source ratio rose from **20× to 24×**. No budget, CPU ceiling,
GPU/boot/architecture/local-disk guard or scoring reweighting is claimed here.
Live preview/API/CORS validation remains a separate approved deployment step.

## Monitoring

### Application Insights

Monitor your application performance:

1. Navigate to your Application Insights resource in Azure Portal
2. View:
   - Live Metrics
   - Failures and exceptions
   - Performance metrics
   - Usage analytics

Frontend usage telemetry events emitted by the site:
- `page_loaded`
- `compare_submitted`
- `compare_completed`
- `compare_failed`
- `compare_validation_failed`
- `export_csv_clicked`
- `export_csv_failed`
- `report_issue_clicked`
- `pricing_os_toggled`
- `result_vendor_filter_changed`

Example KQL for unique users (last 30 days):
```kql
AppEvents
| where TimeGenerated > ago(30d)
| summarize DailyUniqueUsers = dcount(tostring(Properties.analyticsUserId)) by Day = bin(TimeGenerated, 1d)
| order by Day asc
```

Example KQL for key funnel volumes:
```kql
AppEvents
| where TimeGenerated > ago(30d)
| where Name in ("page_loaded", "compare_submitted", "compare_completed", "export_csv_clicked")
| summarize Events = count(), UniqueUsers = dcount(tostring(Properties.analyticsUserId)) by Name
| order by Events desc
```

> **Note:** These queries use workspace-based table names (`AppEvents`, `AppExceptions`,
> `AppRequests`). If querying from the App Insights resource directly (not Log Analytics),
> use the classic names (`customEvents`, `requests`, `exceptions`) with lowercase column names.

### Log Analytics

Query logs using Kusto Query Language (KQL):

```kql
// Function execution logs
traces
| where timestamp > ago(1h)
| where severityLevel >= 2
| project timestamp, message, severityLevel
| order by timestamp desc

// Function performance
requests
| where timestamp > ago(24h)
| summarize
    Count = count(),
    AvgDuration = avg(duration),
    P95Duration = percentile(duration, 95)
    by name
```

## Troubleshooting

### Common Issues

1. **"SKU not found" error**
   - Verify the SKU name is correct
   - Ensure the SKU is available in the specified region
   - Check if you have access to the subscription

2. **"Azure subscription not configured" error**
   - Set `AZURE_SUBSCRIPTION_ID` in Static Web App settings
   - Verify the managed identity has Reader access

3. **Pricing data not showing**
   - Some SKUs may not have pricing available
   - Check internet connectivity to Azure Retail Prices API
   - Verify currency code is supported

4. **Deployment fails**
   - Ensure Azure CLI is up to date
   - Verify you have Owner or Contributor role on subscription
   - Check resource naming conventions

### Enable Verbose Logging

Update [api/host.json](api/host.json):
```json
{
  "logging": {
    "logLevel": {
      "default": "Information",
      "Function": "Trace"
    }
  }
}
```

## Security Considerations

- Managed Identity used for Azure resource access (no stored credentials)
- API authentication can be configured in [staticwebapp.config.json](staticwebapp.config.json)
- Content Security Policy configured
- HTTPS enforced for all traffic
- Secrets stored in Azure Key Vault (recommended for production)

## Cost Estimation

### Free Tier
- Static Web Apps: Free (with limits)
- Azure Functions: Free tier (1M executions/month)
- Application Insights: Free tier (5GB/month)
- Estimated: **$0-5/month** for low usage

### Standard Tier
- Static Web Apps: ~$9/month
- Azure Functions: Consumption pricing
- Application Insights: Pay-as-you-go
- Estimated: **$20-50/month** for moderate usage

## Cleanup

To remove all deployed resources:

```powershell
cd web-app/infra
.\Remove-Infrastructure.ps1 -ResourceGroupName "rg-vmsku-alternatives"
```

## Contributing

Contributions are welcome! Please:
1. Fork the repository
2. Create a feature branch
3. Make your changes
4. Submit a pull request

## License

This project is provided as-is for educational and demonstration purposes.

## Related Resources

- [Azure Static Web Apps Documentation](https://docs.microsoft.com/azure/static-web-apps/)
- [Azure Functions Documentation](https://docs.microsoft.com/azure/azure-functions/)
- [Azure Bicep Documentation](https://docs.microsoft.com/azure/azure-resource-manager/bicep/)
- [Azure VM Sizes](https://docs.microsoft.com/azure/virtual-machines/sizes)

## Support

For issues and questions:
- Use the in-app **Report an issue** link in the web app footer, or open an issue directly: [GitHub Issues](https://github.com/powersshell/AzureVMSkuAlternatives/issues/new/choose)
- Check existing issues for solutions
- Review Azure documentation

---

**Note**: This application is a companion to the PowerShell script [Compare-AzureVms.ps1](../Compare-AzureVms.ps1) located in the root directory. The PowerShell script remains unchanged and can be used independently for command-line VM comparisons.
