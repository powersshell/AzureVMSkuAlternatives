// Dependency-free tests run the production Browse contract and pricing helpers.
// Run: node scripts\test_browse_filters_ui.js
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '..');
const app = fs.readFileSync(path.join(root, 'web-app', 'src', 'app.js'), 'utf8');
const browse = fs.readFileSync(path.join(root, 'web-app', 'src', 'browse-filters.js'), 'utf8');
const nodes = new Map();
function node(id) {
    if (!nodes.has(id)) nodes.set(id, {
        value: '', checked: false, selectedOptions: [], options: [], innerHTML: '', textContent: '',
        listeners: new Map(),
        validity: { badInput: false }, attributes: {}, disabled: false,
        setAttribute(key, value) { this.attributes[key] = String(value); },
        getAttribute(key) { return this.attributes[key] || ''; },
        querySelectorAll: () => [], addEventListener(event, callback) { this.listeners.set(event, callback); }, focus() {},
        classList: { add() {}, remove() {}, toggle() {} }
    });
    return nodes.get(id);
}
const storage = new Map();
let replaced = '', warning = '', gridLoads = 0;
const context = vm.createContext({
    document: { getElementById: node, querySelectorAll: () => [], body: { dataset: {} } },
    window: { location: { href: 'https://example.test/?unrelated=keep' },
        history: { replaceState(a, b, url) { replaced = context.window.location.href = String(url); } } },
    localStorage: { getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value) },
    console: { warn: message => { warning = message; } }, URL,
    ALL_REGIONS: [{ value: 'eastus' }, { value: 'westus' }],
    gridSelectedFamilies: new Set(), gridRows: [], gridPage: 3, gridSort: { col: 'vCPUs', dir: 'asc' },
    gridCurrencyLoaded: 'USD', gridRegionLoaded: 'eastus',
    currentMode: 'browse', currentPricingOS: 'linux', currentPricingModel: 'payg',
    renderGridFacets() {}, renderGrid() {}, showError: message => { throw Error(message); },
    locationChoices: { setChoiceByValue: value => { node('location').value = value; } },
    updateOnboardingState() {}, updateRegionHint() {}, loadSkusForRegion() {},
    trackEvent() {}, showGridEmpty() {}, loadGrid() { gridLoads++; }, exportGridCsv() {}, exportGridXlsx() {},
    setPricingOS: os => { context.currentPricingOS = os; },
    setPricingModel: model => { context.currentPricingModel = model; }
});
context.Choices = class {
    constructor(select, config) {
        this.select = select;
        this.config = config;
        this.input = { element: node('choices-input-' + [...nodes].find(([, value]) => value === select)[0]) };
    }
    clearStore() { this.select.options = []; this.select.selectedOptions = []; }
    setChoices(options) {
        this.select.options = options.map(option => ({ ...option }));
        this.select.selectedOptions = this.select.options.filter(option => option.selected);
    }
    removeActiveItems() {
        this.select.options.forEach(option => { option.selected = false; });
        this.select.selectedOptions = [];
    }
    destroy() {}
};
vm.runInContext(browse, context);
for (const name of ['isSavingsPlan', 'getDiscountMultiplier', 'getHourlyPrice', 'getMonthlyPrice',
    'gridRowPricing', 'gridPriceValue', 'getGridFilters', 'applyGridFilters', 'sortGridRows',
    'buildGridExportModel', 'savingsPlanExportValues', 'resetGridFilters', 'escapeHtml', 'switchMode']) {
    const match = app.match(new RegExp(`^function ${name}\\b[\\s\\S]*?^}`, 'm'));
    assert.ok(match, `Missing production helper ${name}`);
    vm.runInContext(match[0], context);
}
for (const pattern of [/^const SAVINGS_PLAN_ASSUMPTIONS = .*;$/m, /^const SAVINGS_PLAN_EXPORT_COLUMNS = \[[\s\S]*?^\];/m]) {
    vm.runInContext(app.match(pattern)[0], context);
}
const fields = vm.runInContext('BROWSE_FIELDS', context);
for (const field of fields) {
    const id = context.browseId(field);
    if (field.type === 'range') {
        node(id + 'Min').attributes['aria-label'] = field.label + ' minimum';
        node(id + 'Max').attributes['aria-label'] = field.label + ' maximum';
    } else node(id).attributes['aria-label'] = field.label;
}
node('currencyCode').value = 'USD';
node('currencyCode').options = [{ value: 'USD' }, { value: 'EUR' }];
node('location').value = 'eastus';
node('discountPct').value = '0';
context.writeBrowseFilters(context.browseEmptyFilters());

