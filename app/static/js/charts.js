// The dashboard's charts. Loaded between i18n.js and app.js; formatting and
// invoice helpers (fmtNumber, countedItems, …) come from app.js.
//
// Every chart gets a text alternative: the heatmaps and the year table are
// real tables, the location list is text, and the SVG charts carry a table
// for screen readers.

const SVG_NS = 'http://www.w3.org/2000/svg';

function svgEl(name, attributes, parent) {
    const el = document.createElementNS(SVG_NS, name);
    for (const [key, value] of Object.entries(attributes)) el.setAttribute(key, value);
    if (parent) parent.appendChild(el);
    return el;
}

function htmlEl(name, className, text) {
    const el = document.createElement(name);
    if (className) el.className = className;
    if (text !== undefined) el.textContent = text;
    return el;
}

function setCaption(id, label, value) {
    const caption = document.getElementById(id);
    const strong = htmlEl('b', '', value);
    caption.replaceChildren(...(label ? [label + ' ', strong] : value ? [strong] : []));
}

function chartEmpty(container) {
    container.replaceChildren(htmlEl('div', 'chart-empty', t('chart_empty')));
}

// ---------- months ----------

// Charts span every month from the first invoice to the last, so a
// placeholder date (Tesla's 0001-01-01) would draw ~24,000 months and
// freeze the page for seconds. No Tesla invoice predates 2012.
function monthKey(dateStr) {
    const key = (dateStr || '').slice(0, 7); // YYYY-MM
    return key >= '2012' ? key : '';
}

// Every month from the first to the last invoice, so gaps stay visible and
// all charts over time share one x-axis.
function monthsOf(data) {
    const keys = data.map((item) => monthKey(item.date)).filter(Boolean).sort();
    if (!keys.length) return [];
    const months = [];
    let [y, m] = keys[0].split('-').map(Number);
    for (let key = keys[0]; key <= keys[keys.length - 1];) {
        months.push(key);
        if (m === 12) { y++; m = 1; } else m++;
        key = y + '-' + String(m).padStart(2, '0');
    }
    return months;
}

function sumBy(data, keyFn, valueFn) {
    const sums = new Map();
    for (const item of data) {
        const key = keyFn(item);
        if (key !== '') sums.set(key, (sums.get(key) || 0) + valueFn(item));
    }
    return sums;
}

function monthLabel(key) {
    const [y, m] = key.split('-');
    return formatter(Intl.DateTimeFormat, lang, { month: 'short', year: '2-digit' })
        .format(new Date(Number(y), Number(m) - 1, 1));
}

function monthName(index, style = 'short') {
    return formatter(Intl.DateTimeFormat, lang, { month: style }).format(new Date(2024, index, 1));
}

// 2024-01-01 was a Monday
function weekdayName(index, style = 'short') {
    return formatter(Intl.DateTimeFormat, lang, { weekday: style }).format(new Date(2024, 0, 1 + index));
}

// ---------- columns and lines ----------

// Round axis steps (1, 2, 2.5, 5 × 10ⁿ), so every tick label is exact.
// Columns start at zero, since their length is the value. A line may not:
// ``min`` lets it zoom in on where the values are.
function axisTicks(max, min = 0, count = 4) {
    const raw = Math.max(max - min, max * 0.1) / count;
    if (raw <= 0) return [0, 1];
    const pow = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 2.5, 5, 10].find((s) => s * pow >= raw * 0.999) * pow;
    const first = Math.floor(min / step + 0.001);
    return Array.from({ length: Math.ceil(max / step - 0.001) - first + 1 }, (_, i) => (first + i) * step);
}

