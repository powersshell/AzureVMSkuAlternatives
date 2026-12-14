"""Unit tests for pure functions in function_app.py.

These tests require NO network access — they use mock data only.
Run: pytest tests/test_unit.py -m unit
"""

import pytest
import sys
import os
import importlib
import types
import re
from contextlib import nullcontext

# Import specific functions from function_app without triggering azure.functions import.
# We mock the azure modules so the top-level import succeeds even without azure SDK.
_AZURE_MOCKS = {}
for mod_name in ['azure', 'azure.functions', 'azure.data', 'azure.data.tables',
                 'azure.identity', 'azure.core', 'azure.core.exceptions']:
    if mod_name not in sys.modules:
        _AZURE_MOCKS[mod_name] = types.ModuleType(mod_name)
        sys.modules[mod_name] = _AZURE_MOCKS[mod_name]

if 'azure.core' in _AZURE_MOCKS:
    _AZURE_MOCKS['azure.core'].MatchConditions = types.SimpleNamespace(IfNotModified='IfNotModified')
if 'azure.core.exceptions' in _AZURE_MOCKS:
    for name in ('ResourceExistsError', 'ResourceModifiedError', 'ResourceNotFoundError'):
        setattr(_AZURE_MOCKS['azure.core.exceptions'], name, type(name, (Exception,), {}))

# Add fake classes/attributes needed for function_app.py top-level imports
_func_mod = sys.modules['azure.functions']
_func_mod.FunctionApp = type('FunctionApp', (), {
    'route': lambda *a, **kw: (lambda f: f),
    'timer_trigger': lambda *a, **kw: (lambda f: f),
})
_func_mod.AuthLevel = types.SimpleNamespace(ANONYMOUS='anonymous', FUNCTION='function')
_func_mod.HttpRequest = object
_func_mod.HttpResponse = type('HttpResponse', (), {'__init__': lambda self, *a, **kw: None})
_func_mod.TimerRequest = object

_tables_mod = sys.modules['azure.data.tables']
_tables_mod.TableServiceClient = type('TableServiceClient', (), {})
_tables_mod.EntityProperty = type('EntityProperty', (), {})
_tables_mod.EdmType = types.SimpleNamespace(INT64='Int64')

_identity_mod = sys.modules['azure.identity']
_identity_mod.DefaultAzureCredential = type('DefaultAzureCredential', (), {})

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from function_app import (
    _compute_windows_ri,
    _pricing_has_ri,
    _derive_trusted_launch,
    detect_cpu_vendor,
    extract_capabilities,
    extract_capabilities_for_cache,
    extract_capabilities_for_diff,
    calculate_numeric_diff,
    calculate_price_diff,
    calculate_boolean_diff,
    calculate_similarity,
    calculate_detailed_differences,
    _asymmetric_score,
    get_gpu_performance,
    select_region_prices,
    _is_payg_item,
    build_grid_row,
    _price_changed,
    record_price_history,
    prune_price_history,
    _history_summary,
    _build_history_series,
)


# ============================================================================
# build_grid_row tests
# ============================================================================

@pytest.mark.unit
class TestCapacityProtection:
    @pytest.mark.parametrize('cpu,ram,state', [
        (16, 112, 'meets_minimums'), (16, 128, 'meets_minimums'),
        (32, 112, 'meets_minimums'), (16, 64, 'below_minimums'),
        (16, 32, 'below_minimums'), (8, 128, 'below_minimums'),
        (15.999999, 112, 'below_minimums'),
        (None, 64, 'below_minimums'), (None, 128, 'unassessed'),
    ])
    def test_assessment(self, cpu, ram, state):
        from function_app import assess_capacity, capacity_requirements_for
        requirements = capacity_requirements_for({'vCPUs': 16, 'memoryGB': 112})
        actual = assess_capacity(requirements, {'vCPUs': cpu, 'memoryGB': ram})
        assert actual['state'] == state
        if ram == 64:
            reason = next(r for r in actual['reasons'] if r['resource'] == 'memoryGB')
            assert reason == dict(code='below_minimum', resource='memoryGB',
                                  actual=64, required=112, deficit=48,
                                  deficitPercent=48 / 112 * 100)
        if cpu is None:
            assert dict(code='unknown', resource='vCPUs') in actual['reasons']

    @pytest.mark.parametrize('value', [None, 0, -1, True, False, '16', float('nan'), float('inf')])
    @pytest.mark.parametrize('key', ['vCPUs', 'memoryGB'])
    def test_invalid_facts_never_qualify(self, value, key):
        from function_app import assess_capacity, capacity_requirements_for
        valid = dict(vCPUs=16, memoryGB=112)
        requirements = capacity_requirements_for(valid)
        bad = {**valid, key: value}
        assert assess_capacity(requirements, bad)['state'] == 'unassessed'
        assert assess_capacity(capacity_requirements_for(bad), valid)['state'] == 'unassessed'

    def test_effective_cpu_and_bad_cache_boundary(self, caplog):
        from function_app import _effective_vcpus
        assert _effective_vcpus({'vCPUs': '16', 'vCPUsAvailable': '4'}) == 4
        for invalid in [True, 'NaN', 'Infinity', '-1', 'invalid']:
            assert _effective_vcpus({'vCPUs': '16', 'vCPUsAvailable': invalid}) == 0
        for value in [True, '16', None, float('nan'), float('inf')]:
            caps = extract_capabilities({
                'name': 'Standard_E16-4ds_v5', 'cachedCapacity': dict(vCPUs=value, memoryGB=value),
                'capabilities': [{'name': 'vCPUs', 'value': '16'}, {'name': 'MemoryGB', 'value': '112'}]})
            assert caps['vCPUs'] == caps['memoryGB'] == 0
        assert 'Invalid or missing capacity fact' in caplog.text

    @staticmethod
    def sku(name, cpu=16, ram=112, **extra):
        return dict(name=name, pricing=dict(monthlyPrice=100, ri1YearMonthly=80),
                    capabilities=[
                        dict(name='vCPUs', value=cpu), dict(name='MemoryGB', value=ram),
                        dict(name='HyperVGenerations', value='V1,V2'),
                        dict(name='MaxResourceVolumeMB', value='0')], **extra)

    @pytest.fixture
    def compare(self, monkeypatch):
        import json
        import function_app as app

        class Response:
            def __init__(self, body, status_code=200, **kwargs):
                self.body, self.status_code = json.loads(body), status_code

        monkeypatch.setenv('AZURE_SUBSCRIPTION_ID', 'test')
        monkeypatch.setattr(app.func, 'HttpResponse', Response)
        monkeypatch.setattr(app, 'get_access_token', lambda: 'test')

        def run(catalog, **params):
            monkeypatch.setattr(app, 'get_vm_skus_with_cache', lambda *args: (catalog, 'fixture'))
            return app.compare_vms(types.SimpleNamespace(method='POST', get_json=lambda: {
                'skuName': catalog[0]['name'], 'location': 'eastus2',
                'minSimilarityScore': 0, 'targetGen': 'any', **params}))
        return run

    def test_route_default_optional_groups_caps_and_full_pool(self, compare, monkeypatch):
        import function_app as app
        # Force every undersized D-family result above the eligible E-family pool.
        monkeypatch.setattr(app, 'calculate_recommendation_score',
                            lambda score, source, candidate, *args, **kwargs: {
                                'score': 99 if candidate['family'] == 'D' else 10,
                                'components': {}})
        catalog = [self.sku('Standard_D14_v2')]
        catalog += [self.sku(f'Standard_D16s_v{i}', ram=64) for i in range(3, 64)]
        catalog += [self.sku('Standard_E16s_v5', ram=128), self.sku('Standard_E16s_v6', ram=128),
                    self.sku('Unknown', cpu=0)]
        default = compare(catalog, maxResults=1)
        assert default.status_code == 200
        body = default.body
        assert body['totalMatches'] == 2
        assert len(body['alternatives']) == 1
        assert body['alternatives'][0]['memoryGB'] == 128
        assert 'downsizingAlternatives' not in body
        assert 'totalDownsizingMatches' not in body
        assert body['capacitySummary'] == {
            'meets_minimums': dict(assessedCandidates=2, passingSimilarity=2, returned=1),
            'below_minimums': dict(assessedCandidates=61, passingSimilarity=61, returned=0),
            'unassessed': dict(assessedCandidates=1, passingSimilarity=0, returned=0)}
        optional = compare(catalog, maxResults=1, includeDownsizingOptions=True).body
        assert len(optional['downsizingAlternatives']) == 1
        assert optional['totalDownsizingMatches'] == 61
        assert optional['alternatives'] == body['alternatives']
        uncapped = compare(catalog, includeDownsizingOptions=True).body
        assert len(uncapped['alternatives']) == 2
        assert len(uncapped['downsizingAlternatives']) == 61
        for invalid in ['true', 1, None, [], {}]:
            assert compare(catalog, includeDownsizingOptions=invalid).status_code == 400

    def test_no_match_unknown_source_and_constraints(self, compare):
        source = self.sku('Standard_D14_v2')
        below = self.sku('Standard_D16s_v5', ram=64, architecture='Arm64')
        body = compare([source, below], includeDownsizingOptions=True).body
        assert body['alternatives'] == [] and body['totalMatches'] == 0
        assert len(body['downsizingAlternatives']) == 1
        assert body['targetSku']['memoryGB'] == 112
        partial = compare([source, self.sku('Partial', cpu='invalid', ram=64)],
                          includeDownsizingOptions=True).body
        reasons = partial['downsizingAlternatives'][0]['capacityAssessment']['reasons']
        assert {reason['code'] for reason in reasons} == {'below_minimum', 'unknown'}
        for value in ['invalid', True, float('nan'), float('inf'), -1, 0]:
            body = compare([self.sku('Source', ram=value), below],
                           includeDownsizingOptions=True).body
            assert body['capacityRequirements']['state'] == 'unassessed'
            assert body['alternatives'] == body['downsizingAlternatives'] == []
            assert body['capacitySummary']['unassessed']['assessedCandidates'] == 1
        constrained = compare([source, below], architectureFilter='x64').body
        assert sum(g['assessedCandidates'] for g in constrained['capacitySummary'].values()) == 0
        filtered = compare([source, self.sku('Standard_E16s_v5', ram=128)],
                           minSimilarityScore=101).body
        assert filtered['totalMatches'] == 0
        assert filtered['capacitySummary']['meets_minimums']['assessedCandidates'] == 1
        assert compare([source]).body['alternatives'] == []

    def test_scores_order_and_bulk_ri_cover_both_groups(self, compare, monkeypatch):
        import function_app as app
        source, fit, below = self.sku('Source'), self.sku('Standard_E16s_v5', ram=128), self.sku('Standard_D16s_v5', ram=64)
        for row in [source, fit, below]:
            row['pricing'].pop('ri1YearMonthly')
        calls = []

        def get(url, **kwargs):
            calls.append(url)
            return types.SimpleNamespace(ok=True, json=lambda: dict(Items=[
                dict(armSkuName=row['name'], reservationTerm='1 Year', unitPrice=960)
                for row in [source, fit, below]]))
        monkeypatch.setattr(app.requests, 'get', get)
        body = compare([source, fit, below], includeDownsizingOptions=True).body
        assert len(calls) == 1
        assert all(row['pricing']['ri1YearMonthly'] == 80 for row in [
            body['targetSku'], *body['alternatives'], *body['downsizingAlternatives']])
        first = body['alternatives'][0]
        assert compare([source, fit]).body['alternatives'][0] == first

    def test_deployment_contract_cases_against_real_mocked_route(self, compare, monkeypatch):
        from .test_api_contract import TestCapacityContracts
        import requests
        constrained = self.sku('Standard_E16-4ds_v5', cpu=16, ram=128)
        constrained['capabilities'].append(dict(name='vCPUsAvailable', value='4'))
        catalog = [self.sku('Standard_D14_v2'), constrained,
                   self.sku('Standard_E16s_v5', ram=128), self.sku('Standard_D16s_v5', ram=64)]

        def post(url, json, **kwargs):
            response = compare(catalog, **json)
            response.json = lambda: response.body

            def raise_for_status():
                assert response.status_code == 200, response.body
            response.raise_for_status = raise_for_status
            return response
        monkeypatch.setattr(requests, 'post', post)
        contract = TestCapacityContracts()
        for source in ('Standard_D14_v2', 'Standard_E16-4ds_v5'):
            for optional in (False, True):
                contract.test_comparison_partitions_capacity_before_caps('offline', optional, source)
        contract.test_default_and_invalid_flag('offline')

    def test_quality_guard_accepts_explicit_no_match_and_rejects_leaks(self, compare):
        import importlib.util
        from pathlib import Path
        path = Path(__file__).resolve().parents[3] / 'scripts' / 'check_recommendation_quality.py'
        spec = importlib.util.spec_from_file_location('quality_guard', path)
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        source = self.sku('Standard_D14_v2')
        body = compare([source, self.sku('Small', ram=64)]).body
        assert guard.capacity_problems(body) == []
        body = compare([source, self.sku('Fit', ram=128)]).body
        assert guard.capacity_problems(body) == []
        body['alternatives'][0]['memoryGB'] = 64
        assert guard.capacity_problems(body)