const row = {
    name: 'Standard_D4s_v5', family: 'Dsv5', vCPUs: 4, memoryGB: 16,
    hourlyLinux: 1, monthlyLinux: 730, hourlyWindows: 2, monthlyWindows: 1460,
    sp1YearHourlyLinux: 0.6, sp1YearMonthlyLinux: 438,
    spotHourlyLinux: 0.2, spotMonthlyLinux: 146,
    browseCapabilities: { schemaVersion: 1, vCPUs: 4, memoryGB: 16, memoryPerVcpu: 4,
        architecture: 'x64', premiumIO: false, maxDataDisks: 0, gpuCount: 0,
        hyperVGenerations: ['V1', 'V2'], cpuVendor: 'Intel', availabilityZones: ['1', '2'] }
};
const match = filters => context.browseMatch(row, { ...context.browseEmptyFilters(), ...filters });
assert.equal(match({}).matches, true, 'inactive controls preserve rows');
assert.equal(match({ values: { vCPUs: { min: 4, max: 4 }, memoryGB: { min: 16, max: 16 } } }).matches, true);
assert.equal(match({ values: { vCPUs: { min: 5 } } }).matches, false);
assert.equal(match({ values: { premiumIO: 'false', maxDataDisks: { max: 0 } } }).matches, true, 'false and zero are known');
assert.equal(match({ values: { premiumIO: 'true' }, includeUnknown: true }).matches, false, 'known mismatch is never bypassed');
assert.equal(match({ values: { rdmaEnabled: 'true' } }).matches, false);
assert.equal(match({ values: { rdmaEnabled: 'true' }, includeUnknown: true }).unverified, true);
assert.equal(match({ values: { hyperVGenerations: ['V2', 'V3'], availabilityZones: ['2'] } }).matches, true, 'OR within / AND across');
assert.equal(match({ search: 'missing', includeUnknown: true }).matches, false);
assert.equal(match({ vendors: ['AMD'], includeUnknown: true }).matches, false);
assert.equal(match({ gpuOnly: true }).matches, false);

const legacy = { ...row, browseCapabilities: undefined, nvme: false, gpuCount: 0 };
assert.equal(context.browseCapability(legacy, 'nvme'), null);
assert.equal(context.browseCapability(legacy, 'vCPUs'), 4);
assert.equal(context.browseCapability(legacy, 'memoryPerVcpu'), 4);
const fractional = { ...row, browseCapabilities: { schemaVersion: 1, gpuCount: 1, gpuAllocation: 0.125, gpuMemoryGB: 2 } };
assert.equal(context.browseMatch(fractional, { ...context.browseEmptyFilters(), gpuOnly: true,
    values: { gpuAllocation: { min: 0.125, max: 0.125 } } }).matches, true);

node('discountPct').value = '50';
assert.equal(context.browseDisplayedPrice(row, 'monthly'), 365);
assert.equal(match({ values: { price: { max: 365 } } }).matches, true);
context.currentPricingOS = 'windows';
assert.equal(context.browseDisplayedPrice(row, 'monthly'), 730);
context.currentPricingOS = 'linux';
context.currentPricingModel = 'sp1year';
assert.equal(context.browseDisplayedPrice(row, 'monthly'), 438, 'SP ignores Extra Discount');
context.currentPricingModel = 'spot';
assert.equal(context.browseDisplayedPrice(row, 'hourly'), 0.1);
assert.equal(context.browseDisplayedPrice({ ...row, spotHourlyLinux: 0 }, 'hourly'), 0);
assert.equal(context.browseMatch({ ...row, spotMonthlyLinux: null }, {
    ...context.browseEmptyFilters(), requirePrice: true, includeUnknown: true
}).matches, false);
context.currentPricingModel = 'payg';