// For assistive technology: the numbers behind an SVG chart
function hiddenTable(labels, series, format) {
    // In a box of its own: a table ignores the 1px size and stretches the page
    const box = htmlEl('div', 'visually-hidden');
    const table = document.createElement('table');
    box.appendChild(table);
    const head = table.createTHead().insertRow();
    head.appendChild(htmlEl('th', '', ''));
    series.forEach((s) => head.appendChild(htmlEl('th', '', s.name)));
    const body = table.createTBody();
    labels.forEach((label, i) => {
        const row = body.insertRow();
        row.appendChild(htmlEl('th', '', label));
        series.forEach((s) => row.appendChild(htmlEl('td', '', s.values[i] === null ? '-' : format(s.values[i]))));
    });
    return box;
}

// One value axis, one or two series. ``series``: { name, values, className };
// null values are gaps. ``type``: 'columns' or 'line'. ``caption``:
// { id, label, value } is what the caption shows while nothing is pointed at,
// ``describe(i)`` what it shows for a month (default: the values). ``part`` is
// for two charts above each other that share the months: the 'top' one leaves
// the month labels to the 'bottom' one, which carries a ``title``.
function renderAxisChart(containerId, { type, labels, ticksEvery, tickLabels, series, format, caption, describe, part, title }) {
    const container = document.getElementById(containerId);
    const resetCaption = () => setCaption(caption.id, caption.label, caption.value);
    if (!series.some((s) => s.values.some((v) => v))) {
        chartEmpty(container);
        setCaption(caption.id, '', '');
        return;
    }
    resetCaption();

    // Both parts together are as high as one chart
    const H = { top: 112, bottom: 78 }[part] || 190;
    const W = 480, padL = 38, padR = 6, padB = part === 'top' ? 5 : 24, padT = title ? 22 : 10;
    const plotW = W - padL - padR, plotH = H - padB - padT;
    const known = series.flatMap((s) => s.values).filter((v) => v !== null);
    const ticks = axisTicks(Math.max(...known), type === 'line' ? Math.min(...known) : 0, part === 'bottom' ? 2 : 4);
    const min = ticks[0], max = ticks[ticks.length - 1], step = Number((ticks[1] - ticks[0]).toPrecision(2));
    const slot = plotW / labels.length;
    const yFor = (v) => padT + plotH - ((Math.max(v, min) - min) / (max - min)) * plotH;
    const svg = svgEl('svg', { viewBox: `0 0 ${W} ${H}`, 'aria-hidden': 'true' });

    const digits = (String(step).split('.')[1] || '').length; // as many as the step itself has
    ticks.forEach((v, i) => {
        svgEl('line', { class: i ? 'grid' : 'grid base', x1: padL, x2: W - padR, y1: yFor(v), y2: yFor(v) }, svg);
        svgEl('text', { x: padL - 5, y: yFor(v) + 3, 'text-anchor': 'end' }, svg).textContent =
            fmtNumber(v, { maximumFractionDigits: digits, minimumFractionDigits: digits });
    });

    if (title) svgEl('text', { class: 'title', x: padL, y: 12 }, svg).textContent = title;

    if (type === 'line') {
        const x = (i) => padL + (i + 0.5) * slot;
        for (const s of series) {
            const points = s.values.map((v, i) => (v === null ? null : [x(i), yFor(v), i])).filter(Boolean);
            // Dashed across months without a value: nothing was measured there
            points.slice(1).forEach(([x2, y2, i], k) => {
                const [x1, y1, before] = points[k];
                svgEl('line', { class: 'line ' + s.className + (i - before > 1 ? ' gap' : ''), x1, y1, x2, y2 }, svg);
            });
            points.forEach(([cx, cy]) => svgEl('circle', { class: 'dot ' + s.className, cx, cy, r: 2.5 }, svg));
        }
    } else {
        const gap = series.length > 1 ? 1.5 : 0;
        const width = Math.max(2, Math.min(24, (slot * 0.72 - gap * (series.length - 1)) / series.length));
        const group = width * series.length + gap * (series.length - 1);
        series.forEach((s, k) => s.values.forEach((v, i) => {
            const x = padL + i * slot + (slot - group) / 2 + k * (width + gap);
            // Rounded at the data end only; a month without data keeps a stub
            const h = Math.max(padT + plotH - yFor(v || 0), 1.5), r = Math.min(2.5, h, width / 2), y = padT + plotH - h;
            svgEl('path', {
                class: 'bar ' + s.className + (v ? '' : ' zero'),
                d: `M${x} ${y + h}V${y + r}Q${x} ${y} ${x + r} ${y}H${x + width - r}Q${x + width} ${y} ${x + width} ${y + r}V${y + h}Z`,
            }, svg);
        }));
    }

    labels.forEach((label, i) => {
        if (part !== 'top' && i % ticksEvery === 0) {
            svgEl('text', { x: padL + (i + 0.5) * slot, y: H - padB + 12, 'text-anchor': 'middle' }, svg).textContent =
                tickLabels[i];
        }
        // The whole column of a month reacts, not only the painted mark;
        // tapping works where there is no hover
        const hit = svgEl('rect', { class: 'hit', x: padL + i * slot, y: padT, width: slot, height: plotH }, svg);
        const show = () => setCaption(caption.id, label + ' ·', describe ? describe(i) : series
            .map((s) => (series.length > 1 ? s.name + ': ' : '') + (s.values[i] === null ? '-' : format(s.values[i])))
            .join(' · '));
        hit.addEventListener('mouseenter', show);
        hit.addEventListener('mouseleave', resetCaption);
        hit.addEventListener('click', show);
    });
    container.replaceChildren(svg, hiddenTable(labels, series, format));
}

