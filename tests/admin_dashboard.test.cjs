const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/admin/admin.js'), 'utf8');
const response = (payload, status = 200) => new Response(JSON.stringify(payload), { status });

function memoryStorage() {
    const items = new Map();
    return {
        items,
        getItem: key => (items.has(key) ? items.get(key) : null),
        setItem: (key, value) => { items.set(key, String(value)); },
        removeItem: key => { items.delete(key); }
    };
}

// The dashboard only starts when the page has an #app element; without a
// document it just defines its modules, which is what these tests need.
function loadAdmin(fetch, globals = {}) {
    const context = vm.createContext({
        fetch, AbortController, TypeError, Response, setTimeout, clearTimeout,
        setInterval: () => 0,
        clearInterval() {},
        console: { warn() {}, error() {} },
        window: {},
        localStorage: memoryStorage(),
        sessionStorage: memoryStorage(),
        ...globals
    });
    vm.runInContext(source, context);
    const admin = context.window.OpenFPLAdmin;
    admin.CONFIG.retryDelayMs = 1;
    admin.context = context;
    return admin;
}

test('the token is kept for the session, or on the device when remembered', () => {
    const admin = loadAdmin(async () => response({}));
    const { auth, context } = admin;

    auth.save('  secret  ', false);
    assert.equal(auth.token, 'secret');
    assert.equal(context.sessionStorage.getItem('openfpl.admin.token'), 'secret');
    assert.equal(context.localStorage.getItem('openfpl.admin.token'), null);

    auth.save('kept', true);
    assert.equal(context.localStorage.getItem('openfpl.admin.token'), 'kept');
    auth.token = null;
    context.sessionStorage.removeItem('openfpl.admin.token');
    assert.equal(auth.load(), 'kept');

    auth.clear();
    assert.equal(auth.load(), null);
    assert.deepEqual({ ...auth.headers() }, {});
});

test('requests carry the bearer token, a JSON body and the query string', async () => {
    const calls = [];
    const admin = loadAdmin(async (url, init) => {
        calls.push({ url, init });
        return response({ ok: true });
    });
    admin.auth.save('secret', false);

    const result = await admin.api.post('/api/admin/simulate', { gameweek: 3 }, { force: true, empty: '' });

    assert.deepEqual({ ...result }, { ok: true });
    assert.equal(calls[0].url, '/api/admin/simulate?force=true');
    assert.equal(calls[0].init.method, 'POST');
    assert.equal(calls[0].init.headers.Authorization, 'Bearer secret');
    assert.equal(calls[0].init.headers['Content-Type'], 'application/json');
    assert.equal(calls[0].init.body, '{"gameweek":3}');
    assert.equal(calls[0].init.cache, 'no-store');
});

test('public calls can skip the token', async () => {
    let headers;
    const admin = loadAdmin(async (url, init) => { headers = init.headers; return response({}); });
    admin.auth.save('secret', false);
    await admin.api.get('/api/scout', { gameweek: 3 }, { useAuth: false });
    assert.equal(headers.Authorization, undefined);
});

test('GETs retry gateway errors and network failures; POSTs never retry', async () => {
    let requests = 0;
    const admin = loadAdmin(async () => {
        requests++;
        if (requests === 1) return new Response('Bad gateway', { status: 502 });
        if (requests === 2) throw new TypeError('Failed to fetch');
        return response({ fine: true });
    });
    assert.equal((await admin.api.get('/api/admin/overview')).fine, true);
    assert.equal(requests, 3);

    requests = 0;
    const failing = loadAdmin(async () => { requests++; return new Response('nope', { status: 503 }); });
    await assert.rejects(failing.api.post('/api/admin/predictions/recompute'), { status: 503 });
    assert.equal(requests, 1);
});

test('a rejected token signs the owner out; FastAPI details become the message', async () => {
    let signedOut = 0;
    const admin = loadAdmin(async (url) => (url.includes('overview')
        ? response({ detail: 'Invalid API key' }, 401)
        : response({ detail: [{ msg: 'field required' }, { msg: 'too large' }] }, 422)));
    admin.api.onUnauthorized = () => { signedOut++; };

    await assert.rejects(admin.api.get('/api/admin/overview'), { status: 401 });
    assert.equal(signedOut, 1);
    await assert.rejects(admin.api.get('/api/admin/models'), { status: 422, message: 'field required; too large' });
    assert.equal(signedOut, 1);
});