@pytest.mark.unit
class TestPublicRegions:
    @pytest.mark.parametrize('bootstrap_only,expected', [
        (True, ['belgiumcentral']),
        (False, ['eastus', 'belgiumcentral']),
    ])
    def test_scheduled_refresh_uses_discovery_and_bootstraps_new_regions(
            self, monkeypatch, bootstrap_only, expected):
        import function_app as app
        from .test_regions import Table
        table = Table()
        regions = [
            {'name': 'eastus', 'lifecycle': 'active', 'dataStatus': 'ready'},
            {'name': 'belgiumcentral', 'lifecycle': 'active', 'dataStatus': 'pending'},
            {'name': 'futureeast', 'lifecycle': 'announced', 'dataStatus': 'announced'},
        ]
        monkeypatch.setenv('SKU_CACHE_STORAGE_ACCOUNT', 'fixture')
        monkeypatch.setenv('AZURE_SUBSCRIPTION_ID', 'subscription')
        monkeypatch.setattr(app, 'TableServiceClient', lambda **kw: types.SimpleNamespace(
            create_table_if_not_exists=lambda *a: None, get_table_client=lambda *a: table))
        monkeypatch.setattr(app, 'get_access_token', lambda: 'token')
        monkeypatch.setattr(app, '_sku_refresh_lease', lambda *args: nullcontext())
        monkeypatch.setattr(app, 'sync_catalog', lambda *args: {
            'count': 3, 'regions': regions, 'discoveredAt': '2026-11-13T00:00:00+00:00',
            'discoveryError': None,
        })
        monkeypatch.setattr(app, 'fetch_network_bandwidth', lambda: {})
        monkeypatch.setattr(app, 'seed_cpu_performance_table', lambda *args: None)
        monkeypatch.setattr(app, 'seed_gpu_performance_table', lambda *args: None)
        monkeypatch.setattr(app, 'prune_price_history', lambda *args: None)
        called = []

        def refresh(region, *args):
            called.append(region)
            return 2, {'region': region, 'totalSkus': 2, 'paygLinux': 2}

        monkeypatch.setattr(app, 'refresh_region', refresh)
        monkeypatch.setattr(app, '_emit_coverage_telemetry', lambda *args: None)
        app._run_sku_refresh(bootstrap_only)
        assert sorted(called) == sorted(expected)
        assert table.rows['status', 'belgiumcentral']['dataStatus'] == 'ready'

    def test_paginated_skus_are_persisted_and_used_live(self, monkeypatch):
        import function_app as app
        from .test_regions import Table

        pages = 0

        def get(url, **kwargs):
            nonlocal pages
            pages += 1
            return types.SimpleNamespace(ok=True, json=lambda: {
                'value': [{
                    'name': f'Standard_D{pages}s_v5', 'resourceType': 'virtualMachines',
                    'locations': ['BELGIUMCENTRAL'],
                    'capabilities': [{'name': 'vCPUs', 'value': '2'},
                                     {'name': 'MemoryGB', 'value': '8'}],
                }, {
                    'name': 'Standard_Foreign', 'resourceType': 'virtualMachines',
                    'locations': ['eastus'],
                }, {
                    'name': 'Standard_Unknown', 'resourceType': 'virtualMachines',
                }, {
                    'name': 'Standard_D2s_v5_Promo', 'resourceType': 'virtualMachines',
                    'locations': ['belgiumcentral'],
                }],
                **({'nextLink': 'https://management.azure.com/second'} if pages % 2 else {}),
            })

        class SkuTable(Table):
            def submit_transaction(self, operations):
                for _, entity in operations:
                    self.upsert_entity(entity)

            def query_entities(self, **kwargs):
                return super().query_entities(kwargs['query_filter'])

        table = SkuTable()
        monkeypatch.setattr(app.requests, 'get', get)
        monkeypatch.setattr(app, 'fetch_bulk_region_pricing', lambda *a, **k: {})
        count, _ = app.refresh_region('belgiumcentral', 'subscription', 'token', table)
        assert count == 2
        assert {key[1] for key in table.rows} == {'Standard_D1s_v5', 'Standard_D2s_v5'}
        assert len(app.get_vm_skus_for_location('subscription', 'belgiumcentral', 'token')) == 2
        assert pages == 4

    @pytest.mark.parametrize('skus', [
        [],
        [{'name': 'Standard_Foreign', 'resourceType': 'virtualMachines', 'locations': ['eastus']}],
    ])
    def test_empty_compute_response_preserves_previous_cache(self, monkeypatch, skus):
        import function_app as app
        monkeypatch.setattr(app, 'arm_collection', lambda *args: skus)
        monkeypatch.setattr(app, 'fetch_bulk_region_pricing',
                            lambda *args, **kwargs: pytest.fail('Empty Compute must not fetch pricing'))
        count, coverage = app.refresh_region('belgiumcentral', 'subscription', 'token', object())
        assert count == coverage['totalSkus'] == 0

    def test_region_endpoint_and_bootstrap_use_persisted_catalog(self, monkeypatch):
        import function_app as app
        from .test_regions import Table
        table = Table()
        table.upsert_entity({
            'PartitionKey': 'public', 'RowKey': 'catalog', 'discoveredAt': '2026-11-13T00:00:00+00:00',
            'regionsJson': '[{"name":"belgiumcentral","displayName":"Belgium Central","lifecycle":"active"}]',
        })
        monkeypatch.setenv('SKU_CACHE_STORAGE_ACCOUNT', 'fixture')
        monkeypatch.setattr(app, 'TableServiceClient', lambda **kw:
                            types.SimpleNamespace(get_table_client=lambda *a: table))
        monkeypatch.setattr(app.func, 'HttpResponse', lambda body, **kw:
                            types.SimpleNamespace(body=body, **kw))
        result = app.list_regions(object())
        import json
        data = json.loads(result.body)
        assert data['regions'][0]['dataStatus'] == 'pending'
        assert data['regions'][0]['name'] == 'belgiumcentral'
        table.rows.clear()
        assert app.list_regions(object()).status_code == 503

    @pytest.mark.parametrize('hours,stale', [(26, False), (28, True)])
    def test_region_freshness_uses_last_success_not_latest_failed_attempt(self, hours, stale):
        import region_catalog
        from datetime import datetime, timedelta, timezone
        from .test_regions import Table
        table = Table()
        now = datetime.now(timezone.utc)
        succeeded = (now - timedelta(hours=hours)).isoformat()
        table.upsert_entity({
            'PartitionKey': 'public', 'RowKey': 'catalog', 'discoveredAt': now.isoformat(),
            'regionsJson': '[{"name":"eastus","displayName":"East US","lifecycle":"active"}]',
        })
        table.upsert_entity({
            'PartitionKey': 'status', 'RowKey': 'eastus', 'dataStatus': 'ready',
            'lastSuccessfulRefresh': succeeded, 'skuCount': 2, 'pricedSkuCount': 2,
        })
        region_catalog.record_refresh(table, 'eastus', error=RuntimeError('Refresh failed'))
        served = region_catalog.read_catalog(table)['regions'][0]
        assert served['dataStatus'] == 'failed'
        assert served['lastSuccessfulRefresh'] == succeeded
        assert served['dataStale'] is stale

@pytest.mark.unit
class TestSkuCatalogReconciliation:
    @staticmethod
    def sku(name, region):
        return {'name': name, 'resourceType': 'virtualMachines', 'locations': [region]}

    @pytest.fixture
    def setup_reconciliation(self, monkeypatch):
        import function_app as app
        from .test_regions import Table

        class SkuTable(Table):
            def query_entities(self, query_filter, parameters=None, select=None):
                self.queries.append((query_filter, parameters, select))
                if parameters:
                    query_filter = f"PartitionKey eq '{parameters['region']}'"
                rows = super().query_entities(query_filter)
                return [{key: row[key] for key in select} for row in rows] if select else rows

        region_table, sku_table = Table(), SkuTable()
        sku_table.queries = []
        regions = [
            {'name': name, 'lifecycle': 'active', 'dataStatus': 'ready'}
            for name in ('eastus', 'swedencentral', 'westus')
        ]
        regions.extend([
            {'name': 'pending', 'lifecycle': 'active', 'dataStatus': 'pending'},
            {'name': 'failed', 'lifecycle': 'active', 'dataStatus': 'failed'},
            {'name': 'future', 'lifecycle': 'announced', 'dataStatus': 'announced'},
        ])
        catalog = {
            'count': len(regions), 'regions': regions,
            'discoveredAt': '2026-12-14T00:00:00+00:00', 'discoveryError': None,
        }
        monkeypatch.setenv('SKU_CACHE_STORAGE_ACCOUNT', 'fixture')
        monkeypatch.setenv('AZURE_SUBSCRIPTION_ID', 'subscription')
        monkeypatch.setattr(app, 'TableServiceClient', lambda **kw: types.SimpleNamespace(
            create_table_if_not_exists=lambda *a: None,
            get_table_client=lambda name: region_table if name == app.REGION_TABLE else sku_table))
        monkeypatch.setattr(app, 'get_access_token', lambda: 'token')
        monkeypatch.setattr(app, '_sku_refresh_lease', lambda *args: nullcontext())
        monkeypatch.setattr(app, 'read_catalog', lambda *args: catalog)
        monkeypatch.setattr(app, 'sync_catalog', lambda *args: pytest.fail('Hourly checks must not rediscover'))
        monkeypatch.setattr(app, 'fetch_network_bandwidth', lambda: {})
        monkeypatch.setattr(app, 'seed_cpu_performance_table', lambda *args: None)
        monkeypatch.setattr(app, 'seed_gpu_performance_table', lambda *args: None)
        monkeypatch.setattr(app, 'prune_price_history', lambda *args: pytest.fail('No hourly history scan'))
        monkeypatch.setattr(app.time, 'sleep', lambda *args: None)
        monkeypatch.setattr(app, '_emit_coverage_telemetry', lambda *args: None)
        for region in ('eastus', 'swedencentral', 'westus'):
            sku_table.upsert_entity({
                'PartitionKey': region, 'RowKey': 'Standard_D2s_v5', 'name': 'Standard_D2s_v5',
            })
        return app, catalog, region_table, sku_table

    def test_late_published_size_on_second_page_refreshes_only_affected_region(
            self, monkeypatch, setup_reconciliation, caplog):
        app, _, region_table, _ = setup_reconciliation
        refreshed, urls = [], []

        def get(url, **kwargs):
            urls.append(url)
            second = url == 'https://management.azure.com/second'
            region = 'swedencentral' if second else re.search(r"location eq '([^']+)'", url).group(1)
            payload = {'value': [
                self.sku('Standard_L2s_v5' if second else 'Standard_D2s_v5', region.upper()),
                self.sku('Standard_Ignore_Promo', region),
                {**self.sku('Standard_NotAVm', region), 'resourceType': 'disks'},
                self.sku('Standard_Foreign', 'anotherregion'),
            ]}
            if "location eq 'swedencentral'" in url:
                payload['nextLink'] = 'https://management.azure.com/second'
            return types.SimpleNamespace(ok=True, json=lambda: payload)

        def refresh(region, *args):
            refreshed.append(region)
            return 2, {'region': region, 'totalSkus': 2, 'paygLinux': 2}

        monkeypatch.setattr(app.requests, 'get', get)
        monkeypatch.setattr(app, 'refresh_region', refresh)
        with caplog.at_level('INFO'):
            app.reconcile_sku_catalog(None)
        assert refreshed == ['swedencentral']
        assert len(urls) == 4
        assert region_table.rows['status', 'swedencentral']['dataStatus'] == 'ready'
        assert region_table.rows['sku-reconciliation', 'swedencentral']['missingSkuCount'] == 1
        import json
        events = [json.loads(record.message) for record in caplog.records
                  if record.message.startswith('{')]
        assert any(event['event_type'] == 'sku_reconciliation_refresh_run' for event in events)
        assert not any(event['event_type'] == 'sku_refresh_run' for event in events)

    def test_equal_or_smaller_inventory_and_promo_do_not_refresh_prices(
            self, monkeypatch, setup_reconciliation):
        app, _, region_table, sku_table = setup_reconciliation
        sku_table.upsert_entity({
            'PartitionKey': 'eastus', 'RowKey': 'Standard_D4s_v5', 'name': 'Standard_D4s_v5',
        })
        monkeypatch.setattr(app, 'get_vm_skus_for_location', lambda *args: [
            self.sku('Standard_D2s_v5', args[1]), self.sku('Standard_D2s_v5_Promo', args[1]),
        ])
        monkeypatch.setattr(app, 'refresh_region', lambda *args: pytest.fail('No regional refresh'))
        monkeypatch.setattr(app, 'fetch_network_bandwidth', lambda: pytest.fail('No enrichment fetch'))
        monkeypatch.setattr(app, 'fetch_bulk_region_pricing', lambda *a, **k: pytest.fail('No pricing fetch'))
        monkeypatch.setattr(app, 'get_vm_skus_with_cache', lambda *args: pytest.fail('No process cache'))
        app.reconcile_sku_catalog(None)
        assert len(region_table.rows) == 3
        assert all(row['error'] == '' and row['missingSkuCount'] == 0
                   for row in region_table.rows.values())
        assert ('eastus', 'Standard_D4s_v5') in sku_table.rows
        assert all(query[2] == ['RowKey'] and query[1]['region'] in
                   ('eastus', 'swedencentral', 'westus') for query in sku_table.queries)

    @pytest.mark.parametrize('missing,check_limit,refresh_limit,expected', [
        (False, 2, 1, [[], []]),
        (True, 3, 1, [['eastus'], ['swedencentral'], ['westus']]),
    ])
    def test_durable_rotation_respects_check_and_refresh_caps(
            self, monkeypatch, setup_reconciliation, missing, check_limit, refresh_limit, expected):
        app, catalog, region_table, sku_table = setup_reconciliation
        checked = []
        monkeypatch.setattr(app, 'SKU_RECONCILE_CHECK_LIMIT', check_limit)
        monkeypatch.setattr(app, 'SKU_RECONCILE_REFRESH_LIMIT', refresh_limit)

        def fetch(subscription, region, token):
            checked.append(region)
            return [self.sku('Standard_L2s_v5' if missing else 'Standard_D2s_v5', region)]

        monkeypatch.setattr(app, 'get_vm_skus_for_location', fetch)
        for targets in expected:
            found, errors = app._sku_reconciliation_targets(
                catalog, region_table, sku_table, 'subscription', 'token')
            assert found == targets
            assert errors == []
        assert checked == (['eastus', 'swedencentral', 'westus'] if missing else
                           ['eastus', 'swedencentral', 'westus', 'eastus'])
        assert all(row['lastAttempt'] for row in region_table.rows.values())

    @pytest.mark.parametrize('failure', ['page', 'empty', 'off-region', 'cache'])
    def test_failed_checks_surface_and_advance_without_touching_ready_cache(
            self, monkeypatch, setup_reconciliation, failure):
        app, catalog, region_table, sku_table = setup_reconciliation
        monkeypatch.setattr(app, 'SKU_RECONCILE_CHECK_LIMIT', 1)
        if failure == 'page':
            calls = []

            def get(url, **kwargs):
                calls.append(url)
                return types.SimpleNamespace(
                    ok=len(calls) == 1, status_code=403,
                    json=lambda: {'value': [{'name': 'Standard_L2s_v5',
                                            'resourceType': 'virtualMachines'}],
                                  'nextLink': 'https://management.azure.com/second'})

            monkeypatch.setattr(app.requests, 'get', get)
        else:
            monkeypatch.setattr(app, 'get_vm_skus_for_location',
                                lambda *args: [] if failure == 'empty' else [
                                    self.sku('Standard_L2s_v5',
                                             'anotherregion' if failure == 'off-region' else args[1])])
            if failure == 'cache':
                monkeypatch.setattr(sku_table, 'query_entities',
                                    lambda **kw: (_ for _ in ()).throw(RuntimeError('Storage unavailable')))
        monkeypatch.setattr(app, 'refresh_region', lambda *args: pytest.fail('No partial refresh'))
        with pytest.raises(RuntimeError, match='SKU catalog reconciliation failed: eastus'):
            app.reconcile_sku_catalog(None)
        assert region_table.rows['sku-reconciliation', 'eastus']['error']
        assert all(region['dataStatus'] == 'ready' for region in catalog['regions'][:3])
        assert len(sku_table.rows) == 3
        # A permanently failing first region cannot pin the sweep on itself.
        with pytest.raises(RuntimeError, match='SKU catalog reconciliation failed: swedencentral'):
            app.reconcile_sku_catalog(None)
        assert region_table.rows['sku-reconciliation', 'swedencentral']['error']

    def test_progress_persistence_failure_aborts_instead_of_losing_rotation(
            self, monkeypatch, setup_reconciliation):
        app, _, region_table, _ = setup_reconciliation
        monkeypatch.setattr(app, 'get_vm_skus_for_location',
                            lambda *args: [self.sku('Standard_L2s_v5', args[1])])
        monkeypatch.setattr(region_table, 'upsert_entity',
                            lambda *args: (_ for _ in ()).throw(RuntimeError('Cannot persist progress')))
        monkeypatch.setattr(app, 'refresh_region', lambda *args: pytest.fail('No undurable refresh'))
        with pytest.raises(RuntimeError, match='Cannot persist progress'):
            app.reconcile_sku_catalog(None)

    @pytest.mark.parametrize('failure', ['exception', 'unpriced'])
    def test_targeted_refresh_failure_retries_and_preserves_bootstrap_status(
            self, monkeypatch, setup_reconciliation, failure, caplog):
        app, _, region_table, _ = setup_reconciliation
        monkeypatch.setattr(app, 'SKU_RECONCILE_CHECK_LIMIT', 1)
        monkeypatch.setattr(app, 'get_vm_skus_for_location',
                            lambda *args: [self.sku('Standard_L2s_v5', args[1])])
        refreshed = []

        def refresh(region, *args):
            refreshed.append(region)
            if failure == 'exception':
                raise RuntimeError('Pricing pagination incomplete')
            return 2, {'region': region, 'totalSkus': 2, 'paygLinux': 0}

        monkeypatch.setattr(app, 'refresh_region', refresh)
        with caplog.at_level('INFO'), pytest.raises(
                RuntimeError, match=r'1 of 1 region\(s\) not refreshed: eastus'):
            app.reconcile_sku_catalog(None)
        assert refreshed == ['eastus', 'eastus']
        assert region_table.rows['status', 'eastus']['dataStatus'] == (
            'failed' if failure == 'exception' else 'ready')
        assert region_table.rows['sku-reconciliation', 'eastus']['lastAttempt']
        import json
        summary = next(json.loads(record.message) for record in caplog.records
                       if record.message.startswith('{"event_type": "sku_reconciliation_refresh_run"'))
        assert summary['regionsFailed' if failure == 'exception' else 'regionsUnpriced'] == ['eastus']

    def test_missing_region_outcome_fails_closed(self, monkeypatch, setup_reconciliation):
        app, _, _, _ = setup_reconciliation
        monkeypatch.setattr(app, 'SKU_RECONCILE_CHECK_LIMIT', 1)
        monkeypatch.setattr(app, 'get_vm_skus_for_location',
                            lambda *args: [self.sku('Standard_L2s_v5', args[1])])
        monkeypatch.setattr(app, 'refresh_region',
                            lambda *args: (2, {'region': 'eastus', 'totalSkus': 2, 'paygLinux': 2}))
        monkeypatch.setattr(app, '_record_region_outcome', lambda *args: None)
        with pytest.raises(RuntimeError, match=r'1 of 1 region\(s\) not refreshed: eastus'):
            app.reconcile_sku_catalog(None)