// Month charts share their labels
function monthAxis(months) {
    return {
        labels: months.map(monthLabel),
        tickLabels: months.map((key) => key.slice(5) + '/' + key.slice(2, 4)),
        ticksEvery: Math.max(1, Math.ceil(months.length / 12)),
    };
}

// Minutes are no kWh, so sessions billed by time get columns of their own
// below the energy, and only if there are any.
function renderEnergy(months, kwh, minutes, format, sum) {
    const byTime = minutes.some(Boolean);
    const text = (energy, time) => [...(energy || !time ? [format(energy)] : []), ...(time ? [fmtMinutes(time)] : [])].join(' + ');
    const common = {
        type: 'columns', ...monthAxis(months), describe: (i) => text(kwh[i], minutes[i]),
        caption: { id: 'caption-kwh', label: t('chart_total'), value: text(sum(kwh), sum(minutes)) },
    };
    renderAxisChart('chart-kwh', {
        ...common, format, part: byTime ? 'top' : undefined,
        series: [{ name: t('chart_energy'), values: kwh, className: 'current' }],
    });
    document.getElementById('chart-minutes').hidden = !byTime;
    if (byTime) {
        renderAxisChart('chart-minutes', {
            ...common, format: fmtMinutes, part: 'bottom', title: t('chart_minutes'),
            series: [{ name: t('chart_minutes'), values: minutes, className: 'by-time' }],
        });
    }
}

// ---------- year over year ----------

function yearsOf(data) {
    return [...new Set(data.map((item) => monthKey(item.date).slice(0, 4)).filter(Boolean))].sort().reverse();
}