test('formatting helpers are safe with missing values', () => {
    const { utils } = loadAdmin(async () => response({}));
    assert.equal(utils.fmt(null), '–');
    assert.equal(utils.fmt(1234.567, 2), '1,234.57');
    assert.equal(utils.fmtPct(0.125, 1), '12.5%');
    assert.equal(utils.fmtSigned(-1.5, 1), '−1.5');
    assert.equal(utils.fmtSigned(0, 1), '±0.0');
    assert.equal(utils.fmtBytes(1536), '1.5 KB');
    assert.equal(utils.fmtDuration(3725), '1h 2m');
    assert.equal(utils.fmtCompact(12500), '12.5K');
    assert.equal(utils.averageLabel(3), '3-match average');
    assert.equal(utils.averageLabel(undefined), 'Recent-match average');
    assert.equal(utils.escapeHtml('<img src=x onerror="a">'), '&lt;img src=x onerror=&quot;a&quot;&gt;');
    assert.equal(utils.qs({ a: 1, b: null, c: '', d: 'x y' }), '?a=1&d=x%20y');
    assert.equal(utils.csv([{ a: 'x,y', b: 'say "hi"' }], ['a', 'b']), 'a,b\n"x,y","say ""hi"""');
    assert.equal(utils.positionName('Midfielder'), 'MID');
    assert.equal(utils.positionName(1), 'GK');
});

test('axis ticks always cover the data', () => {
    const { charts } = loadAdmin(async () => response({}));
    for (const [low, high] of [[0, 15.2], [3.9, 15.8], [0.55, 0.71], [0, 1], [-2.4, 3.3], [5, 5]]) {
        const ticks = charts.niceTicks(low, high, 5);
        assert.ok(ticks[0] <= low, `${ticks} starts above ${low}`);
        assert.ok(ticks[ticks.length - 1] >= high, `${ticks} ends below ${high}`);
        assert.ok(ticks.length <= 12);
    }
});

test('ensemble labels describe recorded weighting and tolerate older forecasts', () => {
    const { utils } = loadAdmin(async () => response({}));
    assert.equal(utils.ensembleLabel({ strategy: 'model-ensemble' }), '');
    assert.equal(utils.ensembleLabel({ strategy: 'ownership-cold-start' }), '');
    assert.equal(utils.ensembleLabel({ ensemble_method: 'mean', ensemble_weighting: 'model' }), 'mean · model weights');
    const median = { ensemble_method: 'median', ensemble_weighting: 'equal' };
    assert.equal(utils.ensembleLabel(median), 'median · equal weights');
    assert.equal(utils.ensembleLabel({ ...median, weights: { a: 0.01, b: 1 } }), 'median · custom weights');
});

test('service health only degrades on server errors, not rejected requests', () => {
    const { app } = loadAdmin(async () => response({}));
    const base = {
        models: { enabled: 4, minimum_successful: 3 },
        last_inference: { failed_models: {} },
        requests: { total_requests: 100, server_errors: 0, client_errors: 40 },
        upstream: {},
        archive: { last_result: { status: 'saved' } }
    };
    assert.equal(app.healthOf(base).kind, 'good');
    assert.equal(app.healthOf({ ...base, requests: { total_requests: 100, server_errors: 10 } }).kind, 'warning');
    assert.equal(app.healthOf({ ...base, last_inference: { failed_models: { mlp: 'boom' } } }).kind, 'warning');
    assert.equal(app.healthOf({ ...base, models: { enabled: 2, minimum_successful: 3 } }).kind, 'critical');
});

test('pitch rows group starters by position and keep the bench order', () => {
    const { ui } = loadAdmin(async () => response({}));
    const players = [
        { id: 1, element_type: 1 }, { id: 2, element_type: 'Defender' }, { id: 3, element_type: 'Defender' },
        { id: 4, element_type: 2 }, { id: 5, position: 'MID' }, { id: 6, element_type: 3 }, { id: 7, element_type: 3 },
        { id: 8, element_type: 3 }, { id: 9, element_type: 4 }, { id: 10, element_type: 4 }, { id: 11, element_type: 3 },
        { id: 14, element_type: 2 }, { id: 12, element_type: 1 }, { id: 15, element_type: 4 }, { id: 13, element_type: 3 }
    ];
    const { rows, bench } = ui.pitchRows(players, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]);
    const plain = value => JSON.parse(JSON.stringify(value));
    assert.deepEqual(plain(rows.map(row => row.map(player => player.id))), [[1], [2, 3, 4], [5, 6, 7, 8, 11], [9, 10]]);
    assert.deepEqual(plain(bench.map(player => player.id)), [14, 12, 15, 13]);
});