@pytest.mark.unit
class TestSkuRefreshLease:
    @pytest.fixture
    def lease_table(self, monkeypatch):
        import function_app as app
        monkeypatch.delenv('AzureFunctionsJobHost__functionTimeout', raising=False)

        class Row(dict):
            def __init__(self, value, etag):
                super().__init__(value)
                self.metadata = {'etag': etag}

        class LeaseTable:
            row = None
            version = 0

            def create_entity(self, entity):
                if self.row is not None:
                    raise app.ResourceExistsError('Exists')
                self.version += 1
                self.row = Row(entity, str(self.version))
                return self.row.metadata

            def get_entity(self, partition, key):
                assert (partition, key) == ('lease', 'sku-cache-writer')
                return Row(self.row, self.row.metadata['etag'])

            def update_entity(self, entity, etag, match_condition):
                assert match_condition == app.MatchConditions.IfNotModified
                if self.row.metadata['etag'] != etag:
                    raise app.ResourceModifiedError('Changed')
                self.row = None
                return self.create_entity(entity)

            def delete_entity(self, partition, key, etag, match_condition):
                assert (partition, key) == ('lease', 'sku-cache-writer')
                assert match_condition == app.MatchConditions.IfNotModified
                if self.row.metadata['etag'] != etag:
                    raise app.ResourceModifiedError('Changed')
                self.row = None

        return LeaseTable()

    @pytest.mark.parametrize('bootstrap,reconcile', [(False, False), (True, False), (False, True)])
    def test_all_scheduled_modes_share_writer_lease(
            self, monkeypatch, lease_table, bootstrap, reconcile):
        import function_app as app
        monkeypatch.setenv('SKU_CACHE_STORAGE_ACCOUNT', 'fixture')
        monkeypatch.setenv('AZURE_SUBSCRIPTION_ID', 'subscription')
        monkeypatch.setattr(app, 'TableServiceClient', lambda **kw: types.SimpleNamespace(
            create_table_if_not_exists=lambda *args: None,
            get_table_client=lambda *args: lease_table))
        entered = []

        def worker(*args):
            assert lease_table.row
            entered.append(True)
            with pytest.raises(app.SkuRefreshInProgressError):
                app._run_sku_refresh(bootstrap, reconcile)

        monkeypatch.setattr(app, '_run_sku_refresh_locked', worker)
        app._run_sku_refresh(bootstrap, reconcile)
        assert entered == [True]
        assert lease_table.row is None

    def test_manual_refresh_rejects_busy_writer_before_fetching_data(self, monkeypatch, lease_table):
        import function_app as app
        monkeypatch.setenv('SKU_CACHE_STORAGE_ACCOUNT', 'fixture')
        monkeypatch.setenv('AZURE_SUBSCRIPTION_ID', 'subscription')
        monkeypatch.setattr(app, 'TableServiceClient', lambda **kw: types.SimpleNamespace(
            create_table_if_not_exists=lambda *args: None,
            get_table_client=lambda *args: lease_table))
        monkeypatch.setattr(app, 'refresh_region', lambda *args, **kw: pytest.fail('Concurrent write'))
        monkeypatch.setattr(app, 'get_access_token', lambda: pytest.fail('Busy lease must fail early'))
        monkeypatch.setattr(app.func, 'HttpResponse',
                            lambda body, **kw: types.SimpleNamespace(body=body, **kw))
        with app._sku_refresh_lease(lease_table):
            result = app.admin_refresh_region(types.SimpleNamespace(params={'region': 'eastus'}))
            assert result.status_code == 409
        assert lease_table.row is None

    def test_failure_releases_lease_and_expired_crashed_writer_can_be_replaced(self, lease_table):
        import function_app as app
        with pytest.raises(RuntimeError, match='Refresh failed'):
            with app._sku_refresh_lease(lease_table):
                raise RuntimeError('Refresh failed')
        assert lease_table.row is None
        lease_table.create_entity({
            'PartitionKey': 'lease', 'RowKey': 'sku-cache-writer',
            'owner': 'dead-worker', 'expiresAt': '2000-01-01T00:00:00+00:00',
        })
        with app._sku_refresh_lease(lease_table):
            assert lease_table.row['owner'] != 'dead-worker'
        assert lease_table.row is None

    def test_competing_expired_lease_takeover_is_conditional(self, monkeypatch, lease_table):
        import function_app as app
        lease_table.create_entity({
            'PartitionKey': 'lease', 'RowKey': 'sku-cache-writer',
            'owner': 'dead-worker', 'expiresAt': '2000-01-01T00:00:00+00:00',
        })
        original_update = lease_table.update_entity

        def competing_update(entity, etag, match_condition):
            lease_table.row = None
            lease_table.create_entity({**entity, 'owner': 'other-contender'})
            return original_update(entity, etag, match_condition)

        monkeypatch.setattr(lease_table, 'update_entity', competing_update)
        with pytest.raises(app.SkuRefreshInProgressError):
            with app._sku_refresh_lease(lease_table):
                pytest.fail('Lost ETag race must not enter writer body')
        assert lease_table.row['owner'] == 'other-contender'

    def test_old_cleanup_cannot_delete_new_owner(self, lease_table):
        import function_app as app
        with app._sku_refresh_lease(lease_table):
            replacement = {**lease_table.row, 'owner': 'replacement'}
            lease_table.row = None
            lease_table.create_entity(replacement)
        assert lease_table.row['owner'] == 'replacement'

    @pytest.mark.parametrize('timeout', ['02:00:00', '-1', 'invalid'])
    def test_unsafe_host_timeout_fails_before_acquiring_lease(self, monkeypatch, lease_table, timeout):
        import function_app as app
        monkeypatch.setenv('AzureFunctionsJobHost__functionTimeout', timeout)
        with pytest.raises(RuntimeError, match='at most one hour'):
            with app._sku_refresh_lease(lease_table):
                pytest.fail('No writer may outlive the lease safety window')
        assert lease_table.row is None


@pytest.mark.unit
class TestSavingsPlanPricing:
    @staticmethod
    def meter(windows=False, **overrides):
        return {
            'type': 'Consumption', 'armSkuName': 'Standard_D4s_v5',
            'armRegionName': 'eastus', 'skuName': 'D4s v5',
            'productName': 'Virtual Machines Dsv5 Series' + (' Windows' if windows else ''),
            'currencyCode': 'USD', 'unitOfMeasure': '1 Hour',
            'unitPrice': 0.376 if windows else 0.192,
            'savingsPlan': [
                {'term': '1 Year', 'unitPrice': 0.1316736},
                {'term': '3 Years', 'unitPrice': 0.0883584},
            ] if not windows else [],
            **overrides,
        }

    def pricing(self, linux=None, windows=None):
        import function_app as app
        pricing = {'currency': 'USD'}
        app._add_savings_plan_pricing(
            pricing, linux if linux is not None else self.meter(),
            windows if windows is not None else self.meter(True))
        return pricing

    def test_exact_rates_and_windows_estimate(self):
        pricing = self.pricing()
        assert pricing['sp1YearHourly'] == 0.1316736
        assert pricing['sp3YearHourly'] == 0.0883584
        assert pricing['sp1YearMonthly'] == 96.12
        assert pricing['sp1YearHourlyWindows'] == pytest.approx(0.3156736)
        assert pricing['sp3YearMonthlyWindows'] == round((0.0883584 + 0.184) * 730, 2)
        assert pricing['savingsPlanWindowsEstimated'] is True
        assert pricing['savingsPlanPricingStatus'] == 'available'

    @pytest.mark.parametrize('overrides', [
        {'type': 'Reservation'}, {'skuName': 'D4s v5 Spot'},
        {'skuName': 'D4s v5 Low Priority'}, {'productName': 'DedicatedHost'},
        {'productName': 'Cloud Services'}, {'productName': 'Virtual Machines Windows'},
        {'unitOfMeasure': '1 Month'}, {'currencyCode': 'EUR'},
    ])
    def test_ineligible_meters_never_supply_rates(self, overrides):
        pricing = self.pricing(self.meter(**overrides))
        assert pricing['sp1YearHourly'] is None
        assert pricing['savingsPlanPricingStatus'] == 'unavailable'

    @pytest.mark.parametrize('rate', [None, -1, float('nan'), float('inf'), '0.1', True])
    def test_invalid_rates_are_not_prices(self, rate):
        assert self.pricing(self.meter(savingsPlan=[
            {'term': '1 Year', 'unitPrice': rate}
        ]))['sp1YearHourly'] is None

    def test_zero_and_missing_terms(self):
        pricing = self.pricing(self.meter(savingsPlan=[
            {'term': '1 Year', 'unitPrice': 0}, {'term': '3 Year', 'unitPrice': 0.1}
        ]))
        assert pricing['sp1YearHourly'] == pricing['sp1YearMonthly'] == 0
        assert pricing['sp3YearHourly'] is None

    @pytest.mark.parametrize('overrides', [
        {'unitPrice': None}, {'unitPrice': 0.1}, {'currencyCode': 'EUR'},
        {'armRegionName': 'westus'}, {'skuName': 'D4s v5 Spot'},
        {'armSkuName': 'Standard_D2s_v5'}, {'unitOfMeasure': '1 Month'},
    ])
    def test_windows_requires_valid_matching_components(self, overrides):
        pricing = self.pricing(windows=self.meter(True, **overrides))
        assert pricing['sp1YearHourly'] is not None
        assert pricing['sp1YearHourlyWindows'] is None

    def test_cache_round_trip_and_merge_removes_missing_terms(self):
        import function_app as app
        entity = app._savings_plan_cache_fields(self.pricing())
        entity.update(app._savings_plan_cache_fields(self.pricing(self.meter(savingsPlan=[]))))
        recovered = app._cached_savings_plan_pricing(entity)
        assert recovered['sp1YearHourly'] is None
        assert recovered['savingsPlanPricingStatus'] == 'unavailable'
        assert app._cached_savings_plan_pricing({})['savingsPlanPricingStatus'] == 'not_refreshed'
        recovered = app._cached_savings_plan_pricing(app._savings_plan_cache_fields(self.pricing()))
        assert recovered['sp3YearHourly'] == 0.0883584

    def test_grid_preserves_zero_and_never_mixes_currencies(self):
        import function_app as app
        pricing = self.pricing(self.meter(savingsPlan=[{'term': '1 Year', 'unitPrice': 0}]))
        row = build_grid_row({'name': 'Standard_D4s_v5', **app._savings_plan_cache_fields(pricing)})
        assert row['sp1YearHourlyLinux'] == 0
        row = build_grid_row({'name': 'Standard_D4s_v5', **app._savings_plan_cache_fields(pricing)},
                             pricing_override={})
        assert row['sp1YearHourlyLinux'] is None
        assert row['savingsPlanPricingStatus'] == 'unavailable'

    @pytest.mark.parametrize('changes,expected_invalid', [
        ({}, False), ({'sp1YearMonthlyLinux': 1}, True),
        ({'sp1YearHourlyLinux': 0.0883584, 'sp1YearMonthlyLinux': 64.5}, True),
        ({'sp1YearHourlyWindows': 0.1316736}, True),
        ({'sp1YearHourlyLinux': 100}, True),
    ])
    def test_live_invariant_guard_detects_corruption(self, changes, expected_invalid):
        import function_app as app
        filename = os.path.join(os.path.dirname(__file__), '..', '..', '..',
                                'scripts', 'check_pricing_invariants.py')
        spec = importlib.util.spec_from_file_location('pricing_guard', filename)
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        pricing = self.pricing()
        row = build_grid_row({
            'name': 'Standard_D4s_v5', 'hourlyPriceUSD': 0.192,
            'hourlyPriceUSDWindows': 0.376, **app._savings_plan_cache_fields(pricing),
        })
        invalid, _, _ = guard.check_savings_plan_row({**row, **changes}, [self.meter()])
        assert bool(invalid) is expected_invalid

    @pytest.mark.parametrize('fetcher', ['get_vm_pricing', 'fetch_bulk_region_pricing'])
    def test_ingestion_preview_version_and_pagination(self, monkeypatch, fetcher):
        import function_app as app
        urls = []
        def get(url, **kwargs):
            urls.append(url)
            payload = {'Items': [self.meter()], 'NextPageLink': 'https://prices.azure.com/page2'} \
                if len(urls) == 1 else {'Items': [self.meter(True)], 'NextPageLink': None}
            return types.SimpleNamespace(ok=True, json=lambda: payload)
        monkeypatch.setattr(app.requests, 'get', get)
        if fetcher == 'get_vm_pricing':
            pricing = app.get_vm_pricing('Standard_D4s_v5', 'eastus', 'USD')
        else:
            pricing = app.fetch_bulk_region_pricing('eastus')['Standard_D4s_v5']
        assert 'api-version=2023-01-01-preview' in urls[0]
        assert len(urls) == 2
        assert pricing['sp1YearHourlyWindows'] == pytest.approx(0.3156736)

    def test_partial_refresh_raises(self, monkeypatch):
        import function_app as app
        monkeypatch.setattr(app.requests, 'get', lambda *a, **kw: types.SimpleNamespace(
            ok=False, status_code=503))
        monkeypatch.setattr(app.time, 'sleep', lambda *a: None)
        with pytest.raises(RuntimeError, match='incomplete'):
            app.fetch_bulk_region_pricing('eastus', require_complete=True)

    def test_regional_selection_uses_terms_and_windows_totals(self):
        items = [self.meter(), self.meter(True)]
        assert select_region_prices(items)['eastus']['hourlyPrice'] == 0.192
        assert select_region_prices(items, 'linux', 'sp1year')['eastus']['hourlyPrice'] == 0.1316736
        assert select_region_prices(items, 'windows', 'sp3year')['eastus']['hourlyPrice'] == \
            pytest.approx(0.2723584)
        assert select_region_prices([self.meter(savingsPlan=[])], 'linux', 'sp1year') == {}

    @pytest.mark.parametrize('model,status', [
        ('payg', 200), ('sp1year', 200), ('sp3year', 200), ('invalid', 400),
    ])
    def test_regional_route_contract(self, monkeypatch, model, status):
        import json
        import function_app as app
        class Response:
            def __init__(self, body, status_code=200, **kwargs):
                self.body = json.loads(body)
                self.status_code = status_code
        monkeypatch.setattr(app.func, 'HttpResponse', Response)
        monkeypatch.setattr(app, '_fetch_all_region_pricing', lambda *a: [
            self.meter(), self.meter(True),
        ])
        request = types.SimpleNamespace(params={
            'skuName': 'Standard_D4s_v5', 'os': 'windows', 'pricingModel': model,
        })
        response = app.compare_regions(request)
        assert response.status_code == status
        if status == 200:
            assert response.body['pricingModel'] == model
            assert response.body['regionCount'] == 1
            if model == 'sp1year':
                assert response.body['cheapest']['hourlyPrice'] == pytest.approx(0.3156736)

    def test_details_require_both_prices(self):
        pricing = self.pricing()
        source = {'name': 'Standard_D4s_v5'}
        alternative = {'name': 'Standard_D4s_v6'}
        result = calculate_detailed_differences(source, alternative, pricing, pricing)['pricing']
        assert result['sp1Year']['hourly']['target'] == 0.1316736
        assert result['sp1YearWindows']['estimated'] is True
        missing = {**pricing, 'sp1YearHourly': None}
        result = calculate_detailed_differences(source, alternative, pricing, missing)['pricing']
        assert result['sp1Year'] is None

    @pytest.mark.parametrize('priority', ['balanced', 'cost'])
    def test_savings_data_and_display_selection_do_not_change_ranking(self, monkeypatch, priority):
        import json
        import function_app as app

        class Response:
            def __init__(self, body, status_code=200, **kwargs):
                self.body = json.loads(body)
                self.status_code = status_code

        catalog = []
        for name, monthly in [('Standard_D4s_v5', 140), ('Standard_D4s_v6', 120),
                              ('Standard_D4as_v5', 110)]:
            catalog.append({'name': name, 'pricing': {
                'hourlyPrice': monthly / 730, 'monthlyPrice': monthly,
                'currency': 'USD', 'ri1YearMonthly': 80,
            }, 'capabilities': [
                {'name': 'vCPUs', 'value': '4'}, {'name': 'MemoryGB', 'value': '16'},
                {'name': 'HyperVGenerations', 'value': 'V1,V2'},
            ]})
        monkeypatch.setenv('AZURE_SUBSCRIPTION_ID', 'test')
        monkeypatch.setattr(app.func, 'HttpResponse', Response)
        monkeypatch.setattr(app, 'get_access_token', lambda: 'test')
        monkeypatch.setattr(app, 'get_vm_skus_with_cache', lambda *args: (catalog, 'cache'))
        body = {'skuName': 'Standard_D4s_v5', 'location': 'eastus',
                'priorityMode': priority, 'minSimilarityScore': 0,
                'sourceGen': 'gen1', 'targetGen': 'same'}
        request = types.SimpleNamespace(method='POST', get_json=lambda: body)
        before = app.compare_vms(request)
        assert before.status_code == 200
        for idx, sku in enumerate(catalog):
            sku['pricing'].update({'sp1YearHourly': idx, 'sp1YearMonthly': idx * 730})
        body['pricingModel'] = 'sp1year'
        after = app.compare_vms(request)
        assert after.status_code == 200
        assert [(a['name'], a['recommendationScore'], a['scoreBreakdown'])
                for a in before.body['alternatives']] == [
                    (a['name'], a['recommendationScore'], a['scoreBreakdown'])
                    for a in after.body['alternatives']]


