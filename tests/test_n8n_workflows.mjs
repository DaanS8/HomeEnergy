// Offline checks of exported workflow logic; n8n globals are supplied as fixtures.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const dateTime = {
  fromISO(date) {
    const parsed = new Date(`${date}T12:00:00Z`);
    return {
      isValid: !Number.isNaN(+parsed) && parsed.toISOString().slice(0, 10) === date,
      toFormat: format => format === 'yyyy-MM' ? date.slice(0, 7) : date.split('-').reverse().join('-'),
      toISODate: () => date,
      startOf(unit) {
        assert(['day', 'month'].includes(unit));
        return unit === 'month' ? dateTime.fromISO(`${date.slice(0, 7)}-01`) : this;
      },
      plus({ days = 0, months = 0 }) {
        const shifted = new Date(parsed);
        shifted.setUTCMonth(shifted.getUTCMonth() + months);
        shifted.setUTCDate(shifted.getUTCDate() + days);
        return dateTime.fromISO(shifted.toISOString().slice(0, 10));
      },
      minus({ days = 0, months = 0 }) { return this.plus({ days: -days, months: -months }); },
    };
  },
};
const nowAt = instant => ({
  setZone(zone) {
    assert.equal(zone, 'Europe/Brussels');
    const localDate = new Intl.DateTimeFormat('en-CA', { timeZone: zone }).format(new Date(instant));
    return dateTime.fromISO(localDate);
  },
});
const now = nowAt('2026-10-12T12:00:00Z');
const allIds = new Set();
const load = file => JSON.parse(readFileSync(new URL(`../deploy/n8n/${file}`, import.meta.url), 'utf8'));
{
  const workflow = load('daily-usage.json');
  const nodes = Object.fromEntries(workflow.nodes.map(node => [node.name, node]));
  assert.equal(workflow.active, false);
  assert.equal(workflow.settings.timezone, 'Europe/Brussels');
  for (const node of workflow.nodes) {
    assert(!allIds.has(node.id), `Duplicate node ID: ${node.id}`);
    allIds.add(node.id);
  }
  for (const [source, outputs] of Object.entries(workflow.connections)) {
    assert(source in nodes);
    for (const edge of outputs.main.flat()) assert(edge.node in nodes);
  }
  const settings = Object.fromEntries(nodes.Settings.parameters.assignments.assignments.map(a => [a.name, a.value]));
  assert.equal(settings.test_date, '');
  assert.equal(settings.start_date, '2026-09-01');
  for (const node of workflow.nodes.filter(n => n.type === 'n8n-nodes-base.discord')) {
    assert.equal(node.parameters.channelId.value,
      node.name === 'Send admin alert' ? '1532856135546044607' : '1563919880233689248');
    assert.equal(node.parameters.operation, 'send');
  }
  const run = (name, json, context = json, binary = {}, clock = now) => {
    const lookup = () => ({ item: { json: context } });
    return new Function('$json', '$now', 'DateTime', '$', '$binary', '$input', nodes[name].parameters.jsCode)(
      json, clock, dateTime, lookup, binary, { all: () => [{ json }] },
    );
  };
  const selectDate = json => run('Report dates', json)[0].json;
  const expression = (source, json) => new Function('$json', `return (${source.slice(3, -2)});`)(json);
  // Follow the exported IF conditions and connections. A correct evaluation
  // is useful only if the workflow actually routes it to delivery or retry.
  const route = json => {
    let name = 'Report ready';
    const visited = [];
    while (name) {
      assert(visited.length < 20, 'Unexpected workflow loop');
      visited.push(name);
      if (name === 'Request context' || name === 'Loop over days') break;
      const node = nodes[name];
      let output = 0;
      if (node.type === 'n8n-nodes-base.if') {
        const condition = node.parameters.conditions.conditions[0];
        assert.equal(condition.operator.type, 'boolean');
        const actual = expression(condition.leftValue, json);
        const operation = condition.operator.operation;
        assert(['true', 'false'].includes(operation));
        output = actual === (operation === 'true') ? 0 : 1;
      }
      const edges = workflow.connections[name]?.main[output] ?? [];
      assert(edges.length <= 1, 'Unexpected extra delivery branch');
      name = edges[0]?.node;
    }
    return visited;
  };
  const scheduled = run('Request context', selectDate(settings)).json;
  assert.equal(scheduled.date, '2026-10-10');
  assert.equal(scheduled.attempt, 1);
  const override = run('Request context', selectDate({
    ...settings, test_date: '2026-09-02', base_url: 'http://home-energy.test/',
    guild_id: 'test-guild',
  })).json;
  assert.equal(override.date, '2026-09-02');
  assert.equal(nodes['Prepare report'].parameters.method, 'POST');
  assert.equal(expression(nodes['Prepare report'].parameters.url, override), 'http://home-energy.test/api/v1/reports/usage/daily');
  assert.equal(expression(nodes['Prepare report'].parameters.jsonBody, override).date, override.date);
  // Even if the default offset changes on a retry, the originally selected date stays fixed.
  const retry = run('Request context', { ...override, date_offset_days: -3 }).json;
  assert.equal(retry.date, override.date);
  assert.equal(retry.attempt, 2);
  assert.throws(() => run('Request context', selectDate({ ...settings, test_date: '2026-02-30' })));
  const png = {
    date: override.date, status: 'complete', image: 'iVBORw0KGgoAAA', image_filename: 'report.png',
    image_mime_type: 'image/png', total_kwh: '42.750', ev: { total_kwh: '0', blocks: [] },
  };
  const complete = run('Evaluate response', { statusCode: 200, body: png }, override).json;
  assert(complete.complete);
  assert.deepEqual(route(complete), ['Report ready', 'Decode PNG', 'Report and attachment', 'Send usage report',
    'Loop over days']);
  assert(!run('Evaluate response', { statusCode: 200, body: { ...png, date: '2026-09-03' } }, override).json.complete);
  assert(!run('Evaluate response', { statusCode: 200, body: { ...png, image: 'corrupt' } }, override).json.complete);
  const failure = { statusCode: 503, body: { status: 'error', retryable: true, code: 'database_unavailable' } };
  assert(run('Evaluate response', failure, { ...override, attempt: 5 }).json.can_retry);
  assert(!run('Evaluate response', failure, { ...override, attempt: 6 }).json.can_retry);
  assert.deepEqual(route(run('Evaluate response', failure, { ...override, attempt: 5 }).json),
    ['Report ready', 'Retry allowed', 'Wait 10 minutes', 'Request context']);
  assert.deepEqual(route(run('Evaluate response', failure, { ...override, attempt: 6 }).json),
    ['Report ready', 'Retry allowed', 'Send admin alert', 'Report failed']);
  assert(!run('Evaluate response', { statusCode: 422, body: { retryable: false } }, override).json.can_retry);
  assert(run('Evaluate response', {}, override).json.can_retry);
  const binary = { image_file: { id: 'binary-file' } };
  const attachment = run('Report and attachment', {}, { body: png, ...override }, binary);
  assert.equal(attachment.binary, binary);
  assert.equal(attachment.json.guild_id, 'test-guild');
  assert(!('image' in attachment.json));
  assert.deepEqual(nodes['Send usage report'].parameters.files.values, [{ inputFieldName: 'image_file' }]);
  const message = json => nodes['Send usage report'].parameters.content.slice(1)
    .replace(/{{(.+?)}}/g, (_, source) => new Function('$json', 'DateTime', `return ${source}`)(json, dateTime));
  assert.equal(message({ date: '2026-10-10', total_kwh: '21.41', ev: { total_kwh: '4.138083333333333333333333333' } }),
    'Energieverbruik en EV-laden 10-10-2026\nTotaal: 21.41 kWh · Geschat EV-verbruik: 4.14 kWh');
  assert.equal(message({ date: '2026-10-10', total_kwh: '21.41', ev: null }),
    'Energieverbruik 10-10-2026\nTotaal: 21.41 kWh');
  const next = (source, output = 0) => workflow.connections[source].main[output].map(edge => edge.node);
  assert.deepEqual(next('Run manually'), ['Backfill mode']);
  assert.deepEqual(next('Backfill mode'), ['Settings']);
  assert.equal(nodes.Settings.parameters.includeOtherFields, true);
  assert.deepEqual(next('Daily schedule'), ['Settings']);
  assert.deepEqual(next('Settings'), ['Report dates']);
  assert.deepEqual(next('Report dates'), ['Loop over days']);
  assert.equal(nodes['Loop over days'].type, 'n8n-nodes-base.splitInBatches');
  assert.equal(nodes['Loop over days'].typeVersion, 3);
  assert.equal(nodes['Loop over days'].parameters.batchSize, 1);
  assert.equal(nodes['Loop over days'].parameters.options.reset, false);
  assert.deepEqual(next('Loop over days', 0), []);
  assert.deepEqual(next('Loop over days', 1), ['Request context']);
  const manual = { ...run('Backfill mode', {}).json, ...settings };
  const dates = run('Report dates', manual);
  assert.equal(dates.length, 40);
  assert.equal(dates[0].json.date, '2026-09-01');
  assert.equal(dates.at(-1).json.date, '2026-10-10');
  assert.equal(new Set(dates.map(item => item.json.date)).size, 40);
  // Every date gets its own first attempt; a failed report retries that date
  // before returning to the outer loop after successful delivery.
  for (const item of dates) {
    const first = run('Request context', item.json).json;
    assert.equal(first.attempt, 1);
    assert.deepEqual(item.pairedItem, { item: 0 });
    const failed = run('Evaluate response', failure, first).json;
    assert.equal(route(failed).at(-1), 'Request context');
    const retry = run('Request context', failed).json;
    assert.equal(retry.date, first.date);
    assert.equal(retry.attempt, 2);
    const sent = run('Evaluate response', { statusCode: 200, body: { ...png, date: retry.date } }, retry).json;
    assert.equal(route(sent).at(-1), 'Loop over days');
  }
  assert.equal(run('Report dates', { ...manual, test_date: '2026-09-02' }).length, 1);
  assert.throws(() => run('Report dates', { ...manual, test_date: '2026-10-11' }));
  assert.throws(() => run('Report dates', { ...manual, start_date: '2026-09-31' }));
  assert.deepEqual(run('Report dates', { ...manual, start_date: '2026-10-11' }), []);
  // Brussels has already crossed midnight although UTC is still October 12.
  const midnight = nowAt('2026-10-12T22:30:00Z');
  assert.equal(run('Report dates', settings, settings, {}, midnight)[0].json.date, '2026-10-11');
  const dstDates = run('Report dates', { ...manual, start_date: '2026-10-24' }, manual, {},
    nowAt('2026-10-29T12:00:00Z')).map(item => item.json.date);
  assert.deepEqual(dstDates, ['2026-10-24', '2026-10-25', '2026-10-26', '2026-10-27']);
  console.log('PASS daily-usage.json backfill: 40 ordered days, daily-only schedule, per-day retries, inclusive bounds, Brussels midnight and DST');
  console.log('PASS daily-usage.json: connections, destinations, dates, bounded retries, PNG validation and attachments');
}