/* A working squad of 15: ids 1-15 in FPL slot order (1-4-4-2, bench GK, DEF, MID, FWD). */
const LAYOUT = [1, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 1, 2, 3, 4];
function publishedTeam() {
    return {
        entry_id: 77,
        gameweek: 12,
        picks_gameweek: 11,
        published_picks: LAYOUT.map((_, index) => ({ id: index + 1, position: index + 1, is_captain: index === 5, is_vice_captain: index === 6 })),
        squad: LAYOUT.map((position, index) => ({ id: index + 1, web_name: `P${index + 1}`, team_name: `Club ${index + 1}`, element_type: position, price: 5.0 })),
    };
}
const plain = (value) => JSON.parse(JSON.stringify(value));
const order = (value) => plain([...value.picks].sort((a, b) => a.position - b.position).map((pick) => pick.id));

test('a working squad starts from the published picks and survives storage', () => {
    const admin = loadAdmin(async () => response({}));
    const { draft } = admin;
    const value = draft.fromPublished(publishedTeam());
    assert.equal(value.gameweek, 12);
    assert.equal(value.base_picks_gameweek, 11);
    assert.equal(draft.formationOk(value), true);
    assert.equal(draft.formation(value), '4-4-2');
    draft.save(77, value);
    const loaded = draft.load(77);
    assert.deepEqual(order(loaded), order(value));
    assert.ok(loaded.updated_at);
    admin.context.localStorage.setItem('openfpl.admin.draft.v1.78', '{"version":1,"picks":"broken"}');
    assert.equal(draft.load(78), null);
    draft.clear(77);
    assert.equal(draft.load(77), null);
});

test('substitutions keep a legal formation and pass the armband on', () => {
    const { draft } = loadAdmin(async () => response({}));
    const value = draft.fromPublished(publishedTeam());
    // The captain (P6, MID) comes off for the bench defender (P13): 5-3-2 is legal.
    const swapped = draft.swap(value, 6, 13);
    assert.equal(swapped.error, undefined);
    const picks = Object.fromEntries(swapped.draft.picks.map((pick) => [pick.id, pick]));
    assert.ok(picks[13].position <= 11 && picks[13].is_captain);
    assert.ok(picks[6].position > 11 && !picks[6].is_captain);
    assert.equal(draft.formation(swapped.draft), '5-3-2');
    assert.deepEqual(order(value), Array.from({ length: 15 }, (_, index) => index + 1)); // input untouched
    // A keeper only swaps with the keeper; a 3rd forward off for a defender breaks 1+ FWD? no: 2 FWD start.
    assert.match(draft.swap(value, 1, 13).error, /goalkeeper/);
    assert.equal(draft.swap(value, 1, 12).error, undefined);
    const noForward = draft.swap(draft.swap(value, 10, 13).draft, 11, 14);
    assert.match(noForward.error, /illegal formation/);
    assert.match(draft.swap(value, 2, 3).error, /already in the starting XI/);
});

test('bench order, armband and chip edits', () => {
    const { draft } = loadAdmin(async () => response({}));
    const value = draft.fromPublished(publishedTeam());
    const moved = draft.moveBench(value, 15, -1).draft;
    assert.deepEqual(order(moved).slice(11), [12, 13, 15, 14]);
    assert.match(draft.moveBench(value, 13, -1).error, /end of the bench/);
    assert.match(draft.moveBench(value, 12, 1).error, /outfield/);
    const benchSwap = draft.swap(value, 13, 15).draft;
    assert.deepEqual(order(benchSwap).slice(11), [12, 15, 14, 13]);

    const captain = draft.setRole(value, 7, 'is_captain').draft; // the vice becomes captain
    const roles = (item) => plain(item.picks.filter((pick) => pick.is_captain || pick.is_vice_captain).map((pick) => [pick.id, pick.is_captain ? 'C' : 'V']).sort());
    assert.deepEqual(roles(captain), [[6, 'V'], [7, 'C']]);
    assert.deepEqual(roles(draft.setRole(value, 9, 'is_vice_captain').draft), [[6, 'C'], [9, 'V']]);
    assert.match(draft.setRole(value, 13, 'is_captain').error, /starter/);
    assert.equal(draft.setChip(value, '3xc').draft.chip, '3xc');
    assert.equal(draft.setChip(value, 'nonsense').draft.chip, null);
    assert.equal(draft.setPurchasePrice(value, 3, 4.55).draft.purchase_prices[3], 4.6);
    assert.equal(draft.setPurchasePrice(draft.setPurchasePrice(value, 3, 4.5).draft, 3, null).draft.purchase_prices[3], undefined);
});