class TestBuildGridRow:

    @pytest.mark.unit
    def test_family_derivation(self):
        assert build_grid_row({'name': 'Standard_D2s_v5'})['family'] == 'Dsv5'
        assert build_grid_row({'name': 'Standard_E96-24ads_v6'})['family'] == 'Eadsv6'

    @pytest.mark.unit
    def test_nvme_and_gpu_fields_are_enriched_from_reference_data(self):
        row = build_grid_row({
            'name': 'Standard_NC24ads_A100_v4',
            'nvme': True,
            'gpuCount': 1,
            'gpuType': 'A100',
        })

        assert row['nvme'] is True
        assert row['gpuCount'] == 1
        assert row['gpuType'] == 'NVIDIA A100 PCIe'

    @pytest.mark.unit
    def test_zero_and_missing_prices_are_none(self):
        row = build_grid_row({
            'name': 'Standard_D2s_v5',
            'hourlyPriceUSD': 0,
            'monthlyPriceUSD': 0.0,
        })

        assert row['hourlyLinux'] is None
        assert row['monthlyLinux'] is None
        assert row['hourlyWindows'] is None

    @pytest.mark.unit
    def test_pricing_override_takes_precedence(self):
        row = build_grid_row(
            {
                'name': 'Standard_D2s_v5',
                'hourlyPriceUSD': 0.1,
                'monthlyPriceUSD': 73.0,
                'hourlyPriceUSDWindows': 0.2,
                'ri1YearHourlyUSD': 0.05,
            },
            pricing_override={
                'hourlyPrice': 0.15,
                'monthlyPrice': 109.5,
                'hourlyPriceWindows': 0.25,
                'ri1YearHourly': 0.07,
            }
        )

        assert row['hourlyLinux'] == 0.15
        assert row['monthlyLinux'] == 109.5
        assert row['hourlyWindows'] == 0.25
        assert row['ri1YearHourlyLinux'] == 0.07

    @pytest.mark.unit
    def test_availability_zones_list(self):
        row = build_grid_row({
            'name': 'Standard_D2s_v5',
            'availabilityZones': '1,2, 3',
        })
        empty_row = build_grid_row({
            'name': 'Standard_D2s_v5',
            'availabilityZones': '',
        })

        assert row['availabilityZones'] == ['1', '2', '3']
        assert empty_row['availabilityZones'] == []


# ============================================================================
# GPU performance tests
# ============================================================================

class TestGpuPerformance:

    @pytest.mark.unit
    def test_a100_baseline_and_provenance(self):
        gpu = get_gpu_performance('Standard_NC24ads_A100_v4', 1)

        assert gpu['gpuType'] == 'NVIDIA A100 PCIe'
        assert gpu['gpuAllocation'] == 1
        assert gpu['gpuMemoryGB'] == 80
        assert gpu['gpuPerfProfile'] == 'ai-compute'
        assert gpu['gpuPerfScore'] == pytest.approx(100.0)
        assert gpu['gpuAzureSource'].startswith('https://learn.microsoft.com/')
        assert gpu['gpuHardwareSource'].startswith('https://www.nvidia.com/')

    @pytest.mark.unit
    def test_multi_gpu_totals_scale_with_allocation(self):
        gpu = get_gpu_performance('Standard_ND96isr_H100_v5', 8)

        assert gpu['gpuAllocation'] == 8
        assert gpu['gpuMemoryGB'] == 640
        assert gpu['gpuMemoryBandwidthGBps'] == 26800
        assert gpu['gpuPerfScore'] > 100

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ('sku_name', 'expected_type'),
        [
            ('Standard_NC6s_v3', 'NVIDIA Tesla V100 PCIe'),
            ('Standard_NC6s_v2', 'NVIDIA Tesla P100'),
            ('Standard_ND6s', 'NVIDIA Tesla P40'),
            ('Standard_NC24r', 'NVIDIA Tesla K80'),
            ('Standard_ND96asr_v4', 'NVIDIA A100 SXM'),
            ('Standard_ND96amsr_A100_v4', 'NVIDIA A100 SXM'),
        ]
    )
    def test_legacy_gpu_suffixes_are_mapped(self, sku_name, expected_type):
        assert get_gpu_performance(sku_name, 1)['gpuType'] == expected_type

    @pytest.mark.unit
    def test_ndm_a100_uses_80gb_variant(self):
        gpu = get_gpu_performance('Standard_ND96amsr_A100_v4', 8)
        assert gpu['gpuMemoryGB'] == 640

    @pytest.mark.unit
    def test_fractional_a10_allocation(self):
        gpu = get_gpu_performance('Standard_NV6ads_A10_v5', 1)

        assert gpu['gpuAllocation'] == pytest.approx(1 / 6, abs=0.0001)
        assert gpu['gpuMemoryGB'] == 4
        assert gpu['gpuPerfProfile'] == 'graphics'

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ('sku_name', 'allocation', 'memory_gb'),
        [
            ('Standard_NV6', 0.5, 8),
            ('Standard_NV12', 1.0, 16),
            ('Standard_NV24', 2.0, 32),
        ]
    )
    def test_legacy_m60_board_allocations(self, sku_name, allocation, memory_gb):
        gpu = get_gpu_performance(sku_name, 1)
        assert gpu['gpuAllocation'] == allocation
        assert gpu['gpuMemoryGB'] == memory_gb

    @pytest.mark.unit
    def test_unknown_and_non_gpu_skus_remain_unenriched(self):
        assert get_gpu_performance('Standard_D4s_v5', 0) is None
        assert get_gpu_performance('Standard_NX99_unknown_v1', 1) is None

    @pytest.mark.unit
    def test_unsupported_v710_metrics_remain_null(self):
        gpu = get_gpu_performance('Standard_NV24ads_V710_v5', 1)

        assert gpu['gpuType'] == 'AMD Radeon PRO V710'
        assert gpu['gpuMemoryGB'] == 24
        assert gpu['gpuPerfScore'] is None
        assert gpu['gpuFp32Tflops'] is None
        assert gpu['gpuHardwareSource'] is None

    @pytest.mark.unit
    def test_grid_enriches_gpu_data_from_code_mapping(self):
        row = build_grid_row({
            'name': 'Standard_NC24ads_A100_v4',
            'gpuCount': 1,
            'gpuType': '',
        })

        assert row['gpuType'] == 'NVIDIA A100 PCIe'
        assert row['gpuPerfScore'] == pytest.approx(100.0)

    @pytest.mark.unit
    def test_capability_extraction_enriches_before_scoring(self):
        capabilities = extract_capabilities({
            'name': 'Standard_NC24ads_A100_v4',
            'capabilities': [
                {'name': 'GPUs', 'value': '1'},
                {'name': 'GPUType', 'value': ''},
            ],
        })

        assert capabilities['gpuPerfScore'] == pytest.approx(100.0)
        assert capabilities['gpuAiScore'] == pytest.approx(100.0)

    @pytest.mark.unit
    def test_non_gpu_grid_shape_is_unchanged(self):
        row = build_grid_row({'name': 'Standard_D4s_v5', 'gpuCount': 0})

        assert row['gpuCount'] == 0
        assert row['gpuType'] == ''
        assert 'gpuPerfScore' not in row

    @pytest.mark.unit
    def test_detailed_gpu_contract_only_for_gpu_target(self):
        target = {
            'name': 'Standard_NC24ads_A100_v4',
            'vCPUs': 24, 'memoryGB': 220, 'gpuCount': 1,
        }
        alternative = {
            'name': 'Standard_NC40ads_H100_v5',
            'vCPUs': 40, 'memoryGB': 320, 'gpuCount': 1,
        }
        gpu_diff = calculate_detailed_differences(target, alternative, None, None)
        non_gpu_diff = calculate_detailed_differences(
            {'name': 'Standard_D4s_v5', 'vCPUs': 4, 'memoryGB': 16, 'gpuCount': 0},
            alternative,
            None,
            None
        )

        assert gpu_diff['gpu']['profile'] == 'ai-compute'
        assert gpu_diff['gpu']['performanceScore']['alternative'] > 100
        assert gpu_diff['gpu']['performanceBasis'] == 'theoretical-dense-peak'
        assert 'gpu' not in non_gpu_diff


# ============================================================================
# _compute_windows_ri tests
# ============================================================================

class TestComputeWindowsRI:

    @pytest.mark.unit
    def test_basic_surcharge(self):
        """Windows RI = Linux RI + (Windows PAYG - Linux PAYG) license surcharge."""
        pricing = {
            'hourlyPrice': 0.384,          # Linux PAYG hourly
            'hourlyPriceWindows': 0.752,    # Windows PAYG hourly
            'ri1YearHourly': 0.2266,
            'ri3YearHourly': 0.1421,
        }
        _compute_windows_ri(pricing)

        surcharge = 0.752 - 0.384  # 0.368
        assert pricing['ri1YearHourlyWindows'] == pytest.approx(0.2266 + surcharge, abs=0.001)
        assert pricing['ri3YearHourlyWindows'] == pytest.approx(0.1421 + surcharge, abs=0.001)
        assert pricing['ri1YearMonthlyWindows'] == pytest.approx((0.2266 + surcharge) * 730, abs=1.0)
        assert pricing['ri3YearMonthlyWindows'] == pytest.approx((0.1421 + surcharge) * 730, abs=1.0)

    @pytest.mark.unit
    def test_no_windows_pricing(self):
        """Should not add Windows RI fields when Windows PAYG is missing."""
        pricing = {
            'hourlyPrice': 0.384,
            'hourlyPriceWindows': None,
            'ri1YearHourly': 0.2266,
        }
        _compute_windows_ri(pricing)
        assert 'ri1YearHourlyWindows' not in pricing

    @pytest.mark.unit
    def test_no_linux_pricing(self):
        """Should not add Windows RI fields when Linux PAYG is missing."""
        pricing = {
            'hourlyPrice': None,
            'hourlyPriceWindows': 0.752,
            'ri1YearHourly': 0.2266,
        }
        _compute_windows_ri(pricing)
        assert 'ri1YearHourlyWindows' not in pricing

    @pytest.mark.unit
    def test_zero_surcharge(self):
        """Should not add Windows RI when surcharge is zero or negative."""
        pricing = {
            'hourlyPrice': 0.384,
            'hourlyPriceWindows': 0.384,  # Same as Linux = 0 surcharge
            'ri1YearHourly': 0.2266,
        }
        _compute_windows_ri(pricing)
        assert 'ri1YearHourlyWindows' not in pricing

    @pytest.mark.unit
    def test_only_1yr_ri(self):
        """Should compute only 1yr Windows RI when 3yr is missing."""
        pricing = {
            'hourlyPrice': 0.384,
            'hourlyPriceWindows': 0.752,
            'ri1YearHourly': 0.2266,
            'ri3YearHourly': None,
        }
        _compute_windows_ri(pricing)
        assert 'ri1YearHourlyWindows' in pricing
        assert 'ri3YearHourlyWindows' not in pricing

    @pytest.mark.unit
    def test_only_3yr_ri(self):
        """Should compute only 3yr Windows RI when 1yr is missing."""
        pricing = {
            'hourlyPrice': 0.384,
            'hourlyPriceWindows': 0.752,
            'ri1YearHourly': None,
            'ri3YearHourly': 0.1421,
        }
        _compute_windows_ri(pricing)
        assert 'ri1YearHourlyWindows' not in pricing
        assert 'ri3YearHourlyWindows' in pricing


# ============================================================================
# _pricing_has_ri tests
# ============================================================================

