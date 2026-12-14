"""
Azure Functions v2 Programming Model - Flex Consumption Compatible
All HTTP and Timer triggered functions consolidated into a single file
"""
import logging
import json
import os
import sys
import time
import re
import math
import uuid
import requests
from contextlib import contextmanager
from typing import Dict, List, Optional
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
import azure.functions as func
from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.data.tables import TableServiceClient, EntityProperty, EdmType
from azure.identity import DefaultAzureCredential
from region_catalog import (
    REGION_TABLE, arm_collection, read_catalog, sync_catalog, record_refresh, refresh_targets,
)

# Create the Function App instance
app = func.FunctionApp()

# Price-history (I-G) configuration
HISTORY_TABLE = "vmskuhistory"
HISTORY_RETENTION_DAYS = 365
RETAIL_PRICING_VERSION = '2023-01-01-preview'
SKU_RECONCILE_CHECK_LIMIT = 8
SKU_RECONCILE_REFRESH_LIMIT = 2
SKU_REFRESH_LEASE_HOURS = 2
SAVINGS_PLAN_FIELDS = {
    f'sp{term}Year{period}{os_suffix}': f'sp{term}Year{period}USD{os_suffix}'
    for term in (1, 3)
    for period in ('Hourly', 'Monthly')
    for os_suffix in ('', 'Windows')
}
SAVINGS_PLAN_ASSUMPTIONS = (
    'Monthly estimates use 730 hours of eligible usage fully covered by a fixed hourly '
    'commitment. Unused commitment expires; excess usage is PAYG. Compute savings plans '
    'exclude software licensing, storage and networking. Windows totals are estimates '
    'including the PAYG Windows licensing surcharge. Extra discounts are not applied.'
)


def _valid_savings_rate(value):
    return (
        isinstance(value, (int, float)) and not isinstance(value, bool)
        and math.isfinite(value) and value >= 0
    )


def _add_savings_plan_pricing(pricing: Dict, linux_item: Dict,
                             windows_item: Optional[Dict] = None) -> None:
    """Add compute rates and nullable estimated Windows totals from matched meters."""
    pricing.update({key: None for key in SAVINGS_PLAN_FIELDS})
    pricing['savingsPlanPricingStatus'] = 'available' if _is_payg_item(linux_item) else 'unavailable'
    pricing['savingsPlanWindowsEstimated'] = True
    pricing['savingsPlanAssumptions'] = SAVINGS_PLAN_ASSUMPTIONS
    if (
        not _is_payg_item(linux_item)
        or 'windows' in linux_item.get('productName', '').lower()
        or linux_item.get('unitOfMeasure', '1 Hour') != '1 Hour'
        or linux_item.get('currencyCode', pricing.get('currency')) != pricing.get('currency')
    ):
        pricing['savingsPlanPricingStatus'] = 'unavailable'
        return
    linux_payg = linux_item.get('unitPrice')
    windows_payg = (windows_item or {}).get('unitPrice')
    windows_matched = windows_item and all(
        windows_item.get(key) == linux_item.get(key)
        for key in ('armSkuName', 'armRegionName', 'currencyCode', 'unitOfMeasure', 'skuName')
    ) and _is_payg_item(windows_item)
    surcharge = None
    if windows_matched and _valid_savings_rate(linux_payg) and _valid_savings_rate(windows_payg):
        if windows_payg >= linux_payg:
            surcharge = windows_payg - linux_payg
        else:
            logging.warning('Invalid Windows licensing delta for %s', linux_item.get('armSkuName'))
    for item in linux_item.get('savingsPlan') or []:
        prefix = {'1 Year': 'sp1Year', '3 Years': 'sp3Year'}.get(item.get('term'))
        rate = item.get('unitPrice')
        if prefix and _valid_savings_rate(rate):
            pricing[prefix + 'Hourly'] = rate
            pricing[prefix + 'Monthly'] = round(rate * 730, 2)
            if surcharge is not None:
                pricing[prefix + 'HourlyWindows'] = rate + surcharge
                pricing[prefix + 'MonthlyWindows'] = round((rate + surcharge) * 730, 2)
    if not any(pricing[f'sp{term}YearHourly'] is not None for term in (1, 3)):
        pricing['savingsPlanPricingStatus'] = 'unavailable'


def _cached_savings_plan_pricing(entity: Dict) -> Dict:
    values = json.loads(entity['savingsPlanPricing']) if entity.get('savingsPlanPricing') else {}
    return {
        **{key: values.get(key) for key in SAVINGS_PLAN_FIELDS},
        'savingsPlanPricingStatus': entity.get('savingsPlanPricingStatus', 'not_refreshed'),
        'savingsPlanWindowsEstimated': True,
        'savingsPlanAssumptions': SAVINGS_PLAN_ASSUMPTIONS,
    }


def _savings_plan_cache_fields(pricing: Optional[Dict]) -> Dict:
    return {
        **{cache_key: pricing.get(key) for key, cache_key in SAVINGS_PLAN_FIELDS.items()
           if pricing and pricing.get(key) is not None},
        'savingsPlanPricingStatus': (pricing or {}).get('savingsPlanPricingStatus', 'unavailable'),
        # One authoritative value replaces nullable rates even with Table's merge upserts.
        'savingsPlanPricing': json.dumps({key: (pricing or {}).get(key) for key in SAVINGS_PLAN_FIELDS}),
    }


def normalize_location(location):
    """
    Normalize an Azure region to its ARM slug form.

    The SKU cache in Table Storage is partitioned on the exact ARM slug
    ("centralus"), so any other spelling misses the cache entirely and falls
    through to the live Azure API - which is ~10x slower and returns a slightly
    different SKU set. Callers (agents especially) frequently pass the portal
    display name instead, so fold every common spelling onto the slug.

    Azure slugs are the display name lowercased with separators removed, so a
    single transform covers essentially every public region:
        "Central US" / "central us" / "Central-US" -> "centralus"
        "East US 2" -> "eastus2"
        "UK South" -> "uksouth"

    Returns the input unchanged if it is falsy or not a string.
    """
    if not location or not isinstance(location, str):
        return location
    return re.sub(r'[^a-z0-9]', '', location.strip().lower())


def odata_quote(value):
    """
    Escape a value for use inside a single-quoted OData filter literal.

    Table Storage escapes a single quote by doubling it. Without this, a value
    containing a quote breaks the filter or widens it into a full table scan.
    """
    return str(value).replace("'", "''")


# ============================================================================
# HTTP Route: /compare_vms - Compare VM SKUs
# ============================================================================
@app.route(route="compare_vms", methods=["GET", "POST"], auth_level=func.AuthLevel.ANONYMOUS)
def compare_vms(req: func.HttpRequest) -> func.HttpResponse:
    """
    Azure Function to compare VM SKUs (Python)
    Retrieves Azure VM SKU information and finds similar alternatives
    Now with caching support via Azure Storage Tables
    """
    logging.info('Processing VM comparison request')

    # Handle GET request
    if req.method == 'GET':
        return func.HttpResponse(
            json.dumps({
                'message': 'compare-vms endpoint is running (Python)',
                'timestamp': '2026-02-12T00:00:00Z',
                'environment': os.environ.get('AZURE_FUNCTIONS_ENVIRONMENT', 'Production')
            }),
            mimetype='application/json',
            status_code=200
        )

    # Handle POST request
    try:
        # Parse request body
        try:
            req_body = req.get_json()
        except ValueError:
            return func.HttpResponse(
                json.dumps({'error': 'Invalid JSON in request body'}),
                mimetype='application/json',
                status_code=400
            )

        # Extract parameters with defaults
        sku_name = req_body.get('skuName')
        location = normalize_location(req_body.get('location'))
        min_similarity_score = req_body.get('minSimilarityScore', 60)
        max_results = req_body.get('maxResults')
        include_downsizing = req_body.get('includeDownsizingOptions', False)
        if not isinstance(include_downsizing, bool):
            return func.HttpResponse(
                json.dumps({'error': 'includeDownsizingOptions must be a boolean'}),
                mimetype='application/json', status_code=400)
        currency_code = req_body.get('currencyCode', 'USD')
        weight_cpu = req_body.get('weightCPU', 2.0)
        weight_memory = req_body.get('weightMemory', 2.0)
        weight_gpu = req_body.get('weightGPU', 2.0)
        weight_storage = req_body.get('weightStorage', 1.0)
        weight_network = req_body.get('weightNetwork', 1.0)
        weight_features = req_body.get('weightFeatures', 0.5)
        require_nvme_match = req_body.get('requireNVMeMatch', False)
        require_gpu_match = req_body.get('requireGPUMatch', False)
        priority_mode = str(req_body.get('priorityMode', 'balanced')).lower()
        if priority_mode not in RECOMMENDATION_MODE_WEIGHTS:
            priority_mode = 'balanced'
        # 'any' (default) keeps every architecture; 'x64'/'arm64' restrict the pool.
        architecture_filter = str(req_body.get('architectureFilter', 'any')).lower()
        source_gen_pref = req_body.get('sourceGen', 'auto')
        target_gen_pref = req_body.get('targetGen', 'same')
        if source_gen_pref not in ('auto', 'gen1', 'gen2') or target_gen_pref not in ('same', 'any', 'gen1', 'gen2'):
            return func.HttpResponse(
                json.dumps({'error': 'sourceGen must be auto, gen1 or gen2; targetGen must be same, any, gen1 or gen2'}),
                mimetype='application/json', status_code=400
            )

        # Validate inputs
        if not sku_name or not location:
            return func.HttpResponse(
                json.dumps({'error': 'skuName and location are required'}),
                mimetype='application/json',
                status_code=400
            )

        # Get subscription ID from environment
        subscription_id = os.environ.get('AZURE_SUBSCRIPTION_ID')
        if not subscription_id:
            logging.error('AZURE_SUBSCRIPTION_ID environment variable is not set')
            return func.HttpResponse(
                json.dumps({
                    'error': 'Server configuration error',
                    'details': 'Azure subscription ID is not configured'
                }),
                mimetype='application/json',
                status_code=500
            )

        logging.info(f'Using subscription: {subscription_id}')

        # Get access token
        try:
            access_token = get_access_token()
            logging.info('Access token obtained successfully')
        except Exception as auth_error:
            logging.error(f'Authentication error: {auth_error}')
            return func.HttpResponse(
                json.dumps({
                    'error': 'Authentication failed',
                    'details': str(auth_error)
                }),
                mimetype='application/json',
                status_code=500
            )

        # Get all VM SKUs for the location (from cache or live API)
        logging.info(f'Fetching VM SKUs for location: {location}')
        all_skus, data_source = get_vm_skus_with_cache(subscription_id, location, access_token)
        logging.info(f'Retrieved {len(all_skus)} SKUs from {data_source}')

        # Find target SKU
        target_sku = next((s for s in all_skus if s['name'] == sku_name), None)
        if not target_sku:
            return func.HttpResponse(
                json.dumps({'error': f"SKU '{sku_name}' not found in location '{location}'"}),
                mimetype='application/json',
                status_code=404
            )

        # Extract target capabilities
        target_capabilities = extract_capabilities(target_sku)
        capacity_requirements = capacity_requirements_for(target_capabilities)
        try:
            generation_context = _boot_generation_context(
                target_capabilities, source_gen_pref, target_gen_pref)
        except ValueError as error:
            return func.HttpResponse(
                json.dumps({'error': str(error)}), mimetype='application/json', status_code=400)
        gpu_comparison_profile = target_capabilities.get('gpuPerfProfile')

        # Get pricing for target SKU
        # If USD requested and pricing in cache, use it; otherwise fetch from API
        if currency_code == 'USD' and target_sku.get('pricing'):
            target_pricing = target_sku.get('pricing')
            logging.info(f'Using cached USD pricing for target SKU: {sku_name}')
        else:
            if currency_code != 'USD':
                logging.info(f'Non-USD currency ({currency_code}) requested, fetching from API')
            else:
                logging.info(f'Pricing not in cache for {sku_name}, fetching from API')
            target_pricing = get_vm_pricing(sku_name, location, currency_code)

        # Get availability zones
        target_zones = get_availability_zones(target_sku, location)

        # Generation-aware ranking context: what generation each family tops out
        # at in *this* region, and the source size's own family/generation.
        family_generations = build_family_generation_map(all_skus)
        target_identity = _parse_sku_identity(sku_name)
        preferred_source_generation = generation_context['sourceGeneration']
        target_generation_preference = generation_context['targetGeneration']
        target_architecture = target_sku.get('architecture', 'x64')

        # Compare with all other SKUs
        alternatives = []
        capacity_counts = dict(meets_minimums=0, below_minimums=0, unassessed=0)
        for sku in all_skus:
            if sku['name'] == sku_name:
                continue  # Skip the target itself

            sku_capabilities = extract_capabilities(sku)
            sku_architecture = sku.get('architecture', 'x64')

            # Apply filters
            if require_nvme_match and target_capabilities['nvme'] and not sku_capabilities['nvme']:
                continue
            if require_gpu_match and target_capabilities['gpuCount'] > 0 and sku_capabilities['gpuCount'] == 0:
                continue
            if architecture_filter in ('x64', 'arm64') and sku_architecture.lower() != architecture_filter:
                continue

            capacity = assess_capacity(capacity_requirements, sku_capabilities)
            capacity_counts[capacity['state']] += 1
            if capacity['state'] == 'unassessed':
                continue

            # Calculate similarity score
            similarity_score = calculate_similarity(
                target_capabilities,
                sku_capabilities,
                {
                    'weightCPU': weight_cpu,
                    'weightMemory': weight_memory,
                    'weightGPU': weight_gpu,
                    'weightStorage': weight_storage,
                    'weightNetwork': weight_network,
                    'weightFeatures': weight_features
                }
            )

            if similarity_score >= min_similarity_score:
                # Get pricing - use cache for USD, API for other currencies
                if currency_code == 'USD' and sku.get('pricing'):
                    pricing = sku.get('pricing')
                else:
                    pricing = get_vm_pricing(sku['name'], location, currency_code)
                
                zones = get_availability_zones(sku, location)

                alt = {
                    'capacityAssessment': capacity,
                    'name': sku['name'],
                    'similarityScore': round(similarity_score, 2),
                    'cpuVendor': sku.get('cpuVendor', 'Intel'),
                    'architecture': sku_architecture,
                    'cpuPerfScore': sku.get('cpuPerfScore'),
                    'cpuGeneration': sku.get('cpuGeneration'),
                    'vCPUs': sku_capabilities['vCPUs'],
                    'memoryGB': sku_capabilities['memoryGB'],
                    'gpuCount': sku_capabilities['gpuCount'],
                    'gpuType': sku_capabilities['gpuType'],
                    'pricing': pricing,
                    'zones': ', '.join(zones) if zones else 'N/A',
                    'capabilities': sku_capabilities
                }
                _enrich_cpu_perf(alt, sku['name'])
                _enrich_gpu_perf(alt, sku['name'], sku_capabilities['gpuCount'])
                if gpu_comparison_profile:
                    alt['gpuComparisonProfile'] = gpu_comparison_profile
                    alt['gpuComparisonScore'] = _gpu_score_for_profile(
                        alt,
                        gpu_comparison_profile
                    )
                _enrich_network_bw(alt, sku['name'])

                # Retirement + growth-restriction awareness: add status and apply ranking penalties
                retirement_info = _get_retirement_info(sku['name'])
                growth_info = _get_growth_restriction_info(sku['name'])
                if retirement_info or growth_info:
                    if retirement_info:
                        alt.update(retirement_info)
                    if growth_info:
                        alt.update(growth_info)
                    penalty = _retirement_penalty(sku['name']) + _growth_restriction_penalty(sku['name'])
                    alt['originalSimilarityScore'] = alt['similarityScore']
                    alt['similarityScore'] = round(max(0, alt['similarityScore'] - penalty), 2)

                # Generation-aware recommendation ranking. Kept separate from
                # similarityScore so the "how close are the specs" number keeps
                # its existing meaning for any consumer that relies on it.
                candidate_identity = _parse_sku_identity(sku['name'])
                saving_percent = None
                target_monthly = (target_pricing or {}).get('monthlyPrice')
                alt_monthly = (pricing or {}).get('monthlyPrice')
                if target_monthly and alt_monthly and target_monthly > 0:
                    saving_percent = (target_monthly - alt_monthly) / target_monthly * 100

                recommendation = calculate_recommendation_score(
                    alt['similarityScore'],
                    target_identity,
                    candidate_identity,
                    family_generations,
                    mode=priority_mode,
                    cpu_perf_score=alt.get('cpuPerfScore'),
                    saving_percent=saving_percent,
                    source_has_temp_disk=target_capabilities.get('hasTempDisk'),
                    candidate_has_temp_disk=sku_capabilities.get('hasTempDisk'),
                    source_generation=preferred_source_generation,
                    target_generation_preference=target_generation_preference,
                    candidate_generations=_supported_boot_generations(sku_capabilities),
                    lifecycle_penalty=25.0 if retirement_info or growth_info else 0.0,
                )
                alt['recommendationScore'] = round(recommendation['score'], 2)
                alt['scoreBreakdown'] = recommendation['components']
                alt['migrationReadiness'] = _migration_readiness(
                    sku['name'], sku_capabilities, candidate_identity,
                    target_identity, sku_architecture, target_architecture,
                    source_has_temp_disk=target_capabilities.get('hasTempDisk'),
                    candidate_has_temp_disk=sku_capabilities.get('hasTempDisk'),
                    source_generation=preferred_source_generation,
                    target_generation=target_generation_preference,
                )
                alt['migrationAssessment'] = _migration_assessment(
                    alt['migrationReadiness'], sku_capabilities,
                    preferred_source_generation, target_generation_preference)

                alternatives.append(alt)

        # Rank by recommendation score. The sort is fully deterministic --
        # previously a single-key sort left large blocks of tied scores to fall
        # back on alphabetical order, which is why burstable sizes surfaced above
        # better matches.
        alternatives.sort(key=lambda x: (
            -x['recommendationScore'],
            -(x.get('cpuPerfScore') or 0),
            (x.get('pricing') or {}).get('monthlyPrice') or float('inf'),
            x['name'],
        ))

        alternatives, downsizing, capacity_summary = partition_capacity_results(
            alternatives, capacity_counts, max_results, include_downsizing)
        total_matches = capacity_summary['meets_minimums']['passingSimilarity']

        logging.info(f'Found {total_matches} alternatives, returning {len(alternatives)}')

        # Supplement RI pricing for target and alternatives if missing from cache
        # Uses a single bulk API call instead of per-SKU fetches
        all_need_ri = []
        if not _pricing_has_ri(target_pricing):
            all_need_ri.append(('target', target_pricing, sku_name))
        for alt in alternatives + downsizing:
            if alt.get('pricing') and not _pricing_has_ri(alt['pricing']):
                all_need_ri.append(('alt', alt['pricing'], alt['name']))

        if all_need_ri:
            logging.info(f'Supplementing RI pricing for {len(all_need_ri)} SKUs')
            try:
                ri_url = 'https://prices.azure.com/api/retail/prices'
                ri_filter = f"serviceName eq 'Virtual Machines' and armRegionName eq '{location}' and type eq 'Reservation'"
                ri_api_url = f"{ri_url}?currencyCode={currency_code}&$filter={ri_filter}"

                ri_items = []
                while ri_api_url:
                    ri_resp = requests.get(ri_api_url, headers={'Accept': 'application/json'}, timeout=15)
                    if not ri_resp.ok:
                        break
                    ri_data = ri_resp.json()
                    ri_items.extend(ri_data.get('Items', []))
                    ri_api_url = ri_data.get('NextPageLink')

                # Index RI items by armSkuName and term
                ri_index: Dict[str, Dict[str, Dict]] = {}
                for item in ri_items:
                    arm_sku = item.get('armSkuName', '')
                    term = item.get('reservationTerm', '')
                    if not arm_sku or term not in ('1 Year', '3 Years'):
                        continue
                    if 'Spot' in item.get('skuName', '') or 'Low Priority' in item.get('skuName', ''):
                        continue
                    if arm_sku not in ri_index:
                        ri_index[arm_sku] = {}
                    if term not in ri_index[arm_sku]:
                        ri_index[arm_sku][term] = item

                # Apply RI data to pricing dicts
                for _, pricing_dict, name in all_need_ri:
                    if pricing_dict and name in ri_index:
                        ri_data_sku = ri_index[name]
                        ri_1yr = ri_data_sku.get('1 Year')
                        ri_3yr = ri_data_sku.get('3 Years')
                        if ri_1yr:
                            total_1yr = ri_1yr['unitPrice']
                            pricing_dict['ri1YearMonthly'] = round(total_1yr / 12, 2)
                            pricing_dict['ri1YearHourly'] = round(total_1yr / (12 * 730), 4)
                        if ri_3yr:
                            total_3yr = ri_3yr['unitPrice']
                            pricing_dict['ri3YearMonthly'] = round(total_3yr / 36, 2)
                            pricing_dict['ri3YearHourly'] = round(total_3yr / (36 * 730), 4)
                        _compute_windows_ri(pricing_dict)

                logging.info(f'RI supplement complete: {len(ri_index)} SKUs with RI data found')
            except Exception as ri_error:
                logging.warning(f'Failed to supplement RI pricing: {ri_error}')

        # Return results
        # Determine cache freshness from target SKU's lastUpdated field
        data_last_updated = target_sku.get('lastUpdated')
        # Prices move independently of (and far more often than) the hardware
        # facts, so they carry their own stamp.
        prices_as_of = target_sku.get('pricingLastUpdated') or data_last_updated
        target_sku_data = {
                'name': target_sku['name'],
                'cpuVendor': target_sku.get('cpuVendor', 'Intel'),
                'architecture': target_sku.get('architecture', 'x64'),
                'cpuPerfScore': target_sku.get('cpuPerfScore'),
                'cpuGeneration': target_sku.get('cpuGeneration'),
                'vCPUs': target_capabilities['vCPUs'],
                'memoryGB': target_capabilities['memoryGB'],
                'gpuCount': target_capabilities['gpuCount'],
                'gpuType': target_capabilities['gpuType'],
                'pricing': target_pricing,
                'zones': ', '.join(target_zones) if target_zones else 'N/A',
                'capabilities': target_capabilities
        }
        _enrich_cpu_perf(target_sku_data, target_sku['name'])
        _enrich_gpu_perf(target_sku_data, target_sku['name'], target_capabilities['gpuCount'])
        if gpu_comparison_profile:
            target_sku_data['gpuComparisonProfile'] = gpu_comparison_profile
            target_sku_data['gpuComparisonScore'] = _gpu_score_for_profile(
                target_sku_data,
                gpu_comparison_profile
            )
        _enrich_network_bw(target_sku_data, target_sku['name'])
        # Add retirement + growth restriction info for target SKU
        target_retirement = _get_retirement_info(target_sku['name'])
        if target_retirement:
            target_sku_data.update(target_retirement)
        target_growth = _get_growth_restriction_info(target_sku['name'])
        if target_growth:
            target_sku_data.update(target_growth)
        response_data = {
            'targetSku': target_sku_data,
            'alternatives': alternatives,
            'totalMatches': total_matches,
            'capacityRequirements': capacity_requirements,
            'capacitySummary': capacity_summary,
            'dataLastUpdated': data_last_updated,
            'pricesAsOf': prices_as_of,
            'dataSource': data_source,
            'migrationEffort': _migration_effort(generation_context),
            'generationContext': generation_context,
            'searchParameters': {
                'location': location,
                'minSimilarityScore': min_similarity_score,
                'maxResults': max_results,
                'includeDownsizingOptions': include_downsizing,
                'priorityMode': priority_mode,
                'architectureFilter': architecture_filter,
                'sourceGen': source_gen_pref,
                'targetGen': target_gen_pref,
                'weights': {
                    'cpu': weight_cpu,
                    'memory': weight_memory,
                    'gpu': weight_gpu,
                    'storage': weight_storage,
                    'network': weight_network,
                    'features': weight_features
                }
            }
        }

        if include_downsizing:
            response_data['downsizingAlternatives'] = downsizing
            response_data['totalDownsizingMatches'] = capacity_summary['below_minimums']['passingSimilarity']
        return func.HttpResponse(
            json.dumps(response_data),
            mimetype='application/json',
            status_code=200
        )

    except Exception as error:
        logging.error(f'Error processing request: {error}', exc_info=True)
        return func.HttpResponse(
            json.dumps({
                'error': 'Internal server error',
                'details': str(error),
                'type': type(error).__name__
            }),
            mimetype='application/json',
            status_code=500
        )