node('gridVcpuMin').value = '8';
node('gridVcpuMax').value = '4';
context.readBrowseFilters();
assert.ok(vm.runInContext('browseValidationErrors.length', context) > 0);
assert.equal(node('gridVcpuMin').attributes['aria-invalid'], 'true');
context.gridRows = [row];
assert.equal(context.applyGridFilters([row]).length, 0, 'invalid drafts are not applied');
context.writeBrowseFilters(context.browseEmptyFilters());
node('gridRamMin').validity.badInput = true;
context.readBrowseFilters();
assert.ok(vm.runInContext('browseValidationErrors.length', context) > 0);
node('gridRamMin').validity.badInput = false;
context.readBrowseFilters();
assert.equal(vm.runInContext('browseValidationErrors.length', context), 0);

const state = context.captureBrowseState(context.browseEmptyFilters());
const decoded = context.normalizeBrowseState(JSON.parse(JSON.stringify(state)));
assert.equal(decoded.region, 'eastus');
assert.equal(decoded.filters.priceUnit, 'monthly');
for (const invalid of [
    { ...state, v: 99 }, { ...state, discount: Infinity }, { ...state, region: 'bad' },
    { ...state, filters: { ...state.filters, vendors: ['bad'] } },
    { ...state, filters: { ...state.filters, values: { maxNics: { min: 2, max: 1 } } } },
    { ...state, filters: { ...state.filters, values: { maxNics: { min: -1 } } } },
    { ...state, filters: { ...state.filters, search: 'a'.repeat(121) } }
]) assert.throws(() => context.normalizeBrowseState(invalid));
assert.equal(context.normalizeBrowseState({ ...state, filters: {
    ...state.filters, values: { unknownField: '<script>' } } }).filters.values.unknownField, undefined);
vm.runInContext('browseReady = true; browseStateRestored = true;', context);
context.persistBrowseState(state.filters);
assert.equal(new URL(replaced).searchParams.get('unrelated'), 'keep');
assert.equal(storage.size, 1);
node('gridVcpuMin').value = '8';
node('gridVcpuMax').value = '1';
context.readBrowseFilters();
const validUrl = replaced;
context.persistBrowseState(context.browseEmptyFilters());
assert.equal(replaced, validUrl, 'invalid drafts never update shared state');
context.resetGridFilters();
context.readBrowseFilters();
assert.equal(context.gridPage, 1);
assert.equal(node('gridVcpuMin').value, '');
assert.equal(node('location').value, 'eastus', 'reset retains context');
context.persistBrowseState(context.readBrowseFilters());
assert.equal(JSON.parse(new URL(replaced).searchParams.get('browse')).filters.search, '');

context.gridRows = [row, { ...row, name: 'Other', browseCapabilities: { ...row.browseCapabilities, vCPUs: 8 } }];
node('gridVcpuMax').value = '4';
const exported = context.buildGridExportModel();
assert.equal(exported.rowCount, 1);
assert.equal(exported.dataRows[0][0], row.name);
assert.equal(exported.headers.length, exported.dataRows[0].length);
assert.ok(exported.headers.includes('Verified: Maximum data disks'));
assert.equal(exported.dataRows[0][exported.headers.indexOf('Verified: Maximum data disks')], '0');
assert.equal(exported.dataRows[0][exported.headers.indexOf('Verified: RDMA')], 'N/A');
assert.ok(exported.meta.some(([key, value]) => key === 'Active Browse filters' && value.includes('Active vCPUs')));
context.buildBrowseControls();
const multiChoices = vm.runInContext('browseMultiChoices', context);
assert.equal(multiChoices.size, fields.filter(field => field.type === 'multi').length);
for (const instance of multiChoices.values()) {
    assert.equal(instance.config.removeItemButton, true, 'each categorical dropdown permits individual deselection');
    assert.equal(instance.config.searchEnabled, true);
    assert.equal(instance.config.allowHTML, false);
}
const architecture = fields.find(field => field.key === 'architecture');
const boot = fields.find(field => field.key === 'hyperVGenerations');
assert.deepEqual(Array.from(context.browseMultiOptions(architecture, []), option => option.value), ['arm64', 'x64']);
assert.deepEqual(Array.from(context.browseMultiOptions(boot, []), option => option.value), ['V1', 'V2']);
assert.equal(context.browseOptionLabel(boot, 'V1'), 'Gen 1');
assert.equal(context.browseOptionLabel(boot, 'V2'), 'Gen 2');
assert.equal(context.browseOptionLabel(architecture, 'toString'), 'toString');
context.setBrowseMultiValues(architecture, ['arm64', 'x64']);
assert.equal(context.readBrowseFilters().values.architecture.length, 2);
assert.equal(multiChoices.get('architecture').input.element.placeholder, 'Add another...');
assert.equal(node('browse-architectureClear').disabled, false);
node('browse-architectureClear').listeners.get('click')();
assert.equal(context.readBrowseFilters().values.architecture, undefined);
assert.equal(node('browse-architectureClear').disabled, true);
assert.equal(multiChoices.get('architecture').input.element.placeholder, 'Any');
assert.equal(match({ values: { hyperVGenerations: ['V1', 'V2'] } }).matches, true, 'boot-generation selections are ORed');
const gen2Only = { ...row, browseCapabilities: { ...row.browseCapabilities, hyperVGenerations: ['V2'] } };
assert.equal(context.browseMatch(gen2Only, { ...context.browseEmptyFilters(),
    values: { hyperVGenerations: ['V1'] } }).matches, false, 'known generation mismatches remain excluded');