{
  const workflow = load('day-ahead-prices.json');
  const nodes = Object.fromEntries(workflow.nodes.map(node => [node.name, node]));
  const next = (source, output = 0) => workflow.connections[source].main[output].map(edge => edge.node);
  const channels = Object.fromEntries(workflow.nodes.filter(node => node.type === 'n8n-nodes-base.discord')
    .map(node => [node.name, node.parameters.channelId.value]));
  assert.deepEqual(channels, { 'Send daily digest': '1532856098086850680', 'Send Warning': '1532853070852129010',
    'Send admin alert': '1532856135546044607' });
  assert.deepEqual(next('Report and attachment'), ['Send daily digest', 'Is Warning']);
  assert.deepEqual([next('Is Warning', 0), next('Is Warning', 1)], [['Send Warning'], []]);
  assert.deepEqual([next('Retry allowed', 0), next('Retry allowed', 1)], [['Wait 10 minutes'], ['Send admin alert']]);
  const evaluate = (json, attempt) => new Function('$json', '$', nodes['Evaluate response'].parameters.jsCode)(
    json, () => ({ item: { json: { attempt } } })).json;
  for (const status of ['success', 'warning']) {
    assert(evaluate({ statusCode: 200, body: { status, image: 'iVBORw0KGgo' } }, 1).complete);
  }
  const failure = { statusCode: 503, body: { status: 'error', retryable: true } };
  assert.deepEqual([evaluate(failure, 5).can_retry, evaluate(failure, 6).can_retry], [true, false]);
  console.log('PASS day-ahead-prices.json: destinations, warning route and bounded retries');
}