// ``data`` is filtered by everything but the year: comparing years is the
// point here. The chart shows the chosen (or latest) year next to the one
// before; the table has all of them.
function renderYears(data, currency) {
    const years = yearsOf(data);
    const card = document.getElementById('years-card');
    card.hidden = !years.length;
    if (!years.length) return;

    const inCurrency = data.filter((item) => (item.currency || '') === currency);
    const costOf = (items) => items.reduce((sum, item) => sum + (item.total_cost || 0), 0);
    const ofYear = (items, year) => items.filter((item) => item.date.startsWith(year));
    const year = filters.year || years[0], before = String(year - 1);
    const money = (v) => fmtMoney(v) + ' ' + currency;

    const byMonth = sumBy(inCurrency, (item) => monthKey(item.date), (item) => item.total_cost || 0);
    const monthly = (y) => Array.from({ length: 12 }, (_, m) => byMonth.get(y + '-' + String(m + 1).padStart(2, '0')) || 0);
    const series = [{ name: String(year), values: monthly(year), className: 'current' }];
    if (years.includes(before)) series.unshift({ name: before, values: monthly(before), className: 'previous' });

    // A running year is only comparable with the same days of the year before
    const today = new Date();
    const thisYear = String(today.getFullYear());
    const running = thisYear === String(year);
    const cutoff = String(today.getMonth() + 1).padStart(2, '0') + '-' + String(today.getDate()).padStart(2, '0');
    const upToNow = (items) => items.filter((item) => item.date.slice(5, 10) <= cutoff);
    // Nor is the first year if it only began in spring or later
    const firstMonth = monthsOf(data)[0];
    const change = (y) => {
        if (firstMonth > (y - 1) + '-02') return null;
        const current = String(y) === thisYear ? upToNow : (items) => items;
        const now = costOf(current(ofYear(inCurrency, String(y))));
        const then = costOf(current(ofYear(inCurrency, String(y - 1))));
        return then > 0 ? now / then - 1 : null;
    };
    const percent = (v) => (v === null ? '-' : fmtNumber(v, { style: 'percent', maximumFractionDigits: 0, signDisplay: 'exceptZero' }));

    renderAxisChart('chart-years', {
        type: 'columns', series, format: money, ticksEvery: 1,
        labels: series[0].values.map((_, m) => monthName(m, 'long')),
        tickLabels: series[0].values.map((_, m) => monthName(m)),
        caption: {
            id: 'caption-years',
            label: change(year) === null ? String(year) : t(running ? 'years_change_running' : 'years_change', { year: before }),
            value: change(year) === null ? money(costOf(ofYear(inCurrency, String(year)))) : percent(change(year)),
        },
    });
    document.getElementById('legend-years').replaceChildren(...series.map((s) => {
        const entry = htmlEl('span', 'legend-entry');
        entry.append(htmlEl('span', 'swatch ' + s.className), s.name);
        return entry;
    }));

    document.getElementById('years-cost-head').textContent = t('th_cost') + (currency ? ' (' + currency + ')' : '');
    document.getElementById('years-table-body').replaceChildren(...years.map((y) => {
        const items = ofYear(data, y);
        const row = document.createElement('tr');
        const head = htmlEl('th', '', y);
        head.scope = 'row';
        const kwh = items.reduce((sum, item) => sum + (item.type === 'charging' ? item.energy_kwh || 0 : 0), 0);
        const price = averagePrice(items, currency);
        row.append(head,
            htmlEl('td', 'num', fmtNumber(kwh, { maximumFractionDigits: 0 })),
            htmlEl('td', 'num', fmtMoney(costOf(ofYear(inCurrency, y)))),
            htmlEl('td', 'num', price === null ? '-' : fmtMoney(price)),
            htmlEl('td', 'num', percent(change(Number(y)))));
        return row;
    }));
    document.getElementById('years-note').hidden = change(Number(thisYear)) === null;
}

// ---------- average price ----------

// Weighted by energy: what a kWh cost on average, not the average of the
// sessions' prices. Free sessions have no price and are left out.
function averagePrice(items, currency) {
    let cost = 0, kwh = 0;
    for (const item of items) {
        const price = (item.currency || '') === currency ? pricePerKwh(item) : null;
        if (price === null) continue;
        cost += price * item.energy_kwh;
        kwh += item.energy_kwh;
    }
    return kwh ? cost / kwh : null;
}

function renderPrice(data, months, currency) {
    const byMonth = new Map(months.map((month) => [month, []]));
    data.forEach((item) => byMonth.get(monthKey(item.date))?.push(item));
    const format = (v) => fmtMoney(v) + ' ' + currency + '/kWh';
    const average = averagePrice(data, currency);
    renderAxisChart('chart-price', {
        type: 'line', ...monthAxis(months), format,
        series: [{
            name: t('chart_price'), className: 'current',
            values: months.map((month) => averagePrice(byMonth.get(month), currency)),
        }],
        caption: { id: 'caption-price', label: t('chart_average'), value: average === null ? '' : format(average) },
    });
}

