// Tesla Invoices dashboard logic. Translations live in js/i18n.js (loaded
// first), the charts in js/charts.js; this file provides rerenderAll() for
// language switches.
//
// NOTE: all URLs are RELATIVE (no leading "/") so they stay inside the
// Home Assistant ingress path prefix instead of escaping to the HA root.
const API_ANALYTICS = 'api/analytics';
const API_DOWNLOAD = 'api/download/';
const API_EMAIL = 'api/email/';
const API_SYNC_STATUS = 'api/sync';
const API_FILES = 'api/files';
const API_RESCAN = 'api/files/rescan';
const API_SEND_SKIPPED = 'api/email/send-skipped';
const API_DEBUG = 'api/debug';
const API_AUTH_START = 'api/auth/login/start';
const API_AUTH_COMPLETE = 'api/auth/login/complete';
const API_AUTH_TOKEN = 'api/auth/token';

// ---------- theme (Auto / Light / Dark) ----------

const THEME_KEY = 'tesla-invoices-theme';

function applyTheme(choice) {
    // "auto" removes the override so the prefers-color-scheme media
    // query decides — that is what Home Assistant (and the companion
    // app) report, so Auto follows the HA appearance.
    if (choice === 'light' || choice === 'dark') {
        document.documentElement.dataset.theme = choice;
    } else {
        choice = 'auto';
        delete document.documentElement.dataset.theme;
    }
    document.querySelectorAll('[data-theme-choice]').forEach((btn) => {
        btn.classList.toggle('active', btn.dataset.themeChoice === choice);
    });
}

document.querySelectorAll('[data-theme-choice]').forEach((btn) => {
    btn.addEventListener('click', () => {
        const choice = btn.dataset.themeChoice;
        try {
            if (choice === 'auto') localStorage.removeItem(THEME_KEY);
            else localStorage.setItem(THEME_KEY, choice);
        } catch (e) { /* private mode: theme just won't persist */ }
        applyTheme(choice);
    });
});
applyTheme((() => {
    try { return localStorage.getItem(THEME_KEY) || 'auto'; } catch (e) { return 'auto'; }
})());

// ---------- focus ring ----------

// The ring around the focused element helps when using the keyboard. After a
// click it only irritates, but browsers also draw it when a dialog closes and
// hands the focus back.
function noteInput(kind) { document.documentElement.dataset.input = kind; }
document.addEventListener('pointerdown', () => noteInput('pointer'), true);
document.addEventListener('keydown', () => noteInput('keyboard'), true);

// The web view of the Home Assistant app opens a list only when the field gets
// the focus, and leaves the focus there afterwards: a second click on the same
// filter did nothing. Without the focus, every click opens it.
document.addEventListener('pointerdown', (e) => {
    if (e.target instanceof HTMLSelectElement && e.target === document.activeElement) e.target.blur();
}, true);

// ---------- API + dialogs ----------

// Custom header on every mutating request: the backend rejects
// POST/DELETE without it, which blocks cross-site request forgery
// (HTML forms cannot set custom headers).
function apiFetch(url, options = {}) {
    options.headers = { 'X-Requested-With': 'tesla-invoices', ...(options.headers || {}) };
    return fetch(url, options);
}

// All overlays are native modal <dialog>s: the browser keeps the focus inside,
// makes the page behind inert and closes them on Escape.
function openModal(modal, onDismiss) {
    const onBackdrop = (e) => { if (e.target === modal) onDismiss(); };
    const onEscape = (e) => { e.preventDefault(); onDismiss(); };
    modal.addEventListener('click', onBackdrop);
    modal.addEventListener('cancel', onEscape);
    modal.showModal();
    return () => {
        modal.removeEventListener('click', onBackdrop);
        modal.removeEventListener('cancel', onEscape);
        modal.close();
    };
}

// In-page replacement for prompt()/confirm()/alert(): the native
// functions are unreliable in embedded webviews (HA companion app),
// where they can silently return null and make buttons appear dead.
// Resolves to { value, checked } on OK, or null on cancel.
// ``danger``: starts on Cancel, so a stray Enter destroys nothing.
function showDialog({ title, message, okLabel = t('ok'), cancelLabel = t('cancel'), hideCancel = false,
                      input = null, checkbox = null, validate = null, danger = false }) {
    const inputEl = document.getElementById('dialog-input');
    const checkWrap = document.getElementById('dialog-check-wrap');
    const checkEl = document.getElementById('dialog-check');
    const errorEl = document.getElementById('dialog-error');
    const okBtn = document.getElementById('dialog-ok');
    const cancelBtn = document.getElementById('dialog-cancel');

    document.getElementById('dialog-title').textContent = title || '';
    document.getElementById('dialog-message').textContent = message || '';
    inputEl.hidden = !input;
    inputEl.type = input && input.type ? input.type : 'text';
    inputEl.value = input ? (input.value || '') : '';
    inputEl.placeholder = input ? (input.placeholder || '') : '';
    checkWrap.hidden = !checkbox;
    checkEl.checked = !!(checkbox && checkbox.checked);
    document.getElementById('dialog-check-label').textContent = checkbox ? checkbox.label : '';
    errorEl.hidden = true;
    okBtn.textContent = okLabel;
    okBtn.classList.toggle('danger', danger);
    cancelBtn.textContent = cancelLabel;
    cancelBtn.hidden = hideCancel;

    return new Promise((resolve) => {
        const closeModal = openModal(document.getElementById('app-dialog'), () => close(null));
        (input ? inputEl : danger ? cancelBtn : okBtn).focus();
        function close(result) {
            okBtn.removeEventListener('click', onOk);
            cancelBtn.removeEventListener('click', onCancel);
            inputEl.removeEventListener('keydown', onEnter);
            closeModal();
            resolve(result);
        }
        function onOk() {
            const value = inputEl.value.trim();
            const problem = validate ? validate(value) : '';
            if (problem) {
                errorEl.textContent = problem;
                errorEl.hidden = false;
                return;
            }
            close({ value, checked: checkEl.checked });
        }
        function onCancel() { close(null); }
        // Only in the text field: on a button, Enter presses that button
        function onEnter(e) {
            if (e.key !== 'Enter') return;
            e.preventDefault();
            onOk();
        }
        okBtn.addEventListener('click', onOk);
        cancelBtn.addEventListener('click', onCancel);
        inputEl.addEventListener('keydown', onEnter);
    });
}

function showError(message) {
    return showDialog({ title: t('error_title'), message, hideCancel: true });
}

const validEmail = (v) => v.includes('@') ? '' : t('invalid_email');

let allData = [];
let summary = {};
let syncState = {};
let filesLoaded = false;
const filters = { search: '', year: '', account: '', vehicle: '', type: '', email: '' };
// Rows are added on demand: years of invoices make a very long page
const ROWS_STEP = 50;
let visibleRows = ROWS_STEP;
// Files being emailed: the table is rebuilt while a slow send is running
const sending = new Set();

// Where the invoices are meant to go: their account's own recipient, or the
// configured one. Nothing to suggest if they go to different ones.
function recipientsOf(items) {
    return [...new Set(items.map((item) => {
        const account = accounts().find((a) => a.id === rowAccount(item));
        return (account && account.email_to) || summary.email_default_to || '';
    }))];
}
function recipientFor(items) {
    const found = recipientsOf(items);
    return found.length === 1 ? found[0] : '';
}
// File names of the ticked invoices; only ever ones the filters show
const selected = new Set();
let lastTicked = ''; // for ticking a range with Shift
const sort = { key: 'date', dir: -1 };

// ---------- helpers ----------

// Location shows the charging site only; subscriptions have none (the
// type badge already says "subscription", so no filler text there).
function rowLocation(item) {
    return item.site_name || '';
}

// Invoices not tied to a car (charging on other networks, e.g. IONITY)
// are filed under their account's name, so the vehicle filter reaches them.
// So were cars of other makes at a Supercharger, before that was stored.
function rowVehicle(item) {
    return item.vehicle_name || item.vin || (item.non_tesla ? t('non_tesla') : accountName(rowAccount(item)));
}

// Tesla can attach an internal document to a charging session next to the
// invoice (seen in Portugal).
function isInternal(item) {
    return item.document_type === 'internal';
}

// Neither an internal document nor a session without an invoice
function isInvoice(item) {
    return !isInternal(item) && !item.without_invoice;
}

// "2 invoices · 1 without an invoice"
function countText(items) {
    const count = items.filter(isInvoice).length;
    const bare = items.filter((item) => item.without_invoice).length;
    return [
        ...(count || !bare ? [t(count === 1 ? 'list_count_one' : 'list_count', { n: count })] : []),
        ...(bare ? [t('list_count_bare', { n: bare })] : []),
    ].join(' · ');
}

// What a subscription is for. Invoices from before this was stored can only
// be Premium Connectivity, the one subscription the app fetched then.
const product = (item) => item.type === 'subscription' ? item.product || 'connectivity' : '';
const productName = (item) => product(item) && t('product_' + product(item));

// Only with several of them there is something to tell apart
function products() {
    const found = [...new Set(allData.map(product).filter(Boolean))].sort();
    return found.length > 1 ? found : [];
}

// Documents of one charging session all carry its cost and energy; the
// server marks the ones that must not be added to a total again.
function countedItems(data) {
    return data.filter((item) => !item.counted_elsewhere);
}

// Invoices from before multi-account support carry no account: they can
// only have come from the default ("main") account.
const REMOVED_ACCOUNT = '__removed__';

function rowAccount(item) {
    return item.account || 'default';
}

function accounts() {
    return summary.accounts || [];
}

function accountName(id) {
    const account = accounts().find((a) => a.id === id);
    return account ? accountLabel(account) : t('account_removed');
}

function accountLabel(account) {
    return account.name || (account.id === 'default' ? t('account_main') : account.id);
}

function matchesAccount(item) {
    if (!filters.account) return true;
    const owner = rowAccount(item);
    if (filters.account === REMOVED_ACCOUNT) return !accounts().some((a) => a.id === owner);
    return owner === filters.account;
}