class TestPricingHasRI:

    @pytest.mark.unit
    def test_has_both_ri(self):
        assert _pricing_has_ri({'ri1YearMonthly': 100, 'ri3YearMonthly': 60}) is True

    @pytest.mark.unit
    def test_has_only_1yr(self):
        assert _pricing_has_ri({'ri1YearMonthly': 100, 'ri3YearMonthly': None}) is True

    @pytest.mark.unit
    def test_has_only_3yr(self):
        assert _pricing_has_ri({'ri1YearMonthly': None, 'ri3YearMonthly': 60}) is True

    @pytest.mark.unit
    def test_no_ri_fields(self):
        assert _pricing_has_ri({'hourlyPrice': 0.5}) is False

    @pytest.mark.unit
    def test_both_none(self):
        assert _pricing_has_ri({'ri1YearMonthly': None, 'ri3YearMonthly': None}) is False

    @pytest.mark.unit
    def test_none_pricing(self):
        assert _pricing_has_ri(None) is False

    @pytest.mark.unit
    def test_empty_dict(self):
        assert _pricing_has_ri({}) is False


# ============================================================================
# detect_cpu_vendor tests
# ============================================================================

class TestDetectCpuVendor:

    @pytest.mark.unit
    def test_intel_standard(self):
        assert detect_cpu_vendor('Standard_D8s_v5', 'x64') == 'Intel'

    @pytest.mark.unit
    def test_intel_esv5(self):
        assert detect_cpu_vendor('Standard_E8s_v5', 'x64') == 'Intel'

    @pytest.mark.unit
    def test_amd_das(self):
        assert detect_cpu_vendor('Standard_D8as_v5', 'x64') == 'AMD'

    @pytest.mark.unit
    def test_amd_eads(self):
        assert detect_cpu_vendor('Standard_E8ads_v5', 'x64') == 'AMD'

    @pytest.mark.unit
    def test_amd_als(self):
        assert detect_cpu_vendor('Standard_D2als_v6', 'x64') == 'AMD'

    @pytest.mark.unit
    def test_arm_architecture(self):
        assert detect_cpu_vendor('Standard_D8pds_v5', 'Arm64') == 'ARM'

    @pytest.mark.unit
    def test_arm_lowercase(self):
        assert detect_cpu_vendor('Standard_D8pds_v5', 'arm64') == 'ARM'

    @pytest.mark.unit
    def test_fsv2_intel(self):
        assert detect_cpu_vendor('Standard_F8s_v2', 'x64') == 'Intel'

    @pytest.mark.unit
    def test_nv_gpu_intel(self):
        assert detect_cpu_vendor('Standard_NV12s_v3', 'x64') == 'Intel'


# ============================================================================
# extract_capabilities tests
# ============================================================================

@pytest.mark.unit
class TestBootGenerationRecommendations:
    @pytest.mark.parametrize('metadata', ['V1', 'V2', 'V1,V2', '', 'invalid', ' v1 , v2 '])
    @pytest.mark.parametrize('source', [None, 1, 2])
    @pytest.mark.parametrize('preference', [None, 1, 2])
    def test_candidate_path_matrix(self, metadata, source, preference):
        from function_app import _generation_path, _supported_boot_generations
        caps = {'hyperVGenerations': metadata}
        supported = _supported_boot_generations(caps)
        path = _generation_path(caps, source, preference)
        expected_support = ('not_requested' if preference is None else
                            'unknown' if not supported else
                            'supported' if preference in supported else 'unsupported')
        assert path['preferenceSupport'] == expected_support
        if source is None or not supported:
            assert path['destinationGeneration'] is None
            assert path['pathStatus'] == 'unassessed'
        else:
            destination = preference if preference in supported else source if source in supported else supported[0]
            assert path['destinationGeneration'] == destination
            assert path['destinationGeneration'] in supported
            assert path['pathStatus'] == ('same_generation' if source == destination else 'generation_change')

    @pytest.mark.parametrize('metadata,source,preference,effort', [
        ('V1,V2', 1, 1, 'Resize assessment'),
        ('V1,V2', 1, None, 'Resize assessment'),
        ('V1,V2', 1, 2, 'Upgrade or rebuild planning'),
        ('V2', 1, 1, 'Upgrade or rebuild planning'),
        ('V1', 1, 2, 'Resize assessment'),
        ('V2', 2, 2, 'Resize assessment'),
        ('V1', 2, 1, 'Rebuild/migration planning'),
        ('V2', None, 2, 'Cannot assess effort'),
        ('', 1, 2, 'Cannot assess effort'),
    ])
    def test_candidate_effort(self, metadata, source, preference, effort):
        from function_app import _migration_assessment, _migration_readiness, _parse_sku_identity
        identity = _parse_sku_identity('Standard_D2s_v5')
        caps = {'hyperVGenerations': metadata}
        readiness = _migration_readiness(
            'Standard_D2s_v5', caps, identity, identity, 'x64', 'x64',
            source_generation=source, target_generation=preference)
        result = _migration_assessment(readiness, caps, source, preference)
        assert result['effort'] == effort
        assert result['eligibilityAssessed'] is False
        assert readiness['bootGenerationChange'] is (result['pathStatus'] == 'generation_change')
        if result['preferenceSupport'] == 'unsupported':
            assert 'alternate path' in result['reasons'][0]
        if result['destinationGeneration'] == 2 and source == 1:
            checklist = ' '.join(result['checklist'])
            for text in ('Trusted Launch', 'GPT', 'EFI', 'Enhanced', 'Site Recovery',
                         'encrypted Windows', 'rollback', 'deallocation/downtime', 'Windows Server 2016'):
                assert text in checklist
        assert all(url.startswith('https://learn.microsoft.com/') for url in result['guidanceUrls'])

    def test_independent_risks_and_unknown_effort(self):
        from function_app import _migration_assessment
        risks = {'architectureChange': True, 'tempDiskMismatch': True, 'usesManaNetworking': True}
        result = _migration_assessment(risks, {'hyperVGenerations': 'V1,V2'}, 1, 1)
        assert result['effort'] == 'New VM/image planning'
        assert result['pathStatus'] == 'same_generation'
        assert all(any(text in reason for reason in result['reasons']) for text in ('architecture', 'temporary disk', 'MANA'))
        unknown = _migration_assessment(risks, {'hyperVGenerations': ''}, 1, 2)
        assert unknown['effort'] == 'Cannot assess effort'
        assert len(unknown['reasons']) == 4

    @pytest.mark.parametrize('metadata,source,target,expected_source,expected_target', [
        ('V1', 'auto', 'same', 1, 1),
        ('V2', 'auto', 'same', 2, 2),
        ('V1,V2', 'auto', 'same', None, None),
        ('', 'auto', 'same', None, None),
        ('V1,V2', 'gen1', 'same', 1, 1),
        ('V1,V2', 'gen2', 'same', 2, 2),
        ('V1,V2', 'gen1', 'gen2', 1, 2),
        ('V1,V2', 'gen2', 'any', 2, None),
    ])
    def test_generation_context(self, metadata, source, target, expected_source, expected_target):
        from function_app import _boot_generation_context
        context = _boot_generation_context({'hyperVGenerations': metadata}, source, target)
        assert context['sourceGeneration'] == expected_source
        assert context['targetGeneration'] == expected_target
        assert context['sourceSelectionRequired'] is (expected_source is None)
        assert bool(context['warning']) is (expected_source is None)

    def test_rejects_impossible_source(self):
        from function_app import _boot_generation_context
        with pytest.raises(ValueError, match='does not support'):
            _boot_generation_context({'hyperVGenerations': 'V2'}, 'gen1', 'same')

    @pytest.mark.parametrize('supported,preference,penalty,unknown', [
        ([1, 2], 1, 0, 0), ([1, 2], 2, 0, 0),
        ([2], 1, 30, 0), ([1], 2, 30, 0),
        ([], 1, 0, 10), ([2], None, 0, 0),
    ])
    def test_scoring_uses_boot_support_not_sku_version(self, supported, preference, penalty, unknown):
        from function_app import _parse_sku_identity, calculate_recommendation_score
        result = calculate_recommendation_score(
            100, _parse_sku_identity('Standard_D2s_v3'),
            _parse_sku_identity('Standard_D2s_v7'), {},
            source_generation=1, target_generation_preference=preference,
            candidate_generations=supported)
        assert result['components']['generationMismatchPenalty'] == penalty
        assert result['components']['generationUnknownPenalty'] == unknown
        assert result['components']['generationMatchBonus'] == 0

    @pytest.mark.parametrize('source_name,safe_name,bad_name', [
        ('Standard_D2_v3', 'Standard_D2s_v5', 'Standard_D2s_v3'),
        ('Standard_D4s_v3', 'Standard_D4ads_v7', 'Standard_D4_v3'),
        ('Standard_E8s_v4', 'Standard_E8as_v7', 'Standard_L8as_v4'),
        ('Standard_F4s_v2', 'Standard_F4alds_v7', 'Standard_B4als_v2'),
        ('Standard_L8s_v2', 'Standard_L8aos_v5', 'Standard_DS13_v2'),
        ('Standard_B2s', 'Standard_B2als_v2', 'Standard_B2ms'),
    ])
    def test_safe_family_candidates_beat_regressed_leaders(self, source_name, safe_name, bad_name):
        from function_app import _parse_sku_identity, calculate_recommendation_score
        source = _parse_sku_identity(source_name)
        safe = _parse_sku_identity(safe_name)
        bad = _parse_sku_identity(bad_name)
        families = {safe['family']: safe['version'], bad['family']: max(safe['version'], bad['version'])}
        kwargs = dict(source_generation=1, target_generation_preference=1, candidate_generations=[1, 2])
        good_score = calculate_recommendation_score(100, source, safe, families, **kwargs)['score']
        restricted = bad_name in ('Standard_D2s_v3', 'Standard_D4_v3', 'Standard_DS13_v2', 'Standard_B2ms')
        bad_score = calculate_recommendation_score(
            100, source, bad, families, lifecycle_penalty=25 if restricted else 0, **kwargs)['score']
        assert good_score > bad_score

    def test_temp_disk_penalty_is_independent(self):
        from function_app import _parse_sku_identity, calculate_recommendation_score
        identity = _parse_sku_identity('Standard_D2s_v5')
        result = calculate_recommendation_score(
            100, identity, identity, {}, candidate_generations=[1, 2],
            target_generation_preference=1, source_has_temp_disk=True, candidate_has_temp_disk=False)
        assert result['components']['tempDiskPenalty'] == 8
        assert result['components']['generationMismatchPenalty'] == 0

    def test_cross_generation_badge(self):
        from function_app import _migration_readiness, _parse_sku_identity
        identity = _parse_sku_identity('Standard_D2s_v5')
        result = _migration_readiness(
            'Standard_D2s_v5', {'hyperVGenerations': 'V1,V2'}, identity, identity,
            'x64', 'x64', source_generation=1, target_generation=2)
        assert result['bootGenerationChange'] is True

    @pytest.mark.parametrize('source,target,status', [
        ('gen3plus', 'same', 400), ('auto', 'gen3plus', 400),
        ('gen1', 'same', 200), ('gen1', 'gen2', 200), ('gen2', 'any', 200),
        ('auto', 'same', 200),
    ])
    def test_compare_route_generation_contract(self, monkeypatch, source, target, status):
        import json
        import function_app as app

        class Response:
            def __init__(self, body, status_code=200, **kwargs):
                self.body = json.loads(body)
                self.status_code = status_code

        def sku(name, boot):
            return {'name': name, 'pricing': {'monthlyPrice': 100, 'ri1YearMonthly': 80},
                    'capabilities': [
                        {'name': 'vCPUs', 'value': '2'},
                        {'name': 'MemoryGB', 'value': '8'},
                        {'name': 'HyperVGenerations', 'value': boot},
                        {'name': 'MaxResourceVolumeMB', 'value': '0'},
                    ]}

        catalog = [sku('Standard_D2s_v3', 'V1,V2'), sku('Standard_D2s_v5', 'V1,V2'),
                   sku('Standard_D2s_v6', 'V2')]
        monkeypatch.setenv('AZURE_SUBSCRIPTION_ID', 'test')
        monkeypatch.setattr(app.func, 'HttpResponse', Response)
        monkeypatch.setattr(app, 'get_access_token', lambda: 'test')
        monkeypatch.setattr(app, 'get_vm_skus_with_cache', lambda *args: (catalog, 'cache'))
        req = types.SimpleNamespace(method='POST', get_json=lambda: {
            'skuName': 'Standard_D2s_v3', 'location': 'eastus',
            'sourceGen': source, 'targetGen': target, 'minSimilarityScore': 0})
        result = app.compare_vms(req)
        assert result.status_code == status
        if status == 400:
            assert 'error' in result.body
            return
        context = result.body['generationContext']
        assert context['sourceSelectionRequired'] is (source == 'auto')
        assert context['crossGenerationRequested'] is (source == 'gen1' and target == 'gen2')
        for alt in result.body['alternatives']:
            assessment = alt['migrationAssessment']
            assert assessment['eligibilityAssessed'] is False
            assert assessment['sourceGeneration'] == context['sourceGeneration']
            assert alt['migrationReadiness']['bootGenerationChange'] is (assessment['pathStatus'] == 'generation_change')
            b = alt['scoreBreakdown']
            if target == 'any':
                assert b['generationMismatchPenalty'] == b['generationUnknownPenalty'] == 0
            if alt['name'] == 'Standard_D2s_v6' and source == 'gen1' and target == 'same':
                assert b['generationMismatchPenalty'] == 30
                assert alt['migrationReadiness']['bootGenerationChange']
        assert result.body['searchParameters']['sourceGen'] == source
        assert result.body['searchParameters']['targetGen'] == target
        assert result.body['migrationEffort']['level'] == ('Unassessed' if source == 'auto' else 'Candidate-dependent')
        scores = [(alt['name'], alt['recommendationScore'], alt['scoreBreakdown']) for alt in result.body['alternatives']]
        monkeypatch.setattr(app, '_migration_assessment', lambda *args: {'effort': 'Unassessed fixture'})
        without_assessment = app.compare_vms(req)
        assert [(alt['name'], alt['recommendationScore'], alt['scoreBreakdown'])
                for alt in without_assessment.body['alternatives']] == scores