context.gridRows = [{ ...row, browseCapabilities: undefined, architecture: 'arm64' }];
const architectureOptions = context.browseMultiOptions(architecture, []);
assert.equal(architectureOptions.length, 2, 'legacy API still presents both architecture choices');
assert.equal(architectureOptions.find(option => option.value === 'x64').label, 'x64 (verification pending)');
assert.equal(architectureOptions.find(option => option.value === 'arm64').label, 'Arm64');
const legacyX64 = { ...row, architecture: 'x64', browseCapabilities: undefined };
assert.equal(context.browseCapability(legacyX64, 'architecture'), null,
    'static options do not fabricate known x64 capability data');
const x64Filter = { ...context.browseEmptyFilters(), values: { architecture: ['x64'] } };
assert.equal(context.browseMatch(legacyX64, x64Filter).matches, false);
assert.equal(context.browseMatch(legacyX64, { ...x64Filter, includeUnknown: true }).unverified, true);
context.setBrowseMultiValues(architecture, ['arm64', 'x64']);
context.updateBrowseFacets();
assert.ok(node('browseApiNotice').textContent.includes('Legacy x64 values may be defaults'));
assert.ok(node('browseApiNotice').textContent.includes('Unverified does not mean unavailable'));
assert.equal(context.readBrowseFilters().values.architecture.join(','), 'arm64,x64');
context.gridRows = [row];
context.updateBrowseFacets();
assert.equal(context.browseMultiOptions(architecture, []).find(option => option.value === 'x64').label, 'x64',
    'explicit architecture data removes the pending-verification label');
assert.ok(node('browseApiNotice').textContent.includes('Unverified does not mean unavailable'));
context.gridRows = [];
context.updateBrowseFacets();
assert.equal(context.readBrowseFilters().values.architecture.join(','), 'arm64,x64',
    'changing regional coverage preserves selections in the widget and backing select');
context.writeBrowseFilters(context.browseEmptyFilters());
assert.equal(node('browse-architecture').selectedOptions.length, 0);
assert.equal(node('browse-architectureClear').disabled, true);
const stored = { ...state, filters: { ...state.filters, search: 'saved search',
    values: { architecture: ['arm64'], hyperVGenerations: ['V1', 'V2'] } } };