# ============================================================================
# HTTP Route: /health - Health check endpoint
# ============================================================================
@app.route(route="health", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def health(req: func.HttpRequest) -> func.HttpResponse:
    """
    Health check endpoint for Azure Functions (Python)
    """
    logging.info('Health check endpoint called')

    response_data = {
        'status': 'healthy',
        'timestamp': datetime.utcnow().isoformat() + 'Z',
        'message': 'API is running',
        'runtime': 'Python',
        'pythonVersion': sys.version
    }

    return func.HttpResponse(
        json.dumps(response_data),
        mimetype='application/json',
        status_code=200
    )


# ============================================================================
# HTTP Route: /telemetry_config - Frontend telemetry bootstrap (anonymous only)
# ============================================================================
@app.route(route="telemetry_config", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def telemetry_config(req: func.HttpRequest) -> func.HttpResponse:
    """
    Returns minimal frontend telemetry configuration.
    No PII is included; only connection string and enable flag.
    """
    connection_string = os.environ.get('APPLICATIONINSIGHTS_CONNECTION_STRING')
    response_data = {
        'enabled': bool(connection_string),
        'connectionString': connection_string or '',
        'provider': 'application_insights'
    }

    return func.HttpResponse(
        json.dumps(response_data),
        mimetype='application/json',
        status_code=200
    )


# ============================================================================
# HTTP Route: /compare_details - Get detailed comparison between two SKUs
# ============================================================================
@app.route(route="compare_details", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def compare_details(req: func.HttpRequest) -> func.HttpResponse:
    """
    Get detailed comparison between two specific SKUs.
    Called when user expands a row to see full details.
    
    Query Parameters:
    - target: Target SKU name
    - alternative: Alternative SKU name
    - location: Azure region
    - currency: (optional) Currency code, default USD
    """
    logging.info('Processing compare_details request')
    
    try:
        # Get parameters
        target_name = req.params.get('target')
        alternative_name = req.params.get('alternative')
        location = normalize_location(req.params.get('location'))
        currency_code = req.params.get('currency', 'USD')
        
        if not target_name or not alternative_name or not location:
            return func.HttpResponse(
                json.dumps({'error': 'Missing required parameters: target, alternative, location'}),
                mimetype='application/json',
                status_code=400
            )
        
        # Get SKUs from cache
        target_sku = get_sku_from_cache(target_name, location)
        alt_sku = get_sku_from_cache(alternative_name, location)
        
        if not target_sku:
            return func.HttpResponse(
                json.dumps({'error': f'Target SKU not found: {target_name}'}),
                mimetype='application/json',
                status_code=404
            )
        
        if not alt_sku:
            return func.HttpResponse(
                json.dumps({'error': f'Alternative SKU not found: {alternative_name}'}),
                mimetype='application/json',
                status_code=404
            )
        
        # Get pricing
        if currency_code == 'USD' and target_sku.get('pricing'):
            target_pricing = target_sku.get('pricing')
        else:
            target_pricing = get_vm_pricing(target_name, location, currency_code)
        
        if currency_code == 'USD' and alt_sku.get('pricing'):
            alt_pricing = alt_sku.get('pricing')
        else:
            alt_pricing = get_vm_pricing(alternative_name, location, currency_code)
        
        # Supplement RI pricing if missing from cache
        need_ri = []
        if target_pricing and not _pricing_has_ri(target_pricing):
            need_ri.append((target_pricing, target_name))
        if alt_pricing and not _pricing_has_ri(alt_pricing):
            need_ri.append((alt_pricing, alternative_name))
        if need_ri:
            try:
                ri_url = 'https://prices.azure.com/api/retail/prices'
                sku_filters = ' or '.join(f"armSkuName eq '{n}'" for _, n in need_ri)
                ri_filter = f"serviceName eq 'Virtual Machines' and armRegionName eq '{location}' and type eq 'Reservation' and ({sku_filters})"
                ri_api_url = f"{ri_url}?currencyCode={currency_code}&$filter={ri_filter}"
                ri_resp = requests.get(ri_api_url, headers={'Accept': 'application/json'}, timeout=10)
                if ri_resp.ok:
                    for item in ri_resp.json().get('Items', []):
                        arm_sku = item.get('armSkuName', '')
                        term = item.get('reservationTerm', '')
                        if 'Spot' in item.get('skuName', '') or 'Low Priority' in item.get('skuName', ''):
                            continue
                        for pricing_dict, name in need_ri:
                            if arm_sku == name:
                                if term == '1 Year' and pricing_dict.get('ri1YearMonthly') is None:
                                    total = item['unitPrice']
                                    pricing_dict['ri1YearMonthly'] = round(total / 12, 2)
                                    pricing_dict['ri1YearHourly'] = round(total / (12 * 730), 4)
                                elif term == '3 Years' and pricing_dict.get('ri3YearMonthly') is None:
                                    total = item['unitPrice']
                                    pricing_dict['ri3YearMonthly'] = round(total / 36, 2)
                                    pricing_dict['ri3YearHourly'] = round(total / (36 * 730), 4)
                # Compute Windows RI for supplemented pricing
                for pricing_dict, _ in need_ri:
                    _compute_windows_ri(pricing_dict)
            except Exception as ri_err:
                logging.warning(f'Failed to supplement RI in compare_details: {ri_err}')
        
        # Calculate detailed differences
        differences = calculate_detailed_differences(
            target_sku, alt_sku,
            target_pricing, alt_pricing
        )
        
        # Return response
        response_data = {
            'target': target_name,
            'alternative': alternative_name,
            'location': location,
            'differences': differences,
            'targetRetirement': _get_retirement_info(target_name),
            'alternativeRetirement': _get_retirement_info(alternative_name),
            'targetGrowthRestriction': _get_growth_restriction_info(target_name),
            'alternativeGrowthRestriction': _get_growth_restriction_info(alternative_name)
        }
        
        return func.HttpResponse(
            json.dumps(response_data),
            mimetype='application/json',
            status_code=200
        )
        
    except Exception as e:
        logging.error(f'Error in compare_details: {str(e)}')
        return func.HttpResponse(
            json.dumps({'error': f'Internal server error: {str(e)}'}),
            mimetype='application/json',
            status_code=500
        )


# ============================================================================
# HTTP Route: /check_region_availability - Check SKU availability in a region
# ============================================================================
@app.route(route="check_region_availability", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
def check_region_availability(req: func.HttpRequest) -> func.HttpResponse:
    """
    Check whether a list of VM SKUs are available in a specified region.
    Uses the SKU cache (Azure Table Storage) for fast lookups.

    POST Body:
    - skuNames: list of SKU names to check (max 200)
    - region: target region to check availability in
    """
    logging.info('Processing check_region_availability request')

    try:
        try:
            req_body = req.get_json()
        except ValueError:
            return func.HttpResponse(
                json.dumps({'error': 'Invalid JSON in request body'}),
                mimetype='application/json',
                status_code=400
            )

        sku_names = req_body.get('skuNames', [])
        region = normalize_location(req_body.get('region', ''))

        # Validate inputs
        if not sku_names or not isinstance(sku_names, list):
            return func.HttpResponse(
                json.dumps({'error': 'skuNames must be a non-empty array'}),
                mimetype='application/json',
                status_code=400
            )

        if not region or not isinstance(region, str):
            return func.HttpResponse(
                json.dumps({'error': 'region is required and must be a string'}),
                mimetype='application/json',
                status_code=400
            )

        # Enforce max count to prevent abuse
        if len(sku_names) > 200:
            return func.HttpResponse(
                json.dumps({'error': 'Maximum 200 SKU names per request'}),
                mimetype='application/json',
                status_code=400
            )

        # Validate region format (lowercase letters, numbers, no special chars)
        if not re.match(r'^[a-z][a-z0-9]+$', region):
            return func.HttpResponse(
                json.dumps({'error': 'Invalid region format'}),
                mimetype='application/json',
                status_code=400
            )

        # Get storage account
        storage_account_name = os.environ.get('SKU_CACHE_STORAGE_ACCOUNT')
        if not storage_account_name:
            return func.HttpResponse(
                json.dumps({'error': 'SKU cache not configured'}),
                mimetype='application/json',
                status_code=500
            )

        credential = DefaultAzureCredential()
        table_service = TableServiceClient(
            endpoint=f"https://{storage_account_name}.table.core.windows.net",
            credential=credential
        )
        table_client = table_service.get_table_client("vmskus")

        # Use individual point lookups for each SKU (safe and efficient)
        availability = {}
        deduplicated = list(set(sku_names))

        for sku_name in deduplicated:
            try:
                table_client.get_entity(partition_key=region, row_key=sku_name)
                availability[sku_name] = True
            except Exception:
                availability[sku_name] = False

        available_count = sum(1 for v in availability.values() if v)

        response_data = {
            'region': region,
            'availability': availability,
            'availableCount': available_count,
            'totalChecked': len(deduplicated),
            'source': 'cache'
        }

        return func.HttpResponse(
            json.dumps(response_data),
            mimetype='application/json',
            status_code=200
        )

    except Exception as e:
        logging.error(f'Error in check_region_availability: {str(e)}')
        return func.HttpResponse(
            json.dumps({'error': f'Internal server error: {str(e)}'}),
            mimetype='application/json',
            status_code=500
        )


# ============================================================================
# HTTP Route: /compare_regions - Cross-region price comparison for one SKU
# (I-E: "Where is this cheapest?")
# ============================================================================
def _fetch_all_region_pricing(sku_name: str, currency_code: str = 'USD') -> List[Dict]:
    """Fetch every region's Consumption pricing item for a single SKU in one query.

    Uses the Azure Retail Prices API with no ``armRegionName`` filter, so all regions
    where the SKU is offered come back (paginated).
    """
    api_url = 'https://prices.azure.com/api/retail/prices'
    filter_str = (
        "serviceName eq 'Virtual Machines' "
        f"and armSkuName eq '{sku_name}' "
        "and type eq 'Consumption'"
    )
    url = f"{api_url}?api-version={RETAIL_PRICING_VERSION}&currencyCode={currency_code}&$filter={filter_str}"

    items: List[Dict] = []
    pages = 0
    while url and pages < 50:
        response = requests.get(url, headers={'Accept': 'application/json'}, timeout=15)
        if not response.ok:
            raise RuntimeError(f'Region pricing fetch for {sku_name} returned {response.status_code}')
        data = response.json()
        items.extend(data.get('Items', []))
        url = data.get('NextPageLink')
        pages += 1
    if url:
        raise RuntimeError(f'Region pricing fetch for {sku_name} exceeded the pagination limit')
    return items


def _is_payg_item(item: Dict) -> bool:
    """True for a real pay-as-you-go Consumption meter (not Spot/Low Priority/host/cloud)."""
    product_name = (item.get('productName') or '').lower()
    sku_meter = item.get('skuName') or ''
    return (
        item.get('type') == 'Consumption'
        and 'dedicatedhost' not in product_name
        and 'cloud' not in product_name
        and 'Spot' not in sku_meter
        and 'Low Priority' not in sku_meter
    )


def select_region_prices(items: List[Dict], os_type: str = 'linux',
                         pricing_model: str = 'payg') -> Dict[str, Dict]:
    """Group retail-price ``items`` by region and pick the selected model's price.

    Returns ``{region: {region, location, hourlyPrice, monthlyPrice, currency}}``.
    ``os_type`` selects Linux (default) or Windows meters. Regions with no valid
    non-zero PAYG price are omitted; savings plan selection also requires its rate.
    """
    want_windows = os_type == 'windows'

    by_region: Dict[str, List[Dict]] = {}
    for item in items:
        region = item.get('armRegionName')
        if region:
            by_region.setdefault(region, []).append(item)

    result: Dict[str, Dict] = {}
    for region, region_items in by_region.items():
        payg = [i for i in region_items if _is_payg_item(i)]
        if not payg:
            continue

        if want_windows:
            chosen = next(
                (i for i in payg if 'windows' in (i.get('productName') or '').lower()),
                None,
            )
        else:
            chosen = next(
                (i for i in payg if 'windows' not in (i.get('productName') or '').lower()),
                None,
            )
        # Fall back to any PAYG meter if the requested OS wasn't found.
        if not chosen:
            chosen = payg[0]

        hourly = chosen.get('unitPrice')
        if hourly is None or hourly <= 0:
            continue

        result[region] = {
            'region': region,
            'location': chosen.get('location') or region,
            'hourlyPrice': round(hourly, 4),
            'monthlyPrice': round(hourly * 730, 2),
            'currency': chosen.get('currencyCode', 'USD'),
        }
        linux_item = next((i for i in payg if 'windows' not in i.get('productName', '').lower()), None)
        windows_item = next((i for i in payg if 'windows' in i.get('productName', '').lower()), None)
        _add_savings_plan_pricing(result[region], linux_item or {}, windows_item)
        if pricing_model in ('sp1year', 'sp3year'):
            prefix = 'sp1Year' if pricing_model == 'sp1year' else 'sp3Year'
            suffix = 'Windows' if want_windows else ''
            rate = result[region].get(prefix + 'Hourly' + suffix)
            if rate is None:
                del result[region]
                continue
            result[region]['hourlyPrice'] = rate
            result[region]['monthlyPrice'] = result[region][prefix + 'Monthly' + suffix]

    return result


@app.route(route="compare_regions", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def compare_regions(req: func.HttpRequest) -> func.HttpResponse:
    """Cross-region price comparison for a single SKU ("where is this cheapest?").

    Query Parameters:
    - skuName: ARM SKU name (e.g. 'Standard_D8s_v5') (required)
    - currency: ISO currency code (default 'USD')
    - os: 'linux' (default) or 'windows'
    - pricingModel: 'payg' (default), 'sp1year', or 'sp3year'
    """
    logging.info('Processing compare_regions request')

    sku_name = req.params.get('skuName') or req.params.get('sku')
    currency_code = (req.params.get('currency') or 'USD').upper()
    os_type = (req.params.get('os') or 'linux').lower()
    pricing_model = (req.params.get('pricingModel') or 'payg').lower()
    if pricing_model not in ('payg', 'sp1year', 'sp3year'):
        return func.HttpResponse(
            json.dumps({'error': 'pricingModel must be payg, sp1year or sp3year'}),
            mimetype='application/json', status_code=400,
        )

    if not sku_name:
        return func.HttpResponse(
            json.dumps({'error': 'skuName parameter is required'}),
            mimetype='application/json',
            status_code=400,
        )

    # Validate skuName strictly: it is interpolated into the OData filter string.
    if not re.match(r'^[A-Za-z][A-Za-z0-9_]+$', sku_name):
        return func.HttpResponse(
            json.dumps({'error': 'Invalid skuName format'}),
            mimetype='application/json',
            status_code=400,
        )

    if not re.match(r'^[A-Za-z]{3}$', currency_code):
        return func.HttpResponse(
            json.dumps({'error': 'Invalid currency code'}),
            mimetype='application/json',
            status_code=400,
        )

    if os_type not in ('linux', 'windows'):
        os_type = 'linux'

    try:
        items = _fetch_all_region_pricing(sku_name, currency_code)
        region_prices = select_region_prices(items, os_type, pricing_model)
        regions = sorted(region_prices.values(), key=lambda r: r['hourlyPrice'])

        if not regions:
            return func.HttpResponse(
                json.dumps({
                    'skuName': sku_name,
                    'os': os_type,
                    'currency': currency_code,
                    'regionCount': 0,
                    'regions': [],
                    'pricingModel': pricing_model,
                    'message': 'No eligible pricing found for the selected model across regions.',
                }),
                mimetype='application/json',
                status_code=200,
            )

        cheapest = regions[0]
        most_expensive = regions[-1]
        cheapest_hourly = cheapest['hourlyPrice']

        for region in regions:
            region['monthlyVsCheapest'] = round(region['monthlyPrice'] - cheapest['monthlyPrice'], 2)
            region['pctAboveCheapest'] = (
                round((region['hourlyPrice'] - cheapest_hourly) / cheapest_hourly * 100, 1)
                if cheapest_hourly else 0
            )

        response_data = {
            'pricingModel': pricing_model,
            'savingsPlanAssumptions': SAVINGS_PLAN_ASSUMPTIONS,
            'skuName': sku_name,
            'os': os_type,
            'currency': regions[0]['currency'],
            'regionCount': len(regions),
            'cheapest': cheapest,
            'mostExpensive': most_expensive,
            'maxMonthlySavings': round(most_expensive['monthlyPrice'] - cheapest['monthlyPrice'], 2),
            'regions': regions,
        }

        return func.HttpResponse(
            json.dumps(response_data),
            mimetype='application/json',
            status_code=200,
        )

    except Exception as e:
        logging.error(f'Error in compare_regions: {str(e)}')
        return func.HttpResponse(
            json.dumps({'error': f'Internal server error: {str(e)}'}),
            mimetype='application/json',
            status_code=500,
        )


def get_sku_from_cache(sku_name: str, location: str) -> dict:
    """Get single SKU details from cache."""
    try:
        storage_account_name = os.environ.get('SKU_CACHE_STORAGE_ACCOUNT')
        if not storage_account_name:
            return None
        
        credential = DefaultAzureCredential()
        table_service_client = TableServiceClient(
            endpoint=f"https://{storage_account_name}.table.core.windows.net/",
            credential=credential
        )
        table_client = table_service_client.get_table_client(table_name="vmskus")
        
        # Query for specific SKU
        entity = _unwrap_entity(table_client.get_entity(partition_key=location, row_key=sku_name))
        
        # Parse capabilities JSON if present
        if 'capabilities' in entity and entity['capabilities']:
            try:
                entity['capabilities'] = json.loads(entity['capabilities'])
            except:
                entity['capabilities'] = {}
        
        # Parse pricing if present
        if 'pricing' in entity and entity['pricing']:
            try:
                entity['pricing'] = json.loads(entity['pricing'])
            except:
                entity['pricing'] = None
        
        # Reconstruct pricing from separate fields if no JSON pricing field
        if not entity.get('pricing') and entity.get('hourlyPriceUSD') is not None:
            entity['pricing'] = {
                'hourlyPrice': entity.get('hourlyPriceUSD'),
                'monthlyPrice': entity.get('monthlyPriceUSD'),
                'hourlyPriceWindows': entity.get('hourlyPriceUSDWindows'),
                'monthlyPriceWindows': entity.get('monthlyPriceUSDWindows'),
                'spotHourly': entity.get('spotHourlyPriceUSD'),
                'spotMonthly': entity.get('spotMonthlyPriceUSD'),
                'ri1YearHourly': entity.get('ri1YearHourlyUSD'),
                'ri1YearMonthly': entity.get('ri1YearMonthlyUSD'),
                'ri3YearHourly': entity.get('ri3YearHourlyUSD'),
                'ri3YearMonthly': entity.get('ri3YearMonthlyUSD'),
                'ri1YearHourlyWindows': entity.get('ri1YearHourlyUSDWindows'),
                'ri1YearMonthlyWindows': entity.get('ri1YearMonthlyUSDWindows'),
                'ri3YearHourlyWindows': entity.get('ri3YearHourlyUSDWindows'),
                'ri3YearMonthlyWindows': entity.get('ri3YearMonthlyUSDWindows'),
                'currency': entity.get('pricingCurrency', 'USD'),
                **_cached_savings_plan_pricing(entity),
            }
        
        if entity.get('pricing'):
            entity['pricing'].update(_cached_savings_plan_pricing(entity))
        _enrich_gpu_perf(entity, sku_name)
        return entity
        
    except Exception as e:
        logging.error(f'Error fetching SKU from cache: {str(e)}')
        return None


# ============================================================================
# HTTP Route: /regions - Complete public region inventory and data readiness
# ============================================================================
@app.route(route="regions", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def list_regions(req: func.HttpRequest) -> func.HttpResponse:
    storage_account_name = os.environ.get('SKU_CACHE_STORAGE_ACCOUNT')
    if not storage_account_name:
        return func.HttpResponse(
            json.dumps({'error': 'Region catalog storage is not configured'}),
            mimetype='application/json', status_code=503)
    try:
        service = TableServiceClient(
            endpoint=f"https://{storage_account_name}.table.core.windows.net",
            credential=DefaultAzureCredential())
        catalog = read_catalog(service.get_table_client(REGION_TABLE))
        return func.HttpResponse(json.dumps(catalog), mimetype='application/json',
                                 headers={'Cache-Control': 'no-store'})
    except Exception:
        logging.exception('Unable to read public region catalog')
        return func.HttpResponse(
            json.dumps({'error': 'Region catalog unavailable; retry after discovery completes'}),
            mimetype='application/json', status_code=503)


# ============================================================================
# HTTP Route: /skus - List available VM SKUs from cache
# ============================================================================
@app.route(route="skus", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def list_skus(req: func.HttpRequest) -> func.HttpResponse:
    """
    Azure Function to list available VM SKUs from cache
    Used to populate dropdown in frontend
    """
    logging.info('Processing list SKUs request')
    
    # Get location from query parameters
    location = normalize_location(req.params.get('location'))
    
    if not location:
        return func.HttpResponse(
            json.dumps({'error': 'location parameter is required'}),
            mimetype='application/json',
            status_code=400
        )
    
    # Get storage account name from environment
    storage_account_name = os.environ.get('SKU_CACHE_STORAGE_ACCOUNT')
    
    if not storage_account_name:
        return func.HttpResponse(
            json.dumps({'error': 'SKU cache not configured'}),
            mimetype='application/json',
            status_code=500
        )
    
    try:
        # Initialize Table Service with managed identity
        credential = DefaultAzureCredential()
        table_service = TableServiceClient(
            endpoint=f"https://{storage_account_name}.table.core.windows.net",
            credential=credential
        )
        
        table_client = table_service.get_table_client("vmskus")
        
        # Query all SKUs for the location
        query_filter = f"PartitionKey eq '{location}'"
        entities = (_unwrap_entity(e) for e in table_client.query_entities(query_filter=query_filter))
        
        # Format for frontend dropdown - minimal payload for performance
        skus = []
        for entity in entities:
            sku_data = {
                'name': entity['name'],
                'vCPUs': entity['vCPUs'],
                'memoryGB': entity['memoryGB'],
                'cpuVendor': entity.get('cpuVendor', 'Intel'),
                'architecture': entity.get('architecture', 'x64'),
                'cpuPerfScore': entity.get('cpuPerfScore'),
                'cpuGeneration': entity.get('cpuGeneration'),
            }
            _enrich_cpu_perf(sku_data, entity['name'])
            _enrich_gpu_perf(sku_data, entity['name'], entity.get('gpuCount', 0))
            retirement_info = _get_retirement_info(entity['name'])
            if retirement_info:
                sku_data.update(retirement_info)
            growth_info = _get_growth_restriction_info(entity['name'])
            if growth_info:
                sku_data.update(growth_info)
            skus.append(sku_data)
        
        # Sort by vCPUs then memory
        skus.sort(key=lambda x: (x['vCPUs'], x['memoryGB']))
        
        response_data = {
            'location': location,
            'count': len(skus),
            'skus': skus
        }
        
        return func.HttpResponse(
            json.dumps(response_data),
            mimetype='application/json',
            status_code=200
        )
        
    except Exception as e:
        logging.error(f'Error listing SKUs: {e}')
        return func.HttpResponse(
            json.dumps({
                'error': 'Failed to retrieve SKU list',
                'details': str(e)
            }),
            mimetype='application/json',
            status_code=500
        )


def _grid_price_or_none(value):
    """Return None for missing/zero pricing values; preserve real prices."""
    if value is None or value == '':
        return None
    try:
        if float(value) == 0:
            return None
    except (TypeError, ValueError):
        pass
    return value


def _grid_family(name: str) -> str:
    """Derive a display family from a VM SKU name."""
    family = _get_series_prefix(name)
    if family:
        return family
    match = re.match(r'^(?:Standard_|Basic_)?([A-Za-z]+)[0-9]*([a-z]*)_v(\d+)', name or '', re.IGNORECASE)
    if match:
        return f"{match.group(1)}{match.group(2)}v{match.group(3)}"
    return ''


def _browse_source_capabilities(capabilities: Dict) -> Dict:
    """Keep source absence distinct from explicit false/zero for Browse filters."""
    def number(key, positive=False, integer=False):
        raw = capabilities.get(key)
        if raw is None or raw == '' or isinstance(raw, bool):
            return None
        try:
            value = float(raw)
        except (ValueError, TypeError):
            logging.warning('Invalid Browse capability %s: %r', key, raw)
            return None
        if not math.isfinite(value) or value < 0 or (positive and value == 0) or (
                integer and not value.is_integer()):
            logging.warning('Invalid Browse capability %s: %r', key, raw)
            return None
        return int(value) if integer else value

    def flag(key):
        value = str(capabilities.get(key, '')).lower()
        if value in ('true', 'false'):
            return value == 'true'
        if value:
            logging.warning('Invalid Browse capability %s: %r', key, capabilities[key])
        return None

    def tokens(key, allowed):
        raw = capabilities.get(key)
        if not isinstance(raw, str) or not raw.strip():
            return None
        values = [part.strip() for part in raw.split(',')]
        return values if all(part in allowed for part in values) else None

    vcpus = number('vCPUsAvailable', positive=True, integer=True)
    if 'vCPUsAvailable' not in capabilities:
        vcpus = number('vCPUs', positive=True, integer=True)
    memory = number('MemoryGB', positive=True)
    nvme = _temp_disk_size(capabilities, ('NvmeDiskSizeInMiB',))
    generations = tokens('HyperVGenerations', ('V1', 'V2'))
    disabled = flag('TrustedLaunchDisabled')
    architecture = capabilities.get('CpuArchitectureType')
    uncached_bytes = number('UncachedDiskBytesPerSecond')
    return {
        'schemaVersion': 1,
        'vCPUs': vcpus,
        'memoryGB': memory,
        'memoryPerVcpu': memory / vcpus if memory is not None and vcpus else None,
        'architecture': architecture if architecture in ('x64', 'Arm64', 'arm64') else None,
        'vCPUsPerCore': number('vCPUsPerCore', positive=True, integer=True),
        'hasTempDisk': _has_temp_disk(capabilities),
        'nvme': nvme > 0 if nvme is not None else None,
        'maxDataDisks': number('MaxDataDiskCount', integer=True),
        'maxNics': number('MaxNetworkInterfaces', integer=True),
        'uncachedDiskIOPS': number('UncachedDiskIOPS'),
        'uncachedDiskMBps': uncached_bytes / 1000000 if uncached_bytes is not None else None,
        'premiumIO': flag('PremiumIO'),
        'acceleratedNetworking': flag('AcceleratedNetworkingEnabled'),
        'ephemeralOSDisk': flag('EphemeralOSDiskSupported'),
        'encryptionAtHost': flag('EncryptionAtHostSupported'),
        'rdmaEnabled': flag('RdmaEnabled'),
        'hyperVGenerations': generations,
        'diskControllerTypes': tokens('DiskControllerTypes', ('SCSI', 'NVMe')),
        'trustedLaunch': (
            False if generations is not None and 'V2' not in generations else
            not disabled if generations is not None and disabled is not None else None),
        'confidentialComputingType': (
            capabilities.get('ConfidentialComputingType') or 'None'
            if 'ConfidentialComputingType' in capabilities else None),
        'gpuCount': number('GPUs', integer=True),
    }


def _grid_browse_capabilities(entity: Dict, row: Dict) -> Dict:
    source = {}
    raw = entity.get('browseCapabilitiesJson')
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get('schemaVersion') == 1:
                source = parsed
            else:
                logging.warning('Unsupported Browse snapshot for %s', row['name'])
        except (ValueError, TypeError):
            logging.warning('Invalid Browse snapshot for %s', row['name'])
    # A snapshot is replaced as one string even when the surrounding Table entity
    # is merge-upserted, so previously known values cannot survive a missing source.
    result = {key: source.get(key) for key in _browse_source_capabilities({})}
    result['schemaVersion'] = 1
    if not source:
        result['hasTempDisk'] = _cached_temp_disk_presence(entity)
        for key in ('vCPUs', 'memoryGB', 'maxDataDisks', 'maxNics', 'uncachedDiskIOPS',
                    'vCPUsPerCore', 'gpuCount'):
            value = entity.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and (
                    math.isfinite(value) and value > 0):
                result[key] = value
        if result['vCPUs'] and result['memoryGB']:
            result['memoryPerVcpu'] = result['memoryGB'] / result['vCPUs']
        for key in ('nvme', 'premiumIO', 'acceleratedNetworking', 'ephemeralOSDisk',
                    'encryptionAtHost', 'rdmaEnabled'):
            if entity.get(key) is True:
                result[key] = True
        if str(entity.get('architecture', '')).lower() == 'arm64':
            result['architecture'] = 'arm64'
    cpu = get_cpu_performance(row['name'])
    result['cpuGeneration'] = cpu['generation'] if cpu else None
    result['cpuModels'] = cpu['cpuModels'] if cpu else None
    result['cpuVendor'] = _vendor_from_generation(cpu['generation']) if cpu else None
    if str(result.get('architecture') or '').lower() == 'arm64':
        result['architecture'] = 'arm64'
        result['cpuVendor'] = 'ARM'
    bandwidth = (
        entity.get('networkBandwidthMbps')
        if entity.get('browseNetworkBandwidthKnown') is not False else None)
    if not isinstance(bandwidth, (int, float)) or isinstance(bandwidth, bool) or (
            not math.isfinite(bandwidth) or bandwidth <= 0):
        bandwidth = PREVIOUS_GEN_BANDWIDTH.get(row['name'])
    result['networkBandwidthMbps'] = bandwidth
    for key in ('gpuType', 'gpuVendor', 'gpuArchitecture', 'gpuAllocation', 'gpuMemoryGB'):
        result[key] = row.get(key) if row.get('gpuReferenceId') else None
    if result['gpuType'] is None:
        result['gpuType'] = entity.get('gpuType') or None
    result['availabilityZones'] = (
        row['availabilityZones'] if entity.get('browseZonesKnown') is True
        or row['availabilityZones'] else None)
    result['retirementStatus'] = bool(row.get('retirementStatus'))
    result['growthRestricted'] = bool(row.get('growthRestricted'))
    return result


def build_grid_row(entity: Dict, pricing_override: Optional[Dict] = None) -> Dict:
    """
    Build a rich VM grid row from a cached Table entity.
    pricing_override uses fetch_bulk_region_pricing keys for non-USD currencies.
    """
    name = entity.get('name', '')
    zones = entity.get('availabilityZones') or ''
    pricing = pricing_override or {}

    def price(override_key: str, entity_key: str):
        if pricing_override is not None:
            return _grid_price_or_none(pricing.get(override_key))
        return _grid_price_or_none(entity.get(entity_key))

    row = {
        'name': name,
        'family': _grid_family(name),
        'vCPUs': entity.get('vCPUs', 0),
        'memoryGB': entity.get('memoryGB', 0),
        'gpuCount': entity.get('gpuCount', 0),
        'gpuType': entity.get('gpuType', ''),
        'acu': entity.get('acu', 0),
        'vCPUsPerCore': entity.get('vCPUsPerCore', 0),
        'nvme': bool(entity.get('nvme', False)),
        'hasTempDisk': _cached_temp_disk_presence(entity),
        'cpuVendor': entity.get('cpuVendor', 'Intel'),
        'architecture': entity.get('architecture', 'x64'),
        'maxNics': entity.get('maxNics', 0),
        'maxDataDisks': entity.get('maxDataDisks', 0),
        'uncachedDiskIOPS': entity.get('uncachedDiskIOPS', 0),
        'rdmaEnabled': bool(entity.get('rdmaEnabled', False)),
        'confidentialComputingType': entity.get('confidentialComputingType', ''),
        'trustedLaunch': bool(entity.get('trustedLaunch', False)),
        'availabilityZones': [zone.strip() for zone in zones.split(',') if zone.strip()],
        'cpuPerfScore': entity.get('cpuPerfScore'),
        'cpuGeneration': entity.get('cpuGeneration'),
        'hourlyLinux': price('hourlyPrice', 'hourlyPriceUSD'),
        'monthlyLinux': price('monthlyPrice', 'monthlyPriceUSD'),
        'hourlyWindows': price('hourlyPriceWindows', 'hourlyPriceUSDWindows'),
        'monthlyWindows': price('monthlyPriceWindows', 'monthlyPriceUSDWindows'),
        'spotHourlyLinux': price('spotHourly', 'spotHourlyPriceUSD'),
        'spotMonthlyLinux': price('spotMonthly', 'spotMonthlyPriceUSD'),
        'ri1YearHourlyLinux': price('ri1YearHourly', 'ri1YearHourlyUSD'),
        'ri1YearMonthlyLinux': price('ri1YearMonthly', 'ri1YearMonthlyUSD'),
        'ri3YearHourlyLinux': price('ri3YearHourly', 'ri3YearHourlyUSD'),
        'ri3YearMonthlyLinux': price('ri3YearMonthly', 'ri3YearMonthlyUSD'),
        'ri1YearHourlyWindows': price('ri1YearHourlyWindows', 'ri1YearHourlyUSDWindows'),
        'ri1YearMonthlyWindows': price('ri1YearMonthlyWindows', 'ri1YearMonthlyUSDWindows'),
        'ri3YearHourlyWindows': price('ri3YearHourlyWindows', 'ri3YearHourlyUSDWindows'),
        'ri3YearMonthlyWindows': price('ri3YearMonthlyWindows', 'ri3YearMonthlyUSDWindows'),
    }
    sp_pricing = pricing if pricing_override is not None else _cached_savings_plan_pricing(entity)
    for key in SAVINGS_PLAN_FIELDS:
        grid_key = key if key.endswith('Windows') else key + 'Linux'
        value = sp_pricing.get(key)
        row[grid_key] = value if _valid_savings_rate(value) else None
    row['savingsPlanPricingStatus'] = sp_pricing.get(
        'savingsPlanPricingStatus', 'unavailable' if pricing_override is not None else 'not_refreshed')
    row['savingsPlanWindowsEstimated'] = True
    row['savingsPlanAssumptions'] = SAVINGS_PLAN_ASSUMPTIONS
    _enrich_cpu_perf(row, name)
    _enrich_gpu_perf(row, name, entity.get('gpuCount', 0))
    retirement_info = _get_retirement_info(name)
    if retirement_info:
        row.update(retirement_info)
    growth_info = _get_growth_restriction_info(name)
    if growth_info:
        row.update(growth_info)
    row['browseCapabilities'] = _grid_browse_capabilities(entity, row)
    return row


# ============================================================================
# HTTP Route: /grid - Rich VM SKU grid data from cache
# ============================================================================
@app.route(route="grid", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def grid(req: func.HttpRequest) -> func.HttpResponse:
    """
    Azure Function to list all VM SKUs for a region with specs and pricing.
    Used by the Browse all VMs grid for client-side filtering and sorting.
    """
    logging.info('Processing VM grid request')

    location = normalize_location(req.params.get('location'))
    currency = req.params.get('currency', 'USD')

    if not location:
        return func.HttpResponse(
            json.dumps({'error': 'location parameter is required'}),
            mimetype='application/json',
            status_code=400
        )

    if not currency or not re.match(r'^[A-Za-z]{3}$', currency):
        return func.HttpResponse(
            json.dumps({'error': 'currency parameter must be a 3-letter code'}),
            mimetype='application/json',
            status_code=400
        )
    currency = currency.upper()

    storage_account_name = os.environ.get('SKU_CACHE_STORAGE_ACCOUNT')

    if not storage_account_name:
        return func.HttpResponse(
            json.dumps({'error': 'SKU cache not configured'}),
            mimetype='application/json',
            status_code=500
        )

    try:
        credential = DefaultAzureCredential()
        table_service = TableServiceClient(
            endpoint=f"https://{storage_account_name}.table.core.windows.net",
            credential=credential
        )

        table_client = table_service.get_table_client("vmskus")
        query_filter = f"PartitionKey eq '{location}'"
        entities = (_unwrap_entity(e) for e in table_client.query_entities(query_filter=query_filter))

        pricing_by_sku = {}
        if currency != 'USD':
            pricing_by_sku = fetch_bulk_region_pricing(location, currency)

        skus = []
        prices_as_of = None
        for entity in entities:
            pricing_override = pricing_by_sku.get(entity.get('name'), {}) if currency != 'USD' else None
            skus.append(build_grid_row(entity, pricing_override=pricing_override))
            stamp = entity.get('pricingLastUpdated') or entity.get('lastUpdated')
            if stamp and (prices_as_of is None or stamp > prices_as_of):
                prices_as_of = stamp

        skus.sort(key=lambda x: (x['vCPUs'], x['memoryGB']))

        response_data = {
            'location': location,
            'currency': currency,
            'count': len(skus),
            # Spot prices in particular are repriced by Azure continuously while
            # this cache refreshes once a day, so consumers need to know how old
            # the numbers are rather than assume they are live.
            'pricesAsOf': prices_as_of,
            'skus': skus
        }

        return func.HttpResponse(
            json.dumps(response_data),
            mimetype='application/json',
            status_code=200
        )

    except Exception as e:
        logging.error(f'Error building VM grid: {e}')
        return func.HttpResponse(
            json.dumps({
                'error': 'Failed to retrieve VM grid',
                'details': str(e)
            }),
            mimetype='application/json',
            status_code=500
        )


def _history_summary(linux_series: List[float]) -> Optional[Dict]:
    """Summary stats over the Linux hourly USD series (change-points + current)."""
    vals = [v for v in linux_series if v is not None]
    if not vals:
        return None
    first, last = vals[0], vals[-1]
    pct = round((last - first) / first * 100, 1) if first else 0.0
    result = {
        'first': first,
        'last': last,
        'pctChange': pct,
        'min': min(vals),
        'max': max(vals),
    }


def _build_history_series(history_client, sku_entity: Optional[Dict], region: str, sku: str) -> Dict:
    """
    Build a price-history series for one SKU: sorted change-points from the history
    table plus the current cached price appended as the final point. USD only.
    """
    points = []
    try:
        rows = history_client.query_entities(
            query_filter=f"PartitionKey eq '{odata_quote(region)}|{odata_quote(sku)}'"
        )
        for r in rows:
            points.append({
                'date': r.get('RowKey'),
                'hourlyLinux': r.get('hourlyLinuxUSD'),
                'hourlyWindows': r.get('hourlyWindowsUSD'),
                'hourlySpot': r.get('hourlySpotUSD'),
            })
    except Exception as e:
        logging.warning(f"Failed to query history for {region}|{sku}: {e}")

    points.sort(key=lambda p: p['date'] or '')

    # Append the current cached price as the latest point (so a SKU with few or no
    # change-points still renders a line ending at today's price).
    if sku_entity is not None and sku_entity.get('hourlyPriceUSD') is not None:
        cur_date = (sku_entity.get('pricingLastUpdated') or '')[:10] or \
            datetime.now(timezone.utc).strftime('%Y-%m-%d')
        cur = {
            'date': cur_date,
            'hourlyLinux': sku_entity.get('hourlyPriceUSD'),
            'hourlyWindows': sku_entity.get('hourlyPriceUSDWindows'),
            'hourlySpot': sku_entity.get('spotHourlyPriceUSD'),
        }
        # Avoid duplicating a same-date point (replace it with the current value)
        if points and points[-1]['date'] == cur_date:
            points[-1] = cur
        else:
            points.append(cur)

    summary = _history_summary([p['hourlyLinux'] for p in points])
    return {'points': points, 'summary': summary}


# ============================================================================
# HTTP Route: /history - Daily price-history series per SKU (I-G)
# ============================================================================
@app.route(route="history", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def history(req: func.HttpRequest) -> func.HttpResponse:
    """
    Return the daily price-history series for one SKU (sku=) or several (skus=csv)
    in a region. Prices are USD only (history is stored in USD); a currency param
    is accepted but ignored.
    """
    logging.info('Processing price-history request')

    location = normalize_location(req.params.get('location'))
    single = req.params.get('sku')
    batch = req.params.get('skus')

    if not location:
        return func.HttpResponse(
            json.dumps({'error': 'location parameter is required'}),
            mimetype='application/json', status_code=400
        )
    if not single and not batch:
        return func.HttpResponse(
            json.dumps({'error': 'sku or skus parameter is required'}),
            mimetype='application/json', status_code=400
        )

    sku_names = [s.strip() for s in (batch.split(',') if batch else [single]) if s and s.strip()]
    # Cap batch size to keep the response bounded
    sku_names = sku_names[:100]

    storage_account_name = os.environ.get('SKU_CACHE_STORAGE_ACCOUNT')
    if not storage_account_name:
        return func.HttpResponse(
            json.dumps({'error': 'SKU cache not configured'}),
            mimetype='application/json', status_code=500
        )

    try:
        credential = DefaultAzureCredential()
        table_service = TableServiceClient(
            endpoint=f"https://{storage_account_name}.table.core.windows.net",
            credential=credential
        )
        history_client = table_service.get_table_client(HISTORY_TABLE)
        vmskus_client = table_service.get_table_client("vmskus")

        # Fetch current cached prices for the requested SKUs (for the trailing point)
        entity_by_sku: Dict[str, Dict] = {}
        for name in sku_names:
            try:
                entity_by_sku[name] = _unwrap_entity(vmskus_client.get_entity(partition_key=location, row_key=name))
            except Exception:
                entity_by_sku[name] = None

        series = {
            name: _build_history_series(history_client, entity_by_sku.get(name), location, name)
            for name in sku_names
        }

        if single and not batch:
            result = series.get(single, {'points': [], 'summary': None})
            response_data = {
                'region': location, 'sku': single, 'currency': 'USD',
                'points': result['points'], 'summary': result['summary'],
            }
        else:
            response_data = {'region': location, 'currency': 'USD', 'series': series}

        return func.HttpResponse(
            json.dumps(response_data), mimetype='application/json', status_code=200
        )
    except Exception as e:
        logging.error(f'Error building price history: {e}')
        return func.HttpResponse(
            json.dumps({'error': 'Failed to retrieve price history', 'details': str(e)}),
            mimetype='application/json', status_code=500
        )


# ============================================================================
# HTTP Route: /retirements - List VM sizes announced for retirement / retired
# ============================================================================
@app.route(route="retirements", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def retirements(req: func.HttpRequest) -> func.HttpResponse:
    """
    List Azure VM sizes announced for retirement or already retired.

    Query Parameters:
    - sku: (optional) a single ARM SKU name to check. When provided, returns just
      that SKU's retirement status (retirementStatus is null when not retiring).

    With no parameters, returns the full retirement catalog with counts. Each entry's
    sizePattern is a regular expression matching the affected size names (retirement is
    published per size-series, not per individual SKU). Source: Microsoft
    azure-compute-docs retired-sizes list.
    """
    logging.info('Processing retirements request')

    sku_name = req.params.get('sku')
    if sku_name:
        info = _get_retirement_info(sku_name)
        response_data = {'sku': sku_name, **info} if info else {
            'sku': sku_name,
            'retirementStatus': None,
            'retirementDate': None,
            'migrationGuideUrl': None,
        }
        return func.HttpResponse(
            json.dumps(response_data), mimetype='application/json', status_code=200
        )

    items = [
        {
            'sizePattern': entry['pattern'],
            'retirementStatus': entry['status'],
            'retirementDate': entry['retirementDate'],
            'migrationGuideUrl': entry['migrationGuideUrl'],
        }
        for entry in VM_RETIREMENT_INFO
    ]
    announced = sum(1 for e in VM_RETIREMENT_INFO if e['status'] == 'Announced')
    retired = sum(1 for e in VM_RETIREMENT_INFO if e['status'] == 'Retired')
    response_data = {
        'total': len(items),
        'counts': {'announced': announced, 'retired': retired},
        'retirements': items,
    }
    return func.HttpResponse(
        json.dumps(response_data), mimetype='application/json', status_code=200
    )


# ============================================================================
# HTTP Route: /growth-restrictions - List capacity-limited (growth-restricted) VM sizes
# ============================================================================
@app.route(route="growth-restrictions", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def growth_restrictions(req: func.HttpRequest) -> func.HttpResponse:
    """
    List Azure VM size series subject to capacity limitations ("growth restricted").

    Effective July 2026, these previous-generation series cannot be deployed by new
    subscriptions, and existing subscriptions will not be granted additional quota.
    They are NOT retired -- they remain fully supported within already-approved quota.
    Growth restriction is therefore independent of retirement status.

    Query Parameters:
    - sku: (optional) a single ARM SKU name to check. When provided, returns just that
      SKU's growth restriction status (growthRestricted is false when unaffected).

    With no parameters, returns the full catalog with counts by category. Each entry's
    sizePattern is a regular expression matching the affected size names (capacity
    limitations are published per size-series, not per individual SKU).
    """
    logging.info('Processing growth-restrictions request')

    sku_name = req.params.get('sku')
    if sku_name:
        info = _get_growth_restriction_info(sku_name)
        response_data = {'sku': sku_name, **info} if info else {
            'sku': sku_name,
            'growthRestricted': False,
            'growthRestrictionSeries': None,
            'growthRestrictionCategory': None,
            'growthRestrictionEffectiveDate': None,
            'growthRestrictionDocUrl': GROWTH_RESTRICTION_DOC_URL,
            'recommendedTargets': [],
        }
        return func.HttpResponse(
            json.dumps(response_data), mimetype='application/json', status_code=200
        )

    items = [
        {
            'sizePattern': entry['pattern'],
            'series': entry['series'],
            'category': entry['category'],
            'effectiveDate': GROWTH_RESTRICTION_EFFECTIVE_DATE,
            'recommendedTargets': entry['recommendedTargets'],
            'documentationUrl': GROWTH_RESTRICTION_DOC_URL,
        }
        for entry in VM_GROWTH_RESTRICTION_INFO
    ]
    counts: Dict[str, int] = {}
    for entry in VM_GROWTH_RESTRICTION_INFO:
        counts[entry['category']] = counts.get(entry['category'], 0) + 1
    response_data = {
        'total': len(items),
        'effectiveDate': GROWTH_RESTRICTION_EFFECTIVE_DATE,
        'documentationUrl': GROWTH_RESTRICTION_DOC_URL,
        'countsByCategory': counts,
        'growthRestrictions': items,
    }
    return func.HttpResponse(
        json.dumps(response_data), mimetype='application/json', status_code=200
    )


# ============================================================================
# Timer Trigger: refresh_sku_cache - Daily SKU cache refresh
# ============================================================================
@app.timer_trigger(schedule="0 0 2 * * *", arg_name="timer", run_on_startup=False, use_monitor=True)
def refresh_sku_cache(timer: func.TimerRequest) -> None:
    _run_sku_refresh()


@app.timer_trigger(schedule="0 0 3,9,15,21 * * *", arg_name="timer",
                   run_on_startup=False, use_monitor=True)
def discover_regions(timer: func.TimerRequest) -> None:
    """Discover new regions every six hours and bootstrap missing regional data."""
    _run_sku_refresh(bootstrap_only=True)


@app.timer_trigger(schedule="0 30 * * * *", arg_name="timer",
                   run_on_startup=False, use_monitor=True)
def reconcile_sku_catalog(timer: func.TimerRequest) -> None:
    """Check a bounded rotating set of ready regions for newly published sizes."""
    _run_sku_refresh(reconcile_only=True)


def _sku_reconciliation_targets(catalog, region_table, table_client, subscription_id, token):
    """Advance durable oldest-attempt-first progress, including failed checks."""
    attempts = {
        row['RowKey']: row.get('lastAttempt', '')
        for row in region_table.query_entities(query_filter="PartitionKey eq 'sku-reconciliation'")
    }
    candidates = sorted(
        (r['name'] for r in catalog['regions']
         if r['lifecycle'] == 'active' and r['dataStatus'] == 'ready'),
        key=lambda name: (attempts.get(name, ''), name),
    )
    targets, errors = [], []
    for region in candidates[:SKU_RECONCILE_CHECK_LIMIT]:
        missing, error = set(), ''
        try:
            skus = get_vm_skus_for_location(subscription_id, region, token)
            names = {sku['name'] for sku in skus if not sku['name'].endswith('_Promo')}
            if not names:
                raise RuntimeError('Compute returned no non-promo VM sizes')
            cached = {
                row['RowKey'] for row in table_client.query_entities(
                    query_filter="PartitionKey eq @region", parameters={'region': region},
                    select=['RowKey'])
            }
            missing = names - cached
        except Exception as exc:
            error = f'{type(exc).__name__}: {exc}'
            errors.append(region)
            logging.exception('SKU catalog reconciliation failed for %s', region)
        # A failed check must not starve later regions, nor masquerade as success.
        region_table.upsert_entity({
            'PartitionKey': 'sku-reconciliation', 'RowKey': region,
            'lastAttempt': datetime.now(timezone.utc).isoformat(),
            'error': error[:500], 'missingSkuCount': len(missing),
        })
        logging.info(json.dumps({
            'event_type': 'sku_catalog_reconciliation', 'region': region,
            'status': 'failed' if error else 'missing' if missing else 'equal',
            'missingSkuCount': len(missing), 'missingSkuSample': sorted(missing)[:10],
            'error': error[:500],
        }))
        if missing:
            targets.append(region)
            if len(targets) >= SKU_RECONCILE_REFRESH_LIMIT:
                break
    return targets, errors


class SkuRefreshInProgressError(RuntimeError):
    pass


@contextmanager
def _sku_refresh_lease(region_table):
    """Serialize all cache writers; crash recovery expires after the host can run."""
    with open(os.path.join(os.path.dirname(__file__), 'host.json'), encoding='utf-8') as config:
        timeout = os.environ.get(
            'AzureFunctionsJobHost__functionTimeout', json.load(config)['functionTimeout'])
    match = re.fullmatch(r'(\d+):(\d+):(\d+(?:\.\d+)?)', timeout)
    if not match:
        raise RuntimeError('Refresh lease requires a bounded Functions timeout of at most one hour')
    hours, minutes, seconds = map(float, match.groups())
    if not 0 < hours * 3600 + minutes * 60 + seconds <= 3600:
        raise RuntimeError('Refresh lease requires a bounded Functions timeout of at most one hour')

    now = datetime.now(timezone.utc)
    entity = {
        'PartitionKey': 'lease', 'RowKey': 'sku-cache-writer',
        'owner': str(uuid.uuid4()),
        'expiresAt': (now + timedelta(hours=SKU_REFRESH_LEASE_HOURS)).isoformat(),
    }
    try:
        metadata = region_table.create_entity(entity)
    except ResourceExistsError:
        try:
            current = region_table.get_entity('lease', 'sku-cache-writer')
            if datetime.fromisoformat(current['expiresAt']) > now:
                raise SkuRefreshInProgressError('Another SKU cache refresh holds the writer lease')
            metadata = region_table.update_entity(
                entity, etag=current.metadata['etag'], match_condition=MatchConditions.IfNotModified)
        except (ResourceModifiedError, ResourceNotFoundError) as exc:
            raise SkuRefreshInProgressError('SKU cache writer lease changed during acquisition') from exc
    try:
        yield
    finally:
        # Never delete a replacement owner's lease, even if cleanup is delayed.
        try:
            region_table.delete_entity(
                'lease', 'sku-cache-writer', etag=metadata['etag'],
                match_condition=MatchConditions.IfNotModified)
        except (ResourceModifiedError, ResourceNotFoundError):
            logging.warning('SKU cache writer lease no longer belongs to this invocation')


def _run_sku_refresh(bootstrap_only=False, reconcile_only=False) -> None:
    """Refresh active/bootstrap caches, or reconcile bounded ready-region inventory."""
    logging.info('Starting SKU cache refresh...')
    
    # Get configuration
    storage_account_name = os.environ.get('SKU_CACHE_STORAGE_ACCOUNT')
    subscription_id = os.environ.get('AZURE_SUBSCRIPTION_ID')
    
    if not storage_account_name or not subscription_id:
        raise RuntimeError('Missing SKU_CACHE_STORAGE_ACCOUNT or AZURE_SUBSCRIPTION_ID')
    
    # Initialize Table Service with managed identity
    credential = DefaultAzureCredential()
    table_service = TableServiceClient(
        endpoint=f"https://{storage_account_name}.table.core.windows.net",
        credential=credential
    )
    table_service.create_table_if_not_exists(REGION_TABLE)
    with _sku_refresh_lease(table_service.get_table_client(REGION_TABLE)):
        _run_sku_refresh_locked(table_service, subscription_id, bootstrap_only, reconcile_only)


def _run_sku_refresh_locked(table_service, subscription_id, bootstrap_only, reconcile_only):
    # Create table if not exists
    table_name = "vmskus"
    try:
        table_service.create_table_if_not_exists(table_name)
        logging.info(f"Table '{table_name}' is ready")
    except Exception as e:
        logging.error(f"Failed to create table: {e}")
        raise
    
    table_client = table_service.get_table_client(table_name)

    # Price-history table (I-G) — created in-code, no infra change
    history_client = None
    try:
        table_service.create_table_if_not_exists(HISTORY_TABLE)
        history_client = table_service.get_table_client(HISTORY_TABLE)
        logging.info(f"Table '{HISTORY_TABLE}' is ready")
    except Exception as e:
        logging.error(f"Failed to create price-history table (continuing without history): {e}")
    
    # Get access token for Azure Management API
    try:
        token = get_access_token()
    except Exception as e:
        logging.error(f"Failed to get access token: {e}")
        raise

    table_service.create_table_if_not_exists(REGION_TABLE)
    region_table = table_service.get_table_client(REGION_TABLE)
    discovery_error = None
    reconciliation_errors = []
    if reconcile_only:
        catalog = read_catalog(region_table)
        regions, reconciliation_errors = _sku_reconciliation_targets(
            catalog, region_table, table_client, subscription_id, token)
    else:
        try:
            catalog = sync_catalog(region_table, subscription_id, token)
        except Exception as exc:
            discovery_error = exc
            catalog = read_catalog(region_table)
            logging.error('Refreshing known regions despite failed discovery: %s', exc)
        regions = refresh_targets(catalog, bootstrap_only)
    logging.info(json.dumps({
        'event_type': 'sku_reconciliation_selection' if reconcile_only else 'region_discovery',
        'count': catalog['count'],
        'discoveredAt': catalog['discoveredAt'],
        'refreshTargets': len(regions), 'bootstrapOnly': bootstrap_only,
        'reconcileOnly': reconcile_only, 'reconciliationErrors': reconciliation_errors,
        'discoveryError': catalog['discoveryError'],
        'notSeen': [r['name'] for r in catalog['regions'] if r.get('notSeen')],
    }))
    if not regions:
        if reconciliation_errors:
            raise RuntimeError(f"SKU catalog reconciliation failed: {', '.join(reconciliation_errors)}")
        if discovery_error:
            raise RuntimeError('Public region discovery failed') from discovery_error
        return
    
    total_updated = 0
    total_errors = 0
    all_region_coverage = []
    # P2.1 — per-region outcomes so a partial failure is visible instead of silent (issue #21)
    run_started = time.time()
    region_outcomes: Dict[str, Dict] = {}

    # Fetch network bandwidth data once before parallel region processing
    network_bw = fetch_network_bandwidth()
    # Merge static fallback values for previous-gen SKUs not in azure-compute-docs
    for sku_name, bw in PREVIOUS_GEN_BANDWIDTH.items():
        network_bw.setdefault(sku_name, bw)

    # Seed CPU performance reference table
    seed_cpu_performance_table(table_service)
    seed_gpu_performance_table(table_service)

    def process_region(region):
        logging.info(f"Processing region: {region}")
        started = time.time()
        try:
            count, coverage = refresh_region(region, subscription_id, token, table_client, network_bw, history_client)
            if coverage.get('skusFailedToPersist', 0) or coverage.get('skusFailedToProcess', 0):
                raise RuntimeError(f'Incomplete SKU persistence for {region}')
            record_refresh(region_table, region, coverage=coverage)
        except Exception as exc:
            record_refresh(region_table, region, error=exc)
            _record_region_outcome(region_outcomes, region, 'failed', time.time() - started, 0, None)
            raise
        elapsed = time.time() - started
        logging.info(f"Updated {count} SKUs for region {region} in {elapsed:.1f}s")
        _record_region_outcome(region_outcomes, region, 'ok', elapsed, count, coverage)
        return count, region, coverage

    with ThreadPoolExecutor(max_workers=5) as executor:
        future_to_region = {executor.submit(process_region, r): r for r in regions}
        for future in as_completed(future_to_region):
            region = future_to_region[future]
            try:
                count, reg, coverage = future.result()
                total_updated += count
                if coverage:
                    all_region_coverage.append(coverage)
            except Exception as e:
                logging.error(f"Error processing region {region}: {e}")
                total_errors += 1
                if region in region_outcomes:
                    region_outcomes[region]['error'] = str(e)[:300]

    # Delayed retry: re-process regions that got 0 pricing (likely transient API failure)
    # or that raised outright. A raised region appends no coverage row, so before this
    # it fell straight through the retry and silently kept stale prices (issue #21) --
    # exactly what happened to westus2 on 2026-08-17/08-21 and eastus on 2026-08-19.
    unpriced_regions = [
        c['region'] for c in all_region_coverage
        if c.get('paygLinux', 0) == 0 and c.get('totalSkus', 0) > 0
    ]
    raised_regions = [
        r for r, o in region_outcomes.items() if o.get('status') != 'ok'
    ]
    failed_regions = sorted(set(unpriced_regions) | set(raised_regions))
    if failed_regions:
        logging.warning(f"Retrying {len(failed_regions)} degraded regions after 30s delay: {failed_regions}")
        time.sleep(30)
        for cov in list(all_region_coverage):
            if cov['region'] in failed_regions:
                all_region_coverage.remove(cov)
        with ThreadPoolExecutor(max_workers=3) as executor:
            future_to_region = {executor.submit(process_region, r): r for r in failed_regions}
            for future in as_completed(future_to_region):
                region = future_to_region[future]
                try:
                    count, reg, coverage = future.result()
                    total_updated += count
                    if coverage:
                        all_region_coverage.append(coverage)
                    logging.info(f"Retry succeeded for {region}: {coverage.get('paygLinux', 0)} SKUs with pricing")
                except Exception as e:
                    logging.error(f"Retry failed for region {region}: {e}")
                    total_errors += 1
                    if region in region_outcomes:
                        region_outcomes[region]['error'] = str(e)[:300]

    logging.info(f"SKU cache refresh processing finished. Updated: {total_updated}, Errors: {total_errors}")

    # Prune price-history rows beyond the retention window (I-G)
    if history_client is not None and not reconcile_only:
        try:
            prune_price_history(history_client)
        except Exception as e:
            logging.warning(f"Price-history prune failed: {e}")

    # Emit coverage telemetry for workbook visualization
    _emit_coverage_telemetry(all_region_coverage)

    # P2.1 — emit per-region outcomes and a run summary, then surface partial failure.
    # Previously this function returned success unconditionally, so a region that
    # silently produced no pricing left stale data behind with a green checkmark
    # (issue #21). Now the run fails loudly when any region did not land.
    run_elapsed = time.time() - run_started
    _emit_refresh_run_telemetry(region_outcomes, regions, run_elapsed, total_updated, total_errors,
                                bootstrap_only=bootstrap_only, discovery_error=discovery_error,
                                reconcile_only=reconcile_only,
                                reconciliation_errors=reconciliation_errors)

    degraded = sorted(
        r for r, o in region_outcomes.items()
        if o.get('status') != 'ok'
        or o.get('totalSkus', 0) == 0
        or (o.get('pricedSkus', 0) == 0 and o.get('totalSkus', 0) > 0)
    )
    missing = sorted(set(regions) - set(region_outcomes))
    problem_regions = sorted(set(degraded) | set(missing))

    if problem_regions or discovery_error or reconciliation_errors:
        raise RuntimeError(
            f"SKU cache refresh completed with {len(problem_regions)} of {len(regions)} "
            f"region(s) not refreshed: {', '.join(problem_regions)}. "
            f"Updated {total_updated} SKUs in {run_elapsed:.0f}s. "
            f"Discovery error: {discovery_error or 'none'}."
            f" SKU reconciliation failures: {', '.join(reconciliation_errors) or 'none'}."
        )
    if not bootstrap_only:
        logging.info(f"SKU cache refresh completed. Updated: {total_updated}, Errors: {total_errors}")


# ============================================================================
# HTTP Route: /refresh-region - Manual cache refresh for a region
# NOTE: The route intentionally does NOT start with "admin/". The Azure
# Functions host reserves the "admin" route prefix for its built-in
# management API and silently refuses to register HTTP functions under it
# (the function shows in ARM metadata but returns 404 at runtime).
# ============================================================================
@app.route(route="refresh-region", methods=["POST"], auth_level=func.AuthLevel.FUNCTION)
def admin_refresh_region(req: func.HttpRequest) -> func.HttpResponse:
    """
    Manually trigger a cache refresh for a specific region.
    Useful for correcting stale pricing data without waiting for the daily timer.
    
    Query Parameters:
    - region: Azure region name (e.g., 'eastus')
    """
    logging.info('Processing manual cache refresh request')
    
    region = normalize_location(req.params.get('region'))
    if not region:
        return func.HttpResponse(
            json.dumps({'error': 'region parameter is required'}),
            mimetype='application/json',
            status_code=400
        )
    
    storage_account_name = os.environ.get('SKU_CACHE_STORAGE_ACCOUNT')
    subscription_id = os.environ.get('AZURE_SUBSCRIPTION_ID')
    
    if not storage_account_name or not subscription_id:
        return func.HttpResponse(
            json.dumps({'error': 'Missing required environment variables'}),
            mimetype='application/json',
            status_code=500
        )
    
    try:
        credential = DefaultAzureCredential()
        table_service = TableServiceClient(
            endpoint=f"https://{storage_account_name}.table.core.windows.net",
            credential=credential
        )
        table_service.create_table_if_not_exists("vmskus")
        table_client = table_service.get_table_client("vmskus")

        history_client = None
        try:
            table_service.create_table_if_not_exists(HISTORY_TABLE)
            history_client = table_service.get_table_client(HISTORY_TABLE)
        except Exception as e:
            logging.warning(f"Price-history table unavailable for manual refresh: {e}")

        table_service.create_table_if_not_exists(REGION_TABLE)
        region_table = table_service.get_table_client(REGION_TABLE)
        with _sku_refresh_lease(region_table):
            token = get_access_token()
            count, coverage = refresh_region(
                region, subscription_id, token, table_client, history_client=history_client)
            if coverage.get('skusFailedToPersist', 0):
                raise RuntimeError(f'Incomplete SKU persistence for {region}')
            record_refresh(region_table, region, coverage=coverage)
        
        return func.HttpResponse(
            json.dumps({'region': region, 'skusUpdated': count, 'status': 'success', 'coverage': coverage}),
            mimetype='application/json',
            status_code=200
        )
    except SkuRefreshInProgressError as exc:
        return func.HttpResponse(
            json.dumps({'error': str(exc), 'region': region}),
            mimetype='application/json', status_code=409)
    except Exception as e:
        logging.error(f'Error refreshing region {region}: {e}')
        return func.HttpResponse(
            json.dumps({'error': str(e), 'region': region}),
            mimetype='application/json',
            status_code=500
        )


# ============================================================================
# Helper Functions (shared across all functions)
# ============================================================================

def _derive_trusted_launch(capabilities: Dict) -> bool:
    """Trusted Launch is supported when the SKU offers a Gen2 image and it is
    not explicitly disabled. ARM exposes this via HyperVGenerations (must include
    'V2') and an optional 'TrustedLaunchDisabled' capability."""
    hyperv = capabilities.get('HyperVGenerations', '') or ''
    disabled = str(capabilities.get('TrustedLaunchDisabled', 'False')).lower() == 'true'
    return ('V2' in hyperv) and not disabled


def _positive_capacity(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def capacity_requirements_for(capabilities: Dict) -> Dict:
    reasons = [
        {'code': 'source_unknown', 'resource': key,
         'message': f'Source {key} is missing or invalid; retry after catalog refresh or choose another source.'}
        for key in ('vCPUs', 'memoryGB') if not _positive_capacity(capabilities.get(key))
    ]
    return {
        'schemaVersion': 1,
        'state': 'unassessed' if reasons else 'assessed',
        'vCPUs': capabilities.get('vCPUs') if _positive_capacity(capabilities.get('vCPUs')) else None,
        'memoryGB': capabilities.get('memoryGB') if _positive_capacity(capabilities.get('memoryGB')) else None,
        'reasons': reasons,
    }


def assess_capacity(requirements: Dict, candidate: Dict) -> Dict:
    """Assess normalized facts only; neither scores nor missing values imply fit."""
    if requirements['state'] != 'assessed':
        return {'state': 'unassessed', 'reasons': requirements['reasons']}
    reasons = []
    for key in ('vCPUs', 'memoryGB'):
        value, minimum = candidate.get(key), requirements[key]
        if not _positive_capacity(value):
            reasons.append({'code': 'unknown', 'resource': key})
        elif value < minimum:
            deficit = minimum - value
            reasons.append({'code': 'below_minimum', 'resource': key,
                            'required': minimum, 'actual': value,
                            'deficit': deficit, 'deficitPercent': deficit / minimum * 100})
    state = ('below_minimums' if any(r['code'] == 'below_minimum' for r in reasons)
             else 'unassessed' if reasons else 'meets_minimums')
    return {'state': state, 'reasons': reasons}


def partition_capacity_results(ranked: List[Dict], counts: Dict,
                               max_results=None, include_downsizing=False) -> tuple:
    """Partition an already ranked full pool without changing ordering or tie-breaks."""
    groups = {state: [] for state in counts}
    for row in ranked:
        groups[row['capacityAssessment']['state']].append(row)
    summary = {}
    for state, rows in groups.items():
        passing = len(rows)
        if type(max_results) is int and max_results > 0:
            groups[state] = rows[:max_results]
        if state == 'unassessed' or (state == 'below_minimums' and not include_downsizing):
            groups[state] = []
        summary[state] = {'assessedCandidates': counts[state],
                          'passingSimilarity': passing, 'returned': len(groups[state])}
    return groups['meets_minimums'], groups['below_minimums'], summary


def _normalize_capacity(value, name: str, *, wire=False):
    # ARM capabilities are strings; cached normalized facts must already be numeric.
    if wire and isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            pass
    if not _positive_capacity(value):
        logging.warning('Invalid or missing capacity fact %s: %r', name, value)
        return 0
    return value


def _effective_vcpus(capabilities: Dict) -> int:
    """Return the number of vCPUs a size actually exposes to the guest OS.

    Azure publishes two capabilities: ``vCPUs`` is the physical core count of the
    underlying parent size, while ``vCPUsAvailable`` is the number actually usable.
    For the 246 constrained-vCPU sizes (``Standard_E16-4s_v5``, ``Standard_HB368-48rs_v5``)
    these differ -- the whole point of a constrained size is fewer usable cores with the
    parent's memory and I/O, so software licensed per-core costs less. Reading ``vCPUs``
    reports the parent's count and makes a constrained size look identical to its parent.

    ``vCPUsAvailable`` is published for every size and equals ``vCPUs`` for
    non-constrained sizes, so it is the correct value to use unconditionally.
    """
    key = 'vCPUsAvailable' if 'vCPUsAvailable' in capabilities else 'vCPUs'
    return _normalize_capacity(capabilities.get(key), key, wire=True)


def _temp_disk_size(capabilities: Dict, names: tuple) -> Optional[float]:
    values = {name.lower(): value for name, value in capabilities.items()}
    for name in names:
        if name.lower() not in values:
            continue
        raw = values[name.lower()]
        if raw is None or raw == '':
            return None
        try:
            size = float(raw)
        except (TypeError, ValueError):
            size = float('nan')
        if not math.isfinite(size) or size < 0:
            logging.warning('Invalid temporary-disk capability %s: %r', name, raw)
            return None
        return size
    return None


def _has_temp_disk(capabilities: Dict) -> Optional[bool]:
    """Use Compute's resource volume and optional local NVMe capacity."""
    resource_disk_mb = _temp_disk_size(
        capabilities, ('MaxResourceVolumeMB', 'ResourceDiskSizeInMB'))
    nvme_mib = _temp_disk_size(capabilities, ('NvmeDiskSizeInMiB',))
    if (resource_disk_mb or 0) > 0 or (nvme_mib or 0) > 0:
        return True
    # NVMe is optional on older sizes. An explicit zero resource volume with
    # no NVMe capacity field is authoritative; a malformed field is not.
    nvme_keys = [key for key in capabilities if key.lower() == 'nvmedisksizeinmib']
    if resource_disk_mb == 0 and (not nvme_keys or nvme_mib == 0):
        return False
    return None


def _cached_temp_disk_presence(entity: Dict) -> Optional[bool]:
    # The marker overrides stale booleans left by Table Storage merge upserts.
    if entity.get('hasTempDiskKnown') is False:
        return None
    value = entity.get('hasTempDisk')
    if isinstance(value, bool):
        return value
    return True if entity.get('nvme') is True else None


def extract_capabilities(sku: Dict) -> Dict:
    """Extract capabilities from a SKU"""
    capabilities = {}
    if 'capabilities' in sku:
        for cap in sku['capabilities']:
            capabilities[cap['name']] = cap['value']

    result = {
        'vCPUs': _effective_vcpus(capabilities),
        'memoryGB': _normalize_capacity(capabilities.get('MemoryGB'), 'memoryGB', wire=True),
        'maxDataDiskCount': int(capabilities.get('MaxDataDiskCount', 0)),
        'maxNics': int(capabilities.get('MaxNetworkInterfaces', 0)),
        'premiumIO': capabilities.get('PremiumIO') == 'True',
        'ephemeralOSDisk': capabilities.get('EphemeralOSDiskSupported') == 'True',
        'acceleratedNetworking': capabilities.get('AcceleratedNetworkingEnabled') == 'True',
        'encryptionAtHost': capabilities.get('EncryptionAtHostSupported') == 'True',
        'gpuCount': int(capabilities.get('GPUs', 0)),
        'gpuType': capabilities.get('GPUName') or capabilities.get('GPUType'),
        'nvme': (_temp_disk_size(capabilities, ('NvmeDiskSizeInMiB',)) or 0) > 0,
        'hasTempDisk': _has_temp_disk(capabilities),
        'uncachedDiskIOPS': int(capabilities.get('UncachedDiskIOPS', 0)),
        'uncachedDiskBytesPerSecond': int(capabilities.get('UncachedDiskBytesPerSecond', 0)),
        'maxWriteAcceleratorDisks': int(capabilities.get('MaxWriteAcceleratorDisksAllowed', 0)),
        'osVhdSizeMB': int(capabilities.get('OSVhdSizeMB', 0)),
        'hyperVGenerations': capabilities.get('HyperVGenerations', ''),
        # Richer spec fields (I-D)
        'acu': int(capabilities.get('ACUs', 0)),
        'vCPUsPerCore': int(capabilities.get('vCPUsPerCore', 0)),
        'diskControllerTypes': capabilities.get('DiskControllerTypes', '') or '',
        'rdmaEnabled': capabilities.get('RdmaEnabled') == 'True',
        'confidentialComputingType': capabilities.get('ConfidentialComputingType', '') or '',
        'trustedLaunch': _derive_trusted_launch(capabilities)
    }
    if 'cachedCapacity' in sku:
        for key in ('vCPUs', 'memoryGB'):
            result[key] = _normalize_capacity(sku['cachedCapacity'].get(key), key)
    _enrich_gpu_perf(result, sku.get('name', ''), result['gpuCount'])
    return result


def _asymmetric_score(target_val: float, candidate_val: float, overshoot_factor: float = 1.0) -> float:
    """Score one numeric capability dimension on a 0-100 scale.

    Shortfall (candidate below target) is always penalized at full rate.
    Overshoot (candidate at or above target) is penalized at ``overshoot_factor``
    of the full rate, so ``overshoot_factor=0.0`` means meeting-or-exceeding the
    target is not penalized at all (more of a resource is never "worse").
    ``overshoot_factor=1.0`` reproduces the original symmetric scoring.
    """
    if target_val <= 0:
        return 100.0
    diff = candidate_val - target_val
    if diff >= 0:
        penalty = (diff / target_val) * overshoot_factor
    else:
        penalty = (-diff) / target_val
    return max(0.0, 100.0 - penalty * 100.0)


def calculate_similarity(target: Dict, candidate: Dict, weights: Dict) -> float:
    """Calculate similarity score between two SKUs"""
    total_score = 0.0
    total_weight = 0.0

    # CPU comparison
    if target['vCPUs'] > 0:
        cpu_diff = abs(target['vCPUs'] - candidate['vCPUs']) / target['vCPUs']
        cpu_score = max(0, 100 - (cpu_diff * 100))
        total_score += cpu_score * weights['weightCPU']
        total_weight += weights['weightCPU']

    # Memory comparison
    if target['memoryGB'] > 0:
        mem_diff = abs(target['memoryGB'] - candidate['memoryGB']) / target['memoryGB']
        mem_score = max(0, 100 - (mem_diff * 100))
        total_score += mem_score * weights['weightMemory']
        total_weight += weights['weightMemory']

    # GPU comparison
    if target['gpuCount'] > 0 or candidate['gpuCount'] > 0:
        target_profile = target.get('gpuPerfProfile')
        target_gpu_score = _gpu_score_for_profile(target, target_profile)
        candidate_gpu_score = _gpu_score_for_profile(candidate, target_profile)
        if target['gpuCount'] > 0 and target_gpu_score and candidate_gpu_score is not None:
            gpu_match = _asymmetric_score(
                float(target_gpu_score),
                float(candidate_gpu_score),
                overshoot_factor=0.0
            )
        else:
            # Preserve the legacy count comparison for unknown accelerators and
            # for candidate-only GPUs on a non-GPU target.
            gpu_match = 100 if target['gpuCount'] == candidate['gpuCount'] else 0
        total_score += gpu_match * weights['weightGPU']
        total_weight += weights['weightGPU']

    # Storage comparison — a candidate that meets or exceeds the target's IOPS is
    # not "worse", so overshoot is not penalized (overshoot_factor=0.0).
    if target['uncachedDiskIOPS'] > 0:
        iops_score = _asymmetric_score(target['uncachedDiskIOPS'], candidate['uncachedDiskIOPS'], overshoot_factor=0.0)
        total_score += iops_score * weights['weightStorage']
        total_weight += weights['weightStorage']

    # Network comparison — prefer bandwidth (Mbps) when available, fall back to NIC
    # count. Exceeding the target's bandwidth/NICs is not penalized (overshoot_factor=0.0).
    target_bw = target.get('networkBandwidthMbps')
    candidate_bw = candidate.get('networkBandwidthMbps')
    if target_bw and target_bw > 0 and candidate_bw is not None:
        network_score = _asymmetric_score(target_bw, candidate_bw, overshoot_factor=0.0)
        total_score += network_score * weights['weightNetwork']
        total_weight += weights['weightNetwork']
    elif target['maxNics'] > 0:
        nic_score = _asymmetric_score(target['maxNics'], candidate['maxNics'], overshoot_factor=0.0)
        total_score += nic_score * weights['weightNetwork']
        total_weight += weights['weightNetwork']

    # Features comparison — only penalize for features the target has that the
    # candidate lacks; extra capabilities on the candidate are not "worse".
    features = ['premiumIO', 'acceleratedNetworking', 'encryptionAtHost', 'ephemeralOSDisk']
    target_features = [f for f in features if target[f]]
    if target_features:
        feature_matches = sum(1 for f in target_features if candidate[f])
        feature_score = (feature_matches / len(target_features)) * 100
    else:
        feature_score = 100
    total_score += feature_score * weights['weightFeatures']
    total_weight += weights['weightFeatures']

    return total_score / total_weight if total_weight > 0 else 0


# ---------------------------------------------------------------------------
# Generation-aware recommendation scoring
#
# ``similarityScore`` answers "how close are the specs?" and is deliberately
# left unchanged for backward compatibility. ``recommendationScore`` answers
# the question users actually ask -- "what should I move to?" -- by blending
# spec similarity with how modern the size is and how closely it matches the
# source workload family.
#
# Reference: https://learn.microsoft.com/azure/virtual-machines/migration/sizes/sizes-v6-v7-migration-overview
# ---------------------------------------------------------------------------

# Absolute floor for each generation. Acts as a lower bound only -- the
# family-relative score below is what normally drives the value.
GENERATION_TIER = {7: 100, 6: 92, 5: 78, 4: 55, 3: 35, 2: 20, 1: 10}

# Points deducted per generation behind the newest generation the family
# actually ships in the requested region. A "family-current" size therefore
# scores ~100 even when that family has never shipped a v6/v7.
GENERATION_DECAY_PER_STEP = 22

# CPU performance score bands used when a size carries no version at all and
# its family has no versioned members to compare against.
_CPU_PERF_MODERNIZATION_BANDS = ((130, 100), (118, 92), (100, 78), (90, 55))

# Workload class per family letter. Drives family affinity so a storage-
# optimized source is not handed a memory-optimized replacement.
_FAMILY_WORKLOAD_CLASS = {
    'A': 'gp', 'D': 'gp',
    'B': 'burst',
    'F': 'compute', 'FX': 'compute',
    'E': 'mem', 'M': 'mem', 'G': 'mem',
    'L': 'storage',
    'DC': 'conf', 'EC': 'conf',
    'NC': 'gpu', 'ND': 'gpu', 'NV': 'gpu', 'NG': 'gpu', 'NP': 'gpu',
    'HB': 'hpc', 'HC': 'hpc', 'HX': 'hpc', 'H': 'hpc',
}

# Workload classes that are reasonable neighbours when no same-class option
# exists. Anything outside these pairs is treated as a genuine workload change.
_ADJACENT_WORKLOAD_CLASSES = frozenset({
    frozenset({'gp', 'compute'}),
    frozenset({'gp', 'mem'}),
    frozenset({'gp', 'storage'}),
    frozenset({'mem', 'storage'}),
})

# Blend weights per priority mode: (similarity, modernization, familyAffinity).
RECOMMENDATION_MODE_WEIGHTS = {
    'balanced': (0.55, 0.20, 0.25),
    'cost': (0.50, 0.15, 0.25),
}

# Maximum bonus (in points) awarded in cost mode for the cheapest candidate.
COST_MODE_SAVING_BONUS = 10.0

# Deduction applied when a candidate is an older generation than the source.
OLDER_GENERATION_PENALTY = 8.0


def _parse_sku_identity(sku_name: str) -> Dict:
    """Break a SKU name into the family, modifiers and generation used for ranking.

    Reuses the same normalization as :func:`_get_series_prefix` (constrained-vCPU
    prefixes and accelerator segments are stripped) so both agree on what the
    family is. Sizes with no explicit ``_v<n>`` are treated as generation 1,
    which is what they are: ``Standard_M32ls`` is the original M-series, and
    ``Standard_B2s`` the original B-series.
    """
    name = sku_name.replace('Standard_', '').replace('Basic_', '')
    name = re.sub(r'^([A-Z]+)\d+-\d+', lambda m: m.group(1), name)
    name = re.sub(r'(?:_(?![Vv]\d+$)[A-Za-z0-9]+)+(?=_[Vv]\d+$)', '', name)

    match = re.match(r'^([A-Z]+)[0-9]*([a-z]*)(?:_[Vv](\d+))?', name)
    if not match:
        return {'family': None, 'modifiers': '', 'version': 1, 'versioned': False, 'class': 'gp'}

    family = match.group(1).upper()
    modifiers = match.group(2) or ''
    version_raw = match.group(3)

    workload_class = _FAMILY_WORKLOAD_CLASS.get(family)
    if workload_class is None:
        # Two-letter families (DC, EC, NC...) are matched above; fall back to the
        # leading letter for anything unrecognized so new families still rank.
        workload_class = _FAMILY_WORKLOAD_CLASS.get(family[:1], 'gp')

    return {
        'family': family,
        'modifiers': modifiers,
        'version': int(version_raw) if version_raw else 1,
        'versioned': version_raw is not None,
        'class': workload_class,
    }


def _supported_boot_generations(capabilities: Dict) -> List[int]:
    """Read Hyper-V boot support independently of the SKU's hardware version."""
    tokens = {token.strip().upper() for token in
              (capabilities.get('hyperVGenerations') or '').split(',')}
    return [generation for generation in (1, 2) if f'V{generation}' in tokens]


_TRUSTED_LAUNCH_UPGRADE_URL = 'https://learn.microsoft.com/en-us/azure/virtual-machines/trusted-launch-existing-vm-gen-1'
_SIZE_MIGRATION_URL = 'https://learn.microsoft.com/en-us/azure/virtual-machines/migration/sizes/sizes-v6-v7-migration-overview'
_GEN1_UPGRADE_CHECKLIST = [
    'This is not an ordinary resize. A Microsoft-supported Gen1 to Gen2 upgrade through Trusted Launch may be available; eligibility is not assessed from SKU data.',
    'Verify the supported size family, OS version and image origin, Trusted Launch capability, and unsupported features. Gen2 support alone does not establish eligibility.',
    'Validate GPT and EFI boot-disk readiness. Windows has a documented MBR2GPT validation/conversion route; supported Linux Marketplace images may already be ready. Do not proceed if validation fails.',
    'Review OS exclusions and remediation: Windows Server 2016 needs an OS upgrade; Debian, Azure Linux and other Linux images may require the documented additional-support registration.',
    'Assess Secure Boot compatibility, especially custom unsigned kernels or drivers.',
    'If Azure Backup is enabled, use Enhanced policy; migrate Standard policy protection first.',
    'If Azure Site Recovery is enabled, plan disabling protection before upgrade and reconfiguring it afterward.',
    'For encrypted Windows OS volumes, follow the documented disable/re-enable procedure. Review Windows system-volume sizing before conversion.',
    'Test on a non-production VM, take a full backup or restore point, plan deallocation/downtime, and validate boot, drivers, applications and protection afterward.',
    'There is no in-place rollback to Gen1. Recovery requires the pre-upgrade backup or restore point.',
    'The documented upgrade requires enabling Trusted Launch and does not change CPU architecture. If prerequisites cannot be met, plan a supported migration/rebuild.',
]


def _generation_path(capabilities: Dict, source: Optional[int], preference: Optional[int]) -> Dict:
    supported = _supported_boot_generations(capabilities)
    preference_support = ('not_requested' if preference is None else
                          'unknown' if not supported else
                          'supported' if preference in supported else 'unsupported')
    destination = None
    if source is not None and supported:
        if preference in supported:
            destination = preference
        elif source in supported:
            destination = source
        elif len(supported) == 1:
            destination = supported[0]
    status = ('unassessed' if destination is None else
              'same_generation' if destination == source else 'generation_change')
    return {
        'sourceGeneration': source,
        'preferredTargetGeneration': preference,
        'supportedCandidateGenerations': supported,
        'destinationGeneration': destination,
        'preferenceSupport': preference_support,
        'pathStatus': status,
    }


def _migration_assessment(readiness: Dict, capabilities: Dict,
                          source: Optional[int], preference: Optional[int]) -> Dict:
    assessment = _generation_path(capabilities, source, preference)
    destination = assessment['destinationGeneration']
    checklist = ['Verify image, security type, size availability, disk/network drivers and workload compatibility before resizing. Same-generation support alone does not prove a resize is available.']
    urls = [_SIZE_MIGRATION_URL]
    if assessment['pathStatus'] == 'unassessed':
        label, effort = 'Generation path unassessed', 'Cannot assess effort'
        reasons = ['Select the existing VM\'s Source Gen to assess its migration path.' if source is None
                   else 'Candidate boot-generation metadata is missing; verify compatibility.']
    elif destination == source:
        label, effort = f'Gen{source} -> Gen{destination}: same-generation path available', 'Resize assessment'
        reasons = ['No boot-generation conversion is indicated by the SKU metadata; actual VM readiness still needs validation.']
    elif source == 1:
        label, effort = 'Gen1 -> Gen2: generation migration', 'Upgrade or rebuild planning'
        reasons = ['Not an ordinary resize. A conditional Trusted Launch upgrade may be available; otherwise plan a supported migration/rebuild.']
        checklist = list(_GEN1_UPGRADE_CHECKLIST)
        urls.insert(0, _TRUSTED_LAUNCH_UPGRADE_URL)
    else:
        label, effort = 'Gen2 -> Gen1: generation migration', 'Rebuild/migration planning'
        reasons = ['Not an ordinary resize. Do not assume a supported in-place downgrade; plan a suitable Gen1 VM/image and workload migration.']
        checklist += ['Validate the Gen1 image/application requirements and a backup, downtime and recovery plan. The Gen1 to Trusted Launch upgrade guidance is not an in-place downgrade procedure.']
    if assessment['preferenceSupport'] == 'unsupported':
        reasons.insert(0, f'Preferred Gen{preference} unsupported by this candidate. Any assessed path is an alternate path, not the requested target.')
    if readiness.get('architectureChange'):
        reasons.append('CPU architecture changes: create a suitable new VM/image and validate or replace application binaries. A Trusted Launch upgrade does not change architecture.')
        if assessment['pathStatus'] != 'unassessed':
            effort = 'New VM/image planning'
    if readiness.get('usesManaNetworking'):
        reasons.append('Assess MANA network-driver readiness; older images may need updated drivers.')
    if readiness.get('tempDiskMismatch'):
        reasons.append('Local temporary disk is lost. Review scratch data, pagefile/swap and application paths; plan suitable storage.')
    assessment.update({
        'label': label, 'effort': effort, 'reasons': reasons,
        'checklist': checklist, 'guidanceUrls': urls,
        'eligibilityAssessed': False,
    })
    return assessment


def _boot_generation_context(capabilities: Dict, source: str, target: str) -> Dict:
    supported = _supported_boot_generations(capabilities)
    source_generation = {'gen1': 1, 'gen2': 2}.get(source)
    if source_generation is not None and supported and source_generation not in supported:
        raise ValueError(f'The source SKU does not support Hyper-V Gen{source_generation}')
    if source == 'auto' and len(supported) == 1:
        source_generation = supported[0]
    target_generation = (source_generation if target == 'same' else
                         {'gen1': 1, 'gen2': 2}.get(target))
    warning = None
    if source_generation is None:
        warning = ('Select the existing VM\'s Source Gen (Gen1 or Gen2). '
                   'A SKU supporting both generations, or with missing metadata, '
                   'cannot identify the VM\'s boot generation. Same-generation preference '
                   'is not applied until the source generation is known.')
    return {
        'sourceGeneration': source_generation,
        'targetGeneration': target_generation,
        'supportedSourceGenerations': supported,
        'sourceSelectionRequired': source_generation is None,
        'crossGenerationRequested': source_generation is not None and
                                    target_generation is not None and source_generation != target_generation,
        'warning': warning,
    }


def build_family_generation_map(all_skus: List[Dict]) -> Dict[str, int]:
    """Map each VM family to the newest generation available in this region.

    Computed from the region's own catalog, so a family whose v4 has not landed
    in the region is correctly treated as topping out at v3 there.
    """
    newest: Dict[str, int] = {}
    for sku in all_skus:
        identity = _parse_sku_identity(sku.get('name', ''))
        family = identity['family']
        if not family:
            continue
        if identity['version'] > newest.get(family, 0):
            newest[family] = identity['version']
    return newest


def _modernization_score(identity: Dict, family_generations: Dict[str, int],
                         cpu_perf_score: Optional[float] = None) -> float:
    """Score how modern a size is, relative to the newest generation of its own family.

    An absolute "v7 is best" scale permanently punishes families that have never
    shipped a v7 -- L-series tops out at v4 and B-series at v2 -- which pushes
    unrelated cross-family sizes to the top. Scoring relative to the family's own
    newest generation keeps a family-current size competitive.
    """
    family = identity.get('family')
    version = identity.get('version', 1)
    versioned = bool(identity.get('versioned', False))
    newest = family_generations.get(family, version) if family else version

    relative = 100.0 - max(0, newest - version) * GENERATION_DECAY_PER_STEP
    absolute = float(GENERATION_TIER.get(version, 10))
    score = max(absolute, relative)

    # Unversioned size in a family with no versioned members at all: nothing to
    # compare against, so fall back to measured CPU performance.
    if not versioned and newest <= 1 and cpu_perf_score is not None:
        for threshold, banded in _CPU_PERF_MODERNIZATION_BANDS:
            if cpu_perf_score >= threshold:
                return float(banded)
        return 35.0

    return max(0.0, min(100.0, score))


def _family_affinity(target_identity: Dict, candidate_identity: Dict) -> float:
    """Score how well a candidate matches the source's workload family."""
    if target_identity['family'] and target_identity['family'] == candidate_identity['family']:
        return 100.0

    target_class = target_identity['class']
    candidate_class = candidate_identity['class']

    if target_class == candidate_class:
        return 75.0

    # A GPU size is never a drop-in for a non-GPU workload, and vice versa.
    if 'gpu' in (target_class, candidate_class):
        return 0.0

    # Specialized classes carry real constraints (interconnect, attestation,
    # credit-based CPU), so they rank low unless the source is the same class.
    if candidate_class == 'hpc':
        return 15.0
    if candidate_class == 'conf':
        return 20.0
    if candidate_class == 'burst':
        return 25.0

    if frozenset({target_class, candidate_class}) in _ADJACENT_WORKLOAD_CLASSES:
        return 55.0

    return 40.0


def _migration_readiness(sku_name: str, capabilities: Dict, identity: Dict,
                         target_identity: Dict, architecture: str,
                         target_architecture: str,
                         source_has_temp_disk: Optional[bool] = None,
                         candidate_has_temp_disk: Optional[bool] = None,
                         source_generation: Optional[int] = None,
                         target_generation: Optional[int] = None) -> Dict:
    """Platform-change flags a user must plan for when moving to this size.

    Mirrors the platform changes called out in the v6/v7 migration guidance.
    """
    supported = _supported_boot_generations(capabilities)
    supports_gen2 = 2 in supported
    gen1_only = supported == [1]
    path = _generation_path(capabilities, source_generation, target_generation)

    return {
        'requiresGen2': supported == [2],
        'supportsGen2': supports_gen2,
        'gen1Only': gen1_only,
        'bootGenerationChange': path['pathStatus'] == 'generation_change',
        'bootGenerationUnknown': not bool(supported),
        # Our stored flag is NvmeDiskSizeInMiB > 0 -- that is the *local temp*
        # NVMe disk (the 'd' suffix), not the remote-disk NVMe interface. Named
        # accordingly so the badge does not overstate what we actually know.
        'hasLocalNvmeTempDisk': bool(capabilities.get('nvme')),
        'hasTempDisk': candidate_has_temp_disk,
        'tempDiskMismatch': source_has_temp_disk is True and candidate_has_temp_disk is False,
        # v6 and newer use the Microsoft Azure Network Adapter (MANA); older
        # images may need updated drivers.
        'usesManaNetworking': identity['version'] >= 6,
        'architectureChange': bool(
            architecture and target_architecture and architecture != target_architecture
        ),
        'familyChange': identity['family'] != target_identity['family'],
        'generationsAhead': identity['version'] - target_identity['version'],
    }


def _migration_effort(generation_context: Dict) -> Dict:
    source_known = generation_context.get('sourceGeneration') is not None
    return {
        'level': 'Candidate-dependent' if source_known else 'Unassessed',
        'detail': ('Review each alternative\'s migration path and prerequisites. SKU support is not a VM readiness or upgrade eligibility assessment.'
                   if source_known else 'Select Source Gen to assess migration paths. Hardware SKU versions cannot identify an existing VM\'s Hyper-V generation.'),
        'guidanceUrl': _SIZE_MIGRATION_URL,
    }


def calculate_recommendation_score(similarity_score: float, target_identity: Dict,
                                   candidate_identity: Dict, family_generations: Dict[str, int],
                                   mode: str = 'balanced',
                                   cpu_perf_score: Optional[float] = None,
                                   saving_percent: Optional[float] = None,
                                   source_has_temp_disk: Optional[bool] = None,
                                   candidate_has_temp_disk: Optional[bool] = None,
                                   source_generation: Optional[int] = None,
                                   target_generation_preference: Optional[int] = None,
                                   candidate_generations: Optional[List[int]] = None,
                                   lifecycle_penalty: float = 0.0) -> Dict:
    """Blend spec similarity with modernization and family affinity into a ranking score.

    Returns the score plus its components so the UI can explain the ranking.
    """
    weights = RECOMMENDATION_MODE_WEIGHTS.get(mode, RECOMMENDATION_MODE_WEIGHTS['balanced'])
    w_similarity, w_modern, w_affinity = weights

    modernization = _modernization_score(candidate_identity, family_generations, cpu_perf_score)
    affinity = _family_affinity(target_identity, candidate_identity)

    score = (similarity_score * w_similarity) + (modernization * w_modern) + (affinity * w_affinity)

    cost_bonus = 0.0
    if mode == 'cost' and saving_percent and saving_percent > 0:
        cost_bonus = min(saving_percent, 100.0) / 100.0 * COST_MODE_SAVING_BONUS
        score += cost_bonus

    generation_match_bonus = 0.0
    generation_mismatch_penalty = 0.0
    preferred_generation = target_generation_preference
    generation_unknown_penalty = 0.0
    if preferred_generation is not None:
        if not candidate_generations:
            generation_unknown_penalty = 10.0
            score -= generation_unknown_penalty
        elif preferred_generation not in candidate_generations:
            generation_mismatch_penalty = 30.0
            score -= generation_mismatch_penalty

    score -= lifecycle_penalty

    temp_disk_penalty = 0.0
    if source_has_temp_disk is True and candidate_has_temp_disk is False:
        temp_disk_penalty = 8.0
        score -= temp_disk_penalty

    older_generation_penalty = 0.0
    if candidate_identity['version'] < target_identity['version']:
        older_generation_penalty = OLDER_GENERATION_PENALTY
        score -= older_generation_penalty

    return {
        'score': max(0.0, score),
        'components': {
            'similarity': round(similarity_score, 2),
            'modernization': round(modernization, 2),
            'familyAffinity': round(affinity, 2),
            'costBonus': round(cost_bonus, 2),
            'generationMatchBonus': round(generation_match_bonus, 2),
            'generationMismatchPenalty': round(generation_mismatch_penalty, 2),
            'generationUnknownPenalty': generation_unknown_penalty,
            'lifecyclePenalty': lifecycle_penalty,
            'tempDiskPenalty': round(temp_disk_penalty, 2),
            'olderGenerationPenalty': older_generation_penalty,
            'weights': {
                'similarity': w_similarity,
                'modernization': w_modern,
                'familyAffinity': w_affinity,
            },
        },
    }


def _pricing_has_ri(pricing: Optional[Dict]) -> bool:
    """Check if pricing dict includes RI data (vs stale cache without RI fields)."""
    if not pricing:
        return False
    return pricing.get('ri1YearMonthly') is not None or pricing.get('ri3YearMonthly') is not None


def _compute_windows_ri(pricing: Dict) -> None:
    """Compute Windows RI pricing in-place: RI compute + Windows license surcharge.
    Windows license surcharge = Windows PAYG hourly - Linux PAYG hourly."""
    linux_hourly = pricing.get('hourlyPrice')
    windows_hourly = pricing.get('hourlyPriceWindows')
    if linux_hourly is None or windows_hourly is None:
        return
    license_surcharge = windows_hourly - linux_hourly
    if license_surcharge <= 0:
        return

    ri1_hourly = pricing.get('ri1YearHourly')
    if ri1_hourly is not None:
        pricing['ri1YearHourlyWindows'] = round(ri1_hourly + license_surcharge, 4)
        pricing['ri1YearMonthlyWindows'] = round((ri1_hourly + license_surcharge) * 730, 2)

    ri3_hourly = pricing.get('ri3YearHourly')
    if ri3_hourly is not None:
        pricing['ri3YearHourlyWindows'] = round(ri3_hourly + license_surcharge, 4)
        pricing['ri3YearMonthlyWindows'] = round((ri3_hourly + license_surcharge) * 730, 2)


def get_vm_pricing(sku_name: str, location: str, currency_code: str) -> Optional[Dict]:
    """Get VM pricing from Azure Retail Prices API"""
    try:
        api_url = 'https://prices.azure.com/api/retail/prices'
        filter_str = f"serviceName eq 'Virtual Machines' and armSkuName eq '{sku_name}' and armRegionName eq '{location}' and (type eq 'Consumption' or type eq 'Reservation')"
        url = f"{api_url}?api-version={RETAIL_PRICING_VERSION}&currencyCode={currency_code}&$filter={filter_str}"

        items = []
        while url:
            response = requests.get(url, headers={'Accept': 'application/json'}, timeout=10)

            if not response.ok:
                logging.warning(f'Failed to fetch pricing for {sku_name}: {response.status_code}')
                return None

            data = response.json()
            items.extend(data.get('Items', []))
            url = data.get('NextPageLink')
        if not items:
            return None

        # Select Linux PAYG: exclude DedicatedHost/Cloud items and Windows,
        # and skuName does NOT contain "Spot" or "Low Priority"
        linux_item = next((
            item for item in items
            if item.get('type') == 'Consumption'
            and 'productName' in item
            and 'dedicatedhost' not in item['productName'].lower()
            and 'cloud' not in item['productName'].lower()
            and 'windows' not in item['productName'].lower()
            and 'Spot' not in item.get('skuName', '')
            and 'Low Priority' not in item.get('skuName', '')
        ), None)

        # Select Windows PAYG: exclude DedicatedHost/Cloud items, require Windows,
        # and skuName does NOT contain "Spot" or "Low Priority"
        windows_item = next((
            item for item in items
            if item.get('type') == 'Consumption'
            and 'productName' in item
            and 'dedicatedhost' not in item['productName'].lower()
            and 'cloud' not in item['productName'].lower()
            and 'windows' in item['productName'].lower()
            and 'Spot' not in item.get('skuName', '')
            and 'Low Priority' not in item.get('skuName', '')
        ), None)

        # Select Linux Spot: Consumption item whose skuName contains "Spot"
        # (exclude Windows/DedicatedHost/Cloud). Linux spot only per product decision.
        spot_item = next((
            item for item in items
            if item.get('type') == 'Consumption'
            and 'productName' in item
            and 'dedicatedhost' not in item['productName'].lower()
            and 'cloud' not in item['productName'].lower()
            and 'windows' not in item['productName'].lower()
            and 'Spot' in item.get('skuName', '')
        ), None)

        # Fall back to first non-Spot/non-Low Priority Consumption item if no Linux item found
        if not linux_item:
            linux_item = next((
                item for item in items
                if item.get('type') == 'Consumption'
                and 'Spot' not in item.get('skuName', '')
                and 'Low Priority' not in item.get('skuName', '')
            ), None)

        if not linux_item:
            return None

        currency = linux_item.get('currencyCode', currency_code)
        pricing = {
            'hourlyPrice': linux_item['unitPrice'],
            'monthlyPrice': round(linux_item['unitPrice'] * 730, 2),
            'hourlyPriceWindows': windows_item['unitPrice'] if windows_item else None,
            'monthlyPriceWindows': round(windows_item['unitPrice'] * 730, 2) if windows_item else None,
            'spotHourly': spot_item['unitPrice'] if spot_item else None,
            'spotMonthly': round(spot_item['unitPrice'] * 730, 2) if spot_item else None,
            'currency': currency
        }

        # Collect reserved instance pricing (unitPrice = total term cost)
        ri_1yr = next((
            item for item in items
            if item.get('type') == 'Reservation'
            and item.get('reservationTerm') == '1 Year'
            and 'dedicatedhost' not in item.get('productName', '').lower()
            and 'cloud' not in item.get('productName', '').lower()
        ), None)
        ri_3yr = next((
            item for item in items
            if item.get('type') == 'Reservation'
            and item.get('reservationTerm') == '3 Years'
            and 'dedicatedhost' not in item.get('productName', '').lower()
            and 'cloud' not in item.get('productName', '').lower()
        ), None)

        if ri_1yr:
            total_1yr = ri_1yr['unitPrice']
            pricing['ri1YearMonthly'] = round(total_1yr / 12, 2)
            pricing['ri1YearHourly'] = round(total_1yr / (12 * 730), 4)
        if ri_3yr:
            total_3yr = ri_3yr['unitPrice']
            pricing['ri3YearMonthly'] = round(total_3yr / 36, 2)
            pricing['ri3YearHourly'] = round(total_3yr / (36 * 730), 4)

        _compute_windows_ri(pricing)
        _add_savings_plan_pricing(pricing, linux_item, windows_item)

        return pricing

    except Exception as error:
        logging.warning(f'Error fetching pricing for {sku_name}: {error}')
        return None


def get_availability_zones(sku: Dict, location: str) -> List[str]:
    """Get availability zones for a SKU"""
    if 'locationInfo' in sku:
        for loc_info in sku['locationInfo']:
            if loc_info.get('location') == location and loc_info.get('zones'):
                return sorted(loc_info['zones'])
    return []


def get_access_token() -> str:
    """Get access token for Azure Resource Manager using Managed Identity"""
    msi_endpoint = os.environ.get('MSI_ENDPOINT') or os.environ.get('IDENTITY_ENDPOINT')
    msi_secret = os.environ.get('MSI_SECRET') or os.environ.get('IDENTITY_HEADER')

    if not msi_endpoint:
        raise Exception('Managed identity not available')

    token_url = f"{msi_endpoint}?resource=https://management.azure.com/&api-version=2019-08-01"

    response = requests.get(
        token_url,
        headers={'X-IDENTITY-HEADER': msi_secret},
        timeout=10
    )

    if not response.ok:
        raise Exception(f'Failed to get managed identity token: {response.status_code}')

    data = response.json()
    return data['access_token']


def get_vm_skus_with_cache(subscription_id: str, location: str, access_token: str) -> tuple[List[Dict], str]:
    """
    Get VM SKUs from cache with fallback to live API
    Returns: (list of SKUs, data_source)
    data_source: 'cache' or 'live_api'
    """
    # Defensive: the cache is partitioned on the exact ARM slug, so a display
    # name here would silently miss and fall through to the slow live API.
    location = normalize_location(location)
    storage_account_name = os.environ.get('SKU_CACHE_STORAGE_ACCOUNT')
    
    # Try cache first
    if storage_account_name:
        try:
            logging.info('Attempting to load SKUs from cache...')
            credential = DefaultAzureCredential()
            table_service = TableServiceClient(
                endpoint=f"https://{storage_account_name}.table.core.windows.net",
                credential=credential
            )
            
            table_client = table_service.get_table_client("vmskus")
            query_filter = f"PartitionKey eq '{location}'"
            entities = (_unwrap_entity(e) for e in table_client.query_entities(query_filter=query_filter))
            
            skus = []
            for entity in entities:
                # Convert cached entity to SKU format
                sku = {
                    'name': entity['name'],
                    'cachedCapacity': {key: entity.get(key) for key in ('vCPUs', 'memoryGB')},
                    'cpuVendor': entity.get('cpuVendor', 'Intel'),
                    'architecture': entity.get('architecture', 'x64'),
                    'cpuPerfScore': entity.get('cpuPerfScore'),
                    'cpuGeneration': entity.get('cpuGeneration'),
                    'lastUpdated': entity.get('lastUpdated'),
                    'pricingLastUpdated': entity.get('pricingLastUpdated'),
                    'capabilities': [
                        {'name': 'vCPUs', 'value': entity.get('vCPUs')},
                        {'name': 'MemoryGB', 'value': entity.get('memoryGB')},
                        {'name': 'MaxDataDiskCount', 'value': str(entity['maxDataDisks'])},
                        {'name': 'MaxNetworkInterfaces', 'value': str(entity['maxNics'])},
                        {'name': 'UncachedDiskIOPS', 'value': str(entity['uncachedDiskIOPS'])},
                        {'name': 'UncachedDiskBytesPerSecond', 'value': str(entity.get('uncachedDiskBytesPerSecond', 0))},
                        {'name': 'GPUs', 'value': str(entity['gpuCount'])},
                        {'name': 'GPUType', 'value': entity.get('gpuType', '')},
                        {'name': 'PremiumIO', 'value': 'True' if entity['premiumIO'] else 'False'},
                        {'name': 'AcceleratedNetworkingEnabled', 'value': 'True' if entity['acceleratedNetworking'] else 'False'},
                        {'name': 'EncryptionAtHostSupported', 'value': 'True' if entity['encryptionAtHost'] else 'False'},
                        {'name': 'EphemeralOSDiskSupported', 'value': 'True' if entity['ephemeralOSDisk'] else 'False'},
                        {'name': 'NvmeDiskSizeInMiB', 'value': '1' if entity.get('nvme', False) else '0'},
                        {'name': 'MaxResourceVolumeMB', 'value': (
                            '' if _cached_temp_disk_presence(entity) is None else
                            '1' if _cached_temp_disk_presence(entity) else '0'
                        )},
                        {'name': 'OSVhdSizeMB', 'value': str(entity.get('osVhdSizeMB', 0))},
                        {'name': 'HyperVGenerations', 'value': entity.get('hyperVGenerations', '')},
                        {'name': 'ACUs', 'value': str(entity.get('acu', 0))},
                        {'name': 'vCPUsPerCore', 'value': str(entity.get('vCPUsPerCore', 0))},
                        {'name': 'DiskControllerTypes', 'value': entity.get('diskControllerTypes', '') or ''},
                        {'name': 'RdmaEnabled', 'value': 'True' if entity.get('rdmaEnabled', False) else 'False'},
                        {'name': 'ConfidentialComputingType', 'value': entity.get('confidentialComputingType', '') or ''},
                        {'name': 'TrustedLaunchDisabled', 'value': 'False' if entity.get('trustedLaunch', False) else 'True'}
                    ],
                    'locationInfo': [{
                        'location': location,
                        'zones': entity.get('availabilityZones', '').split(',') if entity.get('availabilityZones') else []
                    }],
                    'pricing': {
                        'hourlyPrice': entity.get('hourlyPriceUSD'),
                        'monthlyPrice': entity.get('monthlyPriceUSD'),
                        'hourlyPriceWindows': entity.get('hourlyPriceUSDWindows'),
                        'monthlyPriceWindows': entity.get('monthlyPriceUSDWindows'),
                        'spotHourly': entity.get('spotHourlyPriceUSD'),
                        'spotMonthly': entity.get('spotMonthlyPriceUSD'),
                        'ri1YearHourly': entity.get('ri1YearHourlyUSD'),
                        'ri1YearMonthly': entity.get('ri1YearMonthlyUSD'),
                        'ri3YearHourly': entity.get('ri3YearHourlyUSD'),
                        'ri3YearMonthly': entity.get('ri3YearMonthlyUSD'),
                        'ri1YearHourlyWindows': entity.get('ri1YearHourlyUSDWindows'),
                        'ri1YearMonthlyWindows': entity.get('ri1YearMonthlyUSDWindows'),
                        'ri3YearHourlyWindows': entity.get('ri3YearHourlyUSDWindows'),
                        'ri3YearMonthlyWindows': entity.get('ri3YearMonthlyUSDWindows'),
                        'currency': entity.get('pricingCurrency', 'USD'),
                        **_cached_savings_plan_pricing(entity),
                    } if entity.get('hourlyPriceUSD') is not None else None,
                    'networkBandwidthMbps': entity.get('networkBandwidthMbps')
                }
                _enrich_cpu_perf(sku, entity['name'])
                _enrich_gpu_perf(sku, entity['name'], entity.get('gpuCount', 0))
                _enrich_network_bw(sku, entity['name'])
                skus.append(sku)
            
            if skus:
                logging.info(f'Loaded {len(skus)} SKUs from cache')
                return skus, 'cache'
            else:
                logging.warning('Cache is empty, falling back to live API')
        except Exception as e:
            logging.warning(f'Failed to load from cache: {e}, falling back to live API')
    else:
        logging.info('Cache not configured, using live API')
    
    # Fallback to live API
    skus = get_vm_skus_for_location(subscription_id, location, access_token)
    return skus, 'live_api'


def get_vm_skus_for_location(subscription_id: str, location: str, access_token: str) -> List[Dict]:
    """Get VM SKUs for a location using REST API"""
    api_version = '2021-07-01'
    url = f"https://management.azure.com/subscriptions/{subscription_id}/providers/Microsoft.Compute/skus?api-version={api_version}&$filter=location eq '{location}'"

    vm_skus = [sku for sku in arm_collection(url, access_token)
               if sku.get('resourceType') == 'virtualMachines']

    logging.info(f'Found {len(vm_skus)} VM SKUs')
    return vm_skus


def fetch_pricing_concurrent(sku_names: List[str], location: str, max_workers: int = 20) -> Dict[str, Optional[Dict]]:
    """
    Fetch pricing for multiple SKUs concurrently using ThreadPoolExecutor
    Returns dict mapping SKU name to pricing data
    """
    pricing_results = {}
    
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        # Submit all pricing fetch tasks
        future_to_sku = {
            executor.submit(get_vm_pricing, sku_name, location, 'USD'): sku_name 
            for sku_name in sku_names
        }
        
        # Collect results as they complete
        completed = 0
        total = len(sku_names)
        for future in as_completed(future_to_sku):
            sku_name = future_to_sku[future]
            completed += 1
            try:
                pricing = future.result()
                pricing_results[sku_name] = pricing
                if completed % 100 == 0:
                    logging.info(f"Fetched pricing for {completed}/{total} SKUs")
            except Exception as e:
                logging.warning(f'Failed to fetch pricing for {sku_name}: {e}')
                pricing_results[sku_name] = None
    
    logging.info(f"Completed pricing fetch: {completed}/{total} SKUs")
    return pricing_results


def fetch_bulk_region_pricing(location: str, currency: str = 'USD', require_complete: bool = False) -> Dict[str, Dict]:
    """
    Fetch ALL VM pricing for a region in one paginated API call.
    ~20x fewer HTTP calls vs fetching per-SKU.
    Returns dict keyed by armSkuName -> pricing dict.
    Includes retry logic with exponential backoff to handle transient failures.

    If pagination aborts early the result is PARTIAL — SKUs on unfetched pages
    are simply absent. Callers that persist the result (cache / price history)
    must pass require_complete=True so a truncated fetch raises instead of
    silently overwriting good prices with nulls.
    """
    api_url = 'https://prices.azure.com/api/retail/prices'
    filter_str = f"serviceName eq 'Virtual Machines' and armRegionName eq '{location}' and (type eq 'Consumption' or type eq 'Reservation')"
    url = f"{api_url}?api-version={RETAIL_PRICING_VERSION}&currencyCode={currency}&$filter={filter_str}"

    all_items = []
    page = 0
    max_retries = 3
    complete = True
    while url:
        # Retry loop with exponential backoff for each page
        success = False
        for attempt in range(max_retries):
            try:
                response = requests.get(url, headers={'Accept': 'application/json'}, timeout=45)
                if response.ok:
                    success = True
                    break
                else:
                    logging.warning(f'Bulk pricing fetch for {location} page {page} returned {response.status_code} (attempt {attempt + 1}/{max_retries})')
            except requests.exceptions.RequestException as e:
                logging.warning(f'Bulk pricing fetch for {location} page {page} error: {e} (attempt {attempt + 1}/{max_retries})')
            if attempt < max_retries - 1:
                backoff = 2 ** (attempt + 1)  # 2s, 4s
                time.sleep(backoff)

        if not success:
            logging.error(f'Bulk pricing fetch FAILED for {location} after {max_retries} attempts on page {page}. Returning partial data.')
            complete = False
            break

        data = response.json()
        all_items.extend(data.get('Items', []))
        url = data.get('NextPageLink')
        page += 1
        # Small delay between pages to avoid rate limiting
        if url:
            time.sleep(0.2)

    # Index by armSkuName, tracking best Linux, Windows, and fallback items per SKU
    sku_linux: Dict[str, Dict] = {}
    sku_windows: Dict[str, Dict] = {}
    sku_spot: Dict[str, Dict] = {}
    sku_fallback: Dict[str, Dict] = {}
    # RI items keyed by (armSkuName, reservationTerm)
    sku_ri: Dict[str, Dict[str, Dict]] = {}

    for item in all_items:
        sku_name = item.get('armSkuName', '')
        if not sku_name:
            continue
        product_lower = item.get('productName', '').lower()
        sku_label = item.get('skuName', '')
        item_type = item.get('type', '')

        # Skip non-VM items (DedicatedHost, Cloud Services) that share the
        # 'Virtual Machines' serviceName but aren't actual VM SKU pricing
        if 'dedicatedhost' in product_lower or 'cloud' in product_lower:
            continue

        is_spot = 'Spot' in sku_label
        is_windows = 'windows' in product_lower

        # 'Low Priority' is the deprecated, Batch-only tier — a *different*
        # product from Spot with materially different prices. Drop it entirely
        # so it can never be mistaken for Spot or for pay-as-you-go pricing.
        # (get_vm_pricing applies the same exclusion.)
        if 'Low Priority' in sku_label:
            continue

        # Reservation items (RI) — compute-only, no Windows distinction.
        # Checked before Spot: a Spot-labelled reservation would otherwise have
        # its full term total written into the hourly spot field.
        if item_type == 'Reservation':
            term = item.get('reservationTerm', '')
            if term in ('1 Year', '3 Years'):
                if sku_name not in sku_ri:
                    sku_ri[sku_name] = {}
                if term not in sku_ri[sku_name]:
                    sku_ri[sku_name][term] = item
            continue

        # Capture Linux Spot pricing (exclude Windows spot per product decision)
        if is_spot:
            if not is_windows and sku_name not in sku_spot:
                sku_spot[sku_name] = item
            continue

        if sku_name not in sku_fallback:
            sku_fallback[sku_name] = item
        if not is_windows and sku_name not in sku_linux:
            sku_linux[sku_name] = item
        if is_windows and sku_name not in sku_windows:
            sku_windows[sku_name] = item

    result: Dict[str, Dict] = {}
    all_sku_names = sku_fallback.keys()
    for sku_name in all_sku_names:
        # Never let a Windows meter stand in as the Linux price — report no
        # Linux price rather than a silently mislabelled Windows one.
        fallback_item = sku_fallback.get(sku_name)
        if fallback_item is not None and 'windows' in fallback_item.get('productName', '').lower():
            fallback_item = None
        linux_item = sku_linux.get(sku_name) or fallback_item
        windows_item = sku_windows.get(sku_name)
        spot_item = sku_spot.get(sku_name)
        if not linux_item:
            continue
        linux_price = linux_item['unitPrice']
        windows_price = windows_item['unitPrice'] if windows_item else None
        spot_price = spot_item['unitPrice'] if spot_item else None

        pricing = {
            'hourlyPrice': linux_price,
            'monthlyPrice': round(linux_price * 730, 2),
            'hourlyPriceWindows': windows_price,
            'monthlyPriceWindows': round(windows_price * 730, 2) if windows_price else None,
            'spotHourly': spot_price,
            'spotMonthly': round(spot_price * 730, 2) if spot_price else None,
            'currency': linux_item.get('currencyCode', currency)
        }

        # Add reserved instance pricing (unitPrice = total term cost)
        ri_data = sku_ri.get(sku_name, {})
        ri_1yr = ri_data.get('1 Year')
        ri_3yr = ri_data.get('3 Years')
        if ri_1yr:
            total_1yr = ri_1yr['unitPrice']
            pricing['ri1YearMonthly'] = round(total_1yr / 12, 2)
            pricing['ri1YearHourly'] = round(total_1yr / (12 * 730), 4)
        if ri_3yr:
            total_3yr = ri_3yr['unitPrice']
            pricing['ri3YearMonthly'] = round(total_3yr / 36, 2)
            pricing['ri3YearHourly'] = round(total_3yr / (36 * 730), 4)

        _compute_windows_ri(pricing)
        _add_savings_plan_pricing(pricing, linux_item, windows_item)

        result[sku_name] = pricing

    if not complete and require_complete:
        raise RuntimeError(
            f'Bulk pricing fetch for {location} was incomplete ({page} pages, '
            f'{len(all_items)} items) — refusing to persist partial pricing.'
        )

    logging.info(f"Bulk pricing fetch for {location}: {len(result)} SKUs from {len(all_items)} price items ({page} pages)")
    return result


def fetch_network_bandwidth() -> Dict[str, int]:
    """
    Fetch max network bandwidth (Mbps) for all Azure VM SKUs from the public azure-compute-docs repo.
    Uses one GitHub git tree API call to enumerate all *-series.md files, then fetches each file
    concurrently via raw.githubusercontent.com (CDN, not subject to the 60 req/hr REST rate limit).
    Returns dict: {"Standard_D2_v5": 12500, ...}
    """

    def parse_network_table(content: str) -> Dict[str, int]:
        """Extract Size Name -> Max Network Bandwidth (Mb/s) from a series markdown file."""
        bw: Dict[str, int] = {}
        # Find the Network tab section
        network_match = re.search(r'###\s+\[Network\].*?(?=###|\Z)', content, re.DOTALL | re.IGNORECASE)
        if not network_match:
            # Fallback: parse inline bandwidth from combined tables (e.g., dv2-dsv2-series-memory.md)
            # Format: | Standard_D11_v2 | ... | 2|1500 | or | ... | Expected network bandwidth (Mbps) |
            return _parse_inline_bandwidth(content)
        section = network_match.group(0)
        # Parse markdown table rows: | Size Name | ... | <number> |
        for line in section.splitlines():
            cols = [c.strip() for c in line.split('|') if c.strip()]
            if len(cols) < 2:
                continue
            size_name = cols[0]
            # Skip header/separator rows
            if not size_name.startswith('Standard_') and not size_name.startswith('Basic_'):
                continue
            # Last numeric column is the bandwidth
            for col in reversed(cols[1:]):
                cleaned = col.replace(',', '').replace(' ', '')
                if cleaned.isdigit():
                    bw[size_name] = int(cleaned)
                    break
        return bw

    def _parse_inline_bandwidth(content: str) -> Dict[str, int]:
        """
        Fallback parser for docs that embed bandwidth inline in combined tables.
        Handles format: | Standard_D11_v2 | 2 | 14 | ... | 2|1500 |
        where the last column contains NICs|Bandwidth or just the bandwidth number.
        Also handles: | Standard_DS11_v2 <sup>3</sup> | ... | 2|1500 |
        """
        bw: Dict[str, int] = {}
        # Only parse if the file mentions "network bandwidth" in a header
        if 'network bandwidth' not in content.lower():
            return bw
        for line in content.splitlines():
            cols = [c.strip() for c in line.split('|') if c.strip()]
            if len(cols) < 3:
                continue
            # Extract SKU name (may have <sup> tags)
            size_raw = re.sub(r'<sup>.*?</sup>', '', cols[0]).strip()
            if not size_raw.startswith('Standard_') and not size_raw.startswith('Basic_'):
                continue
            # Look for the last column that matches the NIC|BW or NIC/BW pattern or a plain number
            last_col = re.sub(r'<sup>.*?</sup>', '', cols[-1]).replace(',', '').replace(' ', '')
            # Pattern: "2|1500" or "8|12000" or "2/1000" or "8/25000"
            nics_bw_match = re.match(r'^\d+[|/](\d+)', last_col)
            if nics_bw_match:
                bw[size_raw] = int(nics_bw_match.group(1))
            elif last_col.isdigit():
                bw[size_raw] = int(last_col)
        return bw

    try:
        # Step 1: Get full file tree in one API call
        tree_url = "https://api.github.com/repos/MicrosoftDocs/azure-compute-docs/git/trees/main?recursive=1"
        tree_resp = requests.get(tree_url, headers={'Accept': 'application/vnd.github+json'}, timeout=30)
        if not tree_resp.ok:
            logging.warning(f"Failed to fetch azure-compute-docs file tree: {tree_resp.status_code}")
            return {}

        series_paths = [
            item['path'] for item in tree_resp.json().get('tree', [])
            if (item['path'].startswith('articles/virtual-machines/sizes/') or
                (item['path'].startswith('articles/virtual-machines/') and
                 not item['path'].startswith('articles/virtual-machines/sizes/') and
                 '/includes/' not in item['path']))
            and (item['path'].endswith('-series.md') or item['path'].endswith('-series-memory.md'))
        ]
        logging.info(f"Found {len(series_paths)} series markdown files to parse for network bandwidth")

        # Step 2: Fetch and parse all files concurrently
        base_url = "https://raw.githubusercontent.com/MicrosoftDocs/azure-compute-docs/main"

        def fetch_and_parse(path: str) -> Dict[str, int]:
            try:
                resp = requests.get(f"{base_url}/{path}", timeout=15)
                if resp.ok:
                    return parse_network_table(resp.text)
            except Exception as e:
                logging.debug(f"Failed to fetch {path}: {e}")
            return {}

        result: Dict[str, int] = {}
        with ThreadPoolExecutor(max_workers=20) as executor:
            for bw_map in executor.map(fetch_and_parse, series_paths):
                result.update(bw_map)

        logging.info(f"Network bandwidth loaded for {len(result)} SKUs from {len(series_paths)} series files")
        return result

    except Exception as e:
        logging.warning(f"fetch_network_bandwidth failed: {e}")
        return {}


# Static fallback bandwidth table for previous-gen SKUs whose docs pages no longer
# exist in azure-compute-docs.  Values sourced from archived Microsoft docs (Wayback
# Machine snapshots of learn.microsoft.com/azure/virtual-machines/sizes-previous-gen,
# captured 2023-06-01 and 2023-12-01).
PREVIOUS_GEN_BANDWIDTH: Dict[str, int] = {
    # F-series
    'Standard_F1': 750, 'Standard_F2': 1500, 'Standard_F4': 3000,
    'Standard_F8': 6000, 'Standard_F16': 12000,
    # Fs-series
    'Standard_F1s': 750, 'Standard_F2s': 1500, 'Standard_F4s': 3000,
    'Standard_F8s': 6000, 'Standard_F16s': 12000,
    # D-series (compute)
    'Standard_D1': 500, 'Standard_D2': 1000, 'Standard_D3': 2000, 'Standard_D4': 4000,
    # D-series (memory-optimized)
    'Standard_D11': 1000, 'Standard_D12': 2000, 'Standard_D13': 4000, 'Standard_D14': 8000,
    # DS-series (compute)
    'Standard_DS1': 500, 'Standard_DS2': 1000, 'Standard_DS3': 2000, 'Standard_DS4': 4000,
    # DS-series (memory-optimized)
    'Standard_DS11': 1000, 'Standard_DS12': 2000, 'Standard_DS13': 4000, 'Standard_DS14': 8000,
    # G-series
    'Standard_G1': 2000, 'Standard_G2': 4000, 'Standard_G3': 8000,
    'Standard_G4': 16000, 'Standard_G5': 20000,
    # GS-series
    'Standard_GS1': 2000, 'Standard_GS2': 4000, 'Standard_GS3': 8000,
    'Standard_GS4': 16000, 'Standard_GS5': 20000,
    # Ls-series (storage-optimized v1)
    'Standard_L4s': 4000, 'Standard_L8s': 8000,
    'Standard_L16s': 16000, 'Standard_L32s': 20000,
    # Av2-series
    'Standard_A1_v2': 250, 'Standard_A2_v2': 500, 'Standard_A4_v2': 1000,
    'Standard_A8_v2': 2000, 'Standard_A2m_v2': 500, 'Standard_A4m_v2': 1000,
    'Standard_A8m_v2': 2000,
}


# ============================================================================
# CPU Performance Reference Table
# ============================================================================

# Per-vCPU relative performance scores normalized to Ice Lake (8370C) = 100.
# Calibrated from Azure CoreMark benchmark data (articles/virtual-machines/linux/compute-benchmark-scores.md)
# and extended using public benchmark ratios (Geekbench 6, SPEC CPU 2017) for newer CPUs.
CPU_PERFORMANCE_TABLE = {
    # Intel - older generations (CoreMark-calibrated)
    'E5-2673 v3': {'score': 96, 'generation': 'Haswell', 'year': 2014},
    'E5-2673 v4': {'score': 89, 'generation': 'Broadwell', 'year': 2016},
    '8171M': {'score': 85, 'generation': 'Skylake', 'year': 2017},
    '8168': {'score': 97, 'generation': 'Skylake', 'year': 2017},
    'E-2288G': {'score': 187, 'generation': 'Coffee Lake', 'year': 2019},
    'E-2176G': {'score': 176, 'generation': 'Coffee Lake', 'year': 2018},
    '8272CL': {'score': 96, 'generation': 'Cascade Lake', 'year': 2019},
    '8280M': {'score': 73, 'generation': 'Cascade Lake', 'year': 2019},
    '6246R': {'score': 108, 'generation': 'Cascade Lake', 'year': 2020},
    '8370C': {'score': 100, 'generation': 'Ice Lake', 'year': 2021},
    # Intel - newer generations (public benchmark ratios applied to Ice Lake baseline)
    '8473C': {'score': 115, 'generation': 'Sapphire Rapids', 'year': 2023},
    '8488C': {'score': 115, 'generation': 'Sapphire Rapids', 'year': 2023},
    '8573C': {'score': 120, 'generation': 'Emerald Rapids', 'year': 2024},
    '8592+': {'score': 120, 'generation': 'Emerald Rapids', 'year': 2024},
    # AMD - older generations (CoreMark-calibrated)
    '7551': {'score': 72, 'generation': 'Naples (Zen 1)', 'year': 2017},
    '7452': {'score': 101, 'generation': 'Rome (Zen 2)', 'year': 2019},
    '7V12': {'score': 121, 'generation': 'Rome (Zen 2)', 'year': 2020},
    '7763': {'score': 106, 'generation': 'Milan (Zen 3)', 'year': 2021},
    '7V13': {'score': 136, 'generation': 'Milan (Zen 3)', 'year': 2021},
    '7V73X': {'score': 141, 'generation': 'Milan-X (Zen 3)', 'year': 2022},
    # AMD - newer generations (public benchmark ratios)
    '9004': {'score': 122, 'generation': 'Genoa (Zen 4)', 'year': 2023},
    '9V004': {'score': 122, 'generation': 'Genoa (Zen 4)', 'year': 2023},
    # Custom Azure-exclusive EPYC 9004-series part with HBM3, used by HBv5.
    # https://learn.microsoft.com/azure/virtual-machines/hbv5-series-overview
    '9V64H': {'score': 122, 'generation': 'Genoa (Zen 4)', 'year': 2024},
    '9005': {'score': 135, 'generation': 'Turin (Zen 5)', 'year': 2024},
    '9754': {'score': 95, 'generation': 'Bergamo (Zen 4c)', 'year': 2023},
    # ARM — Cobalt 100 score estimated at ~1.25× Ampere Altra based on Microsoft GA blog
    # ("up to 1.4× CPU performance" vs Altra; customer testimonials show 37-40% gains).
    # Conservative 1.26× applied: 95 × 1.26 ≈ 120.
    'Cobalt 100': {'score': 120, 'generation': 'Cobalt 100 (Neoverse N2)', 'year': 2023},
    'Ampere Altra': {'score': 95, 'generation': 'Ampere Altra (Neoverse N1)', 'year': 2022},
}

# ============================================================================
# GPU Performance Reference Table
# ============================================================================

# Azure publishes which accelerator and allocation each VM size receives, but the
# Resource SKUs API does not expose precision-specific accelerator performance.
# Keep Azure composition and hardware specifications separate so every value has
# first-party provenance and an unsupported metric can remain unknown.
GPU_AZURE_SOURCES = {
    'NC': 'https://learn.microsoft.com/azure/virtual-machines/sizes/gpu-accelerated/nc-family',
    'ND': 'https://learn.microsoft.com/azure/virtual-machines/sizes/gpu-accelerated/nd-family',
    'NV': 'https://learn.microsoft.com/azure/virtual-machines/sizes/gpu-accelerated/nv-family',
}

# Per physical accelerator. Throughput values are theoretical dense peaks; sparse
# acceleration is deliberately excluded. VM totals are calculated from the Azure
# allocation, including fractional NV-series accelerators.
GPU_PERFORMANCE_TABLE = {
    'K80_12GB': {
        'model': 'NVIDIA Tesla K80', 'vendor': 'NVIDIA', 'architecture': 'Kepler',
        'memoryGB': 12, 'memoryBandwidthGBps': 240, 'fp32Tflops': 4.37, 'fp16Tflops': None,
        'hardwareSource': 'https://images.nvidia.com/content/tesla/pdf/nvidia-tesla-k80.pdf',
    },
    'P40_24GB': {
        'model': 'NVIDIA Tesla P40', 'vendor': 'NVIDIA', 'architecture': 'Pascal',
        'memoryGB': 24, 'memoryBandwidthGBps': 346, 'fp32Tflops': 12.0, 'fp16Tflops': None,
        'hardwareSource': 'https://images.nvidia.com/content/pdf/tesla/184427-Tesla-P40-Datasheet-NV-Final-Letter-Web.pdf',
    },
    'P100_16GB': {
        'model': 'NVIDIA Tesla P100', 'vendor': 'NVIDIA', 'architecture': 'Pascal',
        'memoryGB': 16, 'memoryBandwidthGBps': 732, 'fp32Tflops': 9.3, 'fp16Tflops': None,
        'hardwareSource': 'https://images.nvidia.com/content/pdf/tesla/whitepaper/pascal-architecture-whitepaper.pdf',
    },
    'M60_16GB': {
        'model': 'NVIDIA Tesla M60', 'vendor': 'NVIDIA', 'architecture': 'Maxwell',
        'memoryGB': 16, 'memoryBandwidthGBps': 320, 'fp32Tflops': 9.6, 'fp16Tflops': None,
        'hardwareSource': 'https://images.nvidia.com/content/tesla/pdf/188417-Tesla-M60-DS-A4-fnl-Web.pdf',
    },
    'T4_16GB': {
        'model': 'NVIDIA Tesla T4', 'vendor': 'NVIDIA', 'architecture': 'Turing',
        'memoryGB': 16, 'memoryBandwidthGBps': 320, 'fp32Tflops': 8.1, 'fp16Tflops': 65.0,
        'hardwareSource': 'https://www.nvidia.com/content/dam/en-zz/Solutions/Data-Center/tesla-t4/t4-tensor-core-product-brief.pdf',
    },
    'V100_PCIE_16GB': {
        'model': 'NVIDIA Tesla V100 PCIe', 'vendor': 'NVIDIA', 'architecture': 'Volta',
        'memoryGB': 16, 'memoryBandwidthGBps': 900, 'fp32Tflops': 14.0, 'fp16Tflops': 112.0,
        'hardwareSource': 'https://images.nvidia.com/content/volta-architecture/pdf/volta-architecture-whitepaper.pdf',
    },
    'V100_SXM2_32GB': {
        'model': 'NVIDIA Tesla V100 SXM2', 'vendor': 'NVIDIA', 'architecture': 'Volta',
        'memoryGB': 32, 'memoryBandwidthGBps': 900, 'fp32Tflops': 15.7, 'fp16Tflops': 125.0,
        'hardwareSource': 'https://images.nvidia.com/content/volta-architecture/pdf/volta-architecture-whitepaper.pdf',
    },
    'A10_24GB': {
        'model': 'NVIDIA A10', 'vendor': 'NVIDIA', 'architecture': 'Ampere',
        'memoryGB': 24, 'memoryBandwidthGBps': 600, 'fp32Tflops': 31.2, 'fp16Tflops': 125.0,
        'hardwareSource': 'https://www.nvidia.com/content/dam/en-zz/Solutions/Data-Center/a10/pdf/a10-datasheet.pdf',
    },
    'A100_PCIE_80GB': {
        'model': 'NVIDIA A100 PCIe', 'vendor': 'NVIDIA', 'architecture': 'Ampere',
        'memoryGB': 80, 'memoryBandwidthGBps': 1935, 'fp32Tflops': 19.5, 'fp16Tflops': 312.0,
        'hardwareSource': 'https://www.nvidia.com/content/dam/en-zz/Solutions/Data-Center/a100/pdf/nvidia-a100-datasheet-nvidia-us-2188504-web.pdf',
    },
    'A100_SXM_40GB': {
        'model': 'NVIDIA A100 SXM', 'vendor': 'NVIDIA', 'architecture': 'Ampere',
        'memoryGB': 40, 'memoryBandwidthGBps': 1555, 'fp32Tflops': 19.5, 'fp16Tflops': 312.0,
        'hardwareSource': 'https://www.nvidia.com/content/dam/en-zz/Solutions/Data-Center/a100/pdf/nvidia-a100-datasheet-nvidia-us-2188504-web.pdf',
    },
    'A100_SXM_80GB': {
        'model': 'NVIDIA A100 SXM', 'vendor': 'NVIDIA', 'architecture': 'Ampere',
        'memoryGB': 80, 'memoryBandwidthGBps': 2039, 'fp32Tflops': 19.5, 'fp16Tflops': 312.0,
        'hardwareSource': 'https://www.nvidia.com/content/dam/en-zz/Solutions/Data-Center/a100/pdf/nvidia-a100-datasheet-nvidia-us-2188504-web.pdf',
    },
    'H100_SXM_80GB': {
        'model': 'NVIDIA H100 SXM', 'vendor': 'NVIDIA', 'architecture': 'Hopper',
        'memoryGB': 80, 'memoryBandwidthGBps': 3350, 'fp32Tflops': 66.9, 'fp16Tflops': 989.0,
        'hardwareSource': 'https://resources.nvidia.com/en-us-tensor-core/nvidia-tensor-core-gpu-datasheet',
    },
    'H100_NVL_94GB': {
        'model': 'NVIDIA H100 NVL', 'vendor': 'NVIDIA', 'architecture': 'Hopper',
        'memoryGB': 94, 'memoryBandwidthGBps': 3900, 'fp32Tflops': 60.0, 'fp16Tflops': 835.0,
        'hardwareSource': 'https://resources.nvidia.com/en-us-tensor-core/nvidia-h100-nvl-datasheet',
    },
    'MI25_16GB': {
        'model': 'AMD Instinct MI25', 'vendor': 'AMD', 'architecture': 'Vega',
        'memoryGB': 16, 'memoryBandwidthGBps': 484, 'fp32Tflops': 12.3, 'fp16Tflops': None,
        'hardwareSource': 'https://www.amd.com/system/files/documents/amd-radeon-instinct-mi25-datasheet.pdf',
    },
    'MI300X_192GB': {
        'model': 'AMD Instinct MI300X', 'vendor': 'AMD', 'architecture': 'CDNA 3',
        'memoryGB': 192, 'memoryBandwidthGBps': 5300, 'fp32Tflops': 163.4, 'fp16Tflops': 1307.4,
        'hardwareSource': 'https://www.amd.com/content/dam/amd/en/documents/instinct-tech-docs/product-briefs/amd-instinct-mi300x-platform-brochure.pdf',
    },
    # Microsoft documents the Azure allocation and memory, but no first-party
    # specification currently supports the exact performance fields used here.
    'V710_24GB': {
        'model': 'AMD Radeon PRO V710', 'vendor': 'AMD', 'architecture': 'RDNA 3',
        'memoryGB': 24, 'memoryBandwidthGBps': None, 'fp32Tflops': None, 'fp16Tflops': None,
        'hardwareSource': None,
    },
}

GPU_SCORE_BASELINE = {
    'memoryGB': 80.0,
    'memoryBandwidthGBps': 1935.0,
    'fp32Tflops': 19.5,
    'fp16Tflops': 312.0,
}


def _gpu_profile(sku_name: str) -> Optional[str]:
    """Infer the accelerator workload profile from the Azure VM family."""
    family = (sku_name or '').replace('Standard_', '').replace('Basic_', '').upper()
    if family.startswith(('NC', 'NCC', 'ND', 'NP')):
        return 'ai-compute'
    if family.startswith('NV'):
        return 'graphics'
    return None


def _gpu_size_number(sku_name: str) -> Optional[int]:
    match = re.match(
        r'^(?:Standard_|Basic_)?[A-Z]+(\d+)',
        sku_name or '',
        re.IGNORECASE
    )
    return int(match.group(1)) if match else None


def _gpu_reference_id(sku_name: str) -> Optional[str]:
    """Resolve the exact accelerator variant Azure documents for a VM size."""
    name = sku_name or ''
    upper = name.upper()
    if '_MI300X_' in upper:
        return 'MI300X_192GB'
    if '_V710_' in upper:
        return 'V710_24GB'
    if '_H100_' in upper:
        return 'H100_SXM_80GB' if upper.startswith('STANDARD_ND') else 'H100_NVL_94GB'
    if '_A100_' in upper:
        if re.match(r'^Standard_ND\d+amsr_A100_v4$', name):
            return 'A100_SXM_80GB'
        if upper.startswith('STANDARD_ND'):
            return 'A100_SXM_40GB'
        return 'A100_PCIE_80GB'
    if re.match(r'^Standard_ND\d+asr_v4$', name):
        return 'A100_SXM_40GB'
    if '_A10_' in upper:
        return 'A10_24GB'
    if '_T4_' in upper or re.match(r'^Standard_NC\d+as_T4_v3$', name):
        return 'T4_16GB'
    if re.match(r'^Standard_ND\d+rs_v2$', name):
        return 'V100_SXM2_32GB'
    if re.match(r'^Standard_NC\d+(?:r|s|rs)?_v3$', name):
        return 'V100_PCIE_16GB'
    if re.match(r'^Standard_N[CD]\d+(?:r|s|rs)?_v2$', name):
        return 'P100_16GB'
    if re.match(r'^Standard_ND\d+(?:r|s|rs)?$', name):
        return 'P40_24GB'
    if re.match(r'^Standard_NC\d+(?:r|s|rs)?$', name):
        return 'K80_12GB'
    if re.match(r'^Standard_NV\d+as_v4$', name):
        return 'MI25_16GB'
    if re.match(r'^Standard_NV\d+s?_v3$', name) or re.match(r'^Standard_NV\d+$', name):
        return 'M60_16GB'
    return None


def _gpu_allocation(sku_name: str, reported_count=0) -> float:
    """Return Azure's documented physical-GPU allocation for a VM size."""
    size = _gpu_size_number(sku_name)
    upper = (sku_name or '').upper()
    if size is not None and re.match(r'^STANDARD_NV\d+AS_V4$', upper):
        return {4: 0.125, 8: 0.25, 16: 0.5, 32: 1.0}.get(size, 0.0)
    if size is not None and '_A10_' in upper:
        return {6: 1 / 6, 12: 1 / 3, 18: 0.5, 36: 1.0, 72: 2.0}.get(size, 0.0)
    if size is not None and '_V710_' in upper:
        return {4: 1 / 6, 8: 1 / 3, 12: 0.5, 24: 1.0, 28: 1.0}.get(size, 0.0)
    if size is not None and (re.match(r'^STANDARD_NV\d+$', upper)):
        return {6: 0.5, 12: 1.0, 24: 2.0}.get(size, float(reported_count or 0))
    try:
        return float(reported_count or 0)
    except (TypeError, ValueError):
        return 0.0


def _gpu_weighted_score(metrics: Dict, profile: str) -> Optional[float]:
    """Calculate an A100-80GB-normalized score from precision-labelled peaks."""
    if profile == 'ai-compute':
        weights = {'fp16Tflops': 0.65, 'memoryBandwidthGBps': 0.20, 'memoryGB': 0.15}
    else:
        weights = {'fp32Tflops': 0.70, 'memoryBandwidthGBps': 0.20, 'memoryGB': 0.10}
    response_keys = {
        'memoryGB': 'gpuMemoryGB',
        'memoryBandwidthGBps': 'gpuMemoryBandwidthGBps',
        'fp32Tflops': 'gpuFp32Tflops',
        'fp16Tflops': 'gpuFp16Tflops',
    }
    if any(metrics.get(response_keys[key]) is None for key in weights):
        return None
    score = sum(
        (float(metrics[response_keys[key]]) / GPU_SCORE_BASELINE[key]) * weight
        for key, weight in weights.items()
    ) * 100
    return round(score, 1)


def _gpu_score_for_profile(metrics: Dict, profile: Optional[str]) -> Optional[float]:
    if profile == 'ai-compute':
        return metrics.get('gpuAiScore')
    if profile == 'graphics':
        return metrics.get('gpuGraphicsScore')
    return None


def get_gpu_performance(sku_name: str, reported_count=0) -> Optional[Dict]:
    """Return first-party-sourced, VM-level GPU metrics for a SKU."""
    reference_id = _gpu_reference_id(sku_name)
    if not reference_id:
        return None
    spec = GPU_PERFORMANCE_TABLE[reference_id]
    allocation = _gpu_allocation(sku_name, reported_count)
    if allocation <= 0:
        return None

    def total(key):
        value = spec.get(key)
        return round(float(value) * allocation, 2) if value is not None else None

    profile = _gpu_profile(sku_name)
    metrics = {
        'gpuReferenceId': reference_id,
        'gpuType': spec['model'],
        'gpuVendor': spec['vendor'],
        'gpuArchitecture': spec['architecture'],
        'gpuAllocation': round(allocation, 4),
        'gpuMemoryGB': total('memoryGB'),
        'gpuMemoryBandwidthGBps': total('memoryBandwidthGBps'),
        'gpuFp32Tflops': total('fp32Tflops'),
        'gpuFp16Tflops': total('fp16Tflops'),
        'gpuPerfProfile': profile,
        'gpuAzureSource': GPU_AZURE_SOURCES.get(
            'ND' if (sku_name or '').upper().startswith('STANDARD_ND') else
            'NC' if (sku_name or '').upper().startswith(('STANDARD_NC', 'STANDARD_NCC')) else
            'NV'
        ),
        'gpuHardwareSource': spec.get('hardwareSource'),
        'gpuAzureSourceScope': 'azure-sku-model-allocation-memory-topology',
        'gpuHardwareSourceScope': (
            'theoretical-dense-throughput-bandwidth'
            if spec.get('hardwareSource') else None
        ),
        'gpuPerformanceBasis': 'theoretical-dense-peak',
    }
    metrics['gpuAiScore'] = _gpu_weighted_score(metrics, 'ai-compute')
    metrics['gpuGraphicsScore'] = _gpu_weighted_score(metrics, 'graphics')
    metrics['gpuPerfScore'] = (
        metrics['gpuAiScore'] if profile == 'ai-compute' else metrics['gpuGraphicsScore']
    )
    return metrics


GPU_RESPONSE_FIELDS = (
    'gpuReferenceId', 'gpuType', 'gpuVendor', 'gpuArchitecture', 'gpuAllocation', 'gpuMemoryGB',
    'gpuMemoryBandwidthGBps', 'gpuFp32Tflops', 'gpuFp16Tflops',
    'gpuPerfProfile', 'gpuPerfScore', 'gpuAiScore', 'gpuGraphicsScore',
    'gpuAzureSource', 'gpuHardwareSource', 'gpuAzureSourceScope',
    'gpuHardwareSourceScope', 'gpuPerformanceBasis',
)


def _enrich_gpu_perf(data: Dict, sku_name: str, reported_count=None) -> None:
    """Apply current code mappings without fabricating metrics for non-GPU SKUs."""
    count = data.get('gpuCount', 0) if reported_count is None else reported_count
    gpu_perf = get_gpu_performance(sku_name, count)
    if not gpu_perf:
        return
    for field in GPU_RESPONSE_FIELDS:
        data[field] = gpu_perf.get(field)
    capabilities = data.get('capabilities')
    if isinstance(capabilities, dict):
        for field in GPU_RESPONSE_FIELDS:
            capabilities[field] = gpu_perf.get(field)

# Maps VM series prefixes to their CPU model identifiers (from azure-compute-docs specs files).
# Each series may land on multiple CPU models; we list them for averaging.
SERIES_CPU_MAP = {
    # General Purpose - Intel
    'Dv3': ['8272CL', '8171M', 'E5-2673 v4'],
    'Dsv3': ['8272CL', '8171M', 'E5-2673 v4'],
    'Dv4': ['8272CL'],
    'Dsv4': ['8272CL'],
    'Ddv4': ['8272CL'],
    'Ddsv4': ['8272CL'],
    'Dv5': ['8370C'],
    'Dsv5': ['8473C', '8370C', '8573C'],
    'Ddv5': ['8370C'],
    'Ddsv5': ['8370C'],
    'Dlsv5': ['8370C'],
    'Dldsv5': ['8370C'],
    'Dsv6': ['8473C', '8573C'],
    'Ddsv6': ['8473C', '8573C'],
    'Dlsv6': ['8473C', '8573C'],
    'Dldsv6': ['8473C', '8573C'],
    'Dsv7': ['8573C'],
    'Ddsv7': ['8573C'],
    'Dlsv7': ['8573C'],
    'Dldsv7': ['8573C'],
    # General Purpose - AMD
    'Dav4': ['7452'],
    'Dasv4': ['7452'],
    'Dasv5': ['7763'],
    'Dadsv5': ['7763'],
    'Dasv6': ['9004'],
    'Dadsv6': ['9004'],
    'Dalsv6': ['9004'],
    'Daldsv6': ['9004'],
    'Dasv7': ['9005'],
    'Dadsv7': ['9005'],
    'Dalsv7': ['9005'],
    'Daldsv7': ['9005'],
    # General Purpose - ARM
    'Dpsv5': ['Ampere Altra'],
    'Dpdsv5': ['Ampere Altra'],
    'Dplsv5': ['Ampere Altra'],
    'Dpldsv5': ['Ampere Altra'],
    'Dpsv6': ['Cobalt 100'],
    'Dpdsv6': ['Cobalt 100'],
    'Dplsv6': ['Cobalt 100'],
    'Dpldsv6': ['Cobalt 100'],
    # Memory Optimized - Intel
    'Ev3': ['8272CL', '8171M', 'E5-2673 v4'],
    'Esv3': ['8272CL', '8171M', 'E5-2673 v4'],
    'Ev4': ['8272CL'],
    'Esv4': ['8272CL'],
    'Edv4': ['8272CL'],
    'Edsv4': ['8272CL'],
    'Ev5': ['8370C'],
    'Esv5': ['8473C', '8370C', '8573C'],
    'Edv5': ['8370C'],
    'Edsv5': ['8370C'],
    'Esv6': ['8473C', '8573C'],
    'Edsv6': ['8473C', '8573C'],
    'Ensv6': ['8473C', '8573C'],
    'Endsv6': ['8473C', '8573C'],
    'Esv7': ['8573C'],
    'Edsv7': ['8573C'],
    # Memory Optimized - AMD
    'Eav4': ['7452'],
    'Easv4': ['7452'],
    'Easv5': ['7763'],
    'Eadsv5': ['7763'],
    'Easv6': ['9004'],
    'Eadsv6': ['9004'],
    'Easv7': ['9005'],
    'Eadsv7': ['9005'],
    # Memory Optimized - ARM
    'Epsv5': ['Ampere Altra'],
    'Epdsv5': ['Ampere Altra'],
    'Epsv6': ['Cobalt 100'],
    'Epdsv6': ['Cobalt 100'],
    # Memory Optimized - Specialty
    'Ebsv5': ['8370C'],
    'Ebdsv5': ['8370C', '8573C'],
    'Ebsv6': ['8573C'],
    'Ebdsv6': ['8573C'],
    'Msv2': ['8280M'],
    'Mdsv2': ['8280M'],
    'Msv3': ['8473C'],
    'Mdsv3': ['8473C'],
    'Mbsv3': ['8473C'],
    'Mbdsv3': ['8473C'],
    'Mv2': ['8280M'],
    # Compute Optimized - Intel
    'Fsv2': ['8272CL', '8370C', '8168'],
    'FXsv2': ['8370C'],
    'FXmdsv2': ['8370C'],
    # Compute Optimized - AMD
    'Fasv6': ['9004'],
    'Famsv6': ['9004'],
    'Falsv6': ['9004'],
    'Fasv7': ['9005'],
    'Fadsv7': ['9005'],
    'Falsv7': ['9005'],
    'Faldsv7': ['9005'],
    'Famsv7': ['9005'],
    'Famdsv7': ['9005'],
    # Storage Optimized
    'Lsv2': ['7551'],
    'Lasv3': ['7763'],
    'Lsv3': ['8370C'],
    'Lasv4': ['9004'],
    'Lsv4': ['8473C'],
    # Confidential - Intel
    'DCsv2': ['E-2288G'],
    'DCsv3': ['8370C'],
    'DCdsv3': ['8370C'],
    'DCesv6': ['8573C'],
    'DCedsv6': ['8573C'],
    # Confidential - AMD
    'DCasv5': ['7763'],
    'DCadsv5': ['7763'],
    'DCasv6': ['9004'],
    'DCadsv6': ['9004'],
    # Confidential - EC (AMD SEV-SNP)
    'ECasv5': ['7763'],
    'ECadsv5': ['7763'],
    'ECasv6': ['9004'],
    'ECadsv6': ['9004'],
    # B-series (burstable)
    'Bsv2': ['8370C'],
    'Basv2': ['7763'],
    'Bpsv2': ['Ampere Altra'],
    'Balsv2': ['7763'],
    'Blsv2': ['8370C'],
    'Batsv2': ['7763'],
    'Btsv2': ['8370C'],
    'Bplsv2': ['Ampere Altra'],
    'Bptsv2': ['Ampere Altra'],
    # HPC (including constrained-vCPU 'rs' variants)
    'HBv3': ['7V13'],
    'HBv4': ['9V004'],
    'HBv5': ['9V64H'],
    'HBv2': ['7V12'],
    'HBrsv3': ['7V13'],
    'HBrsv4': ['9V004'],
    'HBrsv5': ['9V64H'],
    'HBrsv2': ['7V12'],
    'HC': ['8168'],
    'HX': ['7V13'],
    'HXrs': ['7V13'],
    # Compute Optimized - FX additional
    'FXmsv2': ['8370C'],
    # Storage Optimized - additional
    'Laosv4': ['9004'],
    # Memory Optimized - M additional (including M-medium-memory variants)
    'Mmsv2': ['8280M'],
    'Mmsv3': ['8473C'],
    # Memory Optimized - v7
    'Ensv7': ['8573C'],
    'Endsv7': ['8573C'],
    'Epsv7': ['Cobalt 100'],
    'Epdsv7': ['Cobalt 100'],
    # Previous gen (for reference)
    'Dv2': ['8272CL', '8171M', 'E5-2673 v4', 'E5-2673 v3'],
    'DSv2': ['8272CL', '8171M', 'E5-2673 v4', 'E5-2673 v3'],
    'Av2': ['8272CL', '8171M', 'E5-2673 v4', 'E5-2673 v3'],
    # Old non-versioned series
    'D': ['E5-2673 v3'],
    'DS': ['E5-2673 v3'],
    'F': ['E5-2673 v3', 'E5-2673 v4'],
    'Fs': ['E5-2673 v3', 'E5-2673 v4'],
    'M': ['E5-2673 v4'],
    'Mms': ['E5-2673 v4'],
    'Ms': ['E5-2673 v4'],
    'G': ['E5-2673 v3'],
    'GS': ['E5-2673 v3'],
    'Gs': ['E5-2673 v3'],
    'L': ['E5-2673 v3'],
    'Ls': ['E5-2673 v3'],
    'B': ['E5-2673 v4', '8171M'],
    'Bms': ['E5-2673 v4', '8171M'],
    'Bs': ['E5-2673 v4', '8171M'],
    'Bls': ['E5-2673 v4', '8171M'],
    'DC': ['E-2176G'],
    'DCs': ['E-2176G'],
    'DCv2': ['E-2288G'],
    'EC': ['7763'],
    'FX': ['8370C'],
    'FXmds': ['8370C'],
    # Previous gen additional
    'Amv2': ['8272CL', '8171M', 'E5-2673 v4', 'E5-2673 v3'],
    'HCrs': ['8168'],
}

# Special CPU model identifiers for matching specs file content
_CPU_SPEC_PATTERNS = {
    'E-2288G': ['E-2288G'],
    'E-2176G': ['E-2176G'],
}


def _get_series_prefix(sku_name: str) -> Optional[str]:
    """
    Extract the series prefix from a SKU name for CPU mapping.
    E.g., 'Standard_D2s_v5' -> 'Dsv5', 'Standard_E96-24ads_v6' -> 'Eadsv6'
    """
    name = sku_name.replace('Standard_', '').replace('Basic_', '')
    # Remove constrained vCPU prefix (e.g., E96-24ads_v6 -> Eads_v6, HB120-16rs_v3 -> HBrs_v3)
    name = re.sub(r'^([A-Z]+)\d+-\d+', lambda m: m.group(1), name)
    # Drop qualifier segments that sit between the size and its version, e.g. the
    # accelerator in NC4as_T4_v3 / ND96isr_H100_v5 or the confidential-compute
    # marker in DC32as_cc_v5. They describe the attached device or feature, not
    # the host CPU, and would otherwise stop the version pattern from matching --
    # sending the size to the family-only fallback and the wrong CPU entirely.
    name = re.sub(r'(?:_(?![Vv]\d+$)[A-Za-z0-9]+)+(?=_[Vv]\d+$)', '', name)
    # Match pattern: letter(s) + optional digits + letter modifiers + _v + version
    match = re.match(r'^([A-Z]+)[0-9]*([a-z]*)_v(\d+)', name, re.IGNORECASE)
    if match:
        family = match.group(1)
        modifiers = match.group(2)
        version = match.group(3)
        prefix = f"{family}{modifiers}v{version}"
        if prefix in SERIES_CPU_MAP:
            return prefix
        # The 'i' additive feature means "isolated" -- a dedicated-host variant of
        # the same silicon (Eisv5 is an isolated Esv5), so it is never mapped
        # separately. Drop it and reuse the base series' CPU.
        if 'i' in modifiers:
            isolated_base = f"{family}{modifiers.replace('i', '', 1)}v{version}"
            if isolated_base in SERIES_CPU_MAP:
                return isolated_base
        return prefix
    # Handle non-versioned series (HC, HB, M, etc.)
    match = re.match(r'^([A-Z]+)[0-9]*([a-z]*)', name, re.IGNORECASE)
    if match:
        family = match.group(1)
        modifiers = match.group(2)
        prefix = f"{family}{modifiers}"
        if prefix in SERIES_CPU_MAP:
            return prefix
        # Try without modifiers (HC44rs -> HC)
        if family in SERIES_CPU_MAP:
            return family
    return None


def get_cpu_performance(sku_name: str) -> Optional[Dict]:
    """
    Get CPU performance data for a SKU.
    Returns dict with 'score', 'generation', 'year', 'cpuModels' or None if unknown.
    """
    series = _get_series_prefix(sku_name)
    if not series or series not in SERIES_CPU_MAP:
        return None

    cpu_ids = SERIES_CPU_MAP[series]
    scores = []
    generations = []
    for cpu_id in cpu_ids:
        if cpu_id in CPU_PERFORMANCE_TABLE:
            entry = CPU_PERFORMANCE_TABLE[cpu_id]
            scores.append(entry['score'])
            generations.append(entry['generation'])

    if not scores:
        return None

    avg_score = round(sum(scores) / len(scores))
    # Use the most common/newest generation name
    primary_gen = generations[0] if len(set(generations)) > 1 else generations[0]

    return {
        'score': avg_score,
        'generation': primary_gen,
        'year': CPU_PERFORMANCE_TABLE[cpu_ids[0]]['year'],
        'cpuModels': cpu_ids,
    }


def _enrich_cpu_perf(data: Dict, sku_name: str) -> None:
    """Fill in cpuPerfScore/cpuGeneration on a response dict, always using the code mapping as source of truth."""
    cpu_perf = get_cpu_performance(sku_name)
    if cpu_perf:
        data['cpuPerfScore'] = cpu_perf['score']
        data['cpuGeneration'] = cpu_perf['generation']


def _enrich_network_bw(data: Dict, sku_name: str) -> None:
    """Fill in networkBandwidthMbps from the static fallback table if missing from cache."""
    if data.get('networkBandwidthMbps') is None:
        bw = PREVIOUS_GEN_BANDWIDTH.get(sku_name)
        if bw is not None:
            data['networkBandwidthMbps'] = bw
            # Also enrich capabilities dict if present
            caps = data.get('capabilities')
            if isinstance(caps, dict) and caps.get('networkBandwidthMbps') is None:
                caps['networkBandwidthMbps'] = bw


def seed_cpu_performance_table(table_service: TableServiceClient) -> None:
    """Seed the cpuperf table in Azure Table Storage with the reference data."""
    table_name = "cpuperf"
    try:
        table_service.create_table_if_not_exists(table_name)
    except Exception as e:
        logging.warning(f"Failed to create cpuperf table: {e}")
        return

    table_client = table_service.get_table_client(table_name)

    # Upsert all CPU model entries
    for cpu_id, data in CPU_PERFORMANCE_TABLE.items():
        entity = {
            'PartitionKey': 'cpumodel',
            'RowKey': cpu_id,
            'score': data['score'],
            'generation': data['generation'],
            'year': data['year'],
        }
        try:
            table_client.upsert_entity(entity)
        except Exception as e:
            logging.warning(f"Failed to upsert CPU perf entry {cpu_id}: {e}")

    # Upsert series mapping entries
    for series, cpu_ids in SERIES_CPU_MAP.items():
        entity = {
            'PartitionKey': 'series',
            'RowKey': series,
            'cpuModels': json.dumps(cpu_ids),
        }
        try:
            table_client.upsert_entity(entity)
        except Exception as e:
            logging.warning(f"Failed to upsert series mapping {series}: {e}")

    logging.info(f"Seeded cpuperf table: {len(CPU_PERFORMANCE_TABLE)} CPU models, {len(SERIES_CPU_MAP)} series mappings")


def seed_gpu_performance_table(table_service: TableServiceClient) -> None:
    """Seed inspectable first-party GPU reference records."""
    table_name = "gpuperf"
    try:
        table_service.create_table_if_not_exists(table_name)
    except Exception as e:
        logging.warning(f"Failed to create gpuperf table: {e}")
        return

    table_client = table_service.get_table_client(table_name)
    for reference_id, data in GPU_PERFORMANCE_TABLE.items():
        entity = {
            'PartitionKey': 'gpumodel',
            'RowKey': reference_id,
            'model': data['model'],
            'vendor': data['vendor'],
            'architecture': data['architecture'],
            'memoryGB': data['memoryGB'],
            'sourceScope': 'hardware-specification',
        }
        for field in ('memoryBandwidthGBps', 'fp32Tflops', 'fp16Tflops', 'hardwareSource'):
            if data.get(field) is not None:
                entity[field] = data[field]
        try:
            table_client.upsert_entity(entity)
        except Exception as e:
            logging.warning(f"Failed to upsert GPU perf entry {reference_id}: {e}")
    for family, source_url in GPU_AZURE_SOURCES.items():
        try:
            table_client.upsert_entity({
                'PartitionKey': 'azuresource',
                'RowKey': family,
                'sourceUrl': source_url,
                'sourceScope': 'azure-sku-model-allocation-memory-topology',
            })
        except Exception as e:
            logging.warning(f"Failed to upsert GPU Azure source {family}: {e}")
    logging.info(
        f"Seeded gpuperf table: {len(GPU_PERFORMANCE_TABLE)} GPU models, "
        f"{len(GPU_AZURE_SOURCES)} Azure source records"
    )


def _price_changed(old, new) -> bool:
    """True if a tracked price differs (rounded to 6 dp) from the prior value.
    A None<->value transition counts as a change; None==None does not."""
    if old is None and new is None:
        return False
    if old is None or new is None:
        return True
    return round(float(old), 6) != round(float(new), 6)


def record_price_history(history_client, region: str, entities: List[Dict],
                         existing_prices: Dict[str, tuple]) -> int:
    """
    Write a price-history snapshot row (I-G) for each SKU whose Linux/Windows/Spot
    USD hourly price changed vs the previously-cached value. On-change only keeps the
    table sparse. PartitionKey = "{region}|{sku}", RowKey = today's UTC date.
    Returns the number of history rows written.
    """
    today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    written = 0
    for entity in entities:
        name = entity.get('RowKey')
        linux = entity.get('hourlyPriceUSD')
        # No Linux price -> nothing meaningful to record
        if linux is None:
            continue
        windows = entity.get('hourlyPriceUSDWindows')
        spot = entity.get('spotHourlyPriceUSD')

        old = existing_prices.get(name)
        if old is not None:
            old_linux, old_windows, old_spot = old
            if not (_price_changed(old_linux, linux)
                    or _price_changed(old_windows, windows)
                    or _price_changed(old_spot, spot)):
                continue  # unchanged — skip

        row = {
            'PartitionKey': f"{region}|{name}",
            'RowKey': today,
            'hourlyLinuxUSD': linux,
        }
        # Only write present values — None coerces to 0 in Table Storage
        if windows is not None:
            row['hourlyWindowsUSD'] = windows
        if spot is not None:
            row['hourlySpotUSD'] = spot
        try:
            history_client.upsert_entity(row)
            written += 1
        except Exception as e:
            logging.warning(f"Failed to write price history for {name} in {region}: {e}")
    if written:
        logging.info(f"Recorded {written} price-history changes for {region}")
    return written


def prune_price_history(history_client, retention_days: int = HISTORY_RETENTION_DAYS) -> int:
    """
    Delete price-history rows older than the retention window, but keep the single
    newest pre-cutoff row per SKU partition as a carry-forward anchor (so a SKU whose
    price last changed before the cutoff still has a baseline point). Returns rows deleted.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).strftime('%Y-%m-%d')
    deleted = 0
    try:
        # RowKey is an ISO date string, so lexical comparison == chronological
        stale = history_client.query_entities(
            query_filter=f"RowKey lt '{cutoff}'",
            select=['PartitionKey', 'RowKey']
        )
        # Group stale rows per partition to preserve the newest as an anchor
        by_partition: Dict[str, List[str]] = {}
        for e in stale:
            by_partition.setdefault(e['PartitionKey'], []).append(e['RowKey'])
        for pk, rowkeys in by_partition.items():
            rowkeys.sort()  # ascending date; last is newest pre-cutoff -> keep as anchor
            for rk in rowkeys[:-1]:
                try:
                    history_client.delete_entity(partition_key=pk, row_key=rk)
                    deleted += 1
                except Exception as e:
                    logging.warning(f"Failed to prune history {pk}/{rk}: {e}")
    except Exception as e:
        logging.warning(f"Price-history prune query failed: {e}")
    if deleted:
        logging.info(f"Pruned {deleted} price-history rows older than {cutoff}")
    return deleted


def refresh_region(region: str, subscription_id: str, token: str, table_client, network_bw: Dict[str, int] = None, history_client=None) -> tuple:
    """
    Refresh SKU data for a specific region
    Fetches SKU data and pricing concurrently for performance
    Returns (number of SKUs updated, coverage stats dict)
    """
    if network_bw is None:
        network_bw = {}
    # Get VM SKUs from Azure Management API
    api_version = '2021-07-01'
    url = f"https://management.azure.com/subscriptions/{subscription_id}/providers/Microsoft.Compute/skus?api-version={api_version}&$filter=location eq '{region}'"
    
    skus = [s for s in arm_collection(url, token) if s.get('resourceType') == 'virtualMachines']
    
    # Filter out Promo SKUs — identical hardware to base SKU, adds noise without value
    skus = [s for s in skus if not s.get('name', '').endswith('_Promo')]
    if not skus:
        logging.warning('Compute returned no VM sizes for %s; preserving any cached rows', region)
        return 0, _compute_region_coverage(region, [])
    
    logging.info(f"Fetching pricing for {len(skus)} SKUs in {region} via bulk API call...")

    # Fetch all pricing for the region in one paginated bulk call.
    # require_complete=True: a truncated fetch must abort the refresh rather
    # than overwrite cached prices with nulls and record phantom history points.
    pricing_data = fetch_bulk_region_pricing(region, require_complete=True)

    entities = []
    failed_processing = []
    timestamp = datetime.now(timezone.utc).isoformat()

    for sku in skus:
        try:
            capabilities = extract_capabilities_for_cache(sku)
            cpu_vendor = detect_cpu_vendor(sku['name'], capabilities.get('architecture', 'x64'))
            pricing = pricing_data.get(sku['name'])
            zones = get_availability_zones(sku, region)

            entity = {
                'PartitionKey': region,
                'RowKey': sku['name'],
                'name': sku['name'],
                'vCPUs': capabilities['vCPUs'],
                'memoryGB': capabilities['memoryGB'],
                'maxDataDisks': capabilities['maxDataDisks'],
                'maxNics': capabilities['maxNics'],
                'uncachedDiskIOPS': capabilities['uncachedDiskIOPS'],
                'uncachedDiskBytesPerSecond': capabilities['uncachedDiskBytesPerSecond'],
                'gpuCount': capabilities['gpuCount'],
                'gpuType': capabilities['gpuType'] or '',
                'premiumIO': capabilities['premiumIO'],
                'acceleratedNetworking': capabilities['acceleratedNetworking'],
                'encryptionAtHost': capabilities['encryptionAtHost'],
                'ephemeralOSDisk': capabilities['ephemeralOSDisk'],
                'nvme': capabilities['nvme'],
                'hasTempDisk': capabilities.get('hasTempDisk') is True,
                'hasTempDiskKnown': capabilities.get('hasTempDisk') is not None,
                'architecture': capabilities['architecture'],
                'cpuVendor': cpu_vendor,
                'osVhdSizeMB': capabilities['osVhdSizeMB'],
                'hyperVGenerations': capabilities['hyperVGenerations'],
                'acu': capabilities['acu'],
                'vCPUsPerCore': capabilities['vCPUsPerCore'],
                'diskControllerTypes': capabilities['diskControllerTypes'],
                'rdmaEnabled': capabilities['rdmaEnabled'],
                'confidentialComputingType': capabilities['confidentialComputingType'],
                'trustedLaunch': capabilities['trustedLaunch'],
                'browseCapabilitiesJson': capabilities['browseCapabilitiesJson'],
                'browseZonesKnown': isinstance(sku.get('locationInfo'), list),
                'hourlyPriceUSD': pricing['hourlyPrice'] if pricing else None,
                'monthlyPriceUSD': pricing['monthlyPrice'] if pricing else None,
                'hourlyPriceUSDWindows': pricing.get('hourlyPriceWindows') if pricing else None,
                'monthlyPriceUSDWindows': pricing.get('monthlyPriceWindows') if pricing else None,
                'spotHourlyPriceUSD': pricing.get('spotHourly') if pricing else None,
                'spotMonthlyPriceUSD': pricing.get('spotMonthly') if pricing else None,
                'ri1YearHourlyUSD': pricing.get('ri1YearHourly') if pricing else None,
                'ri1YearMonthlyUSD': pricing.get('ri1YearMonthly') if pricing else None,
                'ri3YearHourlyUSD': pricing.get('ri3YearHourly') if pricing else None,
                'ri3YearMonthlyUSD': pricing.get('ri3YearMonthly') if pricing else None,
                'ri1YearHourlyUSDWindows': pricing.get('ri1YearHourlyWindows') if pricing else None,
                'ri1YearMonthlyUSDWindows': pricing.get('ri1YearMonthlyWindows') if pricing else None,
                'ri3YearHourlyUSDWindows': pricing.get('ri3YearHourlyWindows') if pricing else None,
                'ri3YearMonthlyUSDWindows': pricing.get('ri3YearMonthlyWindows') if pricing else None,
                'pricingCurrency': pricing['currency'] if pricing else 'USD',
                'pricingLastUpdated': timestamp,
                'availabilityZones': ','.join(zones) if zones else '',
                'lastUpdated': timestamp,
                **_savings_plan_cache_fields(pricing),
            }
            # Only include networkBandwidthMbps when we have actual data —
            # writing None to Table Storage coerces to integer 0
            bw = network_bw.get(sku['name'])
            # Constrained-vCPU variants share the same NIC as the base SKU
            if bw is None:
                base_name = _get_constrained_base_sku(sku['name'])
                if base_name:
                    bw = network_bw.get(base_name)
            if bw is not None:
                entity['networkBandwidthMbps'] = bw
            entity['browseNetworkBandwidthKnown'] = bw is not None
            # Add CPU performance data
            cpu_perf = get_cpu_performance(sku['name'])
            if cpu_perf:
                entity['cpuPerfScore'] = cpu_perf['score']
                entity['cpuGeneration'] = cpu_perf['generation']
            gpu_perf = get_gpu_performance(sku['name'], capabilities['gpuCount'])
            if gpu_perf:
                for field in GPU_RESPONSE_FIELDS:
                    value = gpu_perf.get(field)
                    if value is not None:
                        entity[field] = value
            entities.append(entity)

        except Exception as e:
            failed_processing.append(sku.get('name', 'unknown'))
            logging.error(f"Failed to process SKU {sku.get('name', 'unknown')}: {e}")

    if failed_processing:
        raise RuntimeError(f'Failed to process {len(failed_processing)} SKUs for {region}')

    # Capture the currently-cached prices BEFORE upserting today's values so we can
    # detect price changes for the on-change price-history snapshot (I-G).
    existing_prices = {}
    if history_client is not None:
        try:
            for e in table_client.query_entities(
                query_filter=f"PartitionKey eq '{region}'",
                select=['RowKey', 'hourlyPriceUSD', 'hourlyPriceUSDWindows', 'spotHourlyPriceUSD']
            ):
                existing_prices[e['RowKey']] = (
                    e.get('hourlyPriceUSD'),
                    e.get('hourlyPriceUSDWindows'),
                    e.get('spotHourlyPriceUSD'),
                )
        except Exception as e:
            logging.warning(f"Failed to read existing prices for history in {region}: {e}")

    # Batch upsert in groups of 100 (Azure Table Storage transaction limit)
    count = 0
    failed_upserts = []
    BATCH_SIZE = 100
    for i in range(0, len(entities), BATCH_SIZE):
        batch = entities[i:i + BATCH_SIZE]
        try:
            table_client.submit_transaction([("upsert", _table_safe(e)) for e in batch])
            count += len(batch)
        except Exception as e:
            logging.warning(f"Batch upsert failed for {region} batch {i // BATCH_SIZE}, falling back to individual upserts: {e}")
            for entity in batch:
                try:
                    table_client.upsert_entity(_table_safe(entity))
                    count += 1
                except Exception as e2:
                    logging.warning(f"Failed to upsert {entity.get('RowKey')}: {e2}")
                    failed_upserts.append(entity.get('RowKey'))

    # A SKU that fails to upsert disappears from the site entirely, so this is an
    # error rather than a warning -- it is a silent coverage loss, not a degraded row.
    if failed_upserts:
        logging.error(
            f"{len(failed_upserts)} of {len(entities)} SKUs in {region} failed to persist "
            f"and are missing from the catalog: {', '.join(sorted(failed_upserts)[:10])}"
        )

    # Record on-change price-history snapshots (I-G)
    if history_client is not None:
        try:
            record_price_history(history_client, region, entities, existing_prices)
        except Exception as e:
            logging.warning(f"Failed to record price history for {region}: {e}")
    
    # Prune SKUs that no longer exist in the Azure API for this region
    api_sku_names = {s['name'] for s in skus}
    try:
        cached_entities = table_client.query_entities(
            query_filter=f"PartitionKey eq '{region}'",
            select=['RowKey']
        )
        pruned = 0
        for entity in cached_entities:
            if entity['RowKey'] not in api_sku_names:
                table_client.delete_entity(partition_key=region, row_key=entity['RowKey'])
                logging.info(f"Pruned retired SKU: {entity['RowKey']} in {region}")
                pruned += 1
        if pruned:
            logging.info(f"Pruned {pruned} retired SKUs from {region}")
    except Exception as e:
        logging.warning(f"Failed to prune stale SKUs for {region}: {e}")
    
    # Compute coverage stats for this region
    coverage = _compute_region_coverage(region, entities)
    coverage['skusPersisted'] = count
    coverage['skusFailedToPersist'] = len(failed_upserts)
    if failed_upserts:
        coverage['failedToPersistSkus'] = sorted(failed_upserts)[:50]

    return count, coverage


INT32_MAX = 2147483647


def _plain_value(value):
    """Unwrap an Edm.Int64 EntityProperty back to a plain Python int."""
    return value.value if isinstance(value, EntityProperty) else value


def _unwrap_entity(entity):
    """
    Azure Table Storage round-trips Edm.Int64 columns back as EntityProperty
    objects rather than plain ints. Downstream code does arithmetic, comparison
    and str() on these values, so normalise every entity as it leaves storage.
    """
    if entity is None:
        return None
    return {key: _plain_value(value) for key, value in entity.items()}


def _table_safe(entity: dict) -> dict:
    """
    Azure Table Storage defaults Python ints to Edm.Int32 and rejects anything
    larger, which previously failed the whole entity upsert -- silently dropping
    every high-throughput VM size (D128/D160/D192 v6/v7 and other large sizes)
    from the catalog. Tag oversized values as Edm.Int64 so they persist.

    Applied only at write time: EntityProperty does not support comparison with
    int, so callers that inspect the entity keep working with plain numbers.
    """
    safe = {}
    for key, value in entity.items():
        if isinstance(value, int) and not isinstance(value, bool) and abs(value) > INT32_MAX:
            safe[key] = EntityProperty(value, EdmType.INT64)
        else:
            safe[key] = value
    return safe


def _get_constrained_base_sku(name: str) -> Optional[str]:
    """
    For constrained-vCPU SKUs (e.g., Standard_E96-24ads_v6), return the base SKU name
    (e.g., Standard_E96ads_v6). Returns None if not a constrained variant.
    Constrained SKUs have the pattern: Standard_{family}{totalCPU}-{constrainedCPU}{suffix}
    """
    match = re.match(r'^(Standard_[A-Z]+\d+)-\d+(.+)$', name)
    if match:
        return match.group(1) + match.group(2)
    return None


def _is_previous_gen_sku(name: str) -> bool:
    """Check if a SKU is previous-gen/retiring with no official network BW docs."""
    # Original D-series (D1-D14, not Dv2+) — retirement announced
    if re.match(r'^Standard_D\d+$', name):
        return True
    # Original DS-series (DS1-DS14)
    if re.match(r'^Standard_DS\d+$', name):
        return True
    # Original B1ls (only B1ls2 in current docs)
    if name == 'Standard_B1ls':
        return True
    return False


def _is_retired_no_pricing_sku(name: str) -> bool:
    """Check if a SKU is retired/restricted with no pricing in any API source."""
    # G-series (Standard_G1-G5, GS1-GS5) — limited regional availability
    if re.match(r'^Standard_G\d+$', name) or re.match(r'^Standard_GS\d+$', name):
        return True
    # G-series constrained variants (GS4-4, GS4-8, GS5-8, GS5-16)
    if re.match(r'^Standard_GS\d+-\d+$', name):
        return True
    # NV v2 series (NV6s_v2, NV12s_v2, NV24s_v2)
    if re.match(r'^Standard_NV\d+s_v2$', name):
        return True
    # Old L-series (L4s-L32s, not Lsv2/Lsv3+)
    if re.match(r'^Standard_L\d+s$', name):
        return True
    # E96ias_v4 — isolated/dedicated, no public pricing
    if name == 'Standard_E96ias_v4':
        return True
    return False


# ============================================================================
# VM SKU Retirement Data
# Source: https://github.com/MicrosoftDocs/azure-compute-docs/blob/main/articles/virtual-machines/sizes/retirement/retired-sizes-list.md
#
# Mirrored in $script:VmRetirementInfo (powershell-script/Compare-AzureVms.ps1) --
# same patterns, same order. Validate with scripts/check_sku_lifecycle.py.
# Maintenance procedure: docs/sku-lifecycle-runbook.md
#
# Ordering matters (first match wins): narrower patterns -- constrained-vCPU
# '-N' variants and letter-suffixed sizes -- must precede the general pattern
# for their series, or they are permanently shadowed.
# ============================================================================
VM_RETIREMENT_INFO = [
    # General Purpose
    {'pattern': r'^Standard_D\d+$', 'status': 'Announced', 'retirementDate': '2028-05-01',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/migration/sizes/d-ds-dv2-dsv2-ls-series-migration-guide'},
    {'pattern': r'^Standard_DS\d+$', 'status': 'Announced', 'retirementDate': '2028-05-01',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/migration/sizes/d-ds-dv2-dsv2-ls-series-migration-guide'},
    {'pattern': r'^Standard_D\d+_v2$', 'status': 'Announced', 'retirementDate': '2028-05-01',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/migration/sizes/d-ds-dv2-dsv2-ls-series-migration-guide'},
    # Note the (-\d+)? group: constrained-vCPU variants (e.g. Standard_DS11-1_v2)
    # retire with their parent series and must match here too.
    {'pattern': r'^Standard_DS\d+(-\d+)?_v2$', 'status': 'Announced', 'retirementDate': '2028-05-01',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/migration/sizes/d-ds-dv2-dsv2-ls-series-migration-guide'},
    {'pattern': r'^Standard_A\d+m?_v2$', 'status': 'Announced', 'retirementDate': '2028-11-15',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/migration/sizes/d-ds-dv2-dsv2-ls-series-migration-guide'},
    # Narrower B-series pattern must precede the general one: '[a-z]*' would
    # otherwise absorb 'l' and leave this entry permanently shadowed.
    {'pattern': r'^Standard_B\d+ls$', 'status': 'Announced', 'retirementDate': '2028-11-15',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/migration/sizes/d-ds-dv2-dsv2-ls-series-migration-guide'},
    {'pattern': r'^Standard_B\d+[a-z]*s$', 'status': 'Announced', 'retirementDate': '2028-11-15',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/migration/sizes/d-ds-dv2-dsv2-ls-series-migration-guide'},
    # Compute Optimized
    {'pattern': r'^Standard_F\d+$', 'status': 'Announced', 'retirementDate': '2028-11-15',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/migration/sizes/d-ds-dv2-dsv2-ls-series-migration-guide'},
    {'pattern': r'^Standard_F\d+s$', 'status': 'Announced', 'retirementDate': '2028-11-15',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/migration/sizes/d-ds-dv2-dsv2-ls-series-migration-guide'},
    {'pattern': r'^Standard_F\d+s_v2$', 'status': 'Announced', 'retirementDate': '2028-11-15',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/migration/sizes/d-ds-dv2-dsv2-ls-series-migration-guide'},
    # Memory Optimized
    {'pattern': r'^Standard_G\d+$', 'status': 'Announced', 'retirementDate': '2028-11-15',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/migration/sizes/d-ds-dv2-dsv2-ls-series-migration-guide'},
    {'pattern': r'^Standard_GS\d+(-\d+)?$', 'status': 'Announced', 'retirementDate': '2028-11-15',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/migration/sizes/d-ds-dv2-dsv2-ls-series-migration-guide'},
    {'pattern': r'^Standard_M192idms_v2$', 'status': 'Announced', 'retirementDate': '2027-03-31',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/sizes/retirement/msv2-mdsv2-retirement'},
    {'pattern': r'^Standard_M192ids_v2$', 'status': 'Announced', 'retirementDate': '2027-03-31',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/sizes/retirement/msv2-mdsv2-retirement'},
    {'pattern': r'^Standard_M192ims_v2$', 'status': 'Announced', 'retirementDate': '2027-03-31',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/sizes/retirement/msv2-mdsv2-retirement'},
    {'pattern': r'^Standard_M192is_v2$', 'status': 'Announced', 'retirementDate': '2027-03-31',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/sizes/retirement/msv2-mdsv2-retirement'},
    # Storage Optimized
    {'pattern': r'^Standard_L\d+s$', 'status': 'Announced', 'retirementDate': '2028-05-01',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/migration/sizes/d-ds-dv2-dsv2-ls-series-migration-guide'},
    {'pattern': r'^Standard_L\d+s_v2$', 'status': 'Announced', 'retirementDate': '2028-11-15',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/migration/sizes/d-ds-dv2-dsv2-ls-series-migration-guide'},
    # GPU - Retired
    {'pattern': r'^Standard_NC24rs_v3$', 'status': 'Retired', 'retirementDate': '2025-09-30',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/ncv3-nc24rs-retirement'},
    {'pattern': r'^Standard_NC\d+s?_v3$', 'status': 'Retired', 'retirementDate': '2025-09-30',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/ncv3-retirement'},
    # GPU - Announced
    {'pattern': r'^Standard_NV\d+s?_v3$', 'status': 'Announced', 'retirementDate': '2026-09-30',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/sizes/gpu-accelerated/nvv3-series-retirement'},
    {'pattern': r'^Standard_NV\d+as_v4$', 'status': 'Announced', 'retirementDate': '2026-09-30',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/sizes/gpu-accelerated/nvv4-retirement'},
    # FPGA
    {'pattern': r'^Standard_NP\d+s$', 'status': 'Announced', 'retirementDate': '2027-05-31',
     'migrationGuideUrl': 'https://learn.microsoft.com/azure/virtual-machines/sizes/retirement/np-series-retirement'},
]


def _get_retirement_info(sku_name: str) -> Optional[Dict]:
    """
    Check if a SKU is announced for retirement or already retired.
    Returns dict with {status, retirementDate, migrationGuideUrl} or None.
    """
    for entry in VM_RETIREMENT_INFO:
        if re.match(entry['pattern'], sku_name):
            return {
                'retirementStatus': entry['status'],
                'retirementDate': entry['retirementDate'],
                'migrationGuideUrl': entry['migrationGuideUrl']
            }
    return None


def _retirement_penalty(sku_name: str) -> float:
    """
    Calculate a similarity score penalty for retiring/retired SKUs.
    Returns a negative value to subtract from the similarity score.
    """
    info = _get_retirement_info(sku_name)
    if not info:
        return 0.0

    if info['retirementStatus'] == 'Retired':
        return 15.0

    # For 'Announced' status, scale penalty by time until retirement
    try:
        retirement_date = datetime.strptime(info['retirementDate'], '%Y-%m-%d').replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        months_remaining = (retirement_date - now).days / 30.44
        if months_remaining <= 6:
            return 10.0
        elif months_remaining <= 12:
            return 5.0
        else:
            return 2.0
    except (ValueError, TypeError):
        return 2.0


# ============================================================================
# VM SKU Growth Restriction (capacity limitation) Data
# Source: https://learn.microsoft.com/azure/virtual-machines/migration/sizes/previous-gen-series-capacity-limitations
# Doc ms.date: 08/03/2026 -- refresh this table when the article changes.
#
# NOTE: growth restriction is ORTHOGONAL to retirement. Microsoft explicitly
# states the Dv3/Ev3 and Dv4/Ev4 families are NOT retired and remain fully
# supported; they simply cannot receive additional quota. A SKU may be
# retiring, growth-restricted, both, or neither. As of the last reconciliation
# run, 102 SKUs in eastus across 13 series carry BOTH flags.
#
# When a restricted series is later announced for retirement, ADD a retirement
# entry and LEAVE this table untouched -- see docs/sku-lifecycle-runbook.md.
# Mirrored in $script:VmGrowthRestrictionInfo (Compare-AzureVms.ps1).
# ============================================================================
GROWTH_RESTRICTION_DOC_URL = 'https://learn.microsoft.com/azure/virtual-machines/migration/sizes/previous-gen-series-capacity-limitations'
GROWTH_RESTRICTION_EFFECTIVE_DATE = '2026-07-01'

VM_GROWTH_RESTRICTION_INFO = [
    # --- Compute optimized ---
    {'pattern': r'^Standard_F\d+$', 'series': 'F', 'category': 'Compute optimized',
     'recommendedTargets': ['Fsv6', 'Fasv6']},
    {'pattern': r'^Standard_F\d+s$', 'series': 'Fs', 'category': 'Compute optimized',
     'recommendedTargets': ['Fsv6', 'Fasv6']},
    {'pattern': r'^Standard_F\d+s_v2$', 'series': 'Fsv2', 'category': 'Compute optimized',
     'recommendedTargets': ['Fsv6', 'Fasv6']},
    # --- General purpose ---
    {'pattern': r'^Standard_D\d+$', 'series': 'D', 'category': 'General purpose',
     'recommendedTargets': ['Dsv5', 'Dsv6', 'Dsv7']},
    {'pattern': r'^Standard_DS\d+(-\d+)?$', 'series': 'Ds', 'category': 'General purpose',
     'recommendedTargets': ['Dsv5', 'Dsv6', 'Dsv7']},
    {'pattern': r'^Standard_D\d+_v2$', 'series': 'Dv2', 'category': 'General purpose',
     'recommendedTargets': ['Dsv5', 'Dsv6', 'Dsv7']},
    {'pattern': r'^Standard_DS\d+(-\d+)?_v2$', 'series': 'Dsv2', 'category': 'General purpose',
     'recommendedTargets': ['Dsv5', 'Dsv6', 'Dsv7']},
    {'pattern': r'^Standard_D\d+_v3$', 'series': 'Dv3', 'category': 'General purpose',
     'recommendedTargets': ['Dv5', 'Dv6', 'Dv7']},
    {'pattern': r'^Standard_D\d+(-\d+)?s_v3$', 'series': 'Dsv3', 'category': 'General purpose',
     'recommendedTargets': ['Dsv5', 'Dsv6', 'Dsv7']},
    {'pattern': r'^Standard_D\d+_v4$', 'series': 'Dv4', 'category': 'General purpose',
     'recommendedTargets': ['Dv5', 'Dv6', 'Dv7']},
    {'pattern': r'^Standard_D\d+(-\d+)?s_v4$', 'series': 'Dsv4', 'category': 'General purpose',
     'recommendedTargets': ['Dsv5', 'Dsv6', 'Dsv7']},
    {'pattern': r'^Standard_D\d+d_v4$', 'series': 'Ddv4', 'category': 'General purpose',
     'recommendedTargets': ['Ddv5', 'Ddv6', 'Ddv7']},
    {'pattern': r'^Standard_D\d+(-\d+)?ds_v4$', 'series': 'Ddsv4', 'category': 'General purpose',
     'recommendedTargets': ['Ddsv5', 'Ddsv6', 'Ddsv7']},
    {'pattern': r'^Standard_D\d+a_v4$', 'series': 'Dav4', 'category': 'General purpose',
     'recommendedTargets': ['Dasv5', 'Dasv6']},
    {'pattern': r'^Standard_D\d+(-\d+)?as_v4$', 'series': 'Dasv4', 'category': 'General purpose',
     'recommendedTargets': ['Dasv5', 'Dasv6']},
    {'pattern': r'^Standard_D\d+ad_v4$', 'series': 'Ddav4', 'category': 'General purpose',
     'recommendedTargets': ['Dadsv5', 'Dadsv6']},
    {'pattern': r'^Standard_D\d+(-\d+)?ads_v4$', 'series': 'Ddav4', 'category': 'General purpose',
     'recommendedTargets': ['Dadsv5', 'Dadsv6']},
    {'pattern': r'^Standard_B\d+[a-z]*s$', 'series': 'B / Bs', 'category': 'General purpose',
     'recommendedTargets': ['Bsv2', 'Dsv5']},
    {'pattern': r'^Standard_A\d+m?_v2$', 'series': 'Av2 / Amv2', 'category': 'General purpose',
     'recommendedTargets': ['Dsv5', 'Dsv6']},
    # --- Memory optimized ---
    {'pattern': r'^Standard_E\d+i?_v3$', 'series': 'Ev3', 'category': 'Memory optimized',
     'recommendedTargets': ['Ev5', 'Esv6', 'Esv7']},
    {'pattern': r'^Standard_E\d+(-\d+)?i?s_v3$', 'series': 'Esv3', 'category': 'Memory optimized',
     'recommendedTargets': ['Esv5', 'Esv6', 'Esv7']},
    {'pattern': r'^Standard_E\d+i?_v4$', 'series': 'Ev4', 'category': 'Memory optimized',
     'recommendedTargets': ['Ev5', 'Esv6', 'Esv7']},
    {'pattern': r'^Standard_E\d+(-\d+)?i?s_v4$', 'series': 'Esv4', 'category': 'Memory optimized',
     'recommendedTargets': ['Esv5', 'Esv6', 'Esv7']},
    {'pattern': r'^Standard_E\d+i?d_v4$', 'series': 'Edv4', 'category': 'Memory optimized',
     'recommendedTargets': ['Edsv5', 'Edsv6']},
    {'pattern': r'^Standard_E\d+(-\d+)?i?ds_v4$', 'series': 'Edsv4', 'category': 'Memory optimized',
     'recommendedTargets': ['Edsv5', 'Edsv6']},
    {'pattern': r'^Standard_E\d+a_v4$', 'series': 'Eav4', 'category': 'Memory optimized',
     'recommendedTargets': ['Easv5', 'Easv6']},
    {'pattern': r'^Standard_E\d+(-\d+)?as_v4$', 'series': 'Easv4', 'category': 'Memory optimized',
     'recommendedTargets': ['Easv5', 'Easv6']},
    {'pattern': r'^Standard_G\d+$', 'series': 'G', 'category': 'Memory optimized',
     'recommendedTargets': ['Esv5', 'Esv6']},
    {'pattern': r'^Standard_GS\d+(-\d+)?$', 'series': 'Gs', 'category': 'Memory optimized',
     'recommendedTargets': ['Esv5', 'Esv6']},
    # --- Storage optimized ---
    {'pattern': r'^Standard_L\d+s$', 'series': 'Ls', 'category': 'Storage optimized',
     'recommendedTargets': ['Lsv3', 'Lasv3']},
    {'pattern': r'^Standard_L\d+s_v2$', 'series': 'Lsv2', 'category': 'Storage optimized',
     'recommendedTargets': ['Lsv3', 'Lasv3']},
]

# Penalty applied to the similarity score for growth-restricted SKUs. Sits below
# 'Retired' (15.0) and a near-term 'Announced' retirement (10.0) because these
# sizes still work, but above a distant retirement (2.0) because they cannot get
# additional quota.
GROWTH_RESTRICTION_PENALTY = 8.0


def _get_growth_restriction_info(sku_name: str) -> Optional[Dict]:
    """
    Check if a SKU belongs to a growth-restricted (capacity-limited) series.
    Returns dict with growth restriction details or None.
    """
    for entry in VM_GROWTH_RESTRICTION_INFO:
        if re.match(entry['pattern'], sku_name):
            return {
                'growthRestricted': True,
                'growthRestrictionSeries': entry['series'],
                'growthRestrictionCategory': entry['category'],
                'growthRestrictionEffectiveDate': GROWTH_RESTRICTION_EFFECTIVE_DATE,
                'growthRestrictionDocUrl': GROWTH_RESTRICTION_DOC_URL,
                'recommendedTargets': entry['recommendedTargets'],
            }
    return None


def _growth_restriction_penalty(sku_name: str) -> float:
    """
    Similarity score penalty for growth-restricted SKUs. Applied in addition to
    any retirement penalty, since the two conditions are independent.
    """
    return GROWTH_RESTRICTION_PENALTY if _get_growth_restriction_info(sku_name) else 0.0


def _is_promo_sku(name: str) -> bool:
    """Check if a SKU is a Promo variant (no RI available)."""
    return name.endswith('_Promo')


def _is_cc_sku(name: str) -> bool:
    """Check if a SKU is a Confidential Computing (CC) variant — no RI available."""
    return '_cc_' in name.lower()


def _compute_region_coverage(region: str, entities: List[Dict]) -> Dict:
    """Compute data coverage stats for a set of cache entities in a region."""
    total = len(entities)
    if total == 0:
        return {'region': region, 'totalSkus': 0}

    # Eligible SKU counts for smarter denominators
    ri_eligible = [e for e in entities if not _is_promo_sku(e['name']) and not _is_cc_sku(e['name'])]
    # Exclude completely unpriced SKUs from RI denominator (too new, no pricing anywhere)
    ri_eligible = [e for e in ri_eligible if e.get('hourlyPriceUSD') is not None]
    # For 3yr RI: exclude SKUs that have 1yr RI but not 3yr (Azure doesn't offer 3yr for them)
    ri3_eligible = [e for e in ri_eligible if not (e.get('ri1YearHourlyUSD') is not None and e.get('ri3YearHourlyUSD') is None)]
    bw_eligible = [e for e in entities if not _is_previous_gen_sku(e['name'])]
    payg_eligible = [e for e in entities if not _is_retired_no_pricing_sku(e['name'])]

    # Pricing coverage (use payg_eligible denominator)
    has_payg_linux = sum(1 for e in payg_eligible if e.get('hourlyPriceUSD') is not None)
    has_payg_windows = sum(1 for e in payg_eligible if e.get('hourlyPriceUSDWindows') is not None)
    has_ri1year = sum(1 for e in ri_eligible if e.get('ri1YearHourlyUSD') is not None)
    has_ri3year = sum(1 for e in ri3_eligible if e.get('ri3YearHourlyUSD') is not None)
    has_ri1year_win = sum(1 for e in ri_eligible if e.get('ri1YearHourlyUSDWindows') is not None)
    has_ri3year_win = sum(1 for e in ri3_eligible if e.get('ri3YearHourlyUSDWindows') is not None)

    # Capability coverage
    has_vcpus = sum(1 for e in entities if e.get('vCPUs', 0) > 0)
    has_memory = sum(1 for e in entities if e.get('memoryGB', 0) > 0)
    has_disk_iops = sum(1 for e in entities if e.get('uncachedDiskIOPS', 0) > 0)
    has_disk_throughput = sum(1 for e in entities if e.get('uncachedDiskBytesPerSecond', 0) > 0)
    has_network_bw = sum(1 for e in bw_eligible if e.get('networkBandwidthMbps') is not None)
    has_zones = sum(1 for e in entities if e.get('availabilityZones', ''))
    has_hyperv_gen = sum(1 for e in entities if e.get('hyperVGenerations', ''))

    # Collect SKU names missing key data (from eligible pools)
    missing_pricing = [e['name'] for e in payg_eligible if e.get('hourlyPriceUSD') is None]
    missing_ri = [e['name'] for e in ri_eligible if e.get('hourlyPriceUSD') is not None and e.get('ri1YearHourlyUSD') is None]
    missing_network = [e['name'] for e in bw_eligible if e.get('networkBandwidthMbps') is None]

    return {
        'region': region,
        'totalSkus': total,
        'paygEligibleSkus': len(payg_eligible),
        'riEligibleSkus': len(ri_eligible),
        'ri3EligibleSkus': len(ri3_eligible),
        'bwEligibleSkus': len(bw_eligible),
        'paygLinux': has_payg_linux,
        'paygWindows': has_payg_windows,
        'ri1Year': has_ri1year,
        'ri3Year': has_ri3year,
        'ri1YearWindows': has_ri1year_win,
        'ri3YearWindows': has_ri3year_win,
        'savingsPlanRefreshed': sum(
            e.get('savingsPlanPricingStatus') in ('available', 'unavailable') for e in entities),
        'sp1Year': sum(_cached_savings_plan_pricing(e)['sp1YearHourly'] is not None for e in entities),
        'sp3Year': sum(_cached_savings_plan_pricing(e)['sp3YearHourly'] is not None for e in entities),
        'vCPUs': has_vcpus,
        'memory': has_memory,
        'diskIOPS': has_disk_iops,
        'diskThroughput': has_disk_throughput,
        'networkBandwidth': has_network_bw,
        'availabilityZones': has_zones,
        'hyperVGenerations': has_hyperv_gen,
        'missingPricingSkus': missing_pricing[:50],
        'missingRiSkus': missing_ri[:50],
        'missingNetworkSkus': missing_network[:50],
    }


def _record_region_outcome(outcomes: Dict[str, Dict], region: str, status: str,
                           elapsed: float, count: int, coverage: Optional[Dict]) -> None:
    """
    Record the result of one region refresh.

    Exists so the run can report *partial* failure (issue #21). A region that
    completes without raising but produces no pricing used to leave stale data
    behind while the timer still reported success.
    """
    priced = int(coverage.get('paygLinux', 0)) if coverage else 0
    total = int(coverage.get('totalSkus', 0)) if coverage else 0
    outcomes[region] = {
        'region': region,
        'status': status,
        'durationSec': round(elapsed, 1),
        'updatedSkus': int(count or 0),
        'totalSkus': total,
        'pricedSkus': priced,
        'pricedPct': round(priced / total * 100, 1) if total else 0.0,
    }


def _emit_refresh_run_telemetry(outcomes: Dict[str, Dict], regions: List[str], run_elapsed: float,
                                total_updated: int, total_errors: int, bootstrap_only=False,
                                discovery_error=None, reconcile_only=False,
                                reconciliation_errors=None) -> None:
    """
    Emit one event per region plus a run summary.

    Flex Consumption drops extra={'custom_dimensions': ...}, so the payload is
    embedded as JSON in the message and read back with parse_json(Message) in KQL.
    """
    for region in regions:
        payload = dict(outcomes.get(region) or {
            'region': region, 'status': 'missing', 'durationSec': 0.0,
            'updatedSkus': 0, 'totalSkus': 0, 'pricedSkus': 0, 'pricedPct': 0.0,
        })
        payload['event_type'] = 'sku_refresh_region'
        logging.info(json.dumps(payload))

    slowest = max((o.get('durationSec', 0.0) for o in outcomes.values()), default=0.0)
    failed = sorted(r for r, o in outcomes.items() if o.get('status') != 'ok')
    unpriced = sorted(
        r for r, o in outcomes.items()
        if o.get('status') == 'ok' and o.get('pricedSkus', 0) == 0 and o.get('totalSkus', 0) > 0
    )
    missing = sorted(set(regions) - set(outcomes))

    logging.info(json.dumps({
        'event_type': 'sku_reconciliation_refresh_run' if reconcile_only else 'sku_refresh_run',
        'bootstrapOnly': bootstrap_only,
        'reconcileOnly': reconcile_only,
        'reconciliationErrors': reconciliation_errors or [],
        'discoveryError': str(discovery_error)[:500] if discovery_error else '',
        'runDurationSec': round(run_elapsed, 1),
        'slowestRegionSec': slowest,
        'regionsRequested': len(regions),
        'regionsCompleted': len(outcomes),
        'regionsOk': sum(
            1 for o in outcomes.values()
            if o.get('status') == 'ok'
            and (o.get('pricedSkus', 0) > 0 or o.get('totalSkus', 0) == 0)
        ),
        'regionsFailed': failed,
        'regionsUnpriced': unpriced,
        'regionsMissing': missing,
        'regionsEmpty': sorted(r for r, o in outcomes.items() if not o.get('totalSkus')),
        'totalUpdated': total_updated,
        'totalErrors': total_errors,
    }))


def _emit_coverage_telemetry(all_region_coverage: List[Dict]) -> None:
    """Emit per-region and aggregate coverage stats as structured log events."""
    if not all_region_coverage:
        return

    # Per-region coverage events
    # NOTE: Flex Consumption ignores extra={'custom_dimensions': ...}.
    # Embed data as JSON in Message so KQL can parse_json(Message).
    for cov in all_region_coverage:
        total = cov.get('totalSkus', 0)
        if total == 0:
            continue
        payg_eligible = cov.get('paygEligibleSkus', total)
        ri_eligible = cov.get('riEligibleSkus', total)
        ri3_eligible = cov.get('ri3EligibleSkus', ri_eligible)
        bw_eligible = cov.get('bwEligibleSkus', total)
        logging.info(json.dumps({
            'event_type': 'sku_coverage_region',
            'region': cov['region'],
            'totalSkus': total,
            'paygEligibleSkus': payg_eligible,
            'riEligibleSkus': ri_eligible,
            'ri3EligibleSkus': ri3_eligible,
            'bwEligibleSkus': bw_eligible,
            'paygLinuxPct': round(cov['paygLinux'] / payg_eligible * 100, 1) if payg_eligible else 0,
            'paygWindowsPct': round(cov['paygWindows'] / payg_eligible * 100, 1) if payg_eligible else 0,
            'ri1YearPct': round(cov['ri1Year'] / ri_eligible * 100, 1) if ri_eligible else 0,
            'ri3YearPct': round(cov['ri3Year'] / ri3_eligible * 100, 1) if ri3_eligible else 0,
            'ri1YearWindowsPct': round(cov['ri1YearWindows'] / ri_eligible * 100, 1) if ri_eligible else 0,
            'ri3YearWindowsPct': round(cov['ri3YearWindows'] / ri3_eligible * 100, 1) if ri3_eligible else 0,
            'vCPUsPct': round(cov['vCPUs'] / total * 100, 1),
            'memoryPct': round(cov['memory'] / total * 100, 1),
            'diskIOPSPct': round(cov['diskIOPS'] / total * 100, 1),
            'diskThroughputPct': round(cov['diskThroughput'] / total * 100, 1),
            'networkBandwidthPct': round(cov['networkBandwidth'] / bw_eligible * 100, 1) if bw_eligible else 0,
            'availabilityZonesPct': round(cov['availabilityZones'] / total * 100, 1),
            'hyperVGenerationsPct': round(cov['hyperVGenerations'] / total * 100, 1),
            'paygLinuxCount': cov['paygLinux'],
            'paygWindowsCount': cov['paygWindows'],
            'ri1YearCount': cov['ri1Year'],
            'ri3YearCount': cov['ri3Year'],
            'savingsPlanRefreshedCount': cov.get('savingsPlanRefreshed', 0),
            'sp1YearCount': cov.get('sp1Year', 0),
            'sp3YearCount': cov.get('sp3Year', 0),
            'networkBandwidthCount': cov['networkBandwidth'],
            'missingPricingSkus': cov.get('missingPricingSkus', []),
            'missingRiSkus': cov.get('missingRiSkus', [])[:20],
            'missingNetworkSkus': cov.get('missingNetworkSkus', [])[:20],
        }))

    # Aggregate summary across all regions
    totals = sum(c.get('totalSkus', 0) for c in all_region_coverage)
    if totals == 0:
        return

    payg_totals = sum(c.get('paygEligibleSkus', c.get('totalSkus', 0)) for c in all_region_coverage)
    ri_totals = sum(c.get('riEligibleSkus', c.get('totalSkus', 0)) for c in all_region_coverage)
    ri3_totals = sum(c.get('ri3EligibleSkus', c.get('riEligibleSkus', c.get('totalSkus', 0))) for c in all_region_coverage)
    bw_totals = sum(c.get('bwEligibleSkus', c.get('totalSkus', 0)) for c in all_region_coverage)

    agg = {
        'paygLinux': sum(c.get('paygLinux', 0) for c in all_region_coverage),
        'ri1Year': sum(c.get('ri1Year', 0) for c in all_region_coverage),
        'ri3Year': sum(c.get('ri3Year', 0) for c in all_region_coverage),
        'networkBandwidth': sum(c.get('networkBandwidth', 0) for c in all_region_coverage),
        'vCPUs': sum(c.get('vCPUs', 0) for c in all_region_coverage),
        'memory': sum(c.get('memory', 0) for c in all_region_coverage),
    }

    logging.info(json.dumps({
        'event_type': 'sku_coverage_summary',
        'totalRegions': len(all_region_coverage),
        'totalSkus': totals,
        'savingsPlanRefreshedCount': sum(c.get('savingsPlanRefreshed', 0) for c in all_region_coverage),
        'sp1YearCount': sum(c.get('sp1Year', 0) for c in all_region_coverage),
        'sp3YearCount': sum(c.get('sp3Year', 0) for c in all_region_coverage),
        'paygEligibleSkus': payg_totals,
        'riEligibleSkus': ri_totals,
        'ri3EligibleSkus': ri3_totals,
        'bwEligibleSkus': bw_totals,
        'overallPaygPct': round(agg['paygLinux'] / payg_totals * 100, 1) if payg_totals else 0,
        'overallRi1YearPct': round(agg['ri1Year'] / ri_totals * 100, 1) if ri_totals else 0,
        'overallRi3YearPct': round(agg['ri3Year'] / ri3_totals * 100, 1) if ri3_totals else 0,
        'overallNetworkBwPct': round(agg['networkBandwidth'] / bw_totals * 100, 1) if bw_totals else 0,
        'overallVCPUsPct': round(agg['vCPUs'] / totals * 100, 1),
        'overallMemoryPct': round(agg['memory'] / totals * 100, 1),
    }))


def extract_capabilities_for_cache(sku: Dict) -> Dict:
    """Extract VM capabilities from SKU data (for cache refresh)"""
    capabilities = {cap['name']: cap['value'] for cap in sku.get('capabilities', [])}
    
    return {
        'browseCapabilitiesJson': json.dumps(
            _browse_source_capabilities(capabilities), allow_nan=False),
        'vCPUs': _effective_vcpus(capabilities),
        'memoryGB': float(capabilities.get('MemoryGB', 0)),
        'maxDataDisks': int(capabilities.get('MaxDataDiskCount', 0)),
        'maxNics': int(capabilities.get('MaxNetworkInterfaces', 0)),
        'uncachedDiskIOPS': int(capabilities.get('UncachedDiskIOPS', 0)),
        'uncachedDiskBytesPerSecond': int(capabilities.get('UncachedDiskBytesPerSecond', 0)),
        'gpuCount': int(capabilities.get('GPUs', 0)),
        'gpuType': capabilities.get('GPUType'),
        'premiumIO': capabilities.get('PremiumIO', '').lower() == 'true',
        'acceleratedNetworking': capabilities.get('AcceleratedNetworkingEnabled', '').lower() == 'true',
        'encryptionAtHost': capabilities.get('EncryptionAtHostSupported', '').lower() == 'true',
        'ephemeralOSDisk': capabilities.get('EphemeralOSDiskSupported', '').lower() == 'true',
        'nvme': (_temp_disk_size(capabilities, ('NvmeDiskSizeInMiB',)) or 0) > 0,
        'hasTempDisk': _has_temp_disk(capabilities),
        'architecture': capabilities.get('CpuArchitectureType', 'x64'),
        'osVhdSizeMB': int(capabilities.get('OSVhdSizeMB', 0)),
        'hyperVGenerations': capabilities.get('HyperVGenerations', ''),
        # Richer spec fields (I-D)
        'acu': int(capabilities.get('ACUs', 0)),
        'vCPUsPerCore': int(capabilities.get('vCPUsPerCore', 0)),
        'diskControllerTypes': capabilities.get('DiskControllerTypes', '') or '',
        'rdmaEnabled': capabilities.get('RdmaEnabled', '').lower() == 'true',
        'confidentialComputingType': capabilities.get('ConfidentialComputingType', '') or '',
        'trustedLaunch': _derive_trusted_launch(capabilities)
    }


# Vendor for each CPU generation in CPU_PERFORMANCE_TABLE. This is the authoritative
# signal: the generation is resolved from a curated series -> CPU model mapping, so it is
# correct even for series whose names carry no vendor letter (e.g. the HB/HX HPC families,
# which run AMD EPYC but are named 'Standard_HB120rs_v3').
_CPU_VENDOR_BY_GENERATION = {
    # Intel
    'Haswell': 'Intel', 'Broadwell': 'Intel', 'Skylake': 'Intel', 'Coffee Lake': 'Intel',
    'Cascade Lake': 'Intel', 'Ice Lake': 'Intel', 'Sapphire Rapids': 'Intel',
    'Emerald Rapids': 'Intel',
    # AMD
    'Naples (Zen 1)': 'AMD', 'Rome (Zen 2)': 'AMD', 'Milan (Zen 3)': 'AMD',
    'Milan-X (Zen 3)': 'AMD', 'Genoa (Zen 4)': 'AMD', 'Bergamo (Zen 4c)': 'AMD',
    'Turin (Zen 5)': 'AMD',
    # ARM
    'Ampere Altra (Neoverse N1)': 'ARM', 'Cobalt 100 (Neoverse N2)': 'ARM',
}

# Azure VM name grammar: [Family][#vCPUs][-Constrained][AdditiveFeatures]_[Version]
# Family letters are uppercase, additive-feature letters are lowercase, so this is
# deliberately case-sensitive to stop the family group from swallowing feature letters.
_SKU_NAME_PARTS_RE = re.compile(r'^(?:Standard|Basic)_([A-Z]+)(\d+)(?:-\d+)?([a-z]*)')


def _vendor_from_generation(generation: Optional[str]) -> Optional[str]:
    """Map a CPU generation name to its vendor, or None when unrecognised."""
    if not generation:
        return None
    vendor = _CPU_VENDOR_BY_GENERATION.get(generation)
    if vendor:
        return vendor
    # Fall back to the naming conventions AMD/ARM generations follow, so a newly added
    # generation is classified correctly even before it is listed above.
    lowered = generation.lower()
    if 'zen' in lowered or 'epyc' in lowered:
        return 'AMD'
    if 'neoverse' in lowered or 'ampere' in lowered or 'cobalt' in lowered:
        return 'ARM'
    return None


def _additive_feature_letters(sku_name: str) -> str:
    """Return the lowercase additive-feature segment of a VM size name ('' if unparsable)."""
    match = _SKU_NAME_PARTS_RE.match(sku_name)
    return match.group(3) if match else ''


def detect_cpu_vendor(sku_name: str, architecture: str) -> str:
    """
    Detect CPU vendor from SKU name and architecture.
    Returns: 'Intel', 'AMD', or 'ARM'
    """
    # 1. Architecture reported by the Compute API is definitive for ARM.
    if architecture and architecture.lower() in ['arm64', 'arm']:
        return 'ARM'

    # 2. The curated CPU generation mapping is the most reliable signal, because it is
    #    keyed off the actual CPU model Azure documents for the series.
    cpu_perf = get_cpu_performance(sku_name)
    if cpu_perf:
        vendor = _vendor_from_generation(cpu_perf.get('generation'))
        # Ignore an ARM verdict here: architecture above already settled that, and an
        # ARM generation paired with an x64 architecture would be a data conflict.
        if vendor in ('Intel', 'AMD'):
            return vendor

    # 3. Fall back to the documented additive-feature letters: 'a' = AMD, 'p' = ARM.
    #    Matching the whole feature segment (rather than a fixed suffix shape) also covers
    #    names such as Standard_D2a_v4, Standard_F2ams_v6, Standard_B2ats_v2,
    #    Standard_L2aos_v4 and accelerator-suffixed sizes like Standard_NC4as_T4_v3.
    features = _additive_feature_letters(sku_name)
    if 'a' in features:
        return 'AMD'
    if 'p' in features:
        return 'ARM'

    # 4. Default for x64 sizes with no vendor marker.
    return 'Intel'


# ============================================================================
# Helper Functions for SKU Comparison Details (Phase 2)
# ============================================================================

def extract_capabilities_for_diff(sku: dict) -> dict:
    """Extract capabilities from cached SKU for detailed comparison."""
    caps = {}
    
    # The cached SKUs already have parsed capabilities at the top level
    # Not nested in a 'capabilities' field
    caps['maxDataDisks'] = sku.get('maxDataDisks')
    caps['uncachedDiskIOPS'] = sku.get('uncachedDiskIOPS')
    raw_uncached_bps = sku.get('uncachedDiskBytesPerSecond') or 0
    caps['uncachedDiskThroughput'] = raw_uncached_bps // (1024 * 1024) if raw_uncached_bps > 0 else 0
    caps['premiumIO'] = sku.get('premiumIO', False)
    caps['ephemeralOSDisk'] = sku.get('ephemeralOSDisk', False)
    caps['nvme'] = sku.get('nvme', False)
    caps['hasTempDisk'] = _cached_temp_disk_presence(sku)
    caps['osVhdSizeMB'] = sku.get('osVhdSizeMB')
    caps['maxNics'] = sku.get('maxNics')
    caps['networkBandwidthMbps'] = sku.get('networkBandwidthMbps')
    caps['acceleratedNetworking'] = sku.get('acceleratedNetworking', False)
    caps['hyperVGen2'] = 'V2' in (sku.get('hyperVGenerations') or '')
    # Richer spec fields (I-D)
    caps['acu'] = sku.get('acu')
    caps['vCPUsPerCore'] = sku.get('vCPUsPerCore')
    caps['diskControllerTypes'] = sku.get('diskControllerTypes') or ''
    caps['rdmaEnabled'] = sku.get('rdmaEnabled', False)
    caps['confidentialComputingType'] = sku.get('confidentialComputingType') or ''
    caps['trustedLaunch'] = sku.get('trustedLaunch', False)
    
    # Ensure numeric fields are numbers, not strings (Table Storage may return strings)
    for key in ['maxDataDisks', 'uncachedDiskIOPS', 'uncachedDiskThroughput', 'maxNics', 'networkBandwidthMbps', 'osVhdSizeMB', 'acu', 'vCPUsPerCore']:
        if caps.get(key) is None:
            caps[key] = None
        elif not isinstance(caps[key], (int, float)):
            try:
                caps[key] = float(caps[key])
            except:
                caps[key] = None
    
    return caps


def calculate_numeric_diff(target_val, alt_val, unit: str = '') -> dict:
    """Calculate difference for numeric values with percentage change."""
    if target_val is None or alt_val is None:
        return {
            'target': target_val,
            'alternative': alt_val,
            'changed': False,
            'unit': unit
        }
    
    delta = alt_val - target_val
    if target_val == 0:
        percent_change = None
    else:
        percent_change = (delta / target_val) * 100
    
    return {
        'target': target_val,
        'alternative': alt_val,
        'delta': delta,
        'percentChange': round(percent_change, 1) if percent_change is not None else None,
        'direction': 'upgrade' if delta > 0 else 'downgrade' if delta < 0 else 'same',
        'changed': delta != 0,
        'unit': unit
    }


def calculate_price_diff(target_price, alt_price, currency: str, precision: Optional[int] = 4) -> dict:
    """Calculate price difference (higher = negative, lower = positive)."""
    if target_price is None or alt_price is None:
        return {
            'target': target_price,
            'alternative': alt_price,
            'changed': False,
            'currency': currency
        }
    
    delta = alt_price - target_price
    percent_change = (delta / target_price) * 100 if target_price != 0 else None
    
    return {
        'target': round(target_price, precision) if precision is not None else target_price,
        'alternative': round(alt_price, precision) if precision is not None else alt_price,
        'delta': round(delta, precision) if precision is not None else delta,
        'percentChange': round(percent_change, 1) if percent_change is not None else None,
        'direction': 'higher' if delta > 0 else 'lower' if delta < 0 else 'same',
        'changed': delta != 0,
        'currency': currency,
        'isPositive': delta < 0,  # Lower price = positive
        'isNegative': delta > 0   # Higher price = negative
    }


def calculate_cost_efficiency(target_sku, alt_sku, target_pricing, alt_pricing) -> dict:
    """Calculate cost per vCPU and cost per GB metrics."""
    target_vcpus = target_sku.get('vCPUs', 0)
    alt_vcpus = alt_sku.get('vCPUs', 0)
    target_memory = target_sku.get('memoryGB', 0)
    alt_memory = alt_sku.get('memoryGB', 0)
    target_price = target_pricing.get('hourlyPrice', 0)
    alt_price = alt_pricing.get('hourlyPrice', 0)
    
    efficiency = {}
    
    if target_vcpus > 0 and alt_vcpus > 0:
        target_cost_per_vcpu = target_price / target_vcpus
        alt_cost_per_vcpu = alt_price / alt_vcpus
        efficiency['costPerVCPU'] = {
            'target': round(target_cost_per_vcpu, 4),
            'alternative': round(alt_cost_per_vcpu, 4),
            'delta': round(alt_cost_per_vcpu - target_cost_per_vcpu, 4),
            'betterEfficiency': alt_cost_per_vcpu <= target_cost_per_vcpu
        }
    
    if target_memory > 0 and alt_memory > 0:
        target_cost_per_gb = target_price / target_memory
        alt_cost_per_gb = alt_price / alt_memory
        efficiency['costPerGB'] = {
            'target': round(target_cost_per_gb, 4),
            'alternative': round(alt_cost_per_gb, 4),
            'delta': round(alt_cost_per_gb - target_cost_per_gb, 4),
            'betterEfficiency': alt_cost_per_gb <= target_cost_per_gb
        }
    
    return efficiency


def calculate_boolean_diff(target_val: bool, alt_val: bool, feature_name: str) -> dict:
    """Calculate difference for boolean features."""
    changed = target_val != alt_val
    
    if changed:
        if not target_val and alt_val:
            direction = 'added'
        elif target_val and not alt_val:
            direction = 'removed'
        else:
            direction = 'changed'
    else:
        direction = 'same'
    
    return {
        'target': target_val,
        'alternative': alt_val,
        'changed': changed,
        'direction': direction,
        'feature': feature_name
    }


def calculate_detailed_differences(target_sku: dict, alternative_sku: dict, 
                                   target_pricing: dict, alt_pricing: dict) -> dict:
    """
    Calculate comprehensive differences between target and alternative SKU.
    Returns structured difference object with deltas, percentages, and directions.
    """
    differences = {}
    
    # Extract capabilities for comparison (used in compute, storage, and network sections)
    target_caps = extract_capabilities_for_diff(target_sku)
    alt_caps = extract_capabilities_for_diff(alternative_sku)
    
    # Compute differences
    differences['compute'] = {
        'vCPUs': calculate_numeric_diff(
            target_sku.get('vCPUs'), 
            alternative_sku.get('vCPUs'),
            'cores'
        ),
        'memory': calculate_numeric_diff(
            target_sku.get('memoryGB'), 
            alternative_sku.get('memoryGB'),
            'GB'
        ),
        'acu': calculate_numeric_diff(
            target_caps.get('acu'),
            alt_caps.get('acu'),
            'ACU'
        ),
        'vCPUsPerCore': calculate_numeric_diff(
            target_caps.get('vCPUsPerCore'),
            alt_caps.get('vCPUsPerCore'),
            'vCPU/core'
        ),
        'hyperVGen2': calculate_boolean_diff(
            target_caps.get('hyperVGen2', False),
            alt_caps.get('hyperVGen2', False),
            'Hyper-V Gen 2 Supported'
        ),
        'trustedLaunch': calculate_boolean_diff(
            target_caps.get('trustedLaunch', False),
            alt_caps.get('trustedLaunch', False),
            'Trusted Launch'
        ),
        'confidentialComputing': calculate_boolean_diff(
            bool(target_caps.get('confidentialComputingType')),
            bool(alt_caps.get('confidentialComputingType')),
            'Confidential Computing'
        )
    }

    target_gpu = get_gpu_performance(
        target_sku.get('name', ''),
        target_sku.get('gpuCount', 0)
    )
    alt_gpu = get_gpu_performance(
        alternative_sku.get('name', ''),
        alternative_sku.get('gpuCount', 0)
    )
    if target_gpu:
        alt_gpu = alt_gpu or {}
        differences['gpu'] = {
            'targetType': target_gpu.get('gpuType') or target_sku.get('gpuType') or None,
            'alternativeType': alt_gpu.get('gpuType') or alternative_sku.get('gpuType') or None,
            'profile': target_gpu.get('gpuPerfProfile'),
            'allocation': calculate_numeric_diff(
                target_gpu.get('gpuAllocation'),
                alt_gpu.get('gpuAllocation'),
                'GPU'
            ),
            'memory': calculate_numeric_diff(
                target_gpu.get('gpuMemoryGB'),
                alt_gpu.get('gpuMemoryGB'),
                'GB'
            ),
            'memoryBandwidth': calculate_numeric_diff(
                target_gpu.get('gpuMemoryBandwidthGBps'),
                alt_gpu.get('gpuMemoryBandwidthGBps'),
                'GB/s'
            ),
            'fp32': calculate_numeric_diff(
                target_gpu.get('gpuFp32Tflops'),
                alt_gpu.get('gpuFp32Tflops'),
                'TFLOPS'
            ),
            'fp16': calculate_numeric_diff(
                target_gpu.get('gpuFp16Tflops'),
                alt_gpu.get('gpuFp16Tflops'),
                'TFLOPS'
            ),
            'performanceScore': calculate_numeric_diff(
                _gpu_score_for_profile(target_gpu, target_gpu.get('gpuPerfProfile')),
                _gpu_score_for_profile(alt_gpu, target_gpu.get('gpuPerfProfile')),
                'A100 80GB = 100'
            ),
            'performanceBasis': 'theoretical-dense-peak',
            'targetAzureSource': target_gpu.get('gpuAzureSource'),
            'alternativeAzureSource': alt_gpu.get('gpuAzureSource'),
            'targetHardwareSource': target_gpu.get('gpuHardwareSource'),
            'alternativeHardwareSource': alt_gpu.get('gpuHardwareSource'),
        }
    
    # Price differences (PAYG + RI variants, Linux + Windows, for frontend toggle support)
    if target_pricing and alt_pricing:
        currency = target_pricing.get('currency', 'USD')
        differences['pricing'] = {
            'hourly': calculate_price_diff(
                target_pricing.get('hourlyPrice'),
                alt_pricing.get('hourlyPrice'),
                currency
            ),
            'monthly': calculate_price_diff(
                target_pricing.get('monthlyPrice'),
                alt_pricing.get('monthlyPrice'),
                currency
            ),
            'hourlyWindows': calculate_price_diff(
                target_pricing.get('hourlyPriceWindows'),
                alt_pricing.get('hourlyPriceWindows'),
                currency
            ) if target_pricing.get('hourlyPriceWindows') is not None else None,
            'monthlyWindows': calculate_price_diff(
                target_pricing.get('monthlyPriceWindows'),
                alt_pricing.get('monthlyPriceWindows'),
                currency
            ) if target_pricing.get('monthlyPriceWindows') is not None else None,
            'spot': {
                'hourly': calculate_price_diff(
                    target_pricing.get('spotHourly'),
                    alt_pricing.get('spotHourly'),
                    currency
                ),
                'monthly': calculate_price_diff(
                    target_pricing.get('spotMonthly'),
                    alt_pricing.get('spotMonthly'),
                    currency
                )
            } if target_pricing.get('spotHourly') is not None else None,
            'efficiency': calculate_cost_efficiency(
                target_sku, alternative_sku,
                target_pricing, alt_pricing
            ),
            'ri1Year': {
                'hourly': calculate_price_diff(
                    target_pricing.get('ri1YearHourly'),
                    alt_pricing.get('ri1YearHourly'),
                    currency
                ),
                'monthly': calculate_price_diff(
                    target_pricing.get('ri1YearMonthly'),
                    alt_pricing.get('ri1YearMonthly'),
                    currency
                )
            } if target_pricing.get('ri1YearMonthly') is not None else None,
            'ri1YearWindows': {
                'hourly': calculate_price_diff(
                    target_pricing.get('ri1YearHourlyWindows'),
                    alt_pricing.get('ri1YearHourlyWindows'),
                    currency
                ),
                'monthly': calculate_price_diff(
                    target_pricing.get('ri1YearMonthlyWindows'),
                    alt_pricing.get('ri1YearMonthlyWindows'),
                    currency
                )
            } if target_pricing.get('ri1YearMonthlyWindows') is not None else None,
            'ri3Year': {
                'hourly': calculate_price_diff(
                    target_pricing.get('ri3YearHourly'),
                    alt_pricing.get('ri3YearHourly'),
                    currency
                ),
                'monthly': calculate_price_diff(
                    target_pricing.get('ri3YearMonthly'),
                    alt_pricing.get('ri3YearMonthly'),
                    currency
                )
            } if target_pricing.get('ri3YearMonthly') is not None else None,
            'ri3YearWindows': {
                'hourly': calculate_price_diff(
                    target_pricing.get('ri3YearHourlyWindows'),
                    alt_pricing.get('ri3YearHourlyWindows'),
                    currency
                ),
                'monthly': calculate_price_diff(
                    target_pricing.get('ri3YearMonthlyWindows'),
                    alt_pricing.get('ri3YearMonthlyWindows'),
                    currency
                )
            } if target_pricing.get('ri3YearMonthlyWindows') is not None else None
        }
        for term in (1, 3):
            for suffix in ('', 'Windows'):
                prefix = f'sp{term}Year'
                hourly_key = prefix + 'Hourly' + suffix
                monthly_key = prefix + 'Monthly' + suffix
                differences['pricing'][prefix + suffix] = {
                    'hourly': calculate_price_diff(
                        target_pricing.get(hourly_key), alt_pricing.get(hourly_key), currency,
                        precision=None,
                    ),
                    'monthly': calculate_price_diff(
                        target_pricing.get(monthly_key), alt_pricing.get(monthly_key), currency
                    ),
                    'estimated': bool(suffix),
                } if (
                    target_pricing.get(hourly_key) is not None
                    and alt_pricing.get(hourly_key) is not None
                ) else None
    
    # Storage differences
    differences['storage'] = {
        'maxDataDisks': calculate_numeric_diff(
            target_caps.get('maxDataDisks'),
            alt_caps.get('maxDataDisks'),
            'disks'
        ),
        'uncachedIOPS': calculate_numeric_diff(
            target_caps.get('uncachedDiskIOPS'),
            alt_caps.get('uncachedDiskIOPS'),
            'IOPS'
        ),
        'uncachedThroughput': calculate_numeric_diff(
            target_caps.get('uncachedDiskThroughput'),
            alt_caps.get('uncachedDiskThroughput'),
            'MB/s'
        ),
        'osVhdSizeMB': calculate_numeric_diff(
            target_caps.get('osVhdSizeMB'),
            alt_caps.get('osVhdSizeMB'),
            'MB'
        ),
        'premiumIO': calculate_boolean_diff(
            target_caps.get('premiumIO', False),
            alt_caps.get('premiumIO', False),
            'Premium IO'
        ),
        'ephemeralOSDisk': calculate_boolean_diff(
            target_caps.get('ephemeralOSDisk', False),
            alt_caps.get('ephemeralOSDisk', False),
            'Ephemeral OS Disk'
        ),
        'nvmeSupport': calculate_boolean_diff(
            target_caps.get('nvme', False),
            alt_caps.get('nvme', False),
            'NVMe Support'
        ),
        'tempDisk': {
            'target': target_caps.get('hasTempDisk'),
            'alternative': alt_caps.get('hasTempDisk'),
            'changed': target_caps.get('hasTempDisk') != alt_caps.get('hasTempDisk'),
            'label': 'Local Temporary Disk',
        },
    }
    
    # Network differences
    differences['network'] = {
        'networkBandwidthMbps': calculate_numeric_diff(
            target_caps.get('networkBandwidthMbps'),
            alt_caps.get('networkBandwidthMbps'),
            'Mbps'
        ),
        'maxNics': calculate_numeric_diff(
            target_caps.get('maxNics'),
            alt_caps.get('maxNics'),
            'NICs'
        ),
        'acceleratedNetworking': calculate_boolean_diff(
            target_caps.get('acceleratedNetworking', False),
            alt_caps.get('acceleratedNetworking', False),
            'Accelerated Networking'
        ),
        'rdma': calculate_boolean_diff(
            target_caps.get('rdmaEnabled', False),
            alt_caps.get('rdmaEnabled', False),
            'RDMA / InfiniBand'
        )
    }
    
    # Feature differences
    target_features = set(target_sku.get('capabilities', {}).keys() if isinstance(target_sku.get('capabilities'), dict) else [])
    alt_features = set(alternative_sku.get('capabilities', {}).keys() if isinstance(alternative_sku.get('capabilities'), dict) else [])
    
    differences['features'] = {
        'added': sorted(list(alt_features - target_features)),
        'removed': sorted(list(target_features - alt_features)),
        'unchanged': sorted(list(target_features & alt_features))
    }
    
    return differences