// Intl formatters are costly to build and the table formats every row,
// so each (kind, language, options) combination is built once.
const formatters = new Map();
function formatter(Kind, locale, options) {
    const key = Kind.name + '|' + locale + '|' + JSON.stringify(options);
    if (!formatters.has(key)) formatters.set(key, new Kind(locale, options));
    return formatters.get(key);
}

function fmtNumber(value, options) {
    return formatter(Intl.NumberFormat, lang, options).format(value || 0);
}

// Numbers and month labels follow the UI language (de: 1.234,56)
function fmtMoney(value) {
    return fmtNumber(value, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

// A subscription whose PDF no amount could be read from: not a free one.
function amountUnknown(item) {
    return item.type === 'subscription' && !item.total_cost && !item.currency;
}

function fmtCost(item) {
    return amountUnknown(item) ? t('amount_unknown') : fmtMoney(item.total_cost) + ' ' + (item.currency || '');
}

// Where an invoice stands with the email export; '' when it plays no role.
function emailStatus(item) {
    if (item.email_sent) return 'sent';
    if (isInternal(item) || item.pdf_missing) return '';
    if (item.email_skipped) return 'skipped';
    return summary.email_export_enabled ? 'waiting' : '';
}

// A charging session Tesla has no invoice for, or only the car knows about
// because someone else pays: [label, explanation]. The PDF of every other one
// should be there.
function missingPdf(item) {
    if (item.without_invoice === 'car') return [t('no_invoice'), t('reported_by_car')];
    if (!item.without_invoice) return [t('pdf_missing'), t('pdf_missing_hint')];
    return item.total_cost ? [t('no_invoice'), t('no_invoice_hint')] : [t('free_charge'), t('free_charge_hint')];
}

// Per-line effective price per kWh (own currency); null when not applicable.
// Idle and parking fees are left out; invoices saved before those were kept
// apart only know the total.
function pricePerKwh(item) {
    const kwh = item.energy_kwh || 0;
    const cost = item.charging_cost ?? item.total_cost ?? 0;
    // With a credit, the cost is not what this energy costs
    if (item.type !== 'charging' || kwh <= 0 || cost <= 0 || item.credit) return null;
    return item.price_per_kwh || cost / kwh;
}

// All timestamps are shown as "YYYY-MM-DD HH:MM TZ" (24h clock) in
// the browser's time zone. Date-only values stay a plain date — no
// made-up midnight time.
function fmtTimestamp(value) {
    if (!value) return '-';
    const raw = String(value);
    if (!raw.includes('T') && !raw.includes(':')) return raw;
    // Exactly-midnight timestamps are date-only invoices
    // (subscriptions) — don't show a made-up "00:00" time.
    if (/T00:00:00(?:\.0+)?$/.test(raw)) return raw.slice(0, 10);
    const d = new Date(raw);
    if (isNaN(d)) return raw;
    const pad = (n) => String(n).padStart(2, '0');
    let tz = '';
    try {
        tz = formatter(Intl.DateTimeFormat, undefined, { timeZoneName: 'short' })
            .formatToParts(d)
            .find((p) => p.type === 'timeZoneName').value;
    } catch (e) { /* very old browsers: omit the zone */ }
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate())
        + ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes()) + (tz ? ' ' + tz : '');
}

function fmtBytes(n) {
    if (n < 1024) return n + ' B';
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
    return (n / (1024 * 1024)).toFixed(1) + ' MB';
}

// ``anyYear``: ignore the year filter, for comparing years
function filteredData(anyYear = false) {
    const q = filters.search.toLowerCase();
    return allData.filter((item) => {
        if (!anyYear && filters.year && !(item.date || '').startsWith(filters.year)) return false;
        if (!matchesAccount(item)) return false;
        if (filters.vehicle && rowVehicle(item) !== filters.vehicle) return false;
        // "subscription", or one product: "subscription-fsd"
        if (filters.type && ![item.type, item.type + '-' + product(item)].includes(filters.type)) return false;
        if (filters.email && emailStatus(item) !== filters.email) return false;
        if (q) {
            const haystack = [rowLocation(item), item.description, productName(item), rowVehicle(item), item.type,
                item.filename, item.date, isInternal(item) ? t('doc_internal') : '',
                item.without_invoice ? missingPdf(item)[0] : '', item.credit ? t('credit') : ''].join(' ').toLowerCase();
            if (!haystack.includes(q)) return false;
        }
        return true;
    });
}

// Everything that holds dynamic, translated text — called by i18n.js
// after a language switch.
function rerenderAll() {
    populateFilterOptions();
    renderSyncState();
    renderEmailControls();
    renderAccountState();
    renderDownloadsBanner();
    renderBlockedState();
    renderDebugChecks();
    applyFilters();
    if (filesLoaded) loadFiles(true);
}

// Both invoice types switched off is a legal "downloads paused" state;
// warn that syncs only verify the Tesla connection then.
function renderDownloadsBanner() {
    const paused = summary.charging_invoice_enabled === false
        && summary.subscription_invoice_enabled === false;
    document.getElementById('downloads-disabled-banner').hidden = !paused;
}

// ---------- tabs ----------

function filesTabVisible() {
    return !document.getElementById('tab-files').hidden;
}

const TAB_KEY = 'tesla-invoices-tab';

function showTab(id) {
    document.querySelectorAll('.tab-btn').forEach((b) => {
        b.classList.toggle('active', b.dataset.tab === id);
        b.setAttribute('aria-selected', b.dataset.tab === id);
        document.getElementById(b.dataset.tab).hidden = b.dataset.tab !== id;
    });
    // One set of filters for the charts and the list, so they always agree
    document.getElementById('filter-bar').hidden = !['tab-dashboard', 'tab-invoices'].includes(id);
    try { localStorage.setItem(TAB_KEY, id); } catch (e) { /* not remembered */ }
    if (id === 'tab-files' && !filesLoaded) {
        filesLoaded = true;
        loadFiles();
    }
}

document.querySelectorAll('.tab-btn').forEach((btn) => btn.addEventListener('click', () => showTab(btn.dataset.tab)));

// From a chart to the invoices behind it
function showInvoicesMatching(text) {
    document.getElementById('filter-search').value = filters.search = text;
    filtersChanged();
    showTab('tab-invoices');
    scrollTo(0, 0);
}

// ---------- summary cards ----------

// The invoices' costs per currency, never converted into each other. The
// preferred currency comes first if it occurs, then the largest.
function costsByCurrency(data) {
    const costs = new Map();
    for (const item of countedItems(data)) {
        if (item.total_cost) costs.set(item.currency || '', (costs.get(item.currency || '') || 0) + item.total_cost);
    }
    const preferred = (c) => (c === summary.primary_currency ? 1 : 0);
    return [...costs].sort(([a, x], [b, y]) => preferred(b) - preferred(a) || Math.abs(y) - Math.abs(x));
}

const fmtAmount = ([currency, cost]) => (fmtMoney(cost) + ' ' + currency).trim();

// "48.31 EUR + 30.80 CHF"
function costText(data) {
    return costsByCurrency(data).map(fmtAmount).join(' + ') || fmtAmount([summary.primary_currency || '', 0]);
}

// Time instead of energy: sessions Tesla billed by the minute
function minutesOf(data) {
    return countedItems(data).reduce((sum, item) => sum + (item.energy_kwh ? 0 : item.charging_minutes || 0), 0);
}

// "35 min", "3 h 20 min"
function fmtMinutes(minutes) {
    const h = Math.floor(minutes / 60);
    return (h ? h + ' h ' : '') + (minutes % 60) + ' min';
}

// "132 kWh + 1 h 35 min"
function usageText(data) {
    const kwh = energyOf(data), minutes = minutesOf(data);
    return [
        ...(kwh ? [fmtNumber(kwh, { maximumFractionDigits: 0 }) + ' kWh'] : []),
        ...(minutes ? [fmtMinutes(minutes)] : []),
    ].join(' + ');
}

function energyOf(data) {
    return countedItems(data).reduce((sum, item) => sum + (item.type === 'charging' ? item.energy_kwh || 0 : 0), 0);
}

function renderCards(data) {
    const kwh = energyOf(data);
    const vehicles = new Set();
    for (const item of countedItems(data)) {
        vehicles.add(item.vehicle_name || item.vin); // real cars only, not the account fallback
    }

    document.getElementById('stat-count').textContent = data.filter(isInvoice).length;
    document.getElementById('stat-kwh').textContent = fmtNumber(kwh, { maximumFractionDigits: 1 }) + ' kWh';
    const minutes = minutesOf(data);
    document.getElementById('stat-kwh-note').textContent = minutes ? t('minutes_note', { time: fmtMinutes(minutes) }) : '';

    const amount = fmtAmount;
    const [main, ...others] = costsByCurrency(data);
    const total = amount(main || [summary.primary_currency || '', 0]);
    const note = others.length ? t('cost_note', { amounts: others.map(amount).join(', ') }) : '';
    document.getElementById('stat-cost').textContent = total;
    document.getElementById('stat-cost-note').textContent = note;
    // The same figures as one line above the list
    document.getElementById('list-summary').textContent = [
        countText(data),
        usageText(data) || '0 kWh',
        (total + ' ' + note).trim(),
    ].join(' · ');

    document.getElementById('stat-vehicles').textContent = [...vehicles].filter(Boolean).length;
}

// ---------- table ----------

const sortAccessors = {
    date: (i) => i.date || '',
    vehicle: (i) => rowVehicle(i).toLowerCase(),
    type: (i) => i.type || '',
    location: (i) => rowLocation(i).toLowerCase(),
    energy: (i) => i.energy_kwh || 0,
    cost: (i) => i.total_cost || 0,
    perkwh: (i) => pricePerKwh(i) || 0,
};

// ``label`` names the value on small screens, where a row becomes a card
function cell(text, className, label) {
    const td = document.createElement('td');
    if (className) td.className = className;
    if (label) td.dataset.label = label;
    td.textContent = text;
    return td;
}