storage.set('vmsku_browse_v1', JSON.stringify(stored));
context.window.location.href = 'https://example.test/';
context.initializeBrowseFilters();
context.currentMode = 'compare';
context.restoreBrowseFilters();
assert.equal(context.currentMode, 'compare', 'saved Browse preferences must not navigate away from comparison');
assert.equal(node('gridSearch').value, '', 'comparison does not restore hidden Browse preferences');
context.currentMode = 'browse';
context.restoreBrowseFilters();
assert.equal(node('gridSearch').value, 'saved search', 'device state restores without a shared URL');
assert.equal(context.readBrowseFilters().values.architecture[0], 'arm64');
assert.equal(context.readBrowseFilters().values.hyperVGenerations.join(','), 'V1,V2');
assert.ok(node('browse-hyperVGenerations').options.every(option => option.label.startsWith('Gen ')));
context.window.location.href = 'https://example.test/?browse=' + encodeURIComponent(JSON.stringify(state));
context.initializeBrowseFilters();
context.restoreBrowseFilters();
assert.equal(node('gridSearch').value, '', 'explicit empty URL wins over saved filters');
context.window.location.href = 'https://example.test/?browse=bad';
context.initializeBrowseFilters();
context.restoreBrowseFilters();
assert.equal(node('gridSearch').value, '', 'invalid URL never falls back to saved filters');
assert.ok(node('browseStateNotice').textContent.includes('could not be restored'));
context.window.location.href = 'https://example.test/';
context.localStorage.getItem = () => { throw Error('blocked'); };
context.initializeBrowseFilters();
context.restoreBrowseFilters();
assert.ok(node('browseStateNotice').textContent.includes('could not be restored'));
context.localStorage.setItem = () => { throw Error('blocked'); };
context.readBrowseFilters();
context.persistBrowseState(context.readBrowseFilters());
assert.ok(warning.includes('save Browse'));
assert.ok(node('browseStateNotice').textContent.includes('unavailable'));
(async () => {
    let copied;
    context.navigator = { clipboard: { writeText: async text => { copied = text; } } };
    await context.copyBrowseLink();
    assert.equal(node('browseStateNotice').textContent, 'Browse link copied.');
    assert.equal(JSON.parse(new URL(copied).searchParams.get('browse')).region, 'eastus');
    context.navigator.clipboard.writeText = async () => { throw Error('permission denied'); };
    await context.copyBrowseLink();
    assert.ok(node('browseStateNotice').textContent.includes('clipboard permissions'));

    // Run the real startup, retry, tab-switch and empty-grid render paths with a delayed catalog.
    let startup;
    context.document.addEventListener = (event, callback) => { startup = callback; };
    vm.runInContext(app.slice(app.indexOf('// Wire up grid controls once the DOM is ready')), context);
    vm.runInContext(app.match(/^function renderGrid\b[\s\S]*?^}/m)[0], context);
    vm.runInContext(app.match(/document.getElementById\('retryRegions'\).addEventListener\('click', async \(\) => \{[\s\S]*?^    \}\);/m)[0], context);
    const retry = node('retryRegions').listeners.get('click');
    const regions = [{ value: 'eastus' }, { value: 'westus' }];
    const saved = { ...stored, region: 'westus', currency: 'EUR', discount: 10, os: 'windows', model: 'ri3year' };
    const savedText = JSON.stringify(saved);
    const sharedUrl = 'https://example.test/?unrelated=keep&browse=' + encodeURIComponent(savedText) + '#details';
    context.localStorage = { getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value) };
    function start(href, knownRegions = false) {
        context.switchMode('compare');
        context.window.location.href = href;
        context.ALL_REGIONS = knownRegions ? regions : [];
        context.gridRows = [];
        context.gridRegionLoaded = null;
        context.gridCurrencyLoaded = null;
        context.currentPricingOS = 'linux';
        context.currentPricingModel = 'payg';
        node('location').value = '';
        node('currencyCode').value = 'USD';
        node('discountPct').value = '0';
        context.writeBrowseFilters(context.browseEmptyFilters());
        storage.set('vmsku_browse_v1', savedText);
        gridLoads = 0;
        let resolve;
        context.regionCatalogReady = new Promise(done => { resolve = done; });
        const pending = startup();
        return async (ready = true) => {
            if (ready) context.ALL_REGIONS = regions;
            resolve(ready);
            await pending;
        };
    }
    let finish = start('https://example.test/?unrelated=keep#details');
    assert.equal(context.currentMode, 'compare');
    await finish();
    assert.equal(context.currentMode, 'compare', 'region completion cannot activate saved Browse state');
    assert.equal(node('location').value, '', 'saved Browse region does not alter comparison');
    assert.equal(node('currencyCode').value, 'USD');
    assert.equal(storage.get('vmsku_browse_v1'), savedText, 'comparison does not overwrite saved Browse state');
    context.switchMode('browse');
    assert.equal(node('gridSearch').value, 'saved search', 'choosing Browse restores saved filters');
    assert.equal(node('location').value, 'westus', 'unused context restores with the saved Browse view');
    assert.equal(node('currencyCode').value, 'EUR');
    assert.equal(context.currentPricingModel, 'ri3year');
    node('gridSearch').value = 'new session';
    context.switchMode('compare');
    assert.equal(new URL(context.window.location.href).searchParams.has('browse'), false);
    assert.equal(new URL(context.window.location.href).searchParams.get('unrelated'), 'keep');
    assert.equal(new URL(context.window.location.href).hash, '#details');
    context.switchMode('browse');
    assert.equal(node('gridSearch').value, 'new session', 'tab changes do not reapply stale saved filters');

    finish = start('https://example.test/');
    await finish();
    node('location').value = 'eastus';
    node('discountPct').value = '5';
    context.switchMode('browse');
    assert.equal(node('gridSearch').value, 'saved search');
    assert.equal(node('location').value, 'eastus', 'entering Browse preserves an active comparison region');
    assert.equal(node('currencyCode').value, 'USD', 'entering Browse preserves active pricing');
    assert.equal(node('discountPct').value, '5');
    assert.equal(context.currentPricingOS, 'linux');
    assert.equal(context.currentPricingModel, 'payg');

    finish = start(sharedUrl);
    assert.equal(context.currentMode, 'browse', 'a shared link selects Browse before regions finish loading');
    assert.equal(node('tabBrowse').attributes['aria-selected'], 'true');
    assert.equal(node('tabCompare').attributes['aria-selected'], 'false');
    assert.equal(context.document.body.dataset.mode, 'browse');
    assert.equal(context.window.location.href, sharedUrl, 'pending rendering must not replace the incoming shared state');
    assert.equal(storage.get('vmsku_browse_v1'), savedText);
    assert.equal(node('browseCopyLink').disabled, true, 'sharing waits for pending state restoration');
    await finish();
    assert.equal(node('gridSearch').value, 'saved search');
    assert.equal(node('location').value, 'westus');
    assert.equal(node('currencyCode').value, 'EUR');
    assert.equal(Number(node('discountPct').value), 10);
    assert.equal(context.currentPricingOS, 'windows');
    assert.equal(context.currentPricingModel, 'ri3year');
    assert.equal(node('browseCopyLink').disabled, false);
    assert.equal(gridLoads, 1);

    finish = start(sharedUrl);
    context.switchMode('compare');
    await finish();
    assert.equal(context.currentMode, 'compare', 'a manual tab choice wins over delayed shared-link restoration');
    assert.equal(context.document.body.dataset.mode, 'compare');
    assert.equal(node('location').value, '');
    assert.equal(node('currencyCode').value, 'USD');
    assert.equal(gridLoads, 0);
    assert.equal(new URL(context.window.location.href).searchParams.has('browse'), false);

    finish = start(sharedUrl, true);
    assert.equal(node('gridSearch').value, 'saved search');
    await finish();
    assert.equal(gridLoads, 1, 'an already available catalog does not trigger a second initialization');

    finish = start(sharedUrl);
    await finish(false);
    assert.equal(context.currentMode, 'browse');
    assert.equal(context.window.location.href, sharedUrl, 'catalog failure preserves shared state for retry');
    context.loadRegionCatalog = async () => { context.ALL_REGIONS = regions; return true; };
    await retry();
    assert.equal(context.currentMode, 'browse');
    assert.equal(node('gridSearch').value, 'saved search', 'successful retry completes pending Browse restoration');
    assert.equal(gridLoads, 1);

    finish = start(sharedUrl);
    await finish(false);
    let retryComplete;
    context.loadRegionCatalog = () => new Promise(done => { retryComplete = done; });
    const retryPending = retry();
    context.switchMode('compare');
    context.ALL_REGIONS = regions;
    retryComplete(true);
    await retryPending;
    assert.equal(context.currentMode, 'compare', 'a manual tab choice also wins during catalog retry');
    assert.equal(node('location').value, '');
    assert.equal(gridLoads, 0);
    console.log('PASS: Browse contracts, persistence, exports, delayed startup/retry, shared-link initialization and manual tab-choice regressions.');
})().catch(error => { console.error(error); process.exitCode = 1; });