@pytest.mark.unit
class TestRecommendationScoring:
    @pytest.mark.parametrize('mode', ['balanced', 'cost'])
    @pytest.mark.parametrize('similarity,penalty,preferred,supported,expected_family', [
        (92.31, 0, None, [1, 2], 'B'),
        (60, 0, None, [1, 2], 'F'),
        (92.31, 25, None, [1, 2], 'F'),
        (92.31, 0, 1, [2], 'F'),
        (92.31, 0, 1, [], 'F'),
    ])
    def test_family_preference_with_independent_risks(
            self, mode, similarity, penalty, preferred, supported, expected_family):
        from function_app import _parse_sku_identity, calculate_recommendation_score
        source = _parse_sku_identity('Standard_B2s')
        families = {'B': 2, 'F': 7}
        same = calculate_recommendation_score(
            similarity, source, _parse_sku_identity('Standard_B2als_v2'), families,
            mode=mode, source_has_temp_disk=True, candidate_has_temp_disk=False,
            lifecycle_penalty=penalty, target_generation_preference=preferred,
            candidate_generations=supported)
        other = calculate_recommendation_score(
            100, source, _parse_sku_identity('Standard_F2alds_v7'), families,
            mode=mode, source_has_temp_disk=True, candidate_has_temp_disk=True,
            target_generation_preference=preferred, candidate_generations=[1, 2])
        assert ('B' if same['score'] > other['score'] else 'F') == expected_family
        assert same['components']['tempDiskPenalty'] == 8
        assert same['components']['lifecyclePenalty'] == penalty
        assert other['components']['tempDiskPenalty'] == 0
        if similarity == 92.31 and not penalty and preferred is None:
            expected_same, expected_other = ((87.7705, 85) if mode == 'balanced' else (78.155, 75))
            assert same['score'] == pytest.approx(expected_same)
            assert other['score'] == pytest.approx(expected_other)

    @pytest.mark.parametrize('mode', ['balanced', 'cost'])
    def test_compare_route_prefers_family_without_hiding_disk_loss(self, monkeypatch, mode):
        import json
        import function_app as app

        class Response:
            def __init__(self, body, status_code=200, **kwargs):
                self.body = json.loads(body)
                self.status_code = status_code

        def sku(name, disk, price):
            return {'name': name, 'pricing': {'monthlyPrice': price, 'ri1YearMonthly': price},
                    'capabilities': [
                        {'name': 'vCPUs', 'value': '2'},
                        {'name': 'MemoryGB', 'value': '4'},
                        {'name': 'MaxResourceVolumeMB', 'value': str(disk)},
                        {'name': 'HyperVGenerations', 'value': 'V1,V2'},
                    ]}

        catalog = [sku('Standard_B2s', 8192, 30.37),
                   sku('Standard_B2als_v2', 0, 27),
                   sku('Standard_F2alds_v7', 32768, 50)]
        monkeypatch.setenv('AZURE_SUBSCRIPTION_ID', 'test')
        monkeypatch.setattr(app.func, 'HttpResponse', Response)
        monkeypatch.setattr(app, 'get_access_token', lambda: 'test')
        monkeypatch.setattr(app, 'get_vm_skus_with_cache', lambda *args: (catalog, 'cache'))
        monkeypatch.setattr(app, 'calculate_similarity',
                            lambda target, candidate, weights: 92.31 if candidate['hasTempDisk'] is False else 100)
        result = app.compare_vms(types.SimpleNamespace(method='POST', get_json=lambda: {
            'skuName': 'Standard_B2s', 'location': 'eastus', 'priorityMode': mode,
            'sourceGen': 'gen1', 'targetGen': 'same', 'minSimilarityScore': 60}))
        assert result.status_code == 200
        first, second = result.body['alternatives']
        assert first['name'] == 'Standard_B2als_v2'
        assert first['recommendationScore'] > second['recommendationScore']
        assert first['scoreBreakdown']['tempDiskPenalty'] == 8
        assert first['migrationReadiness']['tempDiskMismatch'] is True
        if mode == 'cost':
            assert first['scoreBreakdown']['costBonus'] > 0
        else:
            assert first['scoreBreakdown']['costBonus'] == 0
        assert first['pricing']['monthlyPrice'] == 27


@pytest.mark.unit
class TestTemporaryDisks:
    @pytest.mark.parametrize('resource_mb,nvme_mib,expected', [
        ('16384', '0', True),
        ('0', '16384', True),
        ('0', '0', False),
        (None, '0', None),
    ])
    def test_live_cache_and_details_preserve_temp_disk(self, resource_mb, nvme_mib, expected):
        sku = {'name': 'Standard_F1', 'capabilities': [
            {'name': 'NvmeDiskSizeInMiB', 'value': nvme_mib},
        ]}
        if resource_mb is not None:
            sku['capabilities'].append({'name': 'MaxResourceVolumeMB', 'value': resource_mb})
        assert extract_capabilities(sku)['hasTempDisk'] is expected
        cached = extract_capabilities_for_cache(sku)
        assert cached.get('hasTempDisk') is expected
        assert extract_capabilities_for_diff(cached)['hasTempDisk'] is expected

    @pytest.mark.parametrize('caps,expected', [
        ({'MaxResourceVolumeMB': '32768'}, True),
        ({'MaxResourceVolumeMB': '0'}, False),
        ({'MaxResourceVolumeMB': '0', 'NVMeDiskSizeInMiB': '153600'}, True),
        ({'NvmeDiskSizeInMiB': '153600'}, True),
        ({'NvmeDiskSizeInMiB': '0'}, None),
        ({'ResourceDiskSizeInMB': '32768'}, True),
        ({'MaxResourceVolumeMB': '0', 'ResourceDiskSizeInMB': '32768'}, False),
        ({'MaxResourceVolumeMB': 'bad', 'NvmeDiskSizeInMiB': '0'}, None),
        ({'MaxResourceVolumeMB': '-1'}, None),
        ({'MaxResourceVolumeMB': 'NaN'}, None),
        ({'MaxResourceVolumeMB': 'Infinity'}, None),
        ({'MaxResourceVolumeMB': '0', 'NvmeDiskSizeInMiB': 'bad'}, None),
        ({'MaxResourceVolumeMB': '0', 'NvmeDiskSizeInMiB': ''}, None),
        ({}, None),
    ])
    def test_real_capability_names_and_unknowns(self, caps, expected):
        sku = {'capabilities': [{'name': k, 'value': v} for k, v in caps.items()]}
        assert extract_capabilities(sku)['hasTempDisk'] is expected
        assert extract_capabilities_for_cache(sku).get('hasTempDisk') is expected

    @pytest.mark.parametrize('entity,expected', [
        ({}, None),
        ({'nvme': False}, None),
        ({'nvme': True}, True),
        ({'hasTempDisk': False}, False),
        ({'hasTempDisk': True}, True),
        ({'hasTempDisk': True, 'hasTempDiskKnown': False}, None),
        ({'hasTempDisk': False, 'hasTempDiskKnown': True}, False),
    ])
    def test_legacy_and_explicit_unknown_cache(self, entity, expected):
        assert extract_capabilities_for_diff(entity)['hasTempDisk'] is expected
        assert build_grid_row(entity)['hasTempDisk'] is expected

    @pytest.mark.parametrize('fallback', [False, True])
    def test_actual_refresh_persistence_round_trip(self, monkeypatch, fallback):
        import function_app as app

        cases = [
            ('Standard_D4s_v3', {'MaxResourceVolumeMB': '32768'}, True),
            ('Standard_D4s_v5', {'MaxResourceVolumeMB': '0'}, False),
            ('Standard_D4ds_v5', {'MaxResourceVolumeMB': '153600'}, True),
            ('Standard_D4ds_v6', {'MaxResourceVolumeMB': '0', 'NVMeDiskSizeInMiB': '153600'}, True),
            ('Standard_D4s_v7', {}, None),
            ('Standard_D4s_v6', {'MaxResourceVolumeMB': 'bad'}, None),
        ]
        skus = []
        for name, caps, _ in cases:
            skus.append({'name': name, 'resourceType': 'virtualMachines', 'locations': ['eastus'], 'capabilities': [
                {'name': k, 'value': v} for k, v in {
                    'vCPUs': '4', 'MemoryGB': '16', 'HyperVGenerations': 'V1,V2', **caps
                }.items()
            ]})

        class Table:
            def __init__(self):
                self.rows = {name: {'hasTempDisk': True, 'nvme': True} for name, _, _ in cases}

            def submit_transaction(self, operations):
                if fallback:
                    raise RuntimeError('Simulated batch failure')
                for operation, entity in operations:
                    assert operation == 'upsert'
                    self.upsert_entity(entity)

            def upsert_entity(self, entity):
                self.rows[entity['RowKey']].update(entity)

            def query_entities(self, **kwargs):
                return list(self.rows.values())

            def get_entity(self, partition_key, row_key):
                assert partition_key == 'eastus'
                return self.rows[row_key]

        table = Table()
        monkeypatch.setattr(app.requests, 'get', lambda *args, **kwargs:
                            types.SimpleNamespace(ok=True, json=lambda: {'value': skus}))
        monkeypatch.setattr(app, 'fetch_bulk_region_pricing', lambda *args, **kwargs: {})
        monkeypatch.setenv('SKU_CACHE_STORAGE_ACCOUNT', 'fixture')
        monkeypatch.setattr(app, 'TableServiceClient', lambda **kwargs:
                            types.SimpleNamespace(get_table_client=lambda *args, **kw: table))
        monkeypatch.setattr(app, '_enrich_network_bw', lambda *args: None)

        updated, coverage = app.refresh_region('eastus', 'subscription', 'token', table)
        assert updated == len(cases)
        assert coverage['skusFailedToPersist'] == 0
        reconstructed, source = app.get_vm_skus_with_cache('subscription', 'eastus', 'token')
        assert source == 'cache'
        reconstructed = {sku['name']: sku for sku in reconstructed}
        for name, _, expected in cases:
            stored = table.rows[name]
            assert stored['hasTempDiskKnown'] is (expected is not None)
            assert stored['hasTempDisk'] is (expected is True)
            assert extract_capabilities(reconstructed[name])['hasTempDisk'] is expected
            read = app.get_sku_from_cache(name, 'eastus')
            assert extract_capabilities_for_diff(read)['hasTempDisk'] is expected
            assert build_grid_row(read)['hasTempDisk'] is expected

        diff = calculate_detailed_differences(
            table.rows['Standard_D4s_v3'], table.rows['Standard_D4s_v5'], {}, {})
        assert diff['storage']['tempDisk']['target'] is True
        assert diff['storage']['tempDisk']['alternative'] is False
        import json

        class Response:
            def __init__(self, body, status_code=200, **kwargs):
                self.body = json.loads(body)
                self.status_code = status_code

        monkeypatch.setattr(app.func, 'HttpResponse', Response)
        monkeypatch.setenv('AZURE_SUBSCRIPTION_ID', 'subscription')
        monkeypatch.setattr(app, 'get_access_token', lambda: 'token')
        monkeypatch.setattr(app, 'get_vm_pricing', lambda *args: {
            'hourlyPrice': 0.1, 'monthlyPrice': 73,
        })
        response = app.compare_vms(types.SimpleNamespace(
            method='POST', get_json=lambda: {
                'skuName': 'Standard_D4s_v3', 'location': 'eastus',
                'sourceGen': 'gen1', 'targetGen': 'any',
                'minSimilarityScore': 0, 'maxResults': 50,
            }))
        assert response.status_code == 200
        assert response.body['dataSource'] == 'cache'
        assert response.body['targetSku']['capabilities']['hasTempDisk'] is True
        alternatives = {alt['name']: alt for alt in response.body['alternatives']}
        for name, _, expected in cases[1:]:
            alt = alternatives[name]
            assert alt['migrationReadiness']['hasTempDisk'] is expected
            assert alt['migrationReadiness']['tempDiskMismatch'] is (expected is False)
            assert alt['scoreBreakdown']['tempDiskPenalty'] == (8 if expected is False else 0)

    def test_live_metadata_guard(self, monkeypatch):
        monkeypatch.syspath_prepend(os.path.abspath(os.path.join(os.path.dirname(__file__), '../../../scripts')))
        import check_temp_disk_metadata as guard
        raw = [
            {'resourceType': 'virtualMachines', 'name': 'Standard_D4s_v3',
             'capabilities': [{'name': 'MaxResourceVolumeMB', 'value': '32768'}]},
            {'resourceType': 'virtualMachines', 'name': 'Standard_D4s_v5',
             'capabilities': [{'name': 'MaxResourceVolumeMB', 'value': '0'}]},
        ]
        rows = [{'name': raw[0]['name'], 'hasTempDisk': True},
                {'name': raw[1]['name'], 'hasTempDisk': False}]
        monkeypatch.setattr(guard, 'fetch_json', lambda url, **kwargs:
                            {'skus': rows} if '/grid?' in url else {'value': raw})
        monkeypatch.setattr(guard, 'arm_collection', lambda *args: raw)
        assert guard.check_region('eastus', 'subscription', 'token') == 0
        rows[1]['hasTempDisk'] = None
        assert guard.check_region('eastus', 'subscription', 'token') == 1
        del rows[0]['hasTempDisk']
        assert guard.check_region('eastus', 'subscription', 'token') == 2

    @pytest.mark.parametrize('candidate,penalty', [(False, 8.0), (True, 0.0), (None, 0.0)])
    def test_loss_penalty_and_badge_agree(self, candidate, penalty):
        from function_app import _parse_sku_identity, _migration_readiness, calculate_recommendation_score
        source = _parse_sku_identity('Standard_F1')
        target = _parse_sku_identity('Standard_F1als_v7')
        score = calculate_recommendation_score(
            100, source, target, {}, source_has_temp_disk=True,
            candidate_has_temp_disk=candidate)
        flags = _migration_readiness(
            'Standard_F1als_v7', {}, target, source, 'x64', 'x64',
            source_has_temp_disk=True, candidate_has_temp_disk=candidate)
        assert score['components']['tempDiskPenalty'] == penalty
        assert flags['tempDiskMismatch'] is (candidate is False)

    def test_details_include_explicit_loss(self):
        diff = calculate_detailed_differences(
            {'name': 'Standard_F1', 'hasTempDisk': True},
            {'name': 'Standard_F1als_v7', 'hasTempDisk': False},
            {}, {})
        assert diff['storage']['tempDisk'] == {
            'target': True, 'alternative': False, 'changed': True,
            'label': 'Local Temporary Disk',
        }


class TestExtractCapabilities:

    @pytest.mark.unit
    def test_basic_extraction(self, sample_sku_capabilities):
        result = extract_capabilities(sample_sku_capabilities)
        assert result['vCPUs'] == 8
        assert result['memoryGB'] == 32.0
        assert result['maxDataDiskCount'] == 16
        assert result['maxNics'] == 4
        assert result['premiumIO'] is True
        assert result['acceleratedNetworking'] is True
        assert result['encryptionAtHost'] is True
        assert result['ephemeralOSDisk'] is True
        assert result['gpuCount'] == 0
        assert result['nvme'] is False
        assert result['uncachedDiskIOPS'] == 12800
        # Richer spec fields (I-D)
        assert result['acu'] == 195
        assert result['vCPUsPerCore'] == 2
        assert result['diskControllerTypes'] == 'SCSI, NVMe'
        assert result['rdmaEnabled'] is False
        assert result['confidentialComputingType'] == ''
        assert result['trustedLaunch'] is True

    @pytest.mark.unit
    def test_missing_capabilities(self):
        sku = {'name': 'Standard_B1s', 'capabilities': []}
        result = extract_capabilities(sku)
        assert result['vCPUs'] == 0
        assert result['memoryGB'] == 0.0
        assert result['gpuCount'] == 0
        assert result['premiumIO'] is False

    @pytest.mark.unit
    def test_no_capabilities_key(self):
        sku = {'name': 'Standard_B1s'}
        result = extract_capabilities(sku)
        assert result['vCPUs'] == 0


class TestExtractCapabilitiesForCache:

    @pytest.mark.unit
    def test_basic_extraction(self, sample_sku_capabilities):
        result = extract_capabilities_for_cache(sample_sku_capabilities)
        assert result['vCPUs'] == 8
        assert result['memoryGB'] == 32.0
        assert result['maxDataDisks'] == 16
        assert result['maxNics'] == 4
        assert result['premiumIO'] is True
        assert result['architecture'] == 'x64'
        # Richer spec fields (I-D)
        assert result['acu'] == 195
        assert result['vCPUsPerCore'] == 2
        assert result['diskControllerTypes'] == 'SCSI, NVMe'
        assert result['rdmaEnabled'] is False
        assert result['trustedLaunch'] is True

    @pytest.mark.unit
    def test_defaults_on_empty(self):
        sku = {'capabilities': []}
        result = extract_capabilities_for_cache(sku)
        assert result['vCPUs'] == 0
        assert result['architecture'] == 'x64'
        assert result['premiumIO'] is False
        assert result['acu'] == 0
        assert result['vCPUsPerCore'] == 0
        assert result['diskControllerTypes'] == ''
        assert result['rdmaEnabled'] is False
        assert result['confidentialComputingType'] == ''
        assert result['trustedLaunch'] is False