const ICONS = {
    trash: 'M2.5 4.5h11 M6 4.5v-2h4v2 M4 4.5l.7 9h6.6l.7-9 M6.7 7v4 M9.3 7v4',
    download: 'M8 2v8 M4.5 7 8 10.5 11.5 7 M2.5 13.5h11',
    email: 'M1.5 3.5h13v9h-13z M1.5 4 8 9l6.5-5',
};

// Row actions as icons keep all columns visible; the label stays available
// as a tooltip and to screen readers.
function iconAction(tag, icon, label) {
    const el = document.createElement(tag);
    el.className = 'action icon';
    el.title = label;
    el.setAttribute('aria-label', label);
    if (tag === 'button') el.type = 'button';
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 16 16');
    svg.setAttribute('aria-hidden', 'true');
    const path = document.createElementNS(ns, 'path');
    path.setAttribute('d', ICONS[icon]);
    svg.appendChild(path);
    el.appendChild(svg);
    return el;
}

function badge(className, text, title) {
    const span = document.createElement('span');
    span.className = 'badge ' + className;
    span.textContent = text;
    if (title) span.title = title;
    return span;
}

const COLUMNS = 9;

function messageRow(text, isError) {
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = COLUMNS;
    td.className = 'center' + (isError ? ' error' : '');
    td.textContent = text;
    tr.appendChild(td);
    return tr;
}

function sortedData(data) {
    const accessor = sortAccessors[sort.key] || sortAccessors.date;
    return [...data].sort((a, b) => {
        const va = accessor(a), vb = accessor(b);
        return (va < vb ? -1 : va > vb ? 1 : 0) * sort.dir;
    });
}

// ---------- selection ----------

const selectable = (item) => !!item.filename && !item.pdf_missing;

function checkbox(label, checked, onChange) {
    const input = document.createElement('input');
    input.type = 'checkbox';
    input.checked = checked;
    input.setAttribute('aria-label', label);
    input.addEventListener('click', onChange);
    return input;
}

// Ticked when all of ``items`` are, dashed when only some are
function groupCheckbox(label, items) {
    const names = items.filter(selectable).map((item) => item.filename);
    const count = names.filter((name) => selected.has(name)).length;
    const input = checkbox(label, count > 0 && count === names.length, () => {
        const add = count < names.length;
        names.forEach((name) => (add ? selected.add(name) : selected.delete(name)));
        renderTable(filteredData());
    });
    input.indeterminate = count > 0 && count < names.length;
    input.disabled = !names.length;
    return input;
}

function tick(filename, extend) {
    const names = sortedData(filteredData()).filter(selectable).map((item) => item.filename);
    const on = !selected.has(filename);
    const from = extend ? names.indexOf(lastTicked) : -1;
    const to = names.indexOf(filename);
    const range = from < 0 ? [filename] : names.slice(Math.min(from, to), Math.max(from, to) + 1);
    range.forEach((name) => (on ? selected.add(name) : selected.delete(name)));
    lastTicked = filename;
    renderTable(filteredData());
}

function selectedItems() {
    return filteredData().filter((item) => selected.has(item.filename));
}

function renderSelection(data) {
    // What the filters hide is not selected any more: nothing invisible may
    // end up in an email
    const shown = new Set(data.filter(selectable).map((item) => item.filename));
    for (const name of selected) if (!shown.has(name)) selected.delete(name);
    const items = data.filter((item) => selected.has(item.filename));
    document.getElementById('selection-bar').hidden = !items.length;
    document.getElementById('selection-text').textContent = items.length
        ? t('selection_count', { n: items.length }) + ' · ' + costText(items) : '';
    document.getElementById('selection-email').hidden = !summary.email_configured;
    document.getElementById('select-all').replaceChildren(groupCheckbox(t('select_all'), data));
}

document.getElementById('selection-clear').addEventListener('click', () => {
    selected.clear();
    renderTable(filteredData());
});
document.getElementById('selection-csv').addEventListener('click', (e) =>
    downloadExport('csv', '?style=' + csvStyle(), e.currentTarget, selectedItems()));
document.getElementById('selection-zip').addEventListener('click', (e) =>
    downloadExport('zip', '', e.currentTarget, selectedItems()));
document.getElementById('selection-email').addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    const filenames = selectedItems().map((item) => item.filename);
    const result = await showDialog({
        title: t('dlg_email_title'),
        message: t('dlg_email_selection', { n: filenames.length }),
        okLabel: t('btn_send'),
        input: { type: 'email', value: recipientFor(selectedItems()), placeholder: 'recipient@example.com' },
        validate: validEmail,
    });
    if (result === null) return; // cancelled
    btn.disabled = true;
    btn.textContent = t('sending');
    try {
        const response = await apiFetch(API_EMAIL + 'selection', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ to: result.value, filenames }),
        });
        const body = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(body.detail || ('HTTP ' + response.status));
        selected.clear();
        await showDialog({
            title: t('dlg_email_title'), message: t('sent_summary', { n: body.sent, m: body.emails }), hideCancel: true,
        });
    } catch (error) {
        console.error('Failed to send the selection:', error);
        await showError(t('send_failed', { error: error.message }));
    } finally {
        btn.disabled = false;
        btn.textContent = t('action_email');
        await loadData();
        renderTable(filteredData());
    }
});

// The heading of a month in the list, with its totals
function monthRow(key, items) {
    const tr = document.createElement('tr');
    tr.className = 'group';
    const [year, month] = key.split('-');
    const name = key ? monthName(month - 1, 'long') + ' ' + year : t('unknown');
    const tick = cell('', 'tick');
    tick.appendChild(groupCheckbox(t('select_month', { month: name }), items));
    const th = document.createElement('th');
    th.scope = 'rowgroup';
    th.colSpan = COLUMNS - 1;
    const line = document.createElement('div');
    const title = document.createElement('span');
    title.textContent = name;
    const totals = document.createElement('span');
    totals.className = 'group-totals';
    const usage = usageText(items);
    totals.textContent = [
        countText(items),
        ...(usage ? [usage] : []),
        costText(items),
    ].join(' · ');
    line.append(title, totals);
    th.appendChild(line);
    tr.append(tick, th);
    return tr;
}

function renderTable(data) {
    const tbody = document.getElementById('invoice-table-body');
    const wrap = document.getElementById('invoice-table-wrap');
    const scrolled = wrap.scrollTop; // kept when the list is refreshed
    requestAnimationFrame(() => { wrap.scrollTop = scrolled; });
    tbody.replaceChildren();
    renderSelection(data);
    const more = document.getElementById('show-more-btn');
    more.hidden = data.length <= visibleRows;
    more.textContent = t('show_more', { n: Math.min(ROWS_STEP, data.length - visibleRows), total: data.length });
    if (data.length === 0) {
        tbody.appendChild(messageRow(allData.length === 0
            ? (summary.token_configured === false ? t('no_token') : t('no_invoices'))
            : t('no_match')));
        return;
    }

    const sorted = sortedData(data);
    const severalProducts = products().length > 0;

    document.querySelectorAll('th.sortable').forEach((th) => {
        const active = th.dataset.sort === sort.key;
        th.querySelector('.arrow').textContent = active ? (sort.dir > 0 ? '▲' : '▼') : '';
        if (active) th.setAttribute('aria-sort', sort.dir > 0 ? 'ascending' : 'descending');
        else th.removeAttribute('aria-sort');
    });
    document.getElementById('mobile-sort').value = sort.key + ':' + sort.dir;

    // By month only in date order: in any other the months would be scattered
    const months = new Map();
    if (sort.key === 'date') {
        for (const item of sorted) {
            const key = monthKey(item.date);
            if (!months.has(key)) months.set(key, []);
            months.get(key).push(item);
        }
    }
    let month = null;

    for (const item of sorted.slice(0, visibleRows)) {
        if (months.size && monthKey(item.date) !== month) {
            month = monthKey(item.date);
            tbody.appendChild(monthRow(month, months.get(month)));
        }
        const tr = document.createElement('tr');
        const isCharging = item.type === 'charging';
        const name = fmtTimestamp(item.date).slice(0, 16);
        tr.className = 'invoice' + (selected.has(item.filename) ? ' selected' : '');

        const tickTd = cell('', 'tick');
        if (selectable(item)) {
            tickTd.appendChild(checkbox(t('select_invoice', { date: name }), selected.has(item.filename),
                (e) => tick(item.filename, e.shiftKey)));
        }
        tr.appendChild(tickTd);
        // The whole row opens the details, except where it holds a control
        tr.addEventListener('click', (e) => {
            if (!e.target.closest('button, a, input, .tick') && !String(getSelection())) openInvoice(item);
        });

        // The zone is in the tooltip: in every row it only takes up space
        const dateTd = cell('', 'date');
        dateTd.title = fmtTimestamp(item.date);
        const open = document.createElement('button');
        open.type = 'button';
        open.className = 'link';
        open.textContent = name;
        open.setAttribute('aria-label', t('open_details', { date: name }));
        open.addEventListener('click', () => openInvoice(item));
        dateTd.appendChild(open);
        tr.appendChild(dateTd);
        tr.appendChild(cell(rowVehicle(item) || t('unknown'), 'vehicle'));

        const typeTd = cell('', 'type');
        const typeText = (severalProducts && productName(item)) || (item.type ? t('type_' + item.type) : '-');
        typeTd.append(badge(isCharging ? 'charging' : 'subscription', typeText, productName(item)));
        if (isInternal(item)) typeTd.append(' ', badge('internal', t('doc_internal')));
        if (item.credit) typeTd.append(' ', badge('internal', t('credit'), t('credit_used', { credit: item.credit })));
        const mailed = summary.email_configured ? emailStatus(item) : '';
        if (mailed) {
            const mark = { sent: '✉ ✓', skipped: '✉ –', waiting: '✉ …' }[mailed];
            const el = badge('mail ' + mailed, mark, t('email_status_' + mailed));
            el.setAttribute('role', 'img');
            el.setAttribute('aria-label', t('email_status_' + mailed));
            typeTd.append(' ', el);
        }
        tr.appendChild(typeTd);

        const loc = rowLocation(item) || '-';
        const locTd = cell(loc, 'loc' + (loc === '-' ? ' empty' : ''));
        locTd.title = loc; // full text on hover, since the cell truncates
        tr.appendChild(locTd);

        const rate = pricePerKwh(item);
        const byTime = isCharging && !item.energy_kwh && item.charging_minutes;
        const kwh = isCharging && item.energy_kwh ? (item.energy_estimated ? '≈ ' : '') + fmtMoney(item.energy_kwh)
            : byTime ? fmtMinutes(item.charging_minutes) : '-';
        const energyTd = cell(kwh, 'num' + (kwh === '-' ? ' empty' : byTime ? ' by-time' : ''), t('th_energy'));
        if (byTime) energyTd.title = t('billed_by_time');
        if (item.energy_estimated) energyTd.title = t('energy_estimated');
        tr.appendChild(energyTd);
        tr.appendChild(cell(fmtCost(item), 'num cost', t('th_cost')));
        tr.appendChild(cell(rate !== null ? fmtMoney(rate) + ' ' + (item.currency || '') : '-',
            'num' + (rate === null ? ' empty' : ''), t('th_perkwh')));

        if (item.counted_elsewhere) {
            tr.querySelectorAll('td.num').forEach((td) => {
                td.classList.add('counted-elsewhere');
                td.title = t('counted_elsewhere');
            });
        }

        const actionTd = cell('', 'num actions');
        const actions = document.createElement('div');
        actions.className = 'row-actions';
        if (item.pdf_missing) {
            actions.appendChild(badge('internal', ...missingPdf(item)));
        } else if (item.filename && item.filename.toLowerCase().endsWith('.pdf')) {
            const dl = iconAction('a', 'download', t('action_download'));
            dl.href = API_DOWNLOAD + encodeURIComponent(item.filename);
            actions.appendChild(dl);

            if (summary.email_configured) {
                const busy = sending.has(item.filename);
                const mail = iconAction('button', 'email',
                    busy ? t('sending') : item.email_sent ? t('action_resend') : t('action_email'));
                mail.disabled = busy;
                mail.addEventListener('click', () => emailInvoice(item.filename));
                actions.appendChild(mail);
            }
        }
        if (!actions.childElementCount) actions.textContent = '-';
        actionTd.appendChild(actions);
        tr.appendChild(actionTd);
        tbody.appendChild(tr);
    }
}