test('transfers chain, undo and are sent as plain picks', () => {
    const { draft } = loadAdmin(async () => response({}));
    const value = draft.fromPublished(publishedTeam());
    const striker = { id: 101, web_name: 'New', team_name: 'Club X', element_type: 4, price: 7.5 };
    const one = draft.transfer(value, 10, striker).draft;
    assert.ok(one.picks.some((pick) => pick.id === 101));
    assert.deepEqual(plain(one.transfers), [{ out: 10, in: 101 }]);
    assert.match(draft.transfer(one, 11, striker).error, /already in your squad/);
    assert.match(draft.transfer(value, 2, striker).error, /same position/);
    // Selling the new striker for another one keeps a single transfer from P10.
    const chained = draft.transfer(one, 101, { id: 102, web_name: 'Other', element_type: 'FWD', price: 6 }).draft;
    assert.deepEqual(plain(chained.transfers), [{ out: 10, in: 102 }]);
    const undone = draft.undoTransfer(chained, 102).draft;
    assert.deepEqual(plain(undone.transfers), []);
    assert.deepEqual(order(undone), order(value));
    assert.match(draft.undoTransfer(value, 5).error, /isn't a transfer/);

    const request = draft.toRequest(draft.setField(draft.setField(one, 'free_transfers', 2).draft, 'transfers_made', 2).draft);
    assert.deepEqual(Object.keys(request).sort(), ['bank_override', 'chip', 'free_transfers', 'picks', 'purchase_prices', 'transfers_made']);
    assert.equal(request.transfers_made, 2);
    assert.equal(request.free_transfers, 2);
    assert.deepEqual(Object.keys(request.picks[0]).sort(), ['id', 'is_captain', 'is_vice_captain', 'position']);
});

test('a working squad closes with its deadline and goes once FPL shows the team', () => {
    const admin = loadAdmin(async () => response({}));
    const { draft } = admin;
    const value = draft.fromPublished(publishedTeam());
    assert.equal(draft.status(value, { nextOpen: 12, latestPicks: 11 }), 'active');
    // Past the deadline, but FPL hasn't published the GW12 picks yet: kept.
    assert.equal(draft.status(value, { nextOpen: 13, latestPicks: 11 }), 'closed');
    assert.equal(draft.status(value, { nextOpen: 13, latestPicks: 12 }), 'published');
    assert.equal(draft.status(null, { nextOpen: 40 }), null);
    // A closed squad has its own slot, so a new working squad can't overwrite it.
    draft.saveClosed(77, value);
    draft.save(77, { ...value, gameweek: 13 });
    assert.equal(draft.loadClosed(77).gameweek, 12);
    assert.equal(draft.load(77).gameweek, 13);
    draft.clearClosed(77);
    assert.equal(draft.loadClosed(77), null);
    assert.equal(draft.load(77).gameweek, 13);
});

test('export and import round trip, and foreign files are refused', () => {
    const { draft } = loadAdmin(async () => response({}));
    const value = draft.fromPublished(publishedTeam());
    const text = draft.exportJson(value, { 5: { lock: true, web_name: 'P5' }, 9: { junk: 1 } });
    const back = draft.importJson(text);
    assert.deepEqual(order(back.draft), order(value));
    assert.deepEqual(plain(back.overrides), { 5: { lock: true, web_name: 'P5' } });
    assert.throws(() => draft.importJson('{"kind":"something-else"}'), /isn't an OpenFPL/);
    assert.throws(() => draft.importJson(JSON.stringify({ kind: 'openfpl-working-squad', draft: { version: 1 } })), /damaged/);
});

test('personal overrides: locks exclude bans, availability expires with its gameweek', () => {
    const { overrides } = loadAdmin(async () => response({}));
    let all = overrides.set({}, 5, { lock: true, web_name: 'P5' }, 12);
    all = overrides.set(all, 5, { ban: true }, 12);
    assert.deepEqual(plain(all[5]), { ban: true, web_name: 'P5' });
    all = overrides.set(all, 7, { availability: 150, xp_pct: 80 }, 12);
    assert.deepEqual(plain(all[7]), { availability: 100, xp_pct: 80, set_for_gw: 12 });
    all = overrides.set(all, 8, { xp_pct: 100 }, 12);
    all = overrides.set(all, 8, { xp_pct: null }, 12);
    assert.equal(all[8], undefined); // nothing left to keep
    assert.deepEqual(plain(overrides.toRequest(all)), {
        5: { lock: false, ban: true, availability: null, xp_pct: null },
        7: { lock: false, ban: false, availability: 100, xp_pct: 80 },
    });
    const same = overrides.expire(all, 12);
    assert.deepEqual(plain(same.expired), []);
    const later = overrides.expire(all, 13);
    assert.deepEqual(plain(later.expired), [{ id: 7, availability: 100, set_for_gw: 12 }]);
    assert.deepEqual(plain(later.overrides[7]), { xp_pct: 80, set_for_gw: 12 });
    assert.equal(overrides.remove(all, 5)[5], undefined);
    assert.ok(all[5], 'remove returns a copy');
});

test('alerts list what changed since the last snapshot', () => {
    const { alerts } = loadAdmin(async () => response({}));
    const before = [
        { id: 1, web_name: 'A', status: 'a', news: '', chance_of_playing_next_round: null, price: 7.0 },
        { id: 2, web_name: 'B', status: 'a', news: '', chance_of_playing_next_round: null, price: 5.5 },
    ];
    const snapshot = alerts.snapshot(before, new Date('2026-11-01T10:00:00Z'));
    assert.equal(snapshot.at, '2026-11-01T10:00:00.000Z');
    const after = [
        { ...before[0], status: 'd', news: 'Knock - 75% chance of playing', chance_of_playing_next_round: 75 },
        { ...before[1], price: 5.6 },
        { id: 3, web_name: 'New', status: 'a', news: '', price: 6.0 },
    ];
    const changes = plain(alerts.diff(snapshot, after));
    assert.deepEqual(changes.map((item) => [item.id, item.kind]), [[1, 'news'], [1, 'status'], [1, 'chance'], [2, 'price']]);
    assert.equal(changes[1].text, 'A: available → doubtful');
    assert.equal(changes[2].text, 'A: chance of playing no flag → 75%');
    assert.equal(changes[3].delta, 0.1);
    assert.deepEqual(plain(alerts.diff(null, after)), []);
});

test('sortable headers flip direction, and new columns start sensibly', () => {
    const { ui } = loadAdmin(async () => response({}));
    const plain = (value) => JSON.parse(JSON.stringify(value));
    assert.deepEqual(plain(ui.nextSort('xp', 'desc', { key: 'xp', num: true })), { sortKey: 'xp', sortDir: 'asc' });
    assert.deepEqual(plain(ui.nextSort('xp', 'asc', { key: 'name' })), { sortKey: 'name', sortDir: 'asc' });
    assert.deepEqual(plain(ui.nextSort('name', 'asc', { key: 'price', num: true })), { sortKey: 'price', sortDir: 'desc' });
});

test('Tab wraps around inside the open drawer', () => {
    const { drawer } = loadAdmin(async () => response({}));
    const [close, first, last] = ['close', 'first', 'last'];
    const items = [close, first, last];
    assert.equal(drawer.nextFocus(items, last, false), close);
    assert.equal(drawer.nextFocus(items, close, true), last);
    assert.equal(drawer.nextFocus(items, first, false), null); // the browser moves on
    assert.equal(drawer.nextFocus(items, 'outside', false), close);
    assert.equal(drawer.nextFocus(items, 'outside', true), last);
    assert.equal(drawer.nextFocus([], close, false), null);
});

/* One official fixture-stats row, in the real shape (xG and friends are strings). */
function statRow(element, name, values = {}) {
    return {
        minutes: 90, starts: 1, total_points: 2, goals_scored: 0, assists: 0, own_goals: 0,
        penalties_saved: 0, penalties_missed: 0, yellow_cards: 0, red_cards: 0, saves: 0,
        bonus: 0, bps: 10, clean_sheets: 0, goals_conceded: 1, influence: '0.0', creativity: '0.0',
        threat: '0.0', ict_index: '0.0', expected_goals: '0.00', expected_assists: '0.00',
        expected_goal_involvements: '0.00', expected_goals_conceded: '0.80', defensive_contribution: 0,
        clearances_blocks_interceptions: 0, recoveries: 0, tackles: 0, element, fixture: 108,
        player: name ? { id: element, web_name: name, element_type: 3, team_name: 'Club' } : null,
        ...values,
    };
}

test('a fixture\'s stats become a match report', () => {
    const { fixtureStats } = loadAdmin(async () => response({}));
    const plain = (value) => JSON.parse(JSON.stringify(value));
    const payload = {
        h: [
            statRow(1, 'Keeper', { saves: 4, element_type: 1, total_points: 3, bps: 20 }),
            statRow(2, 'Striker', { goals_scored: 2, expected_goals: '1.10', total_points: 13, bps: 54, bonus: 3 }),
            statRow(3, 'Winger', { assists: 1, expected_assists: '0.40', yellow_cards: 1, total_points: 4, bps: 30, bonus: 1, starts: 0, minutes: 25 }),
            statRow(4, 'Bench', { minutes: 0, starts: 0, total_points: 0, bps: 0 }),
        ],
        a: [
            statRow(11, 'Defender', { own_goals: 1, red_cards: 1, total_points: -1, bps: 2 }),
            statRow(12, 'Forward', { goals_scored: 1, expected_goals: '0.75', total_points: 7, bps: 31, bonus: 2 }),
            statRow(13, null, { total_points: 1, bps: 29 }),
        ],
    };
    const fixture = { home_team: { name: 'Home FC', score: 3 }, away_team: { name: 'Away FC', score: 1 } };
    const report = fixtureStats.summarise(payload, fixture);

    assert.deepEqual(plain(report.home.players.map((row) => row.name)), ['Striker', 'Winger', 'Keeper']);
    assert.deepEqual(plain(report.home.unused.map((row) => row.name)), ['Bench']);
    assert.deepEqual(plain(report.away.players.map((row) => row.name)), ['Forward', '#13', 'Defender']); // no player record: the id
    assert.equal(report.home.players[1].started, false);
    // xG strings are numbers; own goals count for the other side, so the score reconciles.
    assert.equal(report.home.totals.expected_goals, 1.1);
    assert.equal(report.away.totals.expected_goals, 0.75);
    assert.equal(report.home.totals.goals, 3);
    assert.equal(report.away.totals.goals, 1);
    assert.equal(report.home.totals.saves, 4);
    assert.equal(fixtureStats.names(report.home.events.goals), 'Striker ×2');
    assert.deepEqual(plain(report.home.events.yellow_cards.map((item) => item.name)), ['Winger']);
    assert.deepEqual(plain(report.away.events.red_cards.map((item) => item.name)), ['Defender']);
    assert.deepEqual(plain(report.away.events.own_goals.map((item) => item.name)), ['Defender']);
    // Bonus 3/2/1 across both sides, then the best BPS without bonus.
    assert.deepEqual(plain(report.bonus.map((row) => [row.bonus, row.name, row.side])), [[3, 'Striker', 'home'], [2, 'Forward', 'away'], [1, 'Winger', 'home']]);
    assert.equal(report.next_best.name, '#13');
    assert.equal(report.top_id, 2);
    assert.equal(report.home.players[1].cards, 1);
    assert.equal(report.away.players.find((row) => row.name === 'Defender').cards, 2);

    assert.equal(fixtureStats.summarise({ goals_scored: [] }, fixture), null);
    assert.equal(fixtureStats.summarise(null, fixture), null);
});

test('top differentials: projected, under the ownership cutoff, ranked by xP', () => {
    const { views } = loadAdmin(async () => response({}));
    const plain = (value) => JSON.parse(JSON.stringify(value));
    const player = (id, position, expected, ownership, extra = {}) => ({ id, web_name: `P${id}`, position, expected_points: expected, selected_by_percent: ownership, ...extra });
    const players = [
        player(1, 'MID', 7.5, 45.2),                       // template: too popular
        player(2, 'MID', 6.1, 9.9),
        player(3, 'FWD', 6.1, 4.0),                        // ties 2 on xP, wins on edge
        player(4, 'DEF', 5.0, 10),                         // exactly at the cutoff: out
        player(5, 'DEF', 0, 1.2, { availability_factor: 0 }), // ruled out
        player(6, 'GK', 4.2, null),                        // no ownership figure
        player(7, 'DEF', 4.8, 2.5),
        player(8, 'MID', 3.9, 0.4),
    ];
    const before = plain(players);
    const differentials = views.predictions.differentials;

    const rows = differentials(players);
    assert.deepEqual(plain(rows.map((row) => row.id)), [3, 2, 7, 8]);
    assert.ok(Math.abs(rows[0].edge - 6.1 * 0.96) < 1e-9);
    assert.ok(Math.abs(rows[1].edge - 6.1 * 0.901) < 1e-9);
    assert.deepEqual(plain(differentials(players, { maxOwnership: 5 }).map((row) => row.id)), [3, 7, 8]);
    assert.deepEqual(plain(differentials(players, { maxOwnership: 15, position: 'DEF' }).map((row) => row.id)), [4, 7]);
    assert.deepEqual(plain(differentials(players, { limit: 2 }).map((row) => row.id)), [3, 2]);
    assert.deepEqual(plain(differentials(null)), []);
    assert.deepEqual(plain(players), before); // the input rows are untouched
});

test('applying What-if live checks the whole selection before sending anything', () => {
    const { views } = loadAdmin(async () => response({}));
    const plain = (value) => JSON.parse(JSON.stringify(value));
    const payload = { models: [{ name: 'a' }, { name: 'b' }, { name: 'c' }, { name: 'd' }], ensemble: { minimum_successful_models: 3 } };

    const short = views.sandbox.liveChanges(payload, { weights: { a: 1.5, b: 0, c: 2, d: 0 } });
    assert.match(short.error, /At least 3 models must stay on live/);
    assert.match(short.error, /2 would/);

    const ok = views.sandbox.liveChanges(payload, { weights: { a: 1.5, b: 0, c: 2, d: 1 } });
    assert.equal(ok.error, null);
    assert.deepEqual(plain(ok.changes), [
        { name: 'a', enabled: true, weight: 1.5 },
        { name: 'b', enabled: false },
        { name: 'c', enabled: true, weight: 2 },
        { name: 'd', enabled: true, weight: 1 },
    ]);
    // Without a minimum in the payload, one model on is enough.
    assert.equal(views.sandbox.liveChanges({ models: payload.models }, { weights: { a: 1, b: 0, c: 0, d: 0 } }).error, null);
    assert.match(views.sandbox.liveChanges({ models: payload.models }, { weights: { a: 0, b: 0, c: 0, d: 0 } }).error, /At least 1 model/);
});

// Just enough of a page for the views to build their elements.
function fakePage() {
    class Node {
        constructor(tag = '#text', text = '') {
            Object.assign(this, { tag, own: text, children: [], style: {}, dataset: {}, listeners: {}, className: '' });
            const names = new Set();
            this.classList = { add: name => names.add(name), remove: name => names.delete(name), contains: name => names.has(name) };
        }
        get firstChild() { return this.children[0]; }
        get textContent() { return this.own + this.children.map(child => child.textContent).join(''); }
        set textContent(value) { this.children = []; this.own = String(value); }
        append(...nodes) { this.children.push(...nodes); }
        removeChild(node) { this.children = this.children.filter(child => child !== node); }
        setAttribute() {}
        addEventListener(name, listener) { this.listeners[name] = listener; }
        querySelector() { return null; }
    }
    const document = {
        createElement: tag => new Node(tag),
        createTextNode: text => new Node('#text', text),
        getElementById: () => null, querySelector: () => null, addEventListener() {}
    };
    const card = () => ({ root: new Node('section'), body: new Node('div'), actions: new Node('div') });
    return { globals: { document, Node }, card };
}

// Requests the test answers itself, in any order.
function heldRequests() {
    const held = [];
    return {
        held,
        fetch: (url, init) => new Promise((resolve, reject) => held.push({ url, body: init.body && JSON.parse(init.body), resolve, reject }))
    };
}
const settle = () => new Promise(resolve => setTimeout(resolve, 10));

test('an older outlook answer never replaces the newer one', async () => {
    const page = fakePage();
    const { held, fetch } = heldRequests();
    const admin = loadAdmin(fetch, page.globals);
    const { myteam } = admin.views;
    const shown = { chips: [], ticker: [] };
    myteam.requestBody = () => ({});
    myteam.renderChips = (target, outlook) => shown.chips.push(outlook.horizon);
    myteam.renderTicker = (target, outlook) => shown.ticker.push(outlook.horizon);
    const session = {
        entryId: 77, horizon: 5, team: { transfers_open: true }, context: { alive: () => true },
        cards: { chips: page.card(), ticker: page.card() }
    };

    const five = myteam.loadOutlook(session);
    session.horizon = 8;
    const eight = myteam.loadOutlook(session);
    await settle();
    assert.deepEqual(held.map(item => item.body.horizon), [5, 8]);
    held[1].resolve(response({ horizon: 8 }));
    await eight;
    held[0].resolve(response({ horizon: 5 }));
    await five;
    assert.deepEqual(shown, { chips: [8], ticker: [8] });

    // Nor does an older failure, and the cards stay busy until the newest ends.
    held.length = 0;
    const older = myteam.loadOutlook(session);
    const newer = myteam.loadOutlook(session);
    await settle();
    held[0].resolve(response({ detail: 'old failure' }, 422));
    await older;
    assert.doesNotMatch(session.cards.chips.body.textContent, /old failure/);
    assert.ok(session.cards.chips.root.classList.contains('loading'));
    assert.ok(session.cards.ticker.root.classList.contains('loading'));
    held[1].resolve(response({ horizon: 8 }));
    await newer;
    assert.ok(!session.cards.chips.root.classList.contains('loading'));
    assert.ok(!session.cards.ticker.root.classList.contains('loading'));
});

test('switching the reviewed gameweek shows the last one chosen', async () => {
    const page = fakePage();
    const { held, fetch } = heldRequests();
    const admin = loadAdmin(fetch, page.globals);
    const { myteam } = admin.views;
    const shown = [];
    myteam.renderReview = (target, review) => shown.push(review.gameweek);
    admin.ui.table = () => new page.globals.Node('table');
    admin.ui.kv = rows => new page.globals.Node('dl', rows[0][1]);
    const session = {
        entryId: 77, loaded: {}, managerPromise: Promise.resolve({ data: { current_event: 9 } }),
        cards: { review: page.card(), picks: page.card() }
    };

    myteam.loadReview(session, 8);
    myteam.loadReview(session, 9);
    await settle();
    const answer = (gameweek) => held.filter(item => item.url.includes(`gameweek=${gameweek}`) || item.url.includes(`/gameweeks/${gameweek}/`))
        .forEach(item => item.resolve(response({ gameweek, data: { picks: [] } })));
    answer(9);
    await settle();
    answer(8);
    await settle();
    assert.equal(held.length, 4);
    assert.deepEqual(shown, [9]);
    assert.match(session.cards.picks.body.textContent, /GW9/);
    assert.doesNotMatch(session.cards.picks.body.textContent, /GW8/);
});

test('the review shows the points of whoever wore the armband', () => {
    const page = fakePage();
    const admin = loadAdmin(async () => response({}), page.globals);
    const { Node } = page.globals;
    let tiles;
    admin.ui.tiles = items => { tiles = items.filter(Boolean); return new Node('div'); };
    admin.ui.pitch = () => new Node('div');
    const columns = [];
    admin.ui.table = (rows, cols) => { columns.push(cols.map(col => col.key)); return new Node('table'); };
    const captainTile = captain => {
        admin.views.myteam.renderReview(new Node('div'), { captain, transfers: { count: 1, free_hit: true, net: 3, since_net: null, verdict: 'paid off', items: [] } });
        return tiles.find(tile => tile.label === 'Captain');
    };

    const vice = captainTile({ id: 1, armband_id: 2, name: 'Captain', points: 0, armband_name: 'Vice', armband_points: 8, multiplier: 2, cost: 0 });
    assert.equal(vice.value, 'Vice 8×2');
    assert.match(vice.detail, /Captain did not play/);
    assert.equal(captainTile({ id: 1, armband_id: 1, name: 'Captain', points: 6, armband_name: 'Captain', armband_points: 6, multiplier: 3, cost: 0 }).value, 'Captain 6×3');
    assert.equal(captainTile({ id: 1, armband_id: null, name: 'Captain', points: 0, armband_name: null, armband_points: null, multiplier: 2, cost: 0 }).value, '–');
    // A Free Hit is judged on its own week only.
    assert.doesNotMatch(tiles.find(tile => tile.label === 'Transfers').detail, /since/);
    assert.ok(columns.every(keys => !keys.includes('since_delta')));
});

test('the optimizer and What-if keep the plan for the latest settings', async () => {
    const page = fakePage();
    const { held, fetch } = heldRequests();
    const admin = loadAdmin(fetch, page.globals);
    const { optimizerView, views } = admin;
    const answerInReverse = async (first, second, payload) => {
        assert.equal(held.length, 2);
        held[1].resolve(response(payload('new')));
        await second;
        held[0].resolve(response(payload('old')));
        await first;
        held.length = 0;
    };

    const plans = [];
    views.myteam.requestBody = () => ({ overrides: {} });
    optimizerView.results = (target, result) => plans.push(result.name);
    const inputs = bank => ({ free: { value: 1 }, bank: { value: bank }, horizon: { value: 3 }, max: { value: 2 } });
    const planCard = page.card();
    const session = { entryId: 77 };
    await answerInReverse(
        optimizerView.run(session, inputs(1), planCard), optimizerView.run(session, inputs(5), planCard), name => ({ name }));
    assert.deepEqual(plans, ['new']);

    const totals = [];
    views.sandbox.request = () => ({});
    admin.ui.tiles = items => { totals.push(items[0].value); return new page.globals.Node('div'); };
    admin.ui.table = () => new page.globals.Node('table');
    admin.ui.pitch = () => new page.globals.Node('div');
    const results = page.card();
    const total = { new: 60, old: 50 };
    await answerInReverse(
        views.sandbox.run(results), views.sandbox.run(results), name => ({ diff: { projected_total_sandbox: total[name] } }));
    assert.deepEqual(totals, ['60.00']);
});

test('utils.latest tells only the newest call to go on', () => {
    const { utils } = loadAdmin(async () => response({}));
    const start = utils.latest();
    const first = start();
    assert.ok(first());
    const second = start();
    assert.ok(!first());
    assert.ok(second());
    assert.ok(utils.latest()()(), 'separate loaders do not affect each other');
    assert.ok(second());
});

test('a slow player search never replaces a newer one', async () => {
    const page = fakePage();
    const { held, fetch } = heldRequests();
    const admin = loadAdmin(fetch, page.globals);
    admin.utils.debounce = fn => fn;
    const box = admin.ui.playerSearch(() => {});
    const [input, results] = box.children;
    const type = value => { input.value = value; input.listeners.input(); };
    type('sa');
    type('salah');
    await settle();
    held[1].resolve(response({ results: [{ web_name: 'Salah' }] }));
    await settle();
    held[0].resolve(response({ results: [{ web_name: 'Saka' }] }));
    await settle();
    assert.match(results.textContent, /Salah/);
    assert.doesNotMatch(results.textContent, /Saka/);
});