# ============================================================================
# Richer spec fields (I-D)
# ============================================================================

class TestTrustedLaunchDerivation:

    @pytest.mark.unit
    def test_gen2_not_disabled_is_supported(self):
        assert _derive_trusted_launch({'HyperVGenerations': 'V1,V2'}) is True

    @pytest.mark.unit
    def test_gen2_explicitly_disabled(self):
        assert _derive_trusted_launch(
            {'HyperVGenerations': 'V1,V2', 'TrustedLaunchDisabled': 'True'}
        ) is False

    @pytest.mark.unit
    def test_gen1_only_not_supported(self):
        assert _derive_trusted_launch({'HyperVGenerations': 'V1'}) is False

    @pytest.mark.unit
    def test_missing_hyperv_not_supported(self):
        assert _derive_trusted_launch({}) is False


class TestExtractCapabilitiesForDiffRichSpecs:

    @pytest.mark.unit
    def test_reads_new_flat_fields(self, sample_cached_sku):
        caps = extract_capabilities_for_diff(sample_cached_sku)
        assert caps['acu'] == 195
        assert caps['vCPUsPerCore'] == 2
        assert caps['diskControllerTypes'] == 'SCSI, NVMe'
        assert caps['rdmaEnabled'] is False
        assert caps['confidentialComputingType'] == ''
        assert caps['trustedLaunch'] is True

    @pytest.mark.unit
    def test_missing_new_fields_default_safely(self):
        caps = extract_capabilities_for_diff({'name': 'Standard_B1s'})
        assert caps['acu'] is None
        assert caps['vCPUsPerCore'] is None
        assert caps['diskControllerTypes'] == ''
        assert caps['rdmaEnabled'] is False
        assert caps['trustedLaunch'] is False

    @pytest.mark.unit
    def test_cache_roundtrip_preserves_trusted_launch(self, sample_sku_capabilities):
        """Live parse -> reconstructed-cache parse must agree on trustedLaunch."""
        live = extract_capabilities(sample_sku_capabilities)
        # Simulate the cache reconstruction: store trustedLaunch bool, re-emit
        # TrustedLaunchDisabled inverse + HyperVGenerations, then re-parse.
        reconstructed = extract_capabilities({
            'capabilities': [
                {'name': 'HyperVGenerations', 'value': 'V1,V2'},
                {'name': 'TrustedLaunchDisabled',
                 'value': 'False' if live['trustedLaunch'] else 'True'},
            ]
        })
        assert reconstructed['trustedLaunch'] == live['trustedLaunch']


# ============================================================================
# calculate_numeric_diff tests
# ============================================================================

class TestCalculateNumericDiff:

    @pytest.mark.unit
    def test_upgrade(self):
        result = calculate_numeric_diff(4, 8, 'cores')
        assert result['delta'] == 4
        assert result['direction'] == 'upgrade'
        assert result['percentChange'] == 100.0
        assert result['changed'] is True

    @pytest.mark.unit
    def test_downgrade(self):
        result = calculate_numeric_diff(8, 4, 'cores')
        assert result['delta'] == -4
        assert result['direction'] == 'downgrade'
        assert result['changed'] is True

    @pytest.mark.unit
    def test_same(self):
        result = calculate_numeric_diff(8, 8, 'GB')
        assert result['delta'] == 0
        assert result['direction'] == 'same'
        assert result['changed'] is False

    @pytest.mark.unit
    def test_none_values(self):
        result = calculate_numeric_diff(None, 8, 'cores')
        assert result['changed'] is False
        assert 'delta' not in result

    @pytest.mark.unit
    def test_zero_target(self):
        result = calculate_numeric_diff(0, 5, 'cores')
        assert result['percentChange'] is None


# ============================================================================
# calculate_price_diff tests
# ============================================================================

class TestCalculatePriceDiff:

    @pytest.mark.unit
    def test_lower_price(self):
        result = calculate_price_diff(0.5, 0.3, 'USD')
        assert result['direction'] == 'lower'
        assert result['isPositive'] is True
        assert result['delta'] < 0

    @pytest.mark.unit
    def test_higher_price(self):
        result = calculate_price_diff(0.3, 0.5, 'USD')
        assert result['direction'] == 'higher'
        assert result['isNegative'] is True
        assert result['delta'] > 0

    @pytest.mark.unit
    def test_same_price(self):
        result = calculate_price_diff(0.5, 0.5, 'USD')
        assert result['direction'] == 'same'
        assert result['changed'] is False

    @pytest.mark.unit
    def test_none_target(self):
        result = calculate_price_diff(None, 0.5, 'USD')
        assert result['changed'] is False

    @pytest.mark.unit
    def test_zero_target(self):
        result = calculate_price_diff(0, 0.5, 'EUR')
        assert result['percentChange'] is None


# ============================================================================
# calculate_boolean_diff tests
# ============================================================================

class TestCalculateBooleanDiff:

    @pytest.mark.unit
    def test_added(self):
        result = calculate_boolean_diff(False, True, 'Premium IO')
        assert result['direction'] == 'added'
        assert result['changed'] is True

    @pytest.mark.unit
    def test_removed(self):
        result = calculate_boolean_diff(True, False, 'Premium IO')
        assert result['direction'] == 'removed'
        assert result['changed'] is True

    @pytest.mark.unit
    def test_same_true(self):
        result = calculate_boolean_diff(True, True, 'Premium IO')
        assert result['direction'] == 'same'
        assert result['changed'] is False

    @pytest.mark.unit
    def test_same_false(self):
        result = calculate_boolean_diff(False, False, 'NVMe')
        assert result['direction'] == 'same'
        assert result['changed'] is False


# ============================================================================
# Pricing math validation
# ============================================================================

class TestPricingMath:

    @pytest.mark.unit
    def test_monthly_equals_hourly_times_730(self, sample_pricing):
        """Monthly price should be approximately hourly * 730."""
        assert sample_pricing['monthlyPrice'] == pytest.approx(
            sample_pricing['hourlyPrice'] * 730, rel=0.01
        )

    @pytest.mark.unit
    def test_windows_monthly_equals_hourly_times_730(self, sample_pricing):
        assert sample_pricing['monthlyPriceWindows'] == pytest.approx(
            sample_pricing['hourlyPriceWindows'] * 730, rel=0.01
        )

    @pytest.mark.unit
    def test_ri_cheaper_than_payg(self, sample_pricing):
        """RI pricing should always be cheaper than PAYG."""
        assert sample_pricing['ri1YearMonthly'] < sample_pricing['monthlyPrice']
        assert sample_pricing['ri3YearMonthly'] < sample_pricing['monthlyPrice']
        assert sample_pricing['ri3YearMonthly'] < sample_pricing['ri1YearMonthly']

    @pytest.mark.unit
    def test_windows_ri_includes_surcharge(self, sample_pricing):
        """Windows RI = Linux RI + license surcharge."""
        surcharge = sample_pricing['hourlyPriceWindows'] - sample_pricing['hourlyPrice']
        assert sample_pricing['ri1YearHourlyWindows'] == pytest.approx(
            sample_pricing['ri1YearHourly'] + surcharge, abs=0.01
        )
        assert sample_pricing['ri3YearHourlyWindows'] == pytest.approx(
            sample_pricing['ri3YearHourly'] + surcharge, abs=0.01
        )


# ============================================================================
# calculate_similarity tests
# ============================================================================

class TestCalculateSimilarity:

    @pytest.mark.unit
    def test_identical_skus(self):
        sku = {
            'vCPUs': 8, 'memoryGB': 32, 'gpuCount': 0,
            'uncachedDiskIOPS': 12800, 'maxNics': 4,
            'premiumIO': True, 'acceleratedNetworking': True,
            'encryptionAtHost': True, 'ephemeralOSDisk': True,
            'networkBandwidthMbps': None
        }
        weights = {
            'weightCPU': 2, 'weightMemory': 2, 'weightGPU': 1,
            'weightStorage': 1, 'weightNetwork': 1, 'weightFeatures': 1
        }
        score = calculate_similarity(sku, sku, weights)
        assert score == pytest.approx(100.0, abs=0.1)

    @pytest.mark.unit
    def test_different_cpu(self):
        target = {
            'vCPUs': 8, 'memoryGB': 32, 'gpuCount': 0,
            'uncachedDiskIOPS': 12800, 'maxNics': 4,
            'premiumIO': True, 'acceleratedNetworking': True,
            'encryptionAtHost': True, 'ephemeralOSDisk': True,
            'networkBandwidthMbps': None
        }
        candidate = dict(target)
        candidate['vCPUs'] = 16  # Double the CPUs
        weights = {
            'weightCPU': 2, 'weightMemory': 2, 'weightGPU': 1,
            'weightStorage': 1, 'weightNetwork': 1, 'weightFeatures': 1
        }
        score = calculate_similarity(target, candidate, weights)
        assert 0 < score < 100

    @pytest.mark.unit
    def test_zero_weight_total(self):
        """With all zero weights, should return 0."""
        sku = {
            'vCPUs': 0, 'memoryGB': 0, 'gpuCount': 0,
            'uncachedDiskIOPS': 0, 'maxNics': 0,
            'premiumIO': True, 'acceleratedNetworking': True,
            'encryptionAtHost': True, 'ephemeralOSDisk': True,
            'networkBandwidthMbps': None
        }
        weights = {
            'weightCPU': 2, 'weightMemory': 2, 'weightGPU': 1,
            'weightStorage': 1, 'weightNetwork': 1, 'weightFeatures': 1
        }
        score = calculate_similarity(sku, sku, weights)
        # With 0 vCPUs and memory, only features will score
        assert score >= 0


# ============================================================================
# Asymmetric scoring tests (storage/network/features) + burstable regression
# ============================================================================

# Default UI weights used by the website
DEFAULT_WEIGHTS = {
    'weightCPU': 3.0, 'weightMemory': 3.0, 'weightGPU': 1.5,
    'weightStorage': 1.5, 'weightNetwork': 0.5, 'weightFeatures': 0.5
}


class TestAsymmetricScore:

    @pytest.mark.unit
    def test_overshoot_not_penalized_when_factor_zero(self):
        # Candidate exceeds target by 100%, but overshoot_factor=0 => full score
        assert _asymmetric_score(100, 200, overshoot_factor=0.0) == pytest.approx(100.0)
        assert _asymmetric_score(100, 1000, overshoot_factor=0.0) == pytest.approx(100.0)

    @pytest.mark.unit
    def test_overshoot_factor_one_is_symmetric(self):
        # overshoot_factor=1.0 reproduces the original symmetric behavior
        assert _asymmetric_score(100, 200, overshoot_factor=1.0) == pytest.approx(0.0)
        assert _asymmetric_score(100, 150, overshoot_factor=1.0) == pytest.approx(50.0)

    @pytest.mark.unit
    def test_shortfall_always_penalized_full_rate(self):
        # Falling short is penalized at full rate regardless of overshoot_factor
        assert _asymmetric_score(100, 50, overshoot_factor=0.0) == pytest.approx(50.0)
        assert _asymmetric_score(100, 50, overshoot_factor=1.0) == pytest.approx(50.0)
        assert _asymmetric_score(100, 0, overshoot_factor=0.0) == pytest.approx(0.0)

    @pytest.mark.unit
    def test_exact_match_scores_full(self):
        assert _asymmetric_score(100, 100, overshoot_factor=0.0) == pytest.approx(100.0)

    @pytest.mark.unit
    def test_zero_target_guard(self):
        # No target capability to match against => not a penalty
        assert _asymmetric_score(0, 5000, overshoot_factor=0.0) == pytest.approx(100.0)


def _iso_sku(**overrides):
    """A SKU with all dimensions neutralized so a single weight can be isolated."""
    base = {
        'vCPUs': 0, 'memoryGB': 0, 'gpuCount': 0,
        'uncachedDiskIOPS': 0, 'maxNics': 0, 'networkBandwidthMbps': None,
        'premiumIO': False, 'acceleratedNetworking': False,
        'encryptionAtHost': False, 'ephemeralOSDisk': False,
    }
    base.update(overrides)
    return base


class TestSimilarityAsymmetry:

    @pytest.mark.unit
    def test_gpu_performance_shortfall_is_penalized(self):
        weights = {**DEFAULT_WEIGHTS, 'weightGPU': 1.0,
                   'weightCPU': 0, 'weightMemory': 0,
                   'weightStorage': 0, 'weightNetwork': 0, 'weightFeatures': 0}
        target = _iso_sku(
            gpuCount=1, gpuPerfProfile='ai-compute',
            gpuPerfScore=100, gpuAiScore=100
        )
        slower = _iso_sku(gpuCount=1, gpuPerfScore=50, gpuAiScore=50)
        assert calculate_similarity(target, slower, weights) == pytest.approx(50.0)

    @pytest.mark.unit
    def test_gpu_performance_overshoot_is_not_penalized(self):
        weights = {**DEFAULT_WEIGHTS, 'weightGPU': 1.0,
                   'weightCPU': 0, 'weightMemory': 0,
                   'weightStorage': 0, 'weightNetwork': 0, 'weightFeatures': 0}
        target = _iso_sku(
            gpuCount=1, gpuPerfProfile='ai-compute',
            gpuPerfScore=100, gpuAiScore=100
        )
        faster = _iso_sku(gpuCount=8, gpuPerfScore=800, gpuAiScore=800)
        assert calculate_similarity(target, faster, weights) == pytest.approx(100.0)

    @pytest.mark.unit
    def test_cross_family_gpu_uses_target_profile(self):
        weights = {**DEFAULT_WEIGHTS, 'weightGPU': 1.0,
                   'weightCPU': 0, 'weightMemory': 0,
                   'weightStorage': 0, 'weightNetwork': 0, 'weightFeatures': 0}
        target = _iso_sku(
            gpuCount=1, gpuPerfProfile='ai-compute',
            gpuPerfScore=100, gpuAiScore=100, gpuGraphicsScore=100
        )
        graphics_candidate = _iso_sku(
            gpuCount=1, gpuPerfProfile='graphics',
            gpuPerfScore=120, gpuAiScore=40, gpuGraphicsScore=120
        )

        assert calculate_similarity(target, graphics_candidate, weights) == pytest.approx(40.0)

    @pytest.mark.unit
    def test_gpu_count_fallback_when_performance_unknown(self):
        weights = {**DEFAULT_WEIGHTS, 'weightGPU': 1.0,
                   'weightCPU': 0, 'weightMemory': 0,
                   'weightStorage': 0, 'weightNetwork': 0, 'weightFeatures': 0}
        target = _iso_sku(gpuCount=1)
        same_count = _iso_sku(gpuCount=1)
        different_count = _iso_sku(gpuCount=2)
        assert calculate_similarity(target, same_count, weights) == pytest.approx(100.0)
        assert calculate_similarity(target, different_count, weights) == pytest.approx(0.0)

    @pytest.mark.unit
    def test_storage_overshoot_not_penalized(self):
        weights = {**DEFAULT_WEIGHTS, 'weightStorage': 1.0,
                   'weightCPU': 0, 'weightMemory': 0, 'weightGPU': 0,
                   'weightNetwork': 0, 'weightFeatures': 0}
        target = _iso_sku(uncachedDiskIOPS=1000)
        faster = _iso_sku(uncachedDiskIOPS=5000)  # 5x the IOPS
        assert calculate_similarity(target, faster, weights) == pytest.approx(100.0)

    @pytest.mark.unit
    def test_storage_shortfall_still_penalized(self):
        weights = {**DEFAULT_WEIGHTS, 'weightStorage': 1.0,
                   'weightCPU': 0, 'weightMemory': 0, 'weightGPU': 0,
                   'weightNetwork': 0, 'weightFeatures': 0}
        target = _iso_sku(uncachedDiskIOPS=1000)
        slower = _iso_sku(uncachedDiskIOPS=500)  # half the IOPS
        assert calculate_similarity(target, slower, weights) == pytest.approx(50.0)

    @pytest.mark.unit
    def test_network_overshoot_not_penalized(self):
        weights = {**DEFAULT_WEIGHTS, 'weightNetwork': 1.0,
                   'weightCPU': 0, 'weightMemory': 0, 'weightGPU': 0,
                   'weightStorage': 0, 'weightFeatures': 0}
        target = _iso_sku(networkBandwidthMbps=1000)
        faster = _iso_sku(networkBandwidthMbps=10000)
        assert calculate_similarity(target, faster, weights) == pytest.approx(100.0)

    @pytest.mark.unit
    def test_features_extra_capabilities_not_penalized(self):
        weights = {**DEFAULT_WEIGHTS, 'weightFeatures': 1.0,
                   'weightCPU': 0, 'weightMemory': 0, 'weightGPU': 0,
                   'weightStorage': 0, 'weightNetwork': 0}
        target = _iso_sku()  # target needs no features
        loaded = _iso_sku(premiumIO=True, acceleratedNetworking=True,
                          encryptionAtHost=True, ephemeralOSDisk=True)
        assert calculate_similarity(target, loaded, weights) == pytest.approx(100.0)

    @pytest.mark.unit
    def test_features_missing_required_capability_penalized(self):
        weights = {**DEFAULT_WEIGHTS, 'weightFeatures': 1.0,
                   'weightCPU': 0, 'weightMemory': 0, 'weightGPU': 0,
                   'weightStorage': 0, 'weightNetwork': 0}
        target = _iso_sku(premiumIO=True)  # target requires premium IO
        missing = _iso_sku(premiumIO=False)
        assert calculate_similarity(target, missing, weights) == pytest.approx(0.0)