function showMoreRows() {
    visibleRows += ROWS_STEP;
    renderTable(filteredData());
}

document.getElementById('show-more-btn').addEventListener('click', showMoreRows);
// Where the list scrolls by itself (large screens), more rows follow before
// its end is reached
document.getElementById('invoice-table-wrap').addEventListener('scroll', (e) => {
    const { scrollTop, scrollHeight, clientHeight } = e.target;
    const own = scrollHeight > clientHeight + 1;
    if (own && scrollTop + clientHeight > scrollHeight - 400 && !document.getElementById('show-more-btn').hidden) {
        showMoreRows();
    }
});

// ---------- in-app PDF viewer ----------

let closePdfModal = null;
let openItem = null; // the invoice whose details are open, if any

function loadPdf(filename) {
    // Same-origin ingress URL in an iframe keeps the HA session, so the
    // mobile app does not bounce out to an external browser / re-login.
    // Replaced rather than navigated: "back" must not step through PDFs.
    const old = document.getElementById('pdf-modal-frame');
    const frame = old.cloneNode();
    frame.removeAttribute('style');
    pdfPageWidth = 0;
    const url = filename && API_DOWNLOAD + encodeURIComponent(filename) + '?inline=true';
    if (!filename || !scalesPdf) {
        frame.src = url || 'about:blank';
    } else {
        frame.removeAttribute('src');
        fetchPreview(filename).then(({ page_width: width }) => {
            if (!frame.isConnected) return; // another invoice was opened meanwhile
            pdfPageWidth = width || 0;
            fitPdf();
            frame.src = url;
        });
    }
    old.replaceWith(frame);
}

// Safari's engine on iOS and in the Home Assistant apps (iPhone, iPad, Mac)
// shows a PDF in a frame at its real size, in the top left corner, instead of
// fitting it to the width. There, the frame gets the width of the page and is
// enlarged as a whole. On a Mac's Safari, which fits it itself, that changes
// nothing; it cannot be told apart from the app.
const scalesPdf = /AppleWebKit/.test(navigator.userAgent) && !/Chrome|Chromium|Android/.test(navigator.userAgent);
let pdfPageWidth = 0;

function fitPdf() {
    const frame = document.getElementById('pdf-modal-frame');
    const { clientWidth: width, clientHeight: height } = document.getElementById('pdf-pane');
    if (!pdfPageWidth || !width) return;
    const scale = width / pdfPageWidth;
    frame.style.width = pdfPageWidth + 'px';
    frame.style.height = height / scale + 'px';
    frame.style.transform = 'scale(' + scale + ')';
}
new ResizeObserver(fitPdf).observe(document.getElementById('pdf-pane'));

async function fetchPreview(filename) {
    try {
        const response = await fetch(API_FILES + '/' + encodeURIComponent(filename) + '/preview');
        return response.ok ? await response.json() : {};
    } catch (error) {
        console.error('Failed to load the preview:', error);
        return {};
    }
}

function showModal() {
    if (closePdfModal) return;
    closePdfModal = openModal(document.getElementById('pdf-modal'), closePdf);
    document.body.classList.add('no-scroll');
}

// Only the PDF (Files tab)
function openPdf(filename) {
    openItem = null;
    const modal = document.getElementById('pdf-modal');
    modal.classList.remove('with-details', 'pdf-only', 'text-only', 'no-pdf');
    document.getElementById('pdf-modal-title').textContent = filename;
    document.getElementById('pdf-modal-dl').href = API_DOWNLOAD + encodeURIComponent(filename);
    document.getElementById('pdf-modal-dl').hidden = false;
    loadPdf(filename);
    showModal();
}

function closePdf() {
    if (!closePdfModal) return;
    closePdfModal();
    closePdfModal = openItem = null;
    loadPdf(''); // stop loading / free memory
    document.body.classList.remove('no-scroll');
}

document.getElementById('pdf-modal-close').addEventListener('click', closePdf);

// ---------- invoice details ----------

const wideScreen = window.matchMedia('(min-width: 48.01rem)');

function openInvoice(item) {
    openItem = item;
    const modal = document.getElementById('pdf-modal');
    modal.classList.add('with-details');
    modal.classList.remove('pdf-only', 'text-only');
    modal.classList.toggle('no-pdf', !!item.without_invoice);
    document.getElementById('pdf-modal-title').textContent = rowLocation(item) || t('type_' + item.type);
    const dl = document.getElementById('pdf-modal-dl');
    dl.hidden = !!item.pdf_missing;
    dl.href = API_DOWNLOAD + encodeURIComponent(item.filename);
    document.getElementById('details-email').hidden = !summary.email_configured || !!item.pdf_missing;
    // On a phone the details fill the screen; the PDF loads when asked for
    document.getElementById('details-pdf').hidden = !!item.pdf_missing;
    loadPdf(wideScreen.matches && !item.pdf_missing ? item.filename : '');

    const all = sortedData(filteredData());
    const at = all.findIndex((other) => other.filename === item.filename);
    for (const [id, neighbour] of [['details-prev', all[at - 1]], ['details-next', all[at + 1]]]) {
        const btn = document.getElementById(id);
        btn.disabled = at < 0 || !neighbour;
        btn.onclick = () => openInvoice(neighbour);
    }
    renderDetails(item, null);
    showModal();
    fetch('api/invoices/' + encodeURIComponent(item.filename) + '/fees')
        .then((response) => (response.ok ? response.json() : { fees: [] }))
        .then(({ fees }) => { if (openItem === item) renderDetails(item, fees); })
        .catch((error) => console.error('Failed to load the fees:', error));
}

function renderDetails(item, fees) {
    const list = document.createElement('dl');
    const add = (label, value) => {
        if (!value) return;
        const dt = document.createElement('dt'), dd = document.createElement('dd');
        dt.textContent = label;
        dd.textContent = value;
        list.append(dt, dd);
    };
    const currency = item.currency || '';
    const rate = pricePerKwh(item);
    add(t('th_date'), fmtTimestamp(item.date));
    add(t('th_type'), [t('type_' + item.type), productName(item), isInternal(item) ? t('doc_internal') : '']
        .filter(Boolean).join(' · '));
    add(t('th_vehicle'), item.vehicle_name || (item.non_tesla ? t('non_tesla') : ''));
    add('VIN', item.vin);
    if (accounts().length > 1) add(t('account_title'), accountName(rowAccount(item)));
    add(t('th_location'), [rowLocation(item), item.site_name ? item.country : ''].filter(Boolean).join(' · '));
    if (item.type === 'charging' && item.energy_kwh) {
        add(t('details_energy'), (item.energy_estimated ? '≈ ' : '') + fmtMoney(item.energy_kwh) + ' kWh');
    }
    if (item.charging_minutes) add(t('details_duration'), fmtMinutes(item.charging_minutes));
    if (rate !== null) add(t('th_perkwh'), fmtMoney(rate) + ' ' + currency);
    add(t('credit'), item.credit);
    add(t('th_cost'), fmtCost(item));

    const parts = [list];
    const section = (title, rows) => {
        const h = document.createElement('h4');
        h.textContent = title;
        const table = document.createElement('table');
        table.className = 'mini-table';
        for (const values of rows) {
            const tr = table.insertRow();
            values.forEach((value, i) => tr.appendChild(cell(value, i ? 'num' : '')));
        }
        parts.push(h, table);
    };
    if (fees && fees.length) {
        section(t('details_fees'), fees.map((fee) => {
            const key = 'fee_' + fee.type.toLowerCase();
            const unit = fee.unit.toLowerCase() === 'kwh' ? 'kWh' : fee.unit;
            const quantity = fee.quantity ? fmtNumber(fee.quantity, { maximumFractionDigits: 2 }) + ' ' + unit : '';
            return [t(key) === key ? fee.type : t(key),
                fee.quantity && fee.rate ? quantity + ' × ' + fmtNumber(fee.rate, { maximumFractionDigits: 3 }) : quantity,
                fmtMoney(fee.total) + ' ' + (fee.currency || currency)];
        }));
    }
    const status = emailStatus(item);
    const sentTo = item.email_recipients || [];
    if (sentTo.length) {
        section(t('details_emailed'), sentTo.map((mail) =>
            [mail.to, fmtTimestamp(new Date(mail.at * 1000).toISOString()).slice(0, 16)]));
    } else if (item.email_sent) {
        // Sent by a version that did not note the recipient
        section(t('details_emailed'), [[t('recipient_unknown'), fmtTimestamp(new Date(item.email_sent * 1000).toISOString()).slice(0, 16)]]);
    }
    const notes = [
        ...(item.charging_minutes && !item.energy_kwh ? [t('billed_by_time')] : []),
        ...(item.counted_elsewhere ? [t('counted_elsewhere')] : []),
        ...(item.pdf_missing ? [missingPdf(item).join(': ')] : []),
        ...(item.energy_estimated ? [t('energy_estimated')] : []),
        ...(status === 'skipped' || status === 'waiting' ? [t(sentTo.length ? 'details_backlog' : 'email_status_' + status)] : []),
        ...(item.without_invoice ? [] : [item.filename]),
    ];
    for (const text of notes) {
        const p = document.createElement('p');
        p.className = 'chart-note';
        p.textContent = text;
        parts.push(p);
    }
    document.getElementById('details-body').replaceChildren(...parts);
}

