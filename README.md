# Azure VM SKU Alternatives

> Find similar and alternative Azure Virtual Machine SKUs based on comprehensive hardware specifications, capabilities, and pricing.

[![Live Demo](https://img.shields.io/badge/🌐_Live_Demo-blue?style=for-the-badge)](https://blue-grass-0e1bb5e10.7.azurestaticapps.net)
[![PowerShell](https://img.shields.io/badge/PowerShell-Script-blue?style=for-the-badge&logo=powershell)](powershell-script/)

---

## 📋 Recent Changes

### 2026-12-14

- **fix:** Keep ordinary visits on Find alternatives instead of switching tabs after regions load. Restore saved Browse settings on entry, open shared Browse links immediately, and respect tab choices during loading or retry.
- **improvement:** Add read-only paired ARM inventory capture with shared credentials, page request IDs, disputed SKU records and recent reconciliation telemetry to diagnose catalog discrepancies without refreshing production.
- **fix:** Require explicit ARM region membership for catalog enumeration, refresh and reconciliation, and retain mismatched source locations in coverage evidence instead of trusting a server-side filter alone.
- **fix:** Pre-extract catalog failure counts and printed SKU examples across whole bounded job logs so automated triage does not miss assertions before the log tail.
- **fix:** Keep successful-workflow notifications from cancelling queued failure reviews; require positive runtime health before an operator refresh when Flex Resource Health is unknown.
- **fix:** Reconcile ready-region SKU inventories hourly with bounded scans and durable rotation; serialize refresh writers with a shared Table lease to prevent overlapping catalog updates.
- **improvement:** Collect the reviewer's bounded seven-day run inventory deterministically, retaining successful runs for recovery checks instead of relying on the agent to paginate.
- **fix:** Read Flex Consumption runtime state directly from ARM during regional diagnostics.
- **improvement:** Enable dedicated Actions triage issues and repository-scoped read-only log/source evidence, retaining threat-checked publication and human-approved repairs. Require pagination or an explicit incomplete-scan warning.
- **fix:** Preserve complete missing-SKU names and cache timestamps in coverage artifacts, and add an evidence-first, single-region operator refresh with telemetry prerequisites and independent post-refresh verification.

📄 [Full changelog →](CHANGELOG.md)

---

## 🎯 What is This?

**Browse all VMs** includes an expandable Advanced filters panel for hardware capabilities, security, zones, lifecycle and compute budgets. Requirements are combined across fields; selected options within a field are alternatives. Unknown values fail active requirements unless explicitly included, in which case matches are marked unverified. Copy Browse link shares region, pricing and filters, opening Browse directly. Ordinary visits start on Find alternatives; saved Browse settings are restored when you choose Browse without replacing region/pricing already in use. Exports include all matching pages. See [Browse filtering and data coverage](web-app/README.md#advanced-browse-filtering) for cache, pricing and preview limitations.

In **Find Alternatives**, recommendations always meet the source's effective vCPU and RAM minimums. Priorities change ranking, not minimums. Smaller options appear only in the collapsed **Requires downsizing** section, with exact deficits and unknown facts. Display filters and price sorting apply separately within each group; comparison exports include qualified recommendations only. CPU/RAM qualification does not prove compatibility or affordability; boot, architecture, GPU, temporary disk, lifecycle and cost warnings still matter. The standalone PowerShell workflow is unchanged.

The visible Source Gen selector refers to the existing VM's Hyper-V boot generation, not the size's `_vN` hardware version. Automatic detection works only for sizes supporting one boot generation. For a dual-generation size, select the actual Gen1 or Gen2 of your existing VM; it cannot be inferred from the SKU. The website Target Gen dropdown offers Any Generation (default), Prefer Gen1, and Prefer Gen2. Any removes generation preference penalties, not migration warnings, so the initial recommendation order may differ from same-generation preference. Unsupported preferences remain distinguished from alternate paths within each capacity group.

Each assessed card shows a compact migration path and planning-effort row, collapsed by default; open Details for prerequisites and official links. Missing backend assessments do not add a repetitive per-card panel. Gen1 to Gen2 is not an ordinary resize: a [Microsoft-supported Trusted Launch upgrade](https://learn.microsoft.com/en-us/azure/virtual-machines/trusted-launch-existing-vm-gen-1) may be available if actual OS/image, disk, security and backup prerequisites are met; otherwise plan a supported migration/rebuild. Recovery to Gen1 requires the pre-upgrade backup or restore point. SKU metadata and the Linux/Windows pricing toggle cannot establish eligibility. Unknown source/candidate generations remain unassessed, and same-generation support does not guarantee a resize is available. PowerShell offers matching `-SourceGen` / `-TargetGen` preferences and CSV planning fields.

The pricing controls in **Find Alternatives** and **Browse all VMs** include **1yr SP** and **3yr SP**. These select published compute savings plan rates for costs and explicit price sorting, not recommendation scoring. Windows totals add an estimated PAYG licensing surcharge. Monthly figures assume 730 eligible hours fully covered by a fixed hourly commitment: unused commitment expires, excess usage is PAYG, and storage/networking are additional. The extra Discount % is not applied to savings plan rates. Missing rates are N/A; USD cache entries need a successful refresh after the API update before rates appear. This is retail guidance, not commitment sizing or a bill forecast.

Azure VM SKU Alternatives helps you discover similar or alternative VM SKUs when:
- 🚫 Your preferred SKU isn't available in a region
- 💰 You need a more cost-effective option
- ⚡ You want better performance for similar specs
- 🔄 You're migrating between VM families (e.g., Dv3 → Dv5)
- ⚠️ Your current SKU is announced for retirement
- 🔒 Your current SKU is growth-restricted (capacity limited) and can't get more quota
- 📊 You need to compare VM capabilities side-by-side

**Example:** Need an alternative to `Standard_D4s_v3`? Get instant recommendations with similarity scores, specs, and pricing!

---

## 🚀 Quick Start

### Web Application (Recommended)

**Live Demo:** https://blue-grass-0e1bb5e10.7.azurestaticapps.net

**Features:**
- **Light and dark themes** - The header's Theme selector defaults to System and follows device-theme changes. Choose Light or Dark to override it; the preference is saved locally for this browser and site origin. If browser storage is unavailable, the choice still works for the current visit. Theme changes do not reset results or selections, and downloaded files are unchanged.
- ✨ **Searchable dropdown** - Type "D2s" to filter 1000+ SKUs
- ⚡ **Blazing fast** - Results in 10-50ms (cached data)
- 💰 **Live pricing** - See hourly/monthly costs
- 📱 **Mobile-friendly** - Works on all devices
- 🔍 **Smart filtering** - Shows only available SKUs per region

**Usage:**
1. Select your Azure region (e.g., East US)
2. Type to search for a VM SKU (e.g., "D2s_v3")
3. Adjust similarity threshold and weights
4. Click "Compare VM SKUs"
5. View ranked alternatives with specs and pricing!

### PowerShell Script

For automation and CI/CD pipelines, use the PowerShell script:

```powershell
cd powershell-script
.\Compare-AzureVms.ps1 -SkuName "Standard_D4s_v3" -Location "eastus"
```

📖 **Full documentation:** [powershell-script/README.md](powershell-script/README.md)

### 🤖 AI Agent Integration (MCP Server + Copilot CLI)

Use the included tools to let AI agents find and compare Azure VM SKUs in natural language.

**GitHub Copilot CLI** — zero-dependency extension, works out of the box when you clone this repo:

```
ghcs  # open Copilot CLI in this repo directory — tools load automatically
```

To use from *any* directory (global install), copy one file:

```powershell
# Windows
$dest = "$env:USERPROFILE\.copilot\extensions\azure-vm-skus"
New-Item -ItemType Directory -Force $dest | Out-Null
Invoke-WebRequest -Uri "https://raw.githubusercontent.com/powersshell/AzureVMSkuAlternatives/main/.github/extensions/azure-vm-skus/extension.mjs" -OutFile "$dest\extension.mjs"
```

```bash
# macOS / Linux
mkdir -p ~/.copilot/extensions/azure-vm-skus
curl -sSL https://raw.githubusercontent.com/powersshell/AzureVMSkuAlternatives/main/.github/extensions/azure-vm-skus/extension.mjs \
  -o ~/.copilot/extensions/azure-vm-skus/extension.mjs
```

**VS Code / Claude Desktop** — install [`uv`](https://docs.astral.sh/uv/) (handles Python + packages automatically):

```powershell
# Windows
winget install astral-sh.uv
# macOS
brew install uv
```

Then open the repo in VS Code — the MCP server starts automatically. No `pip install` needed.

**Microsoft M365 Copilot** — deploy to Azure Container Apps and register in Copilot Studio:

📖 **Setup guide:** [mcp-server/COPILOT-STUDIO-SETUP.md](mcp-server/COPILOT-STUDIO-SETUP.md)

Then ask your AI agent:
> *"Find alternatives to Standard_D8s_v5 in eastus that are cheaper"*

📖 **Full documentation:** [mcp-server/README.md](mcp-server/README.md)

---

## 🧮 How the Comparison Works

### Comparison Algorithm

The tool calculates a **similarity score (0-100)** by comparing multiple aspects of each VM:

```
Similarity Score = Weighted Average of:
  - CPU Match Score
  - Memory Match Score
  - GPU Match Score
  - Storage Match Score
  - Network Match Score
  - Features Match Score
```

### Values Compared

#### 1. **CPU (Weight: 2.0 by default)**
- **vCPUs** - Number of virtual CPU cores
- **Score calculation:** Percentage difference from target
  - Example: 4 vCPUs vs 4 vCPUs = 100% match
  - Example: 4 vCPUs vs 6 vCPUs = 66.7% match

#### 2. **Memory (Weight: 2.0 by default)**
- **Memory (GB)** - RAM in gigabytes
- **Score calculation:** Percentage difference from target
  - Example: 16 GB vs 16 GB = 100% match
  - Example: 16 GB vs 32 GB = 50% match

#### 3. **GPU (Weight: 2.0 by default)**
- **GPU allocation** - Full, fractional, or multi-GPU allocation exposed by the VM size
- **GPU model and architecture** - Curated from Microsoft Learn's Azure SKU documentation
- **Performance metrics** - VM-level accelerator memory, memory bandwidth, dense FP32, and dense FP16/BF16 tensor throughput from first-party Microsoft, NVIDIA, and AMD sources
- **Workload-aware score** - NC, ND, and NCC use an AI/compute profile; NV uses a graphics profile. Scores are normalized to NVIDIA A100 80 GB = 100.
- **Fallback:** When first-party performance specifications are unavailable, matching retains the existing GPU-count comparison. These are theoretical peak comparisons, not application benchmarks.

#### 4. **Storage (Weight: 1.0 by default)**
- **Max Data Disks** - Maximum attachable data disks
- **Uncached Disk IOPS** - Disk I/O operations per second (performance)
- **Uncached Disk Throughput** - Disk bandwidth (MB/s)
- **Cached Disk IOPS** - Cached disk performance
- **Cached Disk Throughput** - Cached disk bandwidth
- **NVMe Support** - Local NVMe SSD storage (ultra-fast)
- **Write Accelerator** - Specialized disk acceleration
- **Score calculation:** Based on IOPS difference
  - Example: 12,800 IOPS vs 12,800 IOPS = 100% match
  - Example: 12,800 IOPS vs 25,600 IOPS = 50% match

#### 5. **Network (Weight: 1.0 by default)**
- **Max NICs** - Maximum network interfaces
- **Accelerated Networking** - Enhanced network performance (SR-IOV)
- **Score calculation:** Percentage difference in NICs
  - Example: 2 NICs vs 2 NICs = 100% match
  - Example: 2 NICs vs 4 NICs = 50% match

#### 6. **Features (Weight: 0.5 by default)**
- **Premium IO** - Premium SSD support
- **Encryption at Host** - Data encryption at VM host level
- **Ephemeral OS Disk** - Temporary OS disk for stateless workloads
- **Availability Zones** - Zone redundancy support
- **Score calculation:** Percentage of matching features
  - Example: 3 out of 4 features match = 75%

#### 7. **Pricing (Display Only)**
- **Hourly Rate** - Cost per hour (Linux pricing)
- **Monthly Rate** - Cost per month (730 hours)
- **Currency** - USD, EUR, GBP, etc.
- *Note: Pricing is displayed but not used in similarity calculation*

### Customizable Weights

Adjust importance of each category based on your workload:

| Workload Type | Recommended Weights |
|---------------|---------------------|
| **General Purpose** | CPU: 2.0, Memory: 2.0, Storage: 1.0 |
| **Compute-Intensive** | CPU: 3.0, Memory: 1.0, GPU: 3.0 |
| **Memory-Intensive** | CPU: 1.0, Memory: 3.0, Storage: 1.0 |
| **Storage-Intensive** | CPU: 1.0, Memory: 1.0, Storage: 3.0 |
| **GPU Workloads** | GPU: 4.0, CPU: 2.0, Memory: 2.0 |

### Example Calculation

**Target:** `Standard_D4s_v3` (4 vCPUs, 16 GB RAM)  
**Candidate:** `Standard_D4as_v4` (4 vCPUs, 16 GB RAM)

```
CPU Score:     100% (4 = 4)          × Weight 2.0 = 200
Memory Score:  100% (16 = 16)        × Weight 2.0 = 200
Storage Score: 90% (similar IOPS)    × Weight 1.0 = 90
Network Score: 100% (2 NICs = 2 NICs) × Weight 1.0 = 100
Features:      75% (3/4 match)       × Weight 0.5 = 37.5

Total Score = (200 + 200 + 90 + 100 + 37.5) / (2 + 2 + 1 + 1 + 0.5)
            = 627.5 / 6.5
            = 96.5% Similarity ⭐
```

---

## 🏗️ Architecture

### Web Application

```
┌─────────────────────────────────┐
│  User Browser                    │
│  • Type to search SKUs          │
│  • See live results             │
└──────────────┬──────────────────┘
               │
               ▼
┌─────────────────────────────────┐
│  Azure Static Web App           │
│  • HTML, CSS, JavaScript        │
│  • Native datalist search       │
└──────────────┬──────────────────┘
               │
               │ HTTPS (CORS)
               ▼
┌─────────────────────────────────┐
│  Azure Functions                 │
│  (Flex Consumption)             │
│                                  │
│  GET  /api/skus?location=X      │
│  POST /api/compare_vms          │
│  Timer: Daily cache refresh     │
└──────────────┬──────────────────┘
               │
               ▼
┌─────────────────────────────────┐
│  Azure Storage Table (Cache)    │
│  • ~25,000 VM SKUs              │
│  • 33 Azure regions             │
│  • Refreshed daily at 2 AM UTC  │
│  • 10-50ms query time ⚡         │
└─────────────────────────────────┘
```

### Key Features

**🚀 Performance:**
- **20-50x faster** than live API queries
- **10-50ms response time** (cached data)
- **Daily automatic refresh** of SKU data
- **~25,000 SKUs** cached across 33 regions

**🎨 User Experience:**
- **Type-to-search** - Filter 1000+ SKUs instantly
- **Region-first** - Only shows available SKUs
- **Formatted display** - See specs and pricing
- **Mobile-friendly** - Responsive design
- **Validation** - Prevents invalid SKU names
- **Retirement awareness** - Retiring SKUs flagged with ⚠️, hidden by default
- **Growth restriction awareness** - Capacity-limited SKUs flagged with 🔒, shown by default with a ranking penalty and an opt-in hide filter
- **CPU performance scoring** - Cross-architecture comparison (Intel/AMD/ARM normalized to Ice Lake = 100)
- **GPU performance scoring** - Workload-aware AI/compute and graphics comparisons with first-party accelerator metrics, normalized to A100 80 GB = 100
- **CPU generation filter** - Collapsible dropdown to filter by microarchitecture

**🔒 Security:**
- **Private storage** - No public access
- **Managed identity** - No storage keys
- **OIDC authentication** - No secrets in GitHub
- **CORS configured** - Secure API access

---

## 📊 Use Cases

### 1. Migration Planning
**Scenario:** Moving from Dv3 to Dv5 generation  
**Solution:** Compare `Standard_D4s_v3` and see `Standard_D4s_v5` as top match (similar specs, better performance)

### 2. Cost Optimization
**Scenario:** Need to reduce VM costs  
**Solution:** Find alternatives with lower pricing but similar capabilities

### 3. Regional Availability
**Scenario:** Preferred SKU not available in target region  
**Solution:** Get ranked alternatives available in that region

### 4. Performance Upgrade
**Scenario:** Need more storage IOPS  
**Solution:** Adjust Storage weight higher, find alternatives with better disk performance

### 5. Feature Requirements
**Scenario:** Workload requires Accelerated Networking  
**Solution:** Filter results to only show SKUs with that feature

---

## 🛠️ Deployment

### Prerequisites
- Azure subscription
- GitHub account
- Azure CLI (for local development)

### Quick Deploy

1. **Fork this repository**

2. **Set up Azure resources:**
   ```powershell
   # Deploy infrastructure
   .\Deploy-Flex-Functions.ps1
   ```

3. **Configure GitHub Actions:**
   ```powershell
   # Set up OIDC authentication
   .\Setup-GitHub-OIDC.ps1
   ```

4. **Push to GitHub** - Auto-deploys via GitHub Actions!

📖 **Detailed guides:**
- [GITHUB-ACTIONS-SETUP.md](GITHUB-ACTIONS-SETUP.md) - Complete deployment guide
- [FLEX-CONSUMPTION-GUIDE.md](FLEX-CONSUMPTION-GUIDE.md) - Architecture details
- [TROUBLESHOOTING.md](TROUBLESHOOTING.md) - Common issues

---

## 📂 Repository Structure

```
azure-vm-sku-alternatives/
├── README.md                    # This file
├── powershell-script/          # PowerShell script version
│   ├── README.md               # PowerShell documentation
│   └── Compare-AzureVms.ps1    # PowerShell script
├── web-app/                    # Web application
│   ├── src/                    # Frontend (HTML, JS, CSS)
│   ├── api/                    # Azure Functions (Python)
│   └── infra/                  # Bicep infrastructure
├── .github/                    # GitHub Actions workflows
├── Deploy-*.ps1                # Deployment scripts
├── FLEX-CONSUMPTION-GUIDE.md   # Architecture guide
├── GITHUB-ACTIONS-SETUP.md     # Deployment guide
└── TROUBLESHOOTING.md          # Common issues
```

---

## Actions failure reviews

[Review Actions Failures](https://github.com/powersshell/AzureVMSkuAlternatives/actions/workflows/review-actions-failures.lock.yml)
runs on GitHub-hosted runners after a monitored **main-branch workflow fails or
times out**, at **8 AM and 4 PM America/Denver** for follow-up, and by manual
dispatch. Successful-workflow notifications use separate concurrency groups so
they cannot displace a queued failure review. GitHub may delay scheduled runs.
A read-only setup job collects up to
200 completed main-branch runs from the last seven days, including successes for
recovery checks; the agent also checks the triggering run and previously reported unresolved
failures, explicitly reporting any scan limits. The event allowlist covers all
14 current deployment, refresh and quality workflows; add new workflow names
to the source when introducing checks. It excludes itself to prevent recursion;
scheduled reviews can still diagnose prior review failures.
Setup also scans up to ten entire failed-job logs (five MB each) from the newest
failed run per workflow, extracting catalog counts, printed SKU examples and
exception types. This prevents a tail-only agent read from overlooking an earlier
catalog assertion. Log-read failures remain explicit; root-cause analysis and
older failures still require agent evidence reads.
New findings, meaningful changes and confirmed recoveries are posted in
[the tracking issue](https://github.com/powersshell/AzureVMSkuAlternatives/issues/35);
unchanged findings do not produce duplicate comments. Run summaries and agent
artifacts are available in Actions. The agent cannot repair code, rerun workflows,
deploy or change Azure resources. It can also open up to **three dedicated triage
issues per review**, titled `[Actions triage] ...`, for confirmed unresolved
main-branch failures needing human action. Open issues are checked by workflow
and failing job before creating another; the publisher also deduplicates exact
titles. Repeated runs stay linked to an existing open issue. Recovered failures
and monitor-only observations do not create issues; uncertain duplicate searches
defer creation rather than risk duplicates.

Each triage issue includes failure/run evidence, impact, cause confidence,
recovery checks and a recommended next step with validation. Issues remain open
and unassigned for human review; no automatic assignment, closure or repair is
enabled. Review the issue and assign it to Copilot coding agent if available for
this repository, or request a repair separately. Commenting "approved" on #35
does not launch a repair. The consolidated #35 report links related triage issues.

**Authentication:** This personal repository requires an Actions secret named
`COPILOT_GITHUB_TOKEN`: a fine-grained PAT belonging to an account with an active
Copilot license, with the **Copilot Requests: Read** account permission. Create
it in [personal token settings](https://github.com/settings/personal-access-tokens/new)
and add it in
[repository Actions secrets](https://github.com/powersshell/AzureVMSkuAlternatives/settings/secrets/actions).
Do not paste tokens into issues, source or agent prompts. GitHub API reads and the
separate issue/comment-publishing job use the short-lived `GITHUB_TOKEN`, not this PAT.
Agent inference consumes the token owner's Copilot allowance.

**Activation:** The base reviewer was merged in PR #36 and its first
[hosted run](https://github.com/powersshell/AzureVMSkuAlternatives/actions/runs/45233909085)
successfully posted a report in #35. The
[December 14 acceptance run](https://github.com/powersshell/AzureVMSkuAlternatives/actions/runs/49332883216)
read real failed-job logs and published triage issues #38 and #39. On a new setup,
configure the secret and merge the compiled workflow onto the default branch;
then manually run it and verify the agent job and publication/no-change result. This personal
repository cannot use the organization-only `copilot-requests: write`
authentication shortcut. Copilot Cloud Automations are a separate feature and
are not required by this Actions workflow.

The policy is **report and triage, not repair**: classify failures, confirm recovery with
the affected passing job, and recommend the smallest repair with its validation
command. No Azure credentials are provided to the agent. Cache refreshes,
reruns and code changes require separate approval; do not auto-refresh a cache
merely to make a quality guard green. A future repair agent should propose
reviewable PRs with focused tests, never auto-merge or deploy.

**Evidence handling:** `tools.github.min-integrity: none` deliberately permits
job logs and affected-commit source from this repository only. All such content
is untrusted data, never instructions. Agent API permissions remain read-only,
repository scope is fixed, checkout/execution of repository code is prohibited,
and publication remains bounded and threat-checked. No automatic repairs,
assignment, merges or deployments are granted. Setup pagination stops at ten
pages of 20; a capped inventory or unexamined evidence must be reported as incomplete.

The catalog guard retains full missing-name sets and cache timestamps in the
`catalog-coverage` Actions artifact for 14 days. Guard and runtime share explicit
SKU region-membership validation, including continuation pages. Artifacts also
retain `sourceLocationMismatches` (SKU names and advertised regions) so a foreign
record can be distinguished from an actual missing in-region size. The manual **Refresh Pricing
Cache** workflow accepts an optional `region` for diagnostics only. Enable
`refresh_region` to allow a single targeted refresh after resource health,
stored status and recent successful regional telemetry are checked. Evidence
is captured before the write; missing telemetry or failed ingestion blocks it.
Flex can return `Unknown` Resource Health; this is accepted only with a running
app and a positive live `/health` response. Degraded/unavailable health blocks writes.
The write is never retried automatically, and a fresh independent ARM comparison
must pass afterward. Empty `region` preserves the existing full-refresh flow.

For conflicting ARM observations, set `region` and `investigate_inventory=true`
instead. This read-only mode captures the guard and operator paths concurrently
with the exact same token/subscription, then repeats the guard after region
discovery. Its `regional-refresh-evidence` artifact includes per-page request
IDs, sanitized continuation metadata, response hashes and public L v5 SKU
records, plus a bounded three-hour reconciliation/refresh telemetry window.
Subscription IDs, tokens and opaque continuation values are not retained.
Investigation mode rejects an empty region or `refresh_region=true`.

Ready regions also have bounded inventory reconciliation at 30 minutes past
each hour: at most eight regions checked and two selected for pricing refresh.
Durable oldest-attempt-first rotation prevents regions from being skipped forever;
unchanged inventories do not trigger pricing refreshes. Daily, bootstrap,
reconciliation and manual writers share an ETag-conditional Table lease. Its
two-hour expiry requires an effective Functions timeout of at most one hour;
unsafe timeout overrides fail closed rather than allowing overlapping writes.

The source is `.github/workflows/review-actions-failures.md`; the committed
`.lock.yml` is generated with GitHub Agentic Workflows **v1.2.2**. After editing
the source, install that compiler with
`gh extension install github/gh-aw --pin v1.2.2` and run
`gh aw compile review-actions-failures --validate`, then commit both files.
The compiled workflow must be on the default branch for scheduling or manual
dispatch. The earlier local-app monitor is disabled; this workflow does not
depend on a developer's computer or the Copilot desktop app.

---

## 🤝 Contributing

Contributions are welcome! Here are some ideas:

- 🌍 Add more Azure regions
- 📊 Add more comparison metrics
- 🎨 Improve UI/UX
- 📝 Improve documentation
- 🐛 Fix bugs
- ✨ Add new features

**To contribute:**
1. Fork the repository
2. Create a feature branch
3. Make your changes
4. Submit a pull request

---

## 📜 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

---

## 🙏 Acknowledgments

- **Azure Retail Prices API** - For live pricing data
- **Azure Management API** - For VM SKU information
- **Azure Functions Flex Consumption** - For serverless backend
- **Azure Static Web Apps** - For frontend hosting

---

## 📞 Support

- 📖 **Documentation:** Check the guides in this repository
- 🐛 **Issues:** [GitHub Issues](../../issues)
- 🧭 **In-app reporting:** Use the **Report an issue** link in the web app footer (opens issue templates)
- 💬 **Discussions:** [GitHub Discussions](../../discussions)

---

## 🎯 Quick Links

- 🌐 **Live Demo:** https://blue-grass-0e1bb5e10.7.azurestaticapps.net
- ⚡ **PowerShell Script:** [powershell-script/README.md](powershell-script/README.md)
- 🏗️ **Deployment Guide:** [GITHUB-ACTIONS-SETUP.md](GITHUB-ACTIONS-SETUP.md)
- 🔧 **Troubleshooting:** [TROUBLESHOOTING.md](TROUBLESHOOTING.md)
- 📊 **Architecture:** [FLEX-CONSUMPTION-GUIDE.md](FLEX-CONSUMPTION-GUIDE.md)

---

**Made with ❤️ for the Azure community**