class TestBurstableRegression:
    """Regression for the Standard_B2s bug: low-baseline burstable targets
    returned zero alternatives at the default threshold of 80 because exact
    vCPU/memory twins with higher IOPS/bandwidth were scored as dissimilar."""

    def _b2s_like(self):
        # Burstable: low baseline IOPS and network bandwidth
        return {
            'vCPUs': 2, 'memoryGB': 4, 'gpuCount': 0,
            'uncachedDiskIOPS': 1280, 'maxNics': 3, 'networkBandwidthMbps': 1280,
            'premiumIO': True, 'acceleratedNetworking': False,
            'encryptionAtHost': True, 'ephemeralOSDisk': False,
        }

    @pytest.mark.unit
    def test_exact_twin_with_higher_io_passes_default_threshold(self):
        target = self._b2s_like()
        # Same vCPU/memory, but a sustained SKU with much higher IOPS/bandwidth
        twin = {
            'vCPUs': 2, 'memoryGB': 4, 'gpuCount': 0,
            'uncachedDiskIOPS': 3200, 'maxNics': 2, 'networkBandwidthMbps': 5000,
            'premiumIO': True, 'acceleratedNetworking': True,
            'encryptionAtHost': True, 'ephemeralOSDisk': True,
        }
        score = calculate_similarity(target, twin, DEFAULT_WEIGHTS)
        assert score >= 80, f"exact 2vCPU/4GB twin should clear the default threshold, got {score}"

    @pytest.mark.unit
    def test_genuine_downgrade_still_excluded(self):
        # A SKU with half the memory should still score poorly (not a false positive)
        target = self._b2s_like()
        smaller = {
            'vCPUs': 1, 'memoryGB': 2, 'gpuCount': 0,
            'uncachedDiskIOPS': 3200, 'maxNics': 2, 'networkBandwidthMbps': 5000,
            'premiumIO': True, 'acceleratedNetworking': True,
            'encryptionAtHost': True, 'ephemeralOSDisk': True,
        }
        score = calculate_similarity(target, smaller, DEFAULT_WEIGHTS)
        assert score < 80, f"half-size SKU should not clear the default threshold, got {score}"


class TestSelectRegionPrices:
    """Unit tests for I-E cross-region price selection (select_region_prices)."""

    def _item(self, region, price, product='Virtual Machines Dv5 Series',
              sku_meter='D2s v5', itype='Consumption', currency='USD',
              location='East US'):
        return {
            'armRegionName': region,
            'unitPrice': price,
            'productName': product,
            'skuName': sku_meter,
            'type': itype,
            'currencyCode': currency,
            'location': location,
        }

    @pytest.mark.unit
    def test_groups_by_region(self):
        items = [
            self._item('eastus', 0.096),
            self._item('westus', 0.108),
        ]
        result = select_region_prices(items, 'linux')
        assert set(result.keys()) == {'eastus', 'westus'}
        assert result['eastus']['hourlyPrice'] == pytest.approx(0.096)
        assert result['eastus']['monthlyPrice'] == pytest.approx(0.096 * 730, rel=1e-6)

    @pytest.mark.unit
    def test_linux_excludes_windows_meter(self):
        items = [
            self._item('eastus', 0.20, product='Virtual Machines Dv5 Series Windows'),
            self._item('eastus', 0.096, product='Virtual Machines Dv5 Series'),
        ]
        result = select_region_prices(items, 'linux')
        assert result['eastus']['hourlyPrice'] == pytest.approx(0.096)

    @pytest.mark.unit
    def test_windows_selects_windows_meter(self):
        items = [
            self._item('eastus', 0.20, product='Virtual Machines Dv5 Series Windows'),
            self._item('eastus', 0.096, product='Virtual Machines Dv5 Series'),
        ]
        result = select_region_prices(items, 'windows')
        assert result['eastus']['hourlyPrice'] == pytest.approx(0.20)

    @pytest.mark.unit
    def test_excludes_spot_and_low_priority(self):
        items = [
            self._item('eastus', 0.03, sku_meter='D2s v5 Spot'),
            self._item('eastus', 0.02, sku_meter='D2s v5 Low Priority'),
            self._item('eastus', 0.096, sku_meter='D2s v5'),
        ]
        result = select_region_prices(items, 'linux')
        assert result['eastus']['hourlyPrice'] == pytest.approx(0.096)

    @pytest.mark.unit
    def test_excludes_dedicated_host(self):
        items = [
            self._item('eastus', 5.0, product='Virtual Machines Dv5 Series DedicatedHost'),
            self._item('eastus', 0.096, product='Virtual Machines Dv5 Series'),
        ]
        result = select_region_prices(items, 'linux')
        assert result['eastus']['hourlyPrice'] == pytest.approx(0.096)

    @pytest.mark.unit
    def test_skips_zero_and_none_prices(self):
        items = [
            self._item('eastus', 0),
            self._item('westus', None),
            self._item('centralus', 0.10),
        ]
        result = select_region_prices(items, 'linux')
        assert set(result.keys()) == {'centralus'}

    @pytest.mark.unit
    def test_empty_input(self):
        assert select_region_prices([], 'linux') == {}

    @pytest.mark.unit
    def test_is_payg_item_flags(self):
        assert _is_payg_item(self._item('eastus', 0.1)) is True
        assert _is_payg_item(self._item('eastus', 0.1, sku_meter='D2s v5 Spot')) is False
        assert _is_payg_item(self._item('eastus', 0.1, itype='Reservation')) is False


# ============================================================================
# I-A Spot price mapping (build_grid_row)
# ============================================================================

class TestSpotGridMapping:

    @pytest.mark.unit
    def test_spot_fields_from_entity(self):
        row = build_grid_row({
            'name': 'Standard_D2s_v5',
            'spotHourlyPriceUSD': 0.012,
            'spotMonthlyPriceUSD': 8.76,
        })
        assert row['spotHourlyLinux'] == 0.012
        assert row['spotMonthlyLinux'] == 8.76

    @pytest.mark.unit
    def test_spot_zero_is_none(self):
        row = build_grid_row({
            'name': 'Standard_D2s_v5',
            'spotHourlyPriceUSD': 0,
            'spotMonthlyPriceUSD': 0.0,
        })
        assert row['spotHourlyLinux'] is None
        assert row['spotMonthlyLinux'] is None

    @pytest.mark.unit
    def test_spot_override_takes_precedence(self):
        row = build_grid_row(
            {'name': 'Standard_D2s_v5', 'spotHourlyPriceUSD': 0.012},
            pricing_override={'spotHourly': 0.02, 'spotMonthly': 14.6},
        )
        assert row['spotHourlyLinux'] == 0.02
        assert row['spotMonthlyLinux'] == 14.6


# ============================================================================
# I-G Price history helpers
# ============================================================================

class FakeHistoryClient:
    """In-memory stand-in for a Table Storage client used by history helpers."""

    def __init__(self, rows=None):
        # rows: list of dicts with PartitionKey/RowKey/...
        self.rows = list(rows or [])

    def upsert_entity(self, entity):
        for i, r in enumerate(self.rows):
            if r['PartitionKey'] == entity['PartitionKey'] and r['RowKey'] == entity['RowKey']:
                self.rows[i] = dict(entity)
                return
        self.rows.append(dict(entity))

    def delete_entity(self, partition_key=None, row_key=None):
        self.rows = [r for r in self.rows
                     if not (r['PartitionKey'] == partition_key and r['RowKey'] == row_key)]

    def query_entities(self, query_filter=None, select=None):
        # Support the two filter shapes used by the code under test.
        if query_filter and query_filter.startswith('PartitionKey eq '):
            pk = query_filter.split("'", 2)[1]
            return [dict(r) for r in self.rows if r['PartitionKey'] == pk]
        if query_filter and query_filter.startswith('RowKey lt '):
            cutoff = query_filter.split("'", 2)[1]
            return [dict(r) for r in self.rows if r['RowKey'] < cutoff]
        return [dict(r) for r in self.rows]


class TestPriceChanged:

    @pytest.mark.unit
    def test_both_none_no_change(self):
        assert _price_changed(None, None) is False

    @pytest.mark.unit
    def test_none_to_value_is_change(self):
        assert _price_changed(None, 0.1) is True
        assert _price_changed(0.1, None) is True

    @pytest.mark.unit
    def test_equal_within_6dp_no_change(self):
        assert _price_changed(0.1234567, 0.1234569) is False

    @pytest.mark.unit
    def test_differ_beyond_6dp_is_change(self):
        assert _price_changed(0.100000, 0.100002) is True


class TestRecordPriceHistory:

    @pytest.mark.unit
    def test_writes_changed_and_skips_unchanged(self):
        client = FakeHistoryClient()
        entities = [
            {'RowKey': 'Standard_D2s_v5', 'hourlyPriceUSD': 0.11,
             'hourlyPriceUSDWindows': 0.20, 'spotHourlyPriceUSD': 0.02},
            {'RowKey': 'Standard_D4s_v5', 'hourlyPriceUSD': 0.22},
        ]
        existing = {
            'Standard_D2s_v5': (0.10, 0.20, 0.02),  # linux changed
            'Standard_D4s_v5': (0.22, None, None),  # unchanged
        }
        written = record_price_history(client, 'eastus', entities, existing)
        assert written == 1
        assert len(client.rows) == 1
        row = client.rows[0]
        assert row['PartitionKey'] == 'eastus|Standard_D2s_v5'
        assert row['hourlyLinuxUSD'] == 0.11
        assert row['hourlyWindowsUSD'] == 0.20
        assert row['hourlySpotUSD'] == 0.02

    @pytest.mark.unit
    def test_new_sku_without_baseline_is_written(self):
        client = FakeHistoryClient()
        entities = [{'RowKey': 'Standard_D2s_v5', 'hourlyPriceUSD': 0.11}]
        written = record_price_history(client, 'eastus', entities, {})
        assert written == 1
        assert 'hourlyWindowsUSD' not in client.rows[0]  # None omitted

    @pytest.mark.unit
    def test_skips_entity_with_no_linux_price(self):
        client = FakeHistoryClient()
        entities = [{'RowKey': 'Standard_D2s_v5', 'hourlyPriceUSD': None}]
        assert record_price_history(client, 'eastus', entities, {}) == 0
        assert client.rows == []


class TestPrunePriceHistory:

    @pytest.mark.unit
    def test_keeps_newest_pre_cutoff_anchor(self):
        # retention_days=0 -> cutoff = today; everything before today is "stale"
        pk = 'eastus|Standard_D2s_v5'
        client = FakeHistoryClient([
            {'PartitionKey': pk, 'RowKey': '2020-01-01', 'hourlyLinuxUSD': 0.10},
            {'PartitionKey': pk, 'RowKey': '2020-06-01', 'hourlyLinuxUSD': 0.11},
            {'PartitionKey': pk, 'RowKey': '2020-12-01', 'hourlyLinuxUSD': 0.12},
        ])
        deleted = prune_price_history(client, retention_days=0)
        assert deleted == 2
        remaining = [r['RowKey'] for r in client.rows]
        assert remaining == ['2020-12-01']  # newest pre-cutoff anchor kept


class TestHistorySummary:

    @pytest.mark.unit
    def test_summary_stats(self):
        s = _history_summary([0.10, 0.12, None, 0.08])
        assert s['first'] == 0.10
        assert s['last'] == 0.08
        assert s['min'] == 0.08
        assert s['max'] == 0.12
        assert s['pctChange'] == -20.0

    @pytest.mark.unit
    def test_summary_none_when_empty(self):
        assert _history_summary([None, None]) is None


class TestBuildHistorySeries:

    @pytest.mark.unit
    def test_appends_current_price_and_sorts(self):
        pk = 'eastus|Standard_D2s_v5'
        client = FakeHistoryClient([
            {'PartitionKey': pk, 'RowKey': '2026-01-01', 'hourlyLinuxUSD': 0.10},
            {'PartitionKey': pk, 'RowKey': '2026-03-01', 'hourlyLinuxUSD': 0.11},
        ])
        entity = {'hourlyPriceUSD': 0.12, 'pricingLastUpdated': '2026-06-01T00:00:00Z'}
        result = _build_history_series(client, entity, 'eastus', 'Standard_D2s_v5')
        dates = [p['date'] for p in result['points']]
        assert dates == ['2026-01-01', '2026-03-01', '2026-06-01']
        assert result['points'][-1]['hourlyLinux'] == 0.12
        assert result['summary']['last'] == 0.12

    @pytest.mark.unit
    def test_same_date_current_replaces_last_point(self):
        pk = 'eastus|Standard_D2s_v5'
        client = FakeHistoryClient([
            {'PartitionKey': pk, 'RowKey': '2026-06-01', 'hourlyLinuxUSD': 0.10},
        ])
        entity = {'hourlyPriceUSD': 0.13, 'pricingLastUpdated': '2026-06-01T12:00:00Z'}
        result = _build_history_series(client, entity, 'eastus', 'Standard_D2s_v5')
        assert len(result['points']) == 1
        assert result['points'][0]['hourlyLinux'] == 0.13

    @pytest.mark.unit
    def test_no_entity_returns_change_points_only(self):
        pk = 'eastus|Standard_D2s_v5'
        client = FakeHistoryClient([
            {'PartitionKey': pk, 'RowKey': '2026-01-01', 'hourlyLinuxUSD': 0.10},
            {'PartitionKey': pk, 'RowKey': '2026-03-01', 'hourlyLinuxUSD': 0.11},
        ])
        result = _build_history_series(client, None, 'eastus', 'Standard_D2s_v5')
        assert len(result['points']) == 2
        assert result['summary']['last'] == 0.11