document.getElementById('details-email').addEventListener('click', async () => {
    const { filename } = openItem;
    await emailInvoice(filename);
    const updated = allData.find((item) => item.filename === filename);
    if (openItem && openItem.filename === filename && updated) openInvoice(updated);
});
document.getElementById('details-pdf').addEventListener('click', () => {
    document.getElementById('pdf-modal').classList.add('pdf-only');
    loadPdf(openItem.filename);
});
document.getElementById('pdf-modal').addEventListener('keydown', (e) => {
    const btn = { ArrowLeft: 'details-prev', ArrowRight: 'details-next' }[e.key];
    if (btn && openItem && e.target.tagName !== 'INPUT') document.getElementById(btn).click();
});

async function emailInvoice(filename) {
    // Recipient is editable per send; config's email.to is the default
    const result = await showDialog({
        title: t('dlg_email_title'),
        message: t('dlg_email_msg', { file: filename }),
        okLabel: t('btn_send'),
        input: { type: 'email', value: recipientFor(allData.filter((item) => item.filename === filename)), placeholder: 'recipient@example.com' },
        validate: validEmail,
    });
    if (result === null) return; // cancelled
    sending.add(filename);
    renderTable(filteredData());
    try {
        // Recipient in the body, not the query string (proxy logs)
        const response = await apiFetch(API_EMAIL + encodeURIComponent(filename), {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ to: result.value }),
        });
        const body = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(body.detail || ('HTTP ' + response.status));
    } catch (error) {
        console.error('Failed to send email:', error);
        await showError(t('send_failed', { error: error.message }));
    } finally {
        sending.delete(filename);
        await loadData();
        renderTable(filteredData());
    }
}

// ---------- Tesla account login ----------

// Reflect the connection state in the setup banner and the
// Maintenance "Tesla account" section.
function renderAccountState() {
    const connected = !!summary.token_configured;
    const banner = document.getElementById('setup-banner');
    // The banner only nudges first-time users; once connected it is gone
    banner.hidden = connected;

    const list = document.getElementById('account-list');
    const statusEl = document.getElementById('connect-status');
    list.replaceChildren(...(accounts().length ? accounts() : [{ id: 'default', name: '' }]).map((account) => {
        const li = document.createElement('li');
        const name = document.createElement('span');
        name.className = 'account-name';
        name.textContent = accountLabel(account);
        const state = document.createElement('span');
        const failed = account.last_result && account.last_result !== 'ok';
        state.className = 'account-state ' + (account.connected && !failed ? 'connected' : 'disconnected');
        state.textContent = !account.connected ? t('account_disconnected')
            : failed ? t('account_sync_failed', { error: account.last_result }) : t('account_connected');
        li.append(name, state);
        if (account.email_to) {
            const recipient = document.createElement('span');
            recipient.className = 'account-recipient';
            recipient.textContent = t('account_emails_to', { to: account.email_to });
            li.append(recipient);
        }

        const button = (label, onClick) => {
            const b = document.createElement('button');
            b.type = 'button';
            b.className = 'btn';
            b.textContent = label;
            b.addEventListener('click', onClick);
            li.appendChild(b);
        };
        button(account.connected ? t('account_reconnect') : t('account_connect'),
            () => startAuth(statusEl, { account: account.id }));
        button(t('account_rename'), () => renameAccount(account));
        if (summary.email_configured) button(t('account_recipient'), () => changeRecipient(account));
        if (account.id !== 'default') button(t('account_remove'), () => removeAccount(account));
        return li;
    }));
}

async function renameAccount(account) {
    const result = await showDialog({
        title: t('account_rename'),
        message: t('account_name_label'),
        input: { value: account.name, placeholder: t('account_name_placeholder') },
        validate: (v) => (v || account.id === 'default' ? '' : t('account_name_required')),
    });
    if (result) await changeAccount(account, { name: result.value });
}

async function changeRecipient(account) {
    const result = await showDialog({
        title: t('account_recipient'),
        message: t('account_recipient_text', { name: accountLabel(account), to: summary.email_default_to || '–' }),
        input: { value: account.email_to || '', placeholder: 'recipient@example.com' },
        validate: (v) => (v ? validEmail(v) : ''),
    });
    if (result) await changeAccount(account, { email_to: result.value });
}

async function changeAccount(account, changes) {
    const response = await apiFetch('api/accounts/' + encodeURIComponent(account.id), {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(changes),
    });
    if (!response.ok) {
        const body = await response.json().catch(() => ({}));
        await showError(body.detail || ('HTTP ' + response.status));
    }
    loadData();
}

async function removeAccount(account) {
    const ok = await showDialog({
        title: t('account_remove'),
        message: t('account_remove_confirm', { name: accountLabel(account) }),
        okLabel: t('account_remove'),
        danger: true,
    });
    if (!ok) return;
    const response = await apiFetch('api/accounts/' + encodeURIComponent(account.id), { method: 'DELETE' });
    if (!response.ok) {
        const body = await response.json().catch(() => ({}));
        await showError(body.detail || ('HTTP ' + response.status));
    }
    loadData();
}

// Two ways in: the guided browser sign-in (default), or pasting a refresh
// token from a third-party tool when the browser flow is not workable.
let authMethod = 'browser';
// Computer browsers hide the tesla:// address the browser sign-in ends on, so
// the token is the easier way there.
const isComputer = window.matchMedia('(hover: hover) and (pointer: fine)').matches;

function setAuthMethod(method) {
    authMethod = method;
    document.getElementById('auth-browser-pane').hidden = method !== 'browser';
    document.getElementById('auth-token-pane').hidden = method !== 'token';
    document.querySelectorAll('[data-auth-method]').forEach((btn) => {
        btn.classList.toggle('active', btn.dataset.authMethod === method);
    });
    document.getElementById('auth-error').hidden = true;
}

document.querySelectorAll('[data-auth-method]').forEach((btn) => {
    btn.addEventListener('click', () => setAuthMethod(btn.dataset.authMethod));
});

// target: { account: id } reconnects that account, { add: true } adds a
// new one (named in the dialog), null is the default account.
async function startAuth(statusEl, target) {
    if (statusEl) statusEl.textContent = '';
    const adding = !!(target && target.add);
    const nameRow = document.getElementById('auth-name-row');
    const nameInput = document.getElementById('auth-name');
    nameRow.hidden = !adding;
    nameInput.value = '';

    const modal = document.getElementById('auth-modal');
    const input = document.getElementById('auth-input');
    const tokenInput = document.getElementById('auth-token-input');
    const errorEl = document.getElementById('auth-error');
    const completeBtn = document.getElementById('auth-complete');
    const openBtn = document.getElementById('auth-open-btn');

    input.value = '';
    tokenInput.value = '';
    errorEl.hidden = true;
    openBtn.removeAttribute('href');
    setAuthMethod(isComputer ? 'token' : 'browser');

    const closeModal = openModal(modal, close);
    completeBtn.addEventListener('click', onComplete);
    document.getElementById('auth-cancel').addEventListener('click', close);
    (adding ? nameInput : isComputer ? tokenInput : openBtn).focus();

    // Fetch the login URL in the background; the token pane works without it.
    try {
        const response = await apiFetch(API_AUTH_START, { method: 'POST' });
        if (!response.ok) throw new Error('HTTP ' + response.status);
        openBtn.href = (await response.json()).url;
    } catch (error) {
        console.error('Failed to start login:', error);
        errorEl.textContent = t('auth_failed', { error: error.message });
        errorEl.hidden = false;
    }

    function close() {
        completeBtn.removeEventListener('click', onComplete);
        document.getElementById('auth-cancel').removeEventListener('click', close);
        closeModal();
    }

    async function onComplete() {
        const isToken = authMethod === 'token';
        const value = (isToken ? tokenInput : input).value.trim();
        const name = nameInput.value.trim();
        if (adding && !name) {
            errorEl.textContent = t('account_name_required');
            errorEl.hidden = false;
            return;
        }
        const targetFields = adding ? { name } : (target && target.account ? { account: target.account } : {});
        if (!value) {
            errorEl.textContent = t(isToken ? 'auth_token_empty' : 'auth_no_code');
            errorEl.hidden = false;
            return;
        }
        completeBtn.disabled = true;
        completeBtn.textContent = t('auth_connecting');
        errorEl.hidden = true;
        try {
            const response = await apiFetch(isToken ? API_AUTH_TOKEN : API_AUTH_COMPLETE, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    ...targetFields,
                    ...(isToken ? { refresh_token: value } : { callback_url: value }),
                }),
            });
            const body = await response.json().catch(() => ({}));
            if (!response.ok) throw new Error(body.detail || ('HTTP ' + response.status));
            close();
            if (statusEl) statusEl.textContent = t('auth_success');
            loadData(); // token_configured flips, a first sync is starting
            watchSync();
        } catch (error) {
            console.error('Failed to complete login:', error);
            errorEl.textContent = t('auth_failed', { error: error.message });
            errorEl.hidden = false;
        } finally {
            completeBtn.disabled = false;
            completeBtn.textContent = t('btn_auth_complete');
        }
    }
}