// ---------- locations ----------

const TOP_LOCATIONS = 8;

function renderLocations(data, currency) {
    const container = document.getElementById('chart-locations');
    const places = new Map();
    for (const item of data) {
        if (!item.site_name || (item.currency || '') !== currency) continue;
        const place = places.get(item.site_name) || { name: item.site_name, cost: 0, sessions: 0, items: [] };
        place.cost += item.total_cost || 0;
        place.sessions++;
        place.items.push(item);
        places.set(item.site_name, place);
    }
    const ranked = [...places.values()].filter((p) => p.cost > 0).sort((a, b) => b.cost - a.cost);
    setCaption('caption-locations', ranked.length ? t('locations_count') : '', ranked.length ? String(ranked.length) : '');
    if (!ranked.length) { chartEmpty(container); return; }

    const list = htmlEl('ol', 'ranking');
    for (const place of ranked.slice(0, TOP_LOCATIONS)) {
        const row = htmlEl('button', 'rank-row');
        row.type = 'button';
        row.title = t('locations_show');
        const price = averagePrice(place.items, currency);
        const bar = htmlEl('span', 'rank-bar');
        bar.style.width = Math.max(1, (place.cost / ranked[0].cost) * 100) + '%';
        row.append(
            htmlEl('span', 'rank-name', place.name),
            htmlEl('span', 'rank-value', fmtMoney(place.cost) + ' ' + currency),
            bar,
            htmlEl('span', 'rank-detail', t(place.sessions === 1 ? 'location_detail_one' : 'location_detail', {
                n: place.sessions, usage: usageText(place.items) || '0 kWh',
            }) + (price === null ? '' : ' · ' + fmtMoney(price) + ' ' + currency + '/kWh')));
        row.addEventListener('click', () => showInvoicesMatching(place.name));
        const li = document.createElement('li');
        li.appendChild(row);
        list.appendChild(li);
    }
    container.replaceChildren(list);
    const rest = ranked.slice(TOP_LOCATIONS);
    if (rest.length) {
        container.appendChild(htmlEl('p', 'chart-note', t('locations_rest', {
            n: rest.length, cost: fmtMoney(rest.reduce((sum, p) => sum + p.cost, 0)) + ' ' + currency,
        })));
    }
}

// ---------- heatmaps ----------

// A real table: every cell carries its number, the shade only makes the
// pattern visible. ``columns``: [name, short name for phones]; ``rows``:
// { name, title, values }; null is "no such cell".
function renderHeatmap(containerId, columns, rows, describe) {
    const max = Math.max(...rows.flatMap((row) => row.values.map((v) => v || 0)));
    const container = document.getElementById(containerId);
    if (max <= 0) { chartEmpty(container); return; }
    const table = htmlEl('table', 'heatmap');
    const head = table.createTHead().insertRow();
    head.appendChild(document.createElement('td'));
    for (const [name, short] of columns) {
        const th = document.createElement('th');
        th.scope = 'col';
        th.append(htmlEl('span', 'long', name), htmlEl('span', 'short', short));
        head.appendChild(th);
    }
    const body = table.createTBody();
    for (const row of rows) {
        const tr = body.insertRow();
        const th = htmlEl('th', '', row.name);
        th.scope = 'row';
        tr.appendChild(th);
        row.values.forEach((v, i) => {
            const td = htmlEl('td', v ? 'heat-' + Math.ceil((v / max) * 5) : v === null ? 'none' : 'heat-0', v ? String(v) : '');
            if (v !== null) td.title = describe(row, i, v);
            tr.appendChild(td);
        });
    }
    container.replaceChildren(table);
}