// Check syntax of every exported expression, including message templates and request bodies.
function check(value) {
  if (typeof value === 'string' && value.startsWith('=')) {
    for (const [, expression] of value.matchAll(/{{([\s\S]*?)}}/g)) {
      new Function('$json', 'DateTime', '$', `return (${expression});`);
    }
  } else if (value && typeof value === 'object') {
    Object.values(value).forEach(check);
  }
}
for (const file of ['daily-usage.json', 'day-ahead-prices.json', 'monthly-ev-cost.json']) load(file).nodes.forEach(check);

{
  const file = new URL('../deploy/n8n/monthly-ev-cost.json', import.meta.url);
  const monthly = JSON.parse(readFileSync(file, 'utf8'));
  const nodes = Object.fromEntries(monthly.nodes.map(node => [node.name, node]));
  const next = (name, output = 0) => monthly.connections[name].main[output].map(edge => edge.node);
  const settings = Object.fromEntries(nodes.Settings.parameters.assignments.assignments.map(a => [a.name, a.value]));
  const clock = nowAt('2026-11-02T07:00:00Z');
  const code = (name, json, context = json, time = clock, binary = {}) => new Function(
    '$json', '$now', '$', '$binary', nodes[name].parameters.jsCode,
  )(json, time, () => ({ item: { json: context } }), binary);
  const expression = (source, json) => new Function('$json', `return (${source.slice(3, -2)});`)(json);
  const branch = (name, json) => next(name, expression(nodes[name].parameters.conditions.conditions[0].leftValue, json) ? 0 : 1);

  assert.equal(monthly.active, false);
  assert.equal(monthly.settings.timezone, 'Europe/Brussels');
  for (const node of monthly.nodes) {
    assert(!allIds.has(node.id), `Duplicate node ID: ${node.id}`);
    allIds.add(node.id);
  }
  assert.deepEqual(nodes['Monthly schedule'].parameters.rule.interval, [{
    field: 'months', monthsInterval: 1, triggerAtDayOfMonth: 2, triggerAtHour: 8, triggerAtMinute: 0,
  }]);
  assert.deepEqual(next('Monthly schedule'), ['Settings']);
  assert.deepEqual(next('Run manually'), ['Manual mode']);
  assert.deepEqual(next('Manual mode'), ['Settings']);
  assert.deepEqual(next('Settings'), ['Report month']);
  assert.equal(settings.test_month, '');
  assert.equal(code('Report month', settings).json.month, '2026-10');
  const midnight = nowAt('2026-10-31T23:30:00Z');
  assert.equal(code('Report month', settings, settings, midnight).json.month, '2026-10');
  assert.equal(code('Report month', { ...settings, test_month: '2026-09' }).json.month, '2026-10');
  const manual = code('Manual mode', { ...settings, test_month: '2026-09' }).json;
  assert.equal(code('Report month', manual).json.month, '2026-09');
  for (const invalid of ['2026-13', '2026-09-01', '2026-11']) {
    assert.throws(() => code('Report month', { ...manual, test_month: invalid }), /YYYY-MM/);
  }

  const context = code('Request context', code('Report month', settings).json).json;
  assert.equal(context.attempt, 1);
  const request = nodes['Prepare report'].parameters;
  assert.equal(request.method, 'POST');
  assert.equal(expression(request.url, { ...context, base_url: 'http://home-energy.test/' }),
    'http://home-energy.test/api/v1/reports/ev/monthly');
  assert.deepEqual(expression(request.jsonBody, context), { month: '2026-10', include_pdf: true });
  const gaps = {
    statusCode: 503,
    body: { code: 'incomplete_month', status: 'error', error: 'Source data incomplete.', retryable: true, source_issues: [
      { source: 'Usage', day: '2026-10-01' }, { source: 'Usage', day: '2026-10-02' },
      { source: 'Market prices', day: '2026-10-03' }, { source: 'Usage context', day: '2026-11-01' },
    ] },
  };
  const failure = code('Evaluate response', gaps, { ...context, attempt: 5 }).json;
  assert.deepEqual(branch('Report ready', failure), ['Retry allowed']);
  assert.deepEqual(branch('Retry allowed', failure), ['Wait 10 minutes']);
  assert.deepEqual(nodes['Wait 10 minutes'].parameters, { amount: 10, unit: 'minutes' });
  assert.deepEqual(next('Wait 10 minutes'), ['Request context']);
  const retry = code('Request context', failure, failure, nowAt('2026-12-02T07:00:00Z')).json;
  assert.equal(retry.month, '2026-10');
  assert.equal(retry.attempt, 6);
  const exhausted = code('Evaluate response', gaps, retry).json;
  assert.deepEqual(branch('Retry allowed', exhausted), ['Send admin alert']);
  assert.deepEqual(next('Send admin alert'), ['Report failed']);
  assert.match(exhausted.error, /Usage: 2026-10-01, 2026-10-02\n- Market prices: 2026-10-03\n- Usage context: 2026-11-01/);
  assert.match(nodes['Send admin alert'].parameters.content, /\$json\.error/);
  assert(code('Evaluate response', {}, context).json.can_retry);

  const pdf = Buffer.from('%PDF-1.4\nfixture\n%%EOF\n');
  const attachment = { pdf: pdf.toString('base64'), pdf_filename: 'ev-laden-2026-10.pdf', pdf_mime_type: 'application/pdf' };
  const empty = {
    month: context.month, status: 'complete', timezone: 'Europe/Brussels', session_count: 0,
    with_ev_eur_incl_vat: '20.00', without_ev_eur_incl_vat: '20.00',
    charging_kwh: '0.000', cost_eur_incl_vat: '0.00', average_eur_per_kwh_incl_vat: null, sessions: [],
    ev_model: { power_kw: '2.159', method: 'fixed_reference', clean_stops: 4, measured_from: '2026-08-01', measured_through: '2026-09-30' },
  };
  const evaluate = body => code('Evaluate response', { statusCode: 200, body }, context).json;
  assert.deepEqual(branch('Report ready', evaluate({ ...empty, ...attachment })), ['Decode PDF']);
  const decode = nodes['Decode PDF'];
  assert.equal(decode.type, 'n8n-nodes-base.convertToFile');
  assert.equal(decode.parameters.operation, 'toBinary');
  const render = body => {
    const evaluated = evaluate({ ...body, ...attachment });
    const base64 = decode.parameters.sourceProperty.split('.').reduce((value, key) => value[key], evaluated);
    const bytes = Buffer.from(base64, 'base64');
    assert.equal(bytes.subarray(0, 5).toString(), '%PDF-');
    assert.deepEqual(bytes, pdf);
    const binary = { [decode.parameters.binaryPropertyName]: {
      data: base64, fileName: expression(decode.parameters.options.fileName, evaluated),
      mimeType: decode.parameters.options.mimeType,
    } };
    assert.equal(binary.pdf_file.fileName, attachment.pdf_filename);
    assert.equal(binary.pdf_file.mimeType, attachment.pdf_mime_type);
    const result = code('Render Discord report', {}, evaluated, clock, binary);
    assert.equal(result.binary, binary);
    return result.json;
  };
  const emptyReport = render(empty);
  assert.match(emptyReport.content, /\*\*0\*\* laadsessies.*\*\*0,000 kWh\*\*/);
  assert.match(emptyReport.content, /Gemiddeld incl\. btw \*\*—\*\*/);
  assert.match(emptyReport.content, /Laadvermogen \*\*2,159 kW\*\* · vaste schatting/);
  assert(!evaluate({ ...empty, ...attachment, session_count: 1 }).complete);
  for (const body of [empty, { ...empty, ...attachment, pdf: 'iVBORw0KGgo=' },
    { ...empty, ...attachment, pdf: 'JVBERi0!' }, { ...empty, ...attachment, pdf_mime_type: 'image/png' },
    { ...empty, ...attachment, pdf_filename: 'ev-laden-2026-09.pdf' }]) {
    const invalid = evaluate(body);
    assert.deepEqual(branch('Report ready', invalid), ['Retry allowed']);
    assert.deepEqual(branch('Retry allowed', invalid), ['Send admin alert']);
    assert.match(invalid.error, /valid PDF/);
  }

  const sessions = Array.from({ length: 31 }, (_, i) => ({
    observed_start: `2026-10-${String(i + 1).padStart(2, '0')}T02:00:00+02:00`,
    observed_end: `2026-10-${String(i + 1).padStart(2, '0')}T04:00:00+02:00`,
    charging_kwh: '4.318', average_dynamic_eur_per_kwh: `0.${String(i).padStart(4, '0')}`,
  }));
  sessions[0] = { ...sessions[0], observed_start: '2026-09-30T22:00:00+02:00',
    continues_from_previous_month: true, touches_context_start: true };
  sessions[24].observed_end = '2026-10-25T03:00:00+01:00';
  sessions[30] = { ...sessions[30], observed_end: '2026-11-01T02:00:00+01:00',
    continues_into_next_month: true, touches_context_end: true };
  const rendered = render({ ...empty, sessions, session_count: sessions.length, charging_kwh: '133.858',
    with_ev_eur_incl_vat: '60.00', cost_eur_incl_vat: '40.00', average_eur_per_kwh_incl_vat: '0.2988',
    ev_model: { ...empty.ev_model, power_kw: '2.178', method: 'median_clean_stop_drop', clean_stops: 11 } });
  assert.deepEqual(rendered.content.split('\n'), [
    '**EV-laden · oktober 2026**', '**31** laadsessies · **133,858 kWh** geschat',
    'Laadvermogen **2,178 kW** · mediaan van 11 laadstops in augustus en september',
    'Met EV **€ 60,00** · zonder EV **€ 20,00**',
    'Geschatte laadkosten incl. btw **€ 40,00**', 'Gemiddeld incl. btw **€ 0,2988/kWh**',
    '-# Zelfde injectievergoeding · excl. capaciteitstarief en nettariefplafond',
  ]);
  assert.deepEqual(next('Decode PDF'), ['Render Discord report']);
  assert.deepEqual(next('Render Discord report'), ['Send monthly report']);
  assert.deepEqual(nodes['Send monthly report'].parameters.files.values,
    [{ inputFieldName: decode.parameters.binaryPropertyName }]);
  assert.equal(nodes['Send admin alert'].parameters.files, undefined);
  const discord = monthly.nodes.filter(node => node.type === 'n8n-nodes-base.discord');
  assert.equal(discord.length, 2);
  for (const node of discord) {
    assert.equal(node.parameters.operation, 'send');
    assert.equal(node.parameters.channelId.value,
      node.name === 'Send admin alert' ? '1532856135546044607' : '1587558040419303608');
  }
  assert.equal(expression(nodes['Send monthly report'].parameters.content, rendered), rendered.content);
  console.log('PASS monthly-ev-cost.json: Brussels month selection, bounded retries, source dates, one Dutch summary and one PDF');
}