document.getElementById('setup-connect-btn').addEventListener('click', () => startAuth(null, null));
document.getElementById('add-account-btn').addEventListener('click', () =>
    startAuth(document.getElementById('connect-status'), { add: true }));

// ---------- filters ----------

function populateFilterOptions() {
    const years = [...new Set(allData.map((i) => (i.date || '').slice(0, 4)).filter(Boolean))].sort().reverse();
    // Only worth showing once there is more than one account to tell apart.
    const accountSel = document.getElementById('filter-account');
    const currentAccount = accountSel.value;
    accountSel.replaceChildren(new Option(t('all_accounts'), ''));
    accounts().forEach((a) => accountSel.appendChild(new Option(accountLabel(a), a.id)));
    if (allData.some((i) => !accounts().some((a) => a.id === rowAccount(i)))) {
        accountSel.appendChild(new Option(t('account_removed'), REMOVED_ACCOUNT));
    }
    accountSel.hidden = accountSel.options.length <= 2;
    accountSel.value = [...accountSel.options].some((o) => o.value === currentAccount) ? currentAccount : '';
    filters.account = accountSel.hidden ? '' : accountSel.value;

    // The vehicle list follows the account filter: one account's cars only.
    const vehicles = [...new Set(allData.filter(matchesAccount).map(rowVehicle).filter(Boolean))].sort();

    const yearSel = document.getElementById('filter-year');
    const current = yearSel.value;
    yearSel.replaceChildren(new Option(t('all_years'), ''));
    years.forEach((y) => yearSel.appendChild(new Option(y, y)));
    if ([...yearSel.options].some((o) => o.value === current)) yearSel.value = current;

    const vehicleSel = document.getElementById('filter-vehicle');
    const currentVehicle = vehicleSel.value;
    vehicleSel.replaceChildren(new Option(t('all_vehicles'), ''));
    vehicles.forEach((v) => vehicleSel.appendChild(new Option(v, v)));
    if ([...vehicleSel.options].some((o) => o.value === currentVehicle)) vehicleSel.value = currentVehicle;

    const typeSel = document.getElementById('filter-type');
    const currentType = typeSel.value;
    typeSel.querySelectorAll('[value^="subscription-"]').forEach((option) => option.remove());
    products().forEach((p) => typeSel.appendChild(new Option('– ' + t('product_' + p), 'subscription-' + p)));
    typeSel.value = [...typeSel.options].some((o) => o.value === currentType) ? currentType : '';

    document.getElementById('filter-email').hidden = !summary.email_configured;
    if (!summary.email_configured) document.getElementById('filter-email').value = '';

    // A choice that no longer exists (renamed car, deleted invoice) falls back
    // to "all" above: filter by what the lists show, not by what they showed.
    filters.year = yearSel.value;
    filters.vehicle = vehicleSel.value;
    filters.type = typeSel.value;
    filters.email = document.getElementById('filter-email').value;
}

function applyFilters() {
    const data = filteredData();
    renderCards(data);
    renderCharts(data, filteredData(true));
    renderTable(data);
}

// The user changed what is shown: start at the top again
function filtersChanged() {
    visibleRows = ROWS_STEP;
    applyFilters();
    requestAnimationFrame(() => { document.getElementById('invoice-table-wrap').scrollTop = 0; });
}

document.querySelectorAll('.search-clear').forEach((btn) => btn.addEventListener('click', () => {
    const input = btn.previousElementSibling;
    input.value = '';
    input.dispatchEvent(new Event('input'));
    input.focus();
}));
document.getElementById('filter-search').addEventListener('input', (e) => {
    filters.search = e.target.value.trim();
    filtersChanged();
});
document.getElementById('filter-account').addEventListener('change', (e) => {
    filters.account = e.target.value;
    populateFilterOptions();
    filtersChanged();
});
for (const name of ['year', 'vehicle', 'type', 'email']) {
    document.getElementById('filter-' + name).addEventListener('change', (e) => {
        filters[name] = e.target.value;
        filtersChanged();
    });
}
document.querySelectorAll('th.sortable').forEach((th) => {
    th.querySelector('button').addEventListener('click', () => {
        if (sort.key === th.dataset.sort) {
            sort.dir = -sort.dir;
        } else {
            sort.key = th.dataset.sort;
            sort.dir = th.dataset.sort === 'date' ? -1 : 1;
        }
        renderTable(filteredData());
    });
});
// Small screens have no column headers to click
document.getElementById('mobile-sort').addEventListener('change', (e) => {
    const [key, dir] = e.target.value.split(':');
    sort.key = key;
    sort.dir = Number(dir);
    renderTable(filteredData());
});

// ---------- sync status ----------

function renderSyncState() {
    const chip = document.getElementById('sync-chip');
    const banner = document.getElementById('sync-banner');

    if (syncState.running) {
        const progress = syncState.progress;
        // The one-time full sync after an update nobody asked for: say what it is
        const upgrade = syncState.last_kind === 'after an update';
        chip.textContent = progress && progress.total
            ? t(upgrade ? 'chip_upgrade' : 'chip_progress', progress) : t('chip_running');
        chip.classList.remove('warn');
    } else if (syncState.last_success) {
        chip.textContent = t('chip_last', { time: fmtTimestamp(syncState.last_success) });
        chip.classList.remove('warn');
    } else {
        chip.textContent = t('chip_none');
        chip.classList.add('warn');
    }
    document.getElementById('sync-now-btn').disabled = !!syncState.running || !summary.token_configured;
    document.getElementById('sync-btn').disabled = !!syncState.running;

    // On a fresh install the sync "fails" only because no account is
    // connected yet — the friendly setup banner already covers that,
    // so don't also raise an alarming red error banner.
    const problems = [];
    if ((syncState.errors || []).length) problems.push(t('banner_failed', { error: syncState.errors.join('; ') }));
    if (syncState.failed_invoices) problems.push(t('banner_failed_invoices', { n: syncState.failed_invoices }));
    if (syncState.failed_emails) problems.push(t('banner_failed_emails', { n: syncState.failed_emails }));
    banner.hidden = !problems.length || summary.token_configured === false;
    document.getElementById('sync-banner-text').textContent = problems.join('\n');
    document.getElementById('sync-banner-reconnect').hidden = !(syncState.needs_login || []).length;

    document.getElementById('info-running').textContent = syncState.running ? t('yes') : t('no');
    document.getElementById('info-last-finished').textContent = fmtTimestamp(syncState.last_finished);
    document.getElementById('info-last-kind').textContent = syncState.last_kind || '-';
    document.getElementById('info-last-result').textContent = syncState.last_result || '-';
    document.getElementById('info-last-success').textContent = fmtTimestamp(syncState.last_success);
}

document.getElementById('sync-banner-reconnect').addEventListener('click', () =>
    startAuth(document.getElementById('connect-status'), { account: syncState.needs_login[0] }));

// While a sync runs, follow its progress closely with the small status
// request, then load the result once.
let watching = false;
async function watchSync() {
    if (watching) return;
    watching = true;
    try {
        do {
            await new Promise((resolve) => setTimeout(resolve, 2000));
            if (document.hidden) continue;
            const response = await fetch(API_SYNC_STATUS);
            if (!response.ok) throw new Error('HTTP ' + response.status);
            syncState = await response.json();
            renderSyncState();
        } while (syncState.running);
    } catch (error) {
        console.error('Failed to follow the sync:', error);
    } finally {
        watching = false;
        loadData();
    }
}

async function startSync(query, status) {
    status.textContent = t('sync_starting');
    try {
        const response = await apiFetch('api/sync?' + query, { method: 'POST' });
        if (response.status !== 409 && !response.ok) throw new Error('HTTP ' + response.status);
        status.textContent = response.status === 409 ? t('sync_already') : t('sync_started');
        syncState.running = true;
        renderSyncState();
        watchSync();
    } catch (error) {
        console.error('Failed to start sync:', error);
        status.textContent = t('sync_failed_start');
        await showError(t('sync_failed_start'));
    }
}

// What a scheduled sync does, right now
document.getElementById('sync-now-btn').addEventListener('click', () =>
    startSync('month=recent', document.getElementById('sync-status')));

// ---------- data loading ----------

let shownData = '';

// ``pending``: an /api/analytics request already under way (startup).
async function loadData(pending) {
    const tbody = document.getElementById('invoice-table-body');
    try {
        const response = await (pending || fetch(API_ANALYTICS));
        if (!response.ok) throw new Error('HTTP ' + response.status);
        const result = await response.json();
        syncState = result.sync || {};
        if (syncState.running) watchSync();
        else document.getElementById('sync-status').textContent = '';

        // The minutely refresh rarely brings anything new. Rebuilding the page
        // anyway would take the keyboard focus and close open lists.
        const fingerprint = JSON.stringify([result.summary, result.data]);
        if (fingerprint === shownData) {
            renderSyncState();
            return;
        }
        shownData = fingerprint;
        summary = result.summary || {};
        allData = result.data || [];

        // Adopt the server's default language (HA language / LANGUAGE
        // env var) unless the user has picked one via the toggle.
        await setServerLanguage(summary.language);

        populateFilterOptions();
        renderSyncState();
        renderEmailControls();
        renderAccountState();
        renderDownloadsBanner();
        renderBlockedState();
        renderDebugChecks();
        document.getElementById('app-version').textContent = summary.version || '';
        applyFilters();
    } catch (error) {
        console.error('Failed to load analytics:', error);
        shownData = '';
        tbody.replaceChildren(messageRow(t('load_failed'), true));
    }
}