const HOURS_PER_CELL = 3;

function sessionsText(n) {
    return t(n === 1 ? 'sessions_one' : 'sessions', { n });
}

function renderHeatmaps(charging) {
    // Clock time as stored: the installation's time zone, whatever zone this
    // browser is in. Without one, only the day is known.
    const slots = 24 / HOURS_PER_CELL;
    const counts = Array.from({ length: 7 }, () => new Array(slots).fill(0));
    for (const item of charging) {
        const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):.*(?:Z|[+-]\d{2}:\d{2})$/.exec(item.date || '');
        if (!match) continue;
        const day = new Date(Date.UTC(+match[1], match[2] - 1, +match[3])).getUTCDay(); // 0 = Sunday
        counts[(day + 6) % 7][Math.floor(match[4] / HOURS_PER_CELL)]++;
    }
    const hour = (h) => String(h).padStart(2, '0');
    const range = (i) => hour(i * HOURS_PER_CELL) + '–' + hour((i + 1) * HOURS_PER_CELL);
    renderHeatmap('heatmap-week', counts[0].map((_, i) => [range(i), hour(i * HOURS_PER_CELL)]),
        counts.map((values, day) => ({ name: weekdayName(day), title: weekdayName(day, 'long'), values })),
        (row, i, v) => `${row.title}, ${range(i)}: ${sessionsText(v)}`);

    const months = monthsOf(charging);
    const perMonth = sumBy(charging, (item) => monthKey(item.date), () => 1);
    renderHeatmap('heatmap-year', Array.from({ length: 12 }, (_, m) => [monthName(m), monthName(m, 'narrow')]),
        yearsOf(charging).map((year) => ({
            name: year, title: year,
            // Before the first and after the last session there is nothing to show
            values: Array.from({ length: 12 }, (_, m) => {
                const key = year + '-' + String(m + 1).padStart(2, '0');
                return key < months[0] || key > months[months.length - 1] ? null : perMonth.get(key) || 0;
            }),
        })),
        (row, m, v) => `${monthName(m, 'long')} ${row.title}: ${sessionsText(v)}`);
}

// ---------- all of them ----------

function renderCharts(filtered, acrossYears) {
    const data = countedItems(filtered);
    const charging = data.filter((item) => item.type === 'charging');
    // One currency per chart: the one the total cost card shows first
    const currency = (costsByCurrency(filtered)[0] || [summary.primary_currency || ''])[0];
    const months = monthsOf(data);
    const suffix = currency ? ' (' + currency + ')' : '';

    const perMonth = (items, valueFn) => {
        const sums = sumBy(items, (item) => monthKey(item.date), valueFn);
        return months.map((month) => sums.get(month) || 0);
    };
    const sum = (values) => values.reduce((a, b) => a + b, 0);
    const inUnit = (unit) => (v) => fmtNumber(v, { maximumFractionDigits: 2 }) + ' ' + unit;

    renderEnergy(months, perMonth(charging, (item) => item.energy_kwh || 0),
        perMonth(charging, (item) => minutesOf([item])), inUnit('kWh'), sum);
    const costs = perMonth(data.filter((item) => (item.currency || '') === currency), (item) => item.total_cost || 0);
    renderAxisChart('chart-cost', {
        type: 'columns', ...monthAxis(months), format: inUnit(currency),
        series: [{ name: t('chart_cost'), values: costs, className: 'cost' }],
        caption: { id: 'caption-cost', label: t('chart_total'), value: inUnit(currency)(sum(costs)) },
    });
    document.getElementById('chart-cost-title').textContent = t('chart_cost') + suffix;
    document.getElementById('chart-years-title').textContent = t('chart_years') + suffix;
    document.getElementById('chart-locations-title').textContent = t('chart_locations') + suffix;

    renderYears(countedItems(acrossYears), currency);
    renderPrice(charging, months, currency);
    renderLocations(charging, currency);
    renderHeatmaps(charging);
}