// ---------- files tab ----------

// The invoice folder holds up to three files per invoice: the PDF, the data the
// dashboard works with, and what Tesla reported (for bug reports). They are
// shown as one row per invoice.
const FILE_KINDS = ['pdf', 'json', 'raw'];
let storedFiles = [];
let shownFiles = '';
let visibleFiles = 100;

function groupFiles(files) {
    const groups = new Map();
    for (const file of files) {
        const known = FILE_KINDS.includes(file.type);
        const stem = known ? file.name.replace(/\.raw\.json$|\.[^.]+$/, '') : file.name;
        const group = groups.get(stem) || { stem, size: 0, date: '', files: {} };
        group.files[known ? file.type : 'other'] = file;
        group.size += file.size;
        group.date = file.date || group.date || file.modified;
        groups.set(stem, group);
    }
    const invoices = new Map(allData.map((item) => [(item.filename || '').replace(/\.[^.]+$/, ''), item]));
    for (const group of groups.values()) {
        const item = invoices.get(group.stem);
        const type = item ? item.type : (/^tesla_(charging|subscription)_/.exec(group.stem) || [])[1];
        group.title = (item && rowLocation(item)) || (type ? t('type_' + type) : t('files_other'));
        group.item = item;
        group.status = group.files.other ? 'other' : item && item.without_invoice ? 'complete' : !group.files.pdf ? 'no-pdf' : !group.files.json ? 'no-data' : 'complete';
    }
    return [...groups.values()].sort((a, b) => (a.date < b.date ? 1 : a.date > b.date ? -1 : 0));
}

async function loadFiles(force) {
    const status = document.getElementById('files-status');
    try {
        const response = await fetch(API_FILES);
        if (!response.ok) throw new Error('HTTP ' + response.status);
        const text = await response.text();
        if (text === shownFiles && force !== true) return; // keep the focus and open menus
        shownFiles = text;
        const result = JSON.parse(text);
        storedFiles = result.files || [];
        document.getElementById('files-path').textContent = result.path || '';
        renderFiles();
    } catch (error) {
        console.error('Failed to load files:', error);
        shownFiles = '';
        status.textContent = t('files_load_failed');
        document.getElementById('files-table-body').replaceChildren();
    }
}

function renderFiles() {
    const groups = groupFiles(storedFiles);
    const q = document.getElementById('files-search').value.trim().toLowerCase();
    const wanted = document.getElementById('files-filter').value;
    const shown = groups.filter((group) => (!wanted || group.status === wanted)
        && (!q || (group.title + ' ' + group.stem + ' ' + group.date).toLowerCase().includes(q)));

    document.getElementById('files-status').textContent = [
        t('files_groups', { n: shown.length }),
        fmtBytes(shown.reduce((sum, group) => sum + group.size, 0)),
    ].join(' · ');
    // Only offer to look for problems there are
    for (const option of document.getElementById('files-filter').options) {
        option.disabled = option.value !== '' && !groups.some((group) => group.status === option.value);
    }

    const tbody = document.getElementById('files-table-body');
    if (!shown.length) {
        const row = messageRow(t(groups.length ? 'no_match' : 'files_empty'));
        row.firstChild.colSpan = 5;
        tbody.replaceChildren(row);
        return;
    }
    tbody.replaceChildren(...shown.slice(0, visibleFiles).map((group) => {
        const tr = document.createElement('tr');
        const date = cell(fmtTimestamp(group.date).slice(0, 10), 'date');
        date.title = fmtTimestamp(group.date);

        const title = cell('', 'file-title');
        const name = document.createElement('small');
        name.textContent = group.stem;
        title.append(group.title, name);

        const chips = cell('', 'type');
        for (const kind of [...FILE_KINDS, 'other']) {
            const file = group.files[kind];
            if (file) {
                const chip = document.createElement('button');
                chip.type = 'button';
                chip.className = 'action';
                chip.textContent = t('file_' + kind);
                chip.title = file.name + ' · ' + fmtBytes(file.size);
                chip.addEventListener('click', () => (kind === 'pdf' ? openPdf(file.name) : openText(file)));
                chips.append(chip, ' ');
            } else if (kind === 'pdf' && !group.files.other) {
                chips.append(badge('internal', ...missingPdf(group.item || {})), ' ');
            }
        }

        const actions = cell('', 'num actions');
        const file = group.files.pdf || group.files.json || group.files.raw;
        if (file) {
            const del = iconAction('button', 'trash', t('action_delete'));
            del.classList.add('danger');
            del.addEventListener('click', () => deleteFile(file.name));
            actions.appendChild(del);
        }
        tr.append(date, title, chips, cell(fmtBytes(group.size), 'num', t('files_size')), actions);
        return tr;
    }));
    const more = document.getElementById('files-more-btn');
    more.hidden = shown.length <= visibleFiles;
    more.textContent = t('show_more', { n: Math.min(100, shown.length - visibleFiles), total: shown.length });
}

document.getElementById('files-search').addEventListener('input', () => { visibleFiles = 100; renderFiles(); });
document.getElementById('files-filter').addEventListener('change', () => { visibleFiles = 100; renderFiles(); });
document.getElementById('files-more-btn').addEventListener('click', () => { visibleFiles += 100; renderFiles(); });
document.getElementById('files-table-wrap').addEventListener('scroll', (e) => {
    const { scrollTop, scrollHeight, clientHeight } = e.target;
    const more = document.getElementById('files-more-btn');
    if (scrollHeight > clientHeight + 1 && scrollTop + clientHeight > scrollHeight - 400 && !more.hidden) more.click();
});

// A data file, in the same window as the PDFs
let openFile = null;
async function openText(file) {
    openItem = null;
    openFile = file;
    const modal = document.getElementById('pdf-modal');
    modal.classList.remove('with-details', 'pdf-only', 'no-pdf');
    modal.classList.add('text-only');
    document.getElementById('pdf-modal-title').textContent = file.name;
    const dl = document.getElementById('pdf-modal-dl');
    dl.hidden = file.type === 'other'; // only its own files are served
    dl.href = API_DOWNLOAD + encodeURIComponent(file.name);
    document.getElementById('text-delete').hidden = file.type === 'other';
    const view = document.getElementById('text-view');
    view.textContent = t('loading_data');
    showModal();
    const { preview } = await fetchPreview(file.name);
    if (openFile === file) view.textContent = preview || t('no_preview');
}
document.getElementById('text-delete').addEventListener('click', async () => {
    if (await deleteFile(openFile.name)) closePdf();
});

// ---------- maintenance actions ----------

// Maintenance controls that depend on the email configuration
function renderEmailControls() {
    const skipped = summary.email_skipped_count || 0;
    const btn = document.getElementById('send-skipped-btn');
    const status = document.getElementById('send-skipped-status');
    btn.textContent = skipped ? t('btn_send_skipped_n', { n: skipped }) : t('btn_send_skipped');
    if (!summary.email_configured) {
        btn.disabled = true;
        status.textContent = t('email_not_configured');
    } else {
        btn.disabled = skipped === 0 || btn.dataset.busy === '1';
        if (!btn.dataset.busy) status.textContent = skipped === 0 ? t('no_skipped') : '';
    }
    const testBtn = document.getElementById('test-email-btn');
    testBtn.disabled = !summary.email_configured || testBtn.dataset.busy === '1';
    if (!summary.email_configured) document.getElementById('test-email-status').textContent = t('email_not_configured');
}

document.getElementById('test-email-btn').addEventListener('click', async () => {
    const btn = document.getElementById('test-email-btn');
    const status = document.getElementById('test-email-status');
    const result = await showDialog({
        title: t('btn_test_email'),
        message: t('dlg_test_email_msg'),
        okLabel: t('btn_send'),
        input: { type: 'email', value: summary.email_default_to || '', placeholder: 'recipient@example.com' },
        validate: validEmail,
    });
    if (result === null) return; // cancelled
    btn.disabled = true;
    btn.dataset.busy = '1';
    status.textContent = t('sending');
    try {
        const response = await apiFetch(API_EMAIL + 'test', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ to: result.value }),
        });
        const body = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(body.detail || ('HTTP ' + response.status));
        status.textContent = t('test_email_sent', { to: body.to });
    } catch (error) {
        console.error('Test email failed:', error);
        status.textContent = t('send_failed', { error: error.message });
    } finally {
        delete btn.dataset.busy;
        btn.disabled = false;
    }
});

function renderBlockedState() {
    const n = summary.blocked_count || 0;
    document.getElementById('blocked-section').hidden = !n;
    document.getElementById('blocked-text').textContent = t('blocked_text', { n });
}

document.getElementById('allow-deleted-btn').addEventListener('click', async () => {
    const response = await apiFetch(API_FILES + '/allow-deleted', { method: 'POST' });
    if (!response.ok) await showError('HTTP ' + response.status);
    loadData();
});

document.getElementById('send-skipped-btn').addEventListener('click', async () => {
    const btn = document.getElementById('send-skipped-btn');
    const status = document.getElementById('send-skipped-status');
    const recipients = recipientsOf(allData.filter((item) => emailStatus(item) === 'skipped'));
    // Several: every account's invoices go to its own, never all to one
    const each = recipients.length > 1 && recipients.every((to) => to);
    const result = await showDialog({
        title: t('maint_backlog_title'),
        message: each ? t('dlg_backlog_each', { list: recipients.join('\n') }) : t('dlg_backlog_msg'),
        okLabel: t('btn_send'),
        input: each ? null : { type: 'email', value: recipients.length === 1 ? recipients[0] : '', placeholder: 'recipient@example.com' },
        validate: each ? null : validEmail,
    });
    if (result === null) return; // cancelled
    btn.disabled = true;
    btn.dataset.busy = '1';
    status.textContent = t('sending');
    try {
        const response = await apiFetch(API_SEND_SKIPPED, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(each ? {} : { to: result.value }),
        });
        const body = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(body.detail || ('HTTP ' + response.status));
        status.textContent = t('sent_summary', { n: body.sent || 0, m: body.emails || 0 });
    } catch (error) {
        console.error('Failed to send skipped invoices:', error);
        status.textContent = t('send_failed', { error: error.message });
    } finally {
        delete btn.dataset.busy;
        loadData();
    }
});

document.getElementById('sync-btn').addEventListener('click', async () => {
    // Emailing is opt-in per run (a full history sync could produce
    // one mail per invoice); the checkbox only appears when the
    // automatic email export is enabled at all. Unchecked — the safe
    // default — marks new invoices as skipped; they can still be
    // sent later via "Email backlog".
    const result = await showDialog({
        title: t('dlg_sync_title'),
        message: t('dlg_sync_msg'),
        okLabel: t('btn_start_sync'),
        checkbox: summary.email_export_enabled
            ? { label: t('dlg_sync_check'), checked: false }
            : null,
    });
    if (result === null) return; // cancelled
    startSync('month=all&skip_email=' + (result.checked ? 'false' : 'true'), document.getElementById('sync-status'));
});

document.getElementById('rescan-btn').addEventListener('click', async () => {
    const btn = document.getElementById('rescan-btn');
    const status = document.getElementById('rescan-status');
    btn.disabled = true;
    status.textContent = t('rescan_running');
    try {
        const response = await apiFetch(API_RESCAN, { method: 'POST' });
        if (response.status === 409) {
            status.textContent = t('rescan_conflict');
            return;
        }
        if (!response.ok) throw new Error('HTTP ' + response.status);
        const result = await response.json();
        status.textContent = t('rescan_updated', { n: result.updated || 0 });
        loadData();
        if (filesLoaded) loadFiles();
    } catch (error) {
        console.error('Failed to re-scan PDFs:', error);
        status.textContent = t('rescan_failed');
    } finally {
        btn.disabled = false;
    }
});

// ---------- debug mode ----------

// One button per check the server offers; it offers none unless debug mode is on.
let debugRunning = false;
function renderDebugChecks() {
    const checks = summary.debug_checks || [];
    document.getElementById('debug-section').hidden = !checks.length;
    document.getElementById('debug-checks').replaceChildren(...checks.map((check) => {
        const btn = document.createElement('button');
        btn.className = 'btn';
        btn.type = 'button';
        btn.textContent = t('debug_check_' + check);
        btn.disabled = debugRunning;
        btn.addEventListener('click', () => runDebugCheck(check));
        const text = document.createElement('span');
        text.textContent = t('debug_about_' + check);
        const item = document.createElement('li');
        item.append(btn, text);
        return item;
    }));
}

async function runDebugCheck(check) {
    const status = document.getElementById('debug-status');
    debugRunning = true;
    renderDebugChecks();
    status.textContent = t('debug_running');
    try {
        let response = await apiFetch(API_DEBUG + '/' + check, { method: 'POST' });
        if (response.status === 409) {
            status.textContent = t('rescan_conflict');
            return;
        }
        if (!response.ok) throw new Error('HTTP ' + response.status);
        let state;
        do {
            await new Promise((resolve) => setTimeout(resolve, 1000));
            response = await fetch(API_DEBUG);
            if (!response.ok) throw new Error('HTTP ' + response.status);
            state = await response.json();
        } while (state.running);
        if (!state.report) throw new Error('no report');
        status.textContent = '';
        showDebugReport(check, state.report);
    } catch (error) {
        console.error('Debug check failed:', error);
        status.textContent = t('debug_failed', { error: error.message });
    } finally {
        debugRunning = false;
        renderDebugChecks();
    }
}

function showDebugReport(check, report) {
    const modal = document.getElementById('debug-modal');
    const copyBtn = document.getElementById('debug-copy');
    const closeBtn = document.getElementById('debug-close');
    const copied = document.getElementById('debug-copy-status');
    document.getElementById('debug-modal-title').textContent = t('debug_check_' + check);
    document.getElementById('debug-report').textContent = report;
    copied.textContent = '';
    const onCopy = async () => {
        // As a code block, so GitHub keeps the indentation
        const done = await copyText('```text\n' + report + '\n```\n', modal);
        copied.textContent = t(done ? 'debug_copied' : 'debug_copy_failed');
    };
    const close = () => {
        copyBtn.removeEventListener('click', onCopy);
        closeBtn.removeEventListener('click', close);
        closeModal();
    };
    const closeModal = openModal(modal, close);
    copyBtn.addEventListener('click', onCopy);
    closeBtn.addEventListener('click', close);
    copyBtn.focus();
}

// Browsers offer the clipboard only to HTTPS pages and not in every frame;
// this app is mostly opened over HTTP or inside Home Assistant.
// ``within``: the open dialog, outside of which nothing can be selected.
async function copyText(text, within) {
    try {
        await navigator.clipboard.writeText(text);
        return true;
    } catch (e) { /* the old way, then */ }
    const area = document.createElement('textarea');
    area.value = text;
    area.readOnly = true;
    area.className = 'offscreen';
    const focused = document.activeElement;
    within.append(area);
    area.select();
    let done = false;
    try { done = document.execCommand('copy'); } catch (e) { /* reported as failed */ }
    area.remove();
    if (focused) focused.focus();
    return done;
}

async function deleteFile(filename) {
    const name = filename.toLowerCase();
    // All there is of a session without an invoice is its data file
    const session = allData.some((item) => item.without_invoice && item.filename === filename.replace(/\.json$/, '.pdf'));
    let message = t('dlg_delete_pdf', { file: filename });
    if (name.endsWith('.raw.json')) message = t('dlg_delete_raw', { file: filename });
    else if (session) message = t('dlg_delete_session', { file: filename });
    else if (name.endsWith('.json')) message = t('dlg_delete_json', { file: filename });
    const result = await showDialog({
        title: t('dlg_delete_title'),
        message,
        okLabel: t('action_delete'),
        danger: true,
        checkbox: name.endsWith('.pdf') || session
            ? { label: t(session ? 'dlg_block_session' : 'dlg_delete_block'), checked: false } : null,
    });
    if (result === null) return false; // cancelled
    try {
        const response = await apiFetch(
            API_FILES + '/' + encodeURIComponent(filename) + (result.checked ? '?block=true' : ''), { method: 'DELETE' });
        if (!response.ok) {
            const body = await response.json().catch(() => ({}));
            throw new Error(body.detail || ('HTTP ' + response.status));
        }
        await loadData(); // analytics change when a metadata sidecar is removed
        await loadFiles(true);
        return true;
    } catch (error) {
        console.error('Failed to delete file:', error);
        await showError(t('delete_failed', { error: error.message }));
        return false;
    }
}

document.getElementById('files-refresh-btn').addEventListener('click', () => loadFiles(true));

// ---------- exports ----------

// The export endpoints require the X-Requested-With header (see the CSRF
// middleware), which a plain <a href> cannot send — fetch the file and hand
// it to the browser as a download instead.
// ``items``: export exactly these; otherwise what the filters show
async function downloadExport(kind, query, btn, items = null) {
    btn.disabled = true;
    try {
        // With filters set, export what they show
        const filtered = items || Object.values(filters).some(Boolean);
        const response = await apiFetch('api/export.' + kind + query, filtered ? {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ filenames: (items || filteredData()).map((item) => item.filename).filter(Boolean) }),
        } : {});
        if (!response.ok) throw new Error('HTTP ' + response.status);
        const link = document.createElement('a');
        link.href = URL.createObjectURL(await response.blob());
        link.download = items ? 'tesla_invoices_selection.' + kind : exportName(kind);
        document.body.appendChild(link);
        link.click();
        link.remove();
        // Some browsers only start reading the blob after the click
        setTimeout(() => URL.revokeObjectURL(link.href), 60000);
    } catch (error) {
        console.error('Export failed:', error);
        await showError(t('export_failed', { error: error.message }));
    } finally {
        btn.disabled = false;
    }
}

// tesla_invoices_2025_model_3.zip: says which filters were set
function exportName(kind) {
    const account = filters.account && filters.account !== REMOVED_ACCOUNT ? accountName(filters.account) : '';
    const parts = [filters.year, account, filters.vehicle, filters.type, filters.search, filters.email]
        .map((part) => part.normalize('NFKD').replace(/[^\w]+/g, '_').replace(/^_+|_+$/g, '').toLowerCase())
        .filter(Boolean);
    return ['tesla_invoices', ...parts].join('_') + '.' + kind;
}

// Excel follows the system's region: with a decimal comma it expects
// semicolons between the columns.
function csvStyle() {
    const comma = lang === 'de' || (1.5).toLocaleString().includes(',');
    return comma ? 'excel-comma' : 'excel';
}

document.getElementById('export-csv-btn').addEventListener('click', (e) =>
    downloadExport('csv', '?style=' + csvStyle(), e.currentTarget));
document.getElementById('export-zip-btn').addEventListener('click', (e) =>
    downloadExport('zip', '', e.currentTarget));

// ---------- startup ----------

// The invoice data loads while the translations do; rendering waits for
// both, so the initial render is never half-translated.
const initialAnalytics = fetch(API_ANALYTICS);
initialAnalytics.catch(() => {}); // loadData reports a failure, once
initI18n().then(() => loadData(initialAnalytics));
try {
    const tab = localStorage.getItem(TAB_KEY);
    // Not Maintenance or Files: those are for a purpose, not a place to start
    if (tab === 'tab-invoices') showTab(tab);
} catch (e) { /* starts on the dashboard */ }
// Makes the app installable as a PWA (standalone window). Relative URL, so
// the worker registers under the ingress prefix too; failure is fine —
// the dashboard works identically without it.
if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('sw.js').catch(() => {});
}
// Refresh periodically so a running sync's results show up — but not
// from hidden tabs (no point hammering the API in the background).
setInterval(() => {
    if (document.hidden) return;
    loadData();
    if (filesTabVisible()) loadFiles();
}, 60000);
document.addEventListener('visibilitychange', () => {
    if (!document.hidden) loadData();
});
