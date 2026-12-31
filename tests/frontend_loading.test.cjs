const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/script.js'), 'utf8');
const events = [{ id: 1, is_current: true, deadline_time: '2026-11-07T10:00:00Z' }];
const squad = {
    gameweek: 1,
    frozen: true,
    scout_team: [{ id: 1, web_name: 'Player', team_name: 'Arsenal', element_type: 'Midfielder', expected_points: 6 }]
};
const response = (payload, status = 200) => new Response(JSON.stringify(payload), { status });

function deferred() {
    let resolve;
    const promise = new Promise(done => { resolve = done; });
    return { promise, resolve };
}

function abortError() {
    const error = new Error('Request aborted');
    error.name = 'AbortError';
    return error;
}

// Resolves after `delayMs` unless the request is aborted first.
function slowResponse(signal, payload, delayMs) {
    return new Promise((resolve, reject) => {
        const timer = setTimeout(() => resolve(response(payload)), delayMs);
        signal.addEventListener('abort', () => {
            clearTimeout(timer);
            reject(abortError());
        }, { once: true });
    });
}

async function until(predicate) {
    while (!predicate()) await new Promise(resolve => setImmediate(resolve));
}

function fakeClassList() {
    const names = new Set();
    return {
        add: (...items) => items.forEach(name => names.add(name)),
        remove: (...items) => items.forEach(name => names.delete(name)),
        toggle(name, force) {
            const on = force === undefined ? !names.has(name) : Boolean(force);
            if (on) names.add(name); else names.delete(name);
            return on;
        },
        contains: name => names.has(name)
    };
}

// Just enough DOM for the dashboard renderer to run.
function fakeElement() {
    return {
        hidden: false, disabled: false, textContent: '', innerHTML: '', value: '', title: '',
        dataset: {},
        style: { setProperty() {}, removeProperty() {} },
        classList: fakeClassList(),
        setAttribute() {}, removeAttribute() {}, addEventListener() {}, focus() {},
        appendChild() {},
        querySelectorAll: () => []
    };
}

function fakeDocument() {
    const elements = new Map();
    return {
        getElementById(id) {
            if (!elements.has(id)) elements.set(id, fakeElement());
            return elements.get(id);
        },
        querySelectorAll: () => [],
        createElement: () => fakeElement(),
        createRange: () => ({ selectNodeContents() {}, getBoundingClientRect: () => ({ width: 0 }) }),
        addEventListener() {}
    };
}

function loadApp(fetch, globals = {}) {
    const document = fakeDocument();
    const context = vm.createContext({
        fetch, AbortController, TypeError, setTimeout, clearTimeout,
        // A real deadline countdown interval would keep the test process alive.
        setInterval: () => 0,
        clearInterval() {},
        requestAnimationFrame: () => 0,
        console: { warn() {}, error() {} },
        document,
        window: {},
        ...globals
    });
    vm.runInContext(source, context);
    const app = context.window.FPLScoutApp;
    app.document = document;
    app.CONFIG.retryDelayMs = 1;
    app.appState.events = events;
    app.appState.eventsCache = events;
    app.appState.eventsTimestamp = Date.now();
    return app;
}

test('a gateway error and a network failure recover without refreshing', async () => {
    let requests = 0;
    const app = loadApp(async () => {
        requests++;
        if (requests === 1) return new Response('Bad gateway', { status: 502 });
        if (requests === 2) throw new TypeError('Failed to fetch');
        return response(squad);
    });

    const result = await app.utils.fetchJson('/api/scout');

    assert.equal(requests, 3);
    assert.equal(result.scout_team[0].expected_points, 6);
});

test('validation errors are shown without retrying', async () => {
    let requests = 0;
    const app = loadApp(async () => {
        requests++;
        return response({ detail: 'No eligible squad' }, 422);
    });

    await assert.rejects(app.utils.fetchJson('/api/scout'), /No eligible squad/);
    assert.equal(requests, 1);
});

test('temporary failures stop after two retries', async () => {
    let requests = 0;
    const app = loadApp(async () => {
        requests++;
        return response({ detail: 'FPL temporarily unavailable' }, 503);
    });

    await assert.rejects(app.utils.fetchJson('/api/scout'), /FPL temporarily unavailable/);
    assert.equal(requests, 3);
});

test('a timed out read is aborted and retried', async () => {
    let requests = 0;
    const app = loadApp(async (_url, { signal }) => {
        requests++;
        if (requests > 1) return response({ results: events });
        return new Promise((_resolve, reject) => {
            signal.addEventListener('abort', () => {
                const error = new Error('Request timed out');
                error.name = 'AbortError';
                reject(error);
            }, { once: true });
        });
    });

    const result = await app.utils.fetchJson('/api/fpl/gameweeks', { timeoutMs: 5 });

    assert.equal(requests, 2);
    assert.equal(result.results[0].id, 1);
});

test('a timeout while reading the response body also retries', async () => {
    let requests = 0;
    const app = loadApp(async (_url, { signal }) => {
        requests++;
        if (requests > 1) return response({ results: events });
        return {
            ok: true,
            status: 200,
            json: () => new Promise((_resolve, reject) => {
                signal.addEventListener('abort', () => {
                    const error = new Error('Body download timed out');
                    error.name = 'AbortError';
                    reject(error);
                }, { once: true });
            })
        };
    });

    const result = await app.utils.fetchJson('/api/fpl/gameweeks', { timeoutMs: 5 });

    assert.equal(requests, 2);
    assert.equal(result.results[0].id, 1);
});

test('the saved squad is published before slow fixtures', { timeout: 2000 }, async () => {
    const fixtures = deferred();
    const published = deferred();
    const app = loadApp(async url => {
        if (url.startsWith('/api/scout?')) return response(squad);
        if (url.startsWith('/api/fpl/fixtures')) return fixtures.promise;
        throw new Error('Unexpected endpoint: ' + url);
    });
    const loading = app.dataLoader.loadDashboard(1, false, published.resolve);

    const initial = await published.promise;
    assert.equal(initial.scout_team[0].expected_points, 6);
    assert.equal(initial.fixturesLoading, true);

    fixtures.resolve(response({ results: [] }));
    const complete = await loading;
    assert.equal(complete.scout_team[0].position, 'Midfielder');
    assert.equal(complete.fixturesAvailable, true);
    assert.equal(app.appState.dashboardCache.get(1), complete);
});

test('squad players keep the official details the squad arrives with, without a player list', async () => {
    const requested = [];
    const app = loadApp(async url => {
        requested.push(url);
        if (url.startsWith('/api/scout?')) {
            return response({
                ...squad,
                scout_team: [{
                    ...squad.scout_team[0], team_id: 1, position: 'Midfielder',
                    price: 7.5, selected_by_percent: 12.3, status: 'd', news: 'Knock'
                }]
            });
        }
        if (url.startsWith('/api/fpl/fixtures')) {
            return response({ results: [{
                id: 9, kickoff_time: '2026-11-21T15:00:00Z',
                home_team: { id: 1, name: 'Arsenal', short_name: 'ARS', difficulty: 3 },
                away_team: { id: 2, name: 'Chelsea', short_name: 'CHE', difficulty: 4 }
            }] });
        }
        throw new Error('Unexpected endpoint: ' + url);
    });

    const dashboard = await app.dataLoader.loadDashboard(1);

    const [player] = dashboard.scout_team;
    assert.equal(player.price, 7.5);
    assert.equal(player.status, 'd');
    assert.equal(player.news, 'Knock');
    assert.equal(player.fixture_id, 9);
    assert.equal(player.difficulty, 3);
    assert.equal(requested.some(url => url.startsWith('/api/fpl/players')), false);
});

test('failed metadata and fixtures do not hide a squad or poison its cache', async () => {
    let available = false;
    const calls = new Map();
    const app = loadApp(async url => {
        calls.set(url, (calls.get(url) || 0) + 1);
        if (url.startsWith('/api/scout?')) return response(squad);
        if (available) return response({ results: [] });
        return response({ detail: 'Upstream unavailable' }, 503);
    });

    const partial = await app.dataLoader.loadDashboard(1);
    assert.equal(partial.scout_team[0].id, 1);
    assert.equal(partial.fixturesAvailable, false);
    assert.equal(app.appState.dashboardCache.has(1), false);

    available = true;
    const complete = await app.dataLoader.loadDashboard(1);
    assert.equal(complete.fixturesAvailable, true);
    assert.equal(app.appState.dashboardCache.get(1), complete);
});

test('archive collection uses one independent POST while already in flight', async () => {
    const collection = deferred();
    let requests = 0;
    const app = loadApp(async (url, options) => {
        requests++;
        assert.equal(url, app.CONFIG.endpoints.syncResults);
        assert.equal(options.method, 'POST');
        return collection.promise;
    });

    const first = app.dataLoader.syncResults();
    assert.equal(app.dataLoader.syncResults(), first);
    assert.equal(requests, 1);
    collection.resolve(response({ status: 'throttled' }));
    await first;
    assert.equal(app.appState.resultsSyncPromise, null);
});

test('a failed archive POST is not retried and does not reject the UI load', async () => {
    let requests = 0;
    const app = loadApp(async () => {
        requests++;
        return response({ detail: 'Sync unavailable' }, 503);
    });

    await app.dataLoader.syncResults();

    assert.equal(requests, 1);
    assert.equal(app.appState.resultsSyncPromise, null);
});

test('team rating waits for slow inference instead of timing out', async () => {
    let requests = 0;
    const app = loadApp(async (_url, { signal }) => {
        requests++;
        return slowResponse(signal, { rating: 70, gameweek: 1 }, 20);
    });
    app.CONFIG.requestTimeoutMs = 5;

    // The same delay times out an ordinary read, so the timeout is active.
    await assert.rejects(app.utils.fetchJson('/api/fpl/gameweeks'), /timed out/);
    assert.equal(requests, 3);

    requests = 0;
    const rating = await app.dataLoader.loadTeamRating(1234567, 1);
    assert.equal(rating.rating, 70);
    assert.equal(requests, 1);
});

test('inference reads are not rerun after a server error or timeout', async () => {
    for (const status of [500, 504]) {
        let scoutRequests = 0;
        let ratingRequests = 0;
        const app = loadApp(async url => {
            if (url.startsWith('/api/scout?')) {
                scoutRequests++;
                return response({ detail: `Scout failed (${status})` }, status);
            }
            if (url.startsWith('/api/scout/team-rating')) {
                ratingRequests++;
                return response({ detail: `Rating failed (${status})` }, status);
            }
            return response({ results: [] });
        });

        await assert.rejects(app.dataLoader.loadDashboard(1), new RegExp(`Scout failed \\(${status}\\)`));
        await assert.rejects(app.dataLoader.loadTeamRating(1234567, 1), new RegExp(`Rating failed \\(${status}\\)`));
        assert.equal(scoutRequests, 1);
        assert.equal(ratingRequests, 1);
    }
});

test('a squad read still recovers from a gateway failure', async () => {
    let requests = 0;
    const app = loadApp(async url => {
        if (!url.startsWith('/api/scout?')) return response({ results: [] });
        requests++;
        return requests === 1 ? response({ detail: 'Bad gateway' }, 502) : response(squad);
    });

    const dashboard = await app.dataLoader.loadDashboard(1);

    assert.equal(requests, 2);
    assert.equal(dashboard.scout_team[0].id, 1);
});

test('gameweek controls unlock once the squad shows, and a slower load cannot overwrite a newer one', { timeout: 2000 }, async () => {
    const firstFixtures = deferred();
    const app = loadApp(async url => {
        if (url.startsWith('/api/scout?')) {
            const gameweek = Number(new URL(url, 'http://localhost').searchParams.get('gameweek'));
            return response({ ...squad, gameweek });
        }
        if (url === app.CONFIG.endpoints.syncResults) return response({ status: 'throttled' });
        if (url === app.CONFIG.endpoints.fixtures(1)) return firstFixtures.promise;
        if (url.startsWith('/api/fpl/fixtures')) return response({ results: [] });
        throw new Error('Unexpected endpoint: ' + url);
    });
    const select = app.document.getElementById('gameweek-select');

    const first = app.gameweekManager.load(1);
    assert.equal(select.disabled, true);

    // GW1's squad is shown while its fixtures still load.
    await until(() => app.appState.currentData);
    assert.equal(app.appState.currentData.fixturesLoading, true);
    assert.equal(app.appState.isLoading, false);
    assert.equal(select.disabled, false);

    await app.gameweekManager.load(2);
    assert.equal(app.appState.currentGameweek, 2);

    firstFixtures.resolve(response({ results: [] }));
    await first;

    assert.equal(app.appState.currentGameweek, 2);
    assert.equal(app.appState.currentData.gameweek, 2);
    assert.equal(app.appState.isLoading, false);
    assert.equal(select.disabled, false);
    assert.equal(app.appState.dashboardCache.get(1).gameweek, 1);
});

test('a failed Gameweek stays selected, so Try again reloads it instead of the previous squad', async () => {
    const scoutRequests = [];
    let secondAvailable = false;
    const app = loadApp(async url => {
        if (url.startsWith('/api/scout?')) {
            const gameweek = Number(new URL(url, 'http://localhost').searchParams.get('gameweek'));
            scoutRequests.push(gameweek);
            if (gameweek === 2 && !secondAvailable) return response({ detail: 'No eligible squad' }, 422);
            return response({ ...squad, gameweek });
        }
        if (url === app.CONFIG.endpoints.syncResults) return response({ status: 'throttled' });
        return response({ results: [] });
    });

    await app.gameweekManager.load(1);
    await app.gameweekManager.load(2);

    assert.equal(app.appState.currentGameweek, 2);
    assert.equal(app.appState.currentData, null);
    assert.equal(app.document.getElementById('gameweek-select').value, '2');
    assert.equal(app.document.getElementById('gameweek-info').textContent, 'Gameweek 2');

    secondAvailable = true;
    await app.interactions.retry();

    assert.deepEqual([...scoutRequests], [1, 2, 2]);
    assert.equal(app.appState.currentData.gameweek, 2);
});

test('club codes stay distinct before fixtures teach the official ones', () => {
    const app = loadApp(async () => response({}));

    assert.equal(app.utils.teamCode('Manchester City'), 'MCI');
    assert.equal(app.utils.teamCode('Manchester United'), 'MUN');
    assert.equal(app.utils.opponentCode('Man Utd (H) / Man City (A)'), 'MUN (H) / MCI (A)');
    // A club the table does not know still gets a readable code.
    assert.equal(app.utils.teamCode('Coventry'), 'COV');

    app.dataLoader.learnTeamCodes(
        [{ home_team: { id: 1, name: 'Man City', short_name: 'MC1' }, away_team: null }],
        [{ team_id: 1, team_name: 'Manchester City' }]
    );
    assert.equal(app.utils.teamCode('Manchester City'), 'MC1');
});

// The 2026/27 season's real deadlines around Christmas, with `finished`
// Gameweeks marked up to and including the one given.
const winter = (finishedTo = 0) => [
    [14, '2026-12-05T11:00:00Z'], [16, '2026-12-19T11:00:00Z'],
    [17, '2026-12-26T11:00:00Z'], [18, '2026-12-29T18:00:00Z'],
    [19, '2027-01-01T18:30:00Z'], [20, '2027-01-05T18:00:00Z'],
    [21, '2027-01-16T11:00:00Z']
].map(([id, deadline_time]) => ({ id, deadline_time, finished: id <= finishedTo }));

test('the Christmas look runs from 1 December until FPL finishes the last festive Gameweek', () => {
    const { festive } = loadApp(async () => response({}));
    const on = (time, finishedTo) => festive.current(winter(finishedTo), Date.parse(time));

    assert.equal(on('2026-11-30T23:59:59Z', 0), null);
    assert.equal(on('2026-12-01T00:00:00Z', 0), 2026);
    assert.equal(on('2026-12-25T12:00:00Z', 16), 2026);
    // New Year's Gameweek is over, but the festive programme has one more.
    assert.equal(on('2027-01-04T12:00:00Z', 19), 2026);
    assert.equal(on('2027-01-07T23:00:00Z', 19), 2026);
    // FPL marks Gameweek 20 finished: Christmas is done, whatever the time.
    assert.equal(on('2027-01-07T23:00:00Z', 20), null);
    // Even if it never does, the next deadline ends it.
    assert.equal(on('2027-01-16T10:59:59Z', 19), 2026);
    assert.equal(on('2027-01-16T11:00:00Z', 19), null);
});

test('the Christmas look follows each season\'s own Gameweeks, and needs them', () => {
    const { festive } = loadApp(async () => response({}));
    const next = winter().map(event => ({
        ...event, deadline_time: event.deadline_time.replace(/^\d{4}/, year => String(Number(year) + 1))
    }));

    assert.equal(festive.current(next, Date.parse('2027-08-20T12:00:00Z')), null);
    assert.equal(festive.current(next, Date.parse('2027-12-10T12:00:00Z')), 2027);
    assert.equal(festive.current([], Date.parse('2026-12-25T12:00:00Z')), null);
    assert.equal(festive.current([{ id: 1, deadline_time: null }], Date.parse('2026-12-25T12:00:00Z')), null);
});

test('fresh Gameweeks turn the Christmas look on or off, and ?festive=on forces it', async () => {
    let served = winter(16);
    class ChristmasDay extends Date {
        static now() { return Date.parse('2026-12-25T12:00:00Z'); }
    }
    const window = { location: { search: '' } };
    const app = loadApp(async () => response({ results: served }), { Date: ChristmasDay, URLSearchParams, window });
    const { festive } = app;
    const calls = [];
    festive.show = (year, hatOnly) => { festive.shown = true; calls.push([year, hatOnly]); };

    await app.dataLoader.loadEvents(true);
    await app.dataLoader.loadEvents(true);
    assert.deepEqual(calls, [[2026, false]]);

    served = winter(20);
    await app.dataLoader.loadEvents(true);
    assert.equal(festive.shown, false);

    window.location.search = '?festive=on';
    festive.apply();
    assert.deepEqual(calls[1], [null, false]);
});

test('the pitch keeps its Christmas decorations when a new squad is drawn', () => {
    let redrawn;
    let watching = false;
    class MutationObserver {
        constructor(callback) { redrawn = callback; }
        observe() { watching = true; }
        disconnect() { watching = false; }
    }
    const { document, festive } = loadApp(async () => response({}), { MutationObserver });
    const pitch = document.getElementById('pitch');
    const decorations = { parentNode: null, remove() { this.parentNode = null; } };
    let added = 0;
    pitch.prepend = part => { part.parentNode = pitch; added += 1; };

    festive.parts = [decorations];
    festive.dressPitch(decorations);
    assert.equal(added, 1);
    redrawn(); // Its own change to the pitch must not add them again.
    assert.equal(added, 1);
    decorations.parentNode = null; // A new squad replaced the pitch's content.
    redrawn();
    assert.equal(added, 2);

    festive.remove();
    assert.equal(watching, false);
    assert.equal(decorations.parentNode, null);
});

test('hiding the snow is remembered for that Christmas only', () => {
    const store = new Map();
    const localStorage = {
        getItem: key => store.get(key) ?? null, setItem: (key, value) => store.set(key, value)
    };
    const { festive } = loadApp(async () => response({}), { localStorage });

    festive.hide(null);
    assert.equal(store.size, 0);
    festive.hide(2026);
    assert.equal(festive.hidden(2026), true);
    assert.equal(festive.hidden(2027), false);
});

test('the app opens on a live Gameweek, and on the next deadline once it finishes', () => {
    const app = loadApp(async () => response({}));
    const opening = list => app.gameweekManager.openingGameweek(list).id;

    // Matches still in play: the live Gameweek.
    assert.equal(opening([
        { id: 10, is_current: true, finished: false },
        { id: 11, is_next: true }
    ]), 10);
    // International break: GW10 is current and finished, GW11's deadline is next.
    assert.equal(opening([
        { id: 10, is_current: true, finished: true },
        { id: 11, is_next: true },
        { id: 12 }
    ]), 11);
    // Pre-season and after the final deadline.
    assert.equal(opening([{ id: 1, is_next: true }, { id: 2 }]), 1);
    assert.equal(opening([{ id: 37, finished: true }, { id: 38, is_current: true, finished: true }]), 38);
    // No flags at all: the first unfinished Gameweek, then the last one.
    assert.equal(opening([{ id: 4, finished: true }, { id: 5 }]), 5);
    assert.equal(opening([{ id: 4, finished: true }, { id: 5, finished: true }]), 5);
});

test('start-up requests the next deadline squad and keeps the finished Gameweek one click back', async () => {
    const season = [
        { id: 9, finished: true, deadline_time: '2026-10-31T11:00:00Z' },
        { id: 10, is_current: true, finished: true, deadline_time: '2026-11-06T18:30:00Z' },
        { id: 11, is_next: true, deadline_time: '2026-11-21T11:00:00Z' },
        { id: 12, deadline_time: '2026-11-27T18:30:00Z' },
        { id: 13, deadline_time: '2026-12-02T19:30:00Z' }
    ];
    const scoutRequests = [];
    const app = loadApp(async url => {
        if (url.startsWith('/api/scout?')) {
            const gameweek = Number(new URL(url, 'http://localhost').searchParams.get('gameweek'));
            scoutRequests.push(gameweek);
            return response({ ...squad, gameweek, frozen: gameweek < 11 });
        }
        if (url === app.CONFIG.endpoints.syncResults) return response({ status: 'throttled' });
        return response({ results: [] });
    });
    app.appState.events = season;
    app.appState.eventsCache = season;

    await app.app.start();

    assert.deepEqual(scoutRequests, [11]);
    assert.equal(app.appState.currentGameweek, 11);
    assert.equal(app.appState.currentData.gameweek, 11);
    assert.deepEqual(app.appState.visibleEvents.map(event => event.id), [10, 11, 12]);
});

test('the hero buttons open the squad section in their own mode', () => {
    const app = loadApp(async () => response({}));
    const panel = app.document.getElementById('team-rating-panel');
    assert.equal(app.appState.squadMode, 'scout');

    app.interactions.openSquadMode('rating');
    assert.equal(app.appState.squadMode, 'rating');
    assert.equal(panel.hidden, false);

    app.interactions.openSquadMode('scout');
    assert.equal(app.appState.squadMode, 'scout');
    assert.equal(panel.hidden, true);
});

function memoryStorage() {
    const items = new Map();
    return {
        items,
        getItem: key => (items.has(key) ? items.get(key) : null),
        setItem: (key, value) => { items.set(key, String(value)); }
    };
}

test('rated team IDs are suggested newest first, once each, five at most', () => {
    const localStorage = memoryStorage();
    const app = loadApp(async () => response({}), { localStorage });
    const suggestions = app.document.getElementById('team-id-suggestions');

    app.recentTeams.remember({ entry_id: 1, team_name: 'Team <One>' });
    app.recentTeams.remember({ entry_id: 2, team_name: 'Two' });
    app.recentTeams.remember({ entry_id: 1, team_name: 'Team <One>' });
    assert.deepEqual(Array.from(app.recentTeams.read(), item => item.id), [1, 2]);
    // Team names are FPL users' own text, so the label is escaped.
    assert.equal(
        suggestions.innerHTML,
        '<option value="1" label="Team &lt;One&gt;"></option><option value="2" label="Two"></option>'
    );

    for (let id = 3; id <= 8; id++) app.recentTeams.remember({ entry_id: id, team_name: `T${id}` });
    assert.deepEqual(Array.from(app.recentTeams.read(), item => item.id), [8, 7, 6, 5, 4]);

    app.recentTeams.remember({ entry_id: 'abc' });
    app.recentTeams.remember({ entry_id: 0 });
    assert.equal(app.recentTeams.read()[0].id, 8);

    // A later visit reads the same list back.
    const later = loadApp(async () => response({}), { localStorage });
    later.recentTeams.render();
    assert.match(later.document.getElementById('team-id-suggestions').innerHTML, /^<option value="8" label="T8">/);
});

test('suggestions survive blocked or missing storage for the current visit', () => {
    const blocked = {
        getItem() { throw new Error('SecurityError'); },
        setItem() { throw new Error('QuotaExceededError'); }
    };
    for (const globals of [{ localStorage: blocked }, {}]) {
        const app = loadApp(async () => response({}), globals);
        assert.equal(app.recentTeams.read().length, 0);
        app.recentTeams.remember({ entry_id: 4069384, team_name: 'Mine' });
        assert.equal(
            app.document.getElementById('team-id-suggestions').innerHTML,
            '<option value="4069384" label="Mine"></option>'
        );
    }
});

test('only a successful rating is remembered', async () => {
    const localStorage = memoryStorage();
    const app = loadApp(async url => {
        const entryId = Number(new URL(url, 'http://localhost').searchParams.get('entry_id'));
        if (entryId === 999) return response({ detail: 'This FPL team ID was not found.' }, 404);
        // A rating that comes back without players also counts as a failure.
        if (entryId === 998) return response({ entry_id: entryId, team_name: 'Empty', gameweek: 1, squad: [] });
        return response({
            entry_id: entryId, team_name: 'Mine', gameweek: 1, picks_gameweek: 1,
            squad: squad.scout_team.map(player => ({ ...player, pick_position: 1 }))
        });
    }, { localStorage });

    await app.teamRating.rate(999);
    await app.teamRating.rate(998);
    assert.equal(app.recentTeams.read().length, 0);

    await app.teamRating.rate(4069384);
    assert.deepEqual(Array.from(app.recentTeams.read(), item => item.id), [4069384]);
});

function savedSquadEntry(overrides = {}) {
    return JSON.stringify({
        schema: 1,
        savedAt: Date.now(),
        data: {
            ...squad,
            scout_team: [{ ...squad.scout_team[0], web_name: 'Saved' }],
            event: events[0],
            fixtures: [],
            fixturesAvailable: true,
            syncedAt: new Date().toISOString()
        },
        ...overrides
    });
}

function startUpFetch(scoutResponse) {
    return async url => {
        if (url.startsWith('/api/scout?')) return scoutResponse.promise;
        if (url === '/api/scout/sync-results') return response({ status: 'throttled' });
        if (url.startsWith('/api/fpl/fixtures')) return response({ results: [] });
        throw new Error('Unexpected endpoint: ' + url);
    };
}

test('a return visit shows the saved squad at once, then the current one, and saves it', async () => {
    const localStorage = memoryStorage();
    localStorage.setItem('openfpl.lastSquad', savedSquadEntry());
    const scoutResponse = deferred();
    const app = loadApp(startUpFetch(scoutResponse), { localStorage });
    const pitch = app.document.getElementById('pitch');

    const starting = app.app.start();
    assert.equal(app.appState.currentData.scout_team[0].web_name, 'Saved');
    assert.equal(app.document.getElementById('signal-state').textContent, 'Refreshing');

    // The saved squad stays on the pitch while the server predicts.
    await until(() => app.appState.isLoading);
    assert.match(pitch.innerHTML, /Saved/);

    scoutResponse.resolve(response(squad));
    await starting;
    assert.equal(app.appState.currentData.scout_team[0].web_name, 'Player');
    assert.match(pitch.innerHTML, /Player/);
    const saved = JSON.parse(localStorage.getItem('openfpl.lastSquad'));
    assert.equal(saved.data.scout_team[0].web_name, 'Player');
    assert.equal(saved.data.events, undefined);
});

test('an expired or older-format saved squad is not shown', async () => {
    for (const entry of [
        savedSquadEntry({ savedAt: Date.now() - 13 * 60 * 60 * 1000 }),
        savedSquadEntry({ schema: 0 }),
        '{not json'
    ]) {
        const localStorage = memoryStorage();
        localStorage.setItem('openfpl.lastSquad', entry);
        const scoutResponse = deferred();
        const app = loadApp(startUpFetch(scoutResponse), { localStorage });

        const starting = app.app.start();
        assert.equal(app.appState.currentData, null);
        await until(() => app.appState.isLoading);
        assert.match(app.document.getElementById('pitch').innerHTML, /class="loading[ "]/);

        scoutResponse.resolve(response(squad));
        await starting;
        assert.equal(app.appState.currentData.scout_team[0].web_name, 'Player');
    }
});

test('start-up works when storage is blocked', async () => {
    const blocked = {
        getItem() { throw new Error('SecurityError'); },
        setItem() { throw new Error('QuotaExceededError'); }
    };
    const scoutResponse = deferred();
    const app = loadApp(startUpFetch(scoutResponse), { localStorage: blocked });

    const starting = app.app.start();
    scoutResponse.resolve(response(squad));
    await starting;

    assert.equal(app.appState.currentData.scout_team[0].web_name, 'Player');
});

test('a stale squad asks for one refresh in its own request and is not kept', async () => {
    const refresh = deferred();
    const requests = [];
    const app = loadApp(async (url, options) => {
        requests.push([options.method || 'GET', url]);
        if (url.startsWith('/api/scout?')) return response({ ...squad, frozen: false, refresh_due: true });
        if (url === '/api/scout/refresh?gameweek=1') return refresh.promise;
        if (url.startsWith('/api/fpl/fixtures')) return response({ results: [] });
        throw new Error('Unexpected endpoint: ' + url);
    });

    await app.gameweekManager.load(1);
    // Loading the same Gameweek again does not send a second refresh.
    await app.gameweekManager.load(1);

    const refreshes = requests.filter(([, url]) => url.startsWith('/api/scout/refresh'));
    assert.deepEqual(refreshes, [['POST', '/api/scout/refresh?gameweek=1']]);
    assert.equal(app.appState.dashboardCache.has(1), false);
    assert.equal(app.appState.currentData.scout_team[0].web_name, 'Player');

    refresh.resolve(response({ status: 'refreshed' }));
    await app.appState.refreshPromises.get(1);
    assert.equal(app.appState.refreshPromises.size, 0);
});

test('a fresh squad sends no refresh, and a failed refresh does not disturb the page', async () => {
    for (const refreshDue of [false, true]) {
        const requests = [];
        const app = loadApp(async (url, options) => {
            requests.push(url);
            if (url.startsWith('/api/scout?')) return response({ ...squad, frozen: false, refresh_due: refreshDue });
            if (url.startsWith('/api/scout/refresh')) return response({ detail: 'FPL is updating' }, 502);
            if (url.startsWith('/api/fpl/fixtures')) return response({ results: [] });
            throw new Error('Unexpected endpoint: ' + url);
        });

        await app.gameweekManager.load(1);
        await Promise.all(app.appState.refreshPromises.values());

        assert.equal(requests.filter(url => url.startsWith('/api/scout/refresh')).length, refreshDue ? 1 : 0);
        assert.equal(app.appState.currentData.scout_team[0].web_name, 'Player');
        assert.equal(app.appState.isLoading, false);
    }
});

// A browser address bar the app reads and rewrites.
function addressBar(href) {
    const location = new URL(href);
    const history = {
        replaceState(_state, _title, url) { location.href = String(url); }
    };
    return { location, history };
}

const planner = [
    { id: 1, is_current: true, finished: true, deadline_time: '2026-11-07T10:00:00Z' },
    { id: 2, is_next: true, deadline_time: '2026-11-21T10:00:00Z' },
    { id: 3, deadline_time: '2026-11-28T10:00:00Z' }
];

function ratingResponse(entryId, gameweek, extra = {}) {
    return response({
        entry_id: entryId, team_name: 'Mine', gameweek, picks_gameweek: gameweek, rating: 81,
        squad: squad.scout_team.map(player => ({ ...player, pick_position: 1 })),
        ...extra
    });
}

function plannerApp(href, requests = [], globals = {}) {
    const { location, history } = addressBar(href);
    const app = loadApp(async url => {
        requests.push(url);
        const params = new URL(url, 'http://localhost').searchParams;
        if (url.startsWith('/api/scout/team-rating')) {
            return ratingResponse(Number(params.get('entry_id')), Number(params.get('gameweek')));
        }
        if (url.startsWith('/api/scout?')) return response({ ...squad, gameweek: Number(params.get('gameweek')) });
        if (url === '/api/scout/sync-results') return response({ status: 'throttled' });
        if (url.startsWith('/api/fpl/fixtures')) return response({ results: [] });
        throw new Error('Unexpected endpoint: ' + url);
    }, { window: { location, history }, URL, URLSearchParams, ...globals });
    app.appState.events = planner;
    app.appState.eventsCache = planner;
    return { app, location };
}

test('a shared link opens its Gameweek and rates its team without raising the keyboard', async () => {
    const requests = [];
    const { app, location } = plannerApp('https://openfpl.kassem.dev/?gw=3&team=4069384', requests);
    let focused = false;
    app.document.getElementById('team-id-input').focus = () => { focused = true; };

    await app.app.start();

    assert.equal(app.appState.openingGameweek, 2);
    assert.equal(app.appState.currentGameweek, 3);
    assert.ok(requests.includes('/api/scout?gameweek=3'));
    assert.ok(requests.includes('/api/scout/team-rating?entry_id=4069384&gameweek=3'));
    assert.equal(app.appState.ratingData.entry_id, 4069384);
    assert.equal(app.document.getElementById('team-id-input').value, '4069384');
    assert.equal(focused, false);
    assert.equal(location.search, '?gw=3&team=4069384');
});

test('the address bar follows the Gameweek and rating, and leaves out the opening Gameweek', async () => {
    const { app, location } = plannerApp('https://openfpl.kassem.dev/');

    await app.app.start();
    assert.equal(location.search, '');

    await app.gameweekManager.load(3);
    assert.equal(location.search, '?gw=3');

    app.teamRating.setMode('rating');
    await app.teamRating.rate(123);
    assert.equal(location.search, '?gw=3&team=123');

    app.teamRating.setMode('scout');
    assert.equal(location.search, '?gw=3');

    await app.gameweekManager.load(2);
    assert.equal(location.search, '');
});

test('a shared Gameweek the planner no longer offers, or a malformed one, opens the current one', async () => {
    for (const query of ['?gw=30', '?gw=abc&team=-4', '?gw=0']) {
        const requests = [];
        const { app } = plannerApp(`https://openfpl.kassem.dev/${query}`, requests);

        await app.app.start();

        assert.equal(app.appState.currentGameweek, 2, query);
        assert.equal(requests.some(url => url.includes('team-rating')), false, query);
    }
});

test('suggested transfers open from their button, are listed safely, and the button closes with transfers', () => {
    const app = loadApp(async () => response({}));
    const panel = app.document.getElementById('rating-transfers');
    const list = app.document.getElementById('rating-transfer-list');
    const toggle = app.document.getElementById('transfers-toggle');
    const note = app.document.getElementById('transfers-toggle-note');
    const transfer = {
        out: { web_name: '<img src=x>', team_name: 'Arsenal', price: 5.9, expected_points: 2.1 },
        in: { web_name: 'Pickford', team_name: 'Everton', price: 5.4, expected_points: 4.2 },
        gain: 2.1349
    };
    const show = data => {
        app.appState.ratingData = data;
        app.teamRating.transfers(data);
    };

    // Open: the button works, and the suggestions wait for it.
    show({ gameweek: 11, bank: 0.5, transfers_open: true, transfers: [transfer] });
    assert.equal(toggle.disabled, false);
    assert.equal(toggle.textContent, 'Show suggested transfers');
    assert.equal(note.textContent, 'Available until the Gameweek 11 deadline.');
    assert.equal(panel.hidden, true);

    app.teamRating.toggleTransfers();
    assert.equal(panel.hidden, false);
    assert.equal(toggle.textContent, 'Hide suggested transfers');
    assert.match(list.innerHTML, /&lt;img src=x&gt;/);
    assert.match(list.innerHTML, /ARS · £5\.9m/);
    assert.match(list.innerHTML, /\+2\.13 xPts/);
    assert.equal(app.document.getElementById('rating-bank').textContent, '£0.5m in the bank at the last deadline');

    app.teamRating.toggleTransfers();
    assert.equal(panel.hidden, true);
    app.teamRating.toggleTransfers();
    show({ gameweek: 11, bank: 0.5, transfers_open: true, transfers: [] });
    assert.match(list.innerHTML, /No affordable single transfer/);

    // Closed: the button cannot be used, says why, and the suggestions go.
    for (const closed of [
        { gameweek: 11, bank: 0.5, transfers_open: false, frozen: false, transfers: [transfer] },
        { gameweek: 11, bank: 0.5, transfers_open: false, frozen: true, transfers: [transfer] }
    ]) {
        show(closed);
        assert.equal(toggle.disabled, true);
        assert.equal(toggle.textContent, 'Suggested transfers closed');
        assert.equal(note.textContent, 'Transfers are closed: the Gameweek 11 deadline has passed.');
        assert.equal(panel.hidden, true);
        app.teamRating.toggleTransfers();
        assert.equal(panel.hidden, true);
    }

    show({ gameweek: 11, bank: null, transfers_open: true, transfers: [transfer] });
    assert.equal(toggle.disabled, true);
    assert.match(note.textContent, /has not published this team's bank/);
    assert.equal(panel.hidden, true);
});

test('a new rating starts with its suggestions closed, and showing the same one again keeps them open', () => {
    const app = loadApp(async () => response({}));
    const panel = app.document.getElementById('rating-transfers');
    const rating = entryId => ({
        entry_id: entryId, team_name: 'Mine', gameweek: 11, picks_gameweek: 10, rating: 80,
        squad: squad.scout_team.map(player => ({ ...player, pick_position: 1 })),
        bank: 0.5, transfers_open: true, transfers: []
    });
    const first = rating(1);

    app.teamRating.render(first);
    app.teamRating.toggleTransfers();
    assert.equal(panel.hidden, false);

    app.teamRating.render(first);
    assert.equal(panel.hidden, false);

    app.teamRating.render(rating(2));
    assert.equal(panel.hidden, true);
});

test('a squad over the club limit is told why only those sales are suggested', () => {
    const app = loadApp(async () => response({}));
    const note = app.document.getElementById('rating-club-limit');
    const list = app.document.getElementById('rating-transfer-list');

    const overLimit = { bank: 0.5, transfers_open: true, transfers: [], clubs_over_limit: { Arsenal: 4 } };
    app.appState.ratingData = overLimit;
    app.teamRating.toggleTransfers();
    assert.equal(note.hidden, false);
    assert.equal(note.textContent, 'Your squad has 4 Arsenal players. '
        + 'FPL requires your next transfer to sell one of them, so only those sales are suggested.');
    assert.match(list.innerHTML, /No affordable sale of one of those players/);

    app.teamRating.transfers({ bank: 0.5, transfers_open: true, transfers: [], clubs_over_limit: {} });
    assert.equal(note.hidden, true);
});

const lineupPositions = ['Goalkeeper', ...Array(4).fill('Defender'), ...Array(4).fill('Midfielder'),
    ...Array(2).fill('Forward'), 'Goalkeeper', 'Defender', 'Midfielder', 'Forward'];

// Player 13 comes in for Player 5 and takes the armband from Player 10.
function lineupRating(extra = {}, lineup = {}) {
    const roles = { 10: 'captain', 6: 'vice' };
    const order = [1, 2, 3, 4, 13, 6, 7, 8, 9, 10, 11, 12, 14, 15, 5];
    return {
        entry_id: 1, team_name: 'Mine', gameweek: 11, picks_gameweek: 10, rating: 70,
        bank: 0.5, transfers_open: true, transfers: [],
        squad: lineupPositions.map((position, index) => ({
            id: index + 1, web_name: `Player ${index + 1}`, team_name: 'Arsenal', element_type: position,
            expected_points: 4, pick_position: index + 1, role: roles[index + 1] || ''
        })),
        optimized_lineup: {
            changed: true, gain: 5, rating: 77,
            picks: order.map((id, index) => ({
                id, pick_position: index + 1, multiplier: 1,
                role: { 13: 'captain', 10: 'vice' }[id] || ''
            })),
            changes: {
                starts: [{ in: 'Player 13', out: 'Player 5' }],
                captain: { from: 'Player 10', to: 'Player 13' },
                vice: { from: 'Player 6', to: 'Player 10' },
                bench: ['Player 14', 'Player 15', 'Player 5']
            },
            ...lineup
        },
        ...extra
    };
}

const shownPlayer = (app, id) => app.appState.shownSquad.players.find(player => player.id === id);

test('optimizing redraws the lineup with a note of the changes, and undo restores it', () => {
    const app = loadApp(async () => response({}));
    const toggle = app.document.getElementById('lineup-toggle');
    const note = app.document.getElementById('lineup-note');
    app.teamRating.render(lineupRating());
    assert.equal(toggle.textContent, 'Optimize my lineup');
    assert.equal(toggle.disabled, false);
    assert.equal(note.hidden, true);

    app.teamRating.toggleLineup();
    assert.equal(toggle.textContent, 'Undo changes');
    assert.equal(note.hidden, false);
    for (const text of [
        'Lineup optimized · +5.00 xPts · rating 70 → 77', 'Player 13 for Player 5',
        'Player 13 (was Player 10)', 'Player 10 (was Player 6)',
        '1 Player 14 · 2 Player 15 · 3 Player 5',
        'Make these changes in the FPL app before the deadline.'
    ]) assert.ok(note.innerHTML.includes(text), text);
    assert.equal(shownPlayer(app, 13).role, 'captain');
    assert.equal(shownPlayer(app, 5).pick_position, 15);
    // The score and the rating kept for sharing stay the published ones.
    assert.equal(app.document.getElementById('rating-score').textContent, '70');
    assert.equal(app.appState.ratingData.squad[12].role, '');

    app.teamRating.toggleLineup();
    assert.equal(toggle.textContent, 'Optimize my lineup');
    assert.equal(note.hidden, true);
    assert.equal(shownPlayer(app, 10).role, 'captain');
    assert.equal(shownPlayer(app, 5).pick_position, 5);
});

test('the note lists only what changed, a rating only when it rises, and escapes names', () => {
    const app = loadApp(async () => response({}));
    const note = app.document.getElementById('lineup-note');
    const none = { starts: [], captain: null, vice: null, bench: null };
    const optimize = lineup => {
        app.teamRating.render(lineupRating({}, lineup));
        app.teamRating.toggleLineup();
        return note.innerHTML;
    };

    const doubtful = optimize({ gain: 0.02, rating: 69, changes: { ...none, starts: [{ in: '<img src=x>', out: 'Player 5' }] } });
    assert.match(doubtful, /Lineup optimized · \+0\.02 xPts/);
    assert.doesNotMatch(doubtful, /→|Captain|Vice|Bench/);
    assert.match(doubtful, /&lt;img src=x&gt; for Player 5/);

    const reordered = optimize({ gain: 0, rating: 70, changes: { ...none, bench: ['A', 'B', 'C'] } });
    assert.doesNotMatch(reordered, /xPts/);
    assert.match(reordered, /1 A · 2 B · 3 C/);

    assert.match(optimize({ changed: false, gain: 0, rating: 70, changes: none }),
        /Your lineup is already the best we can find\./);
    assert.equal(app.document.getElementById('lineup-toggle').textContent, 'Optimize my lineup');
});

test('the optimizer is closed, with its reason, after the deadline or without a legal lineup', () => {
    const app = loadApp(async () => response({}));
    const toggle = app.document.getElementById('lineup-toggle');
    const reason = app.document.getElementById('lineup-toggle-note');

    app.teamRating.render(lineupRating({ transfers_open: false, optimized_lineup: null }));
    assert.equal(toggle.disabled, true);
    assert.equal(toggle.textContent, 'Lineup optimizer closed');
    assert.equal(reason.textContent, 'Lineups are locked: the Gameweek 11 deadline has passed.');
    app.teamRating.toggleLineup();
    assert.equal(app.appState.lineupOptimized, false);

    app.teamRating.render(lineupRating({ optimized_lineup: null }));
    assert.equal(toggle.disabled, true);
    assert.equal(reason.textContent, 'This squad has no legal starting XI to optimize.');
});

test('an optimized lineup survives a look at the AI squad, but not another team', () => {
    const app = loadApp(async () => response({}));
    const note = app.document.getElementById('lineup-note');
    app.appState.currentGameweek = 11;
    app.appState.currentData = squad;
    app.teamRating.render(lineupRating());
    app.teamRating.toggleLineup();

    app.teamRating.setMode('scout');
    app.teamRating.setMode('rating');
    assert.equal(note.hidden, false);
    assert.equal(shownPlayer(app, 13).role, 'captain');

    app.teamRating.render(lineupRating({ entry_id: 2 }));
    assert.equal(note.hidden, true);
    assert.equal(shownPlayer(app, 10).role, 'captain');
});

test('an open page returns to the published lineup at the deadline, even without a bank', () => {
    let tick = null;
    const app = loadApp(async () => response({}), { setInterval: callback => { tick = callback; return 1; } });
    const deadline = Date.parse('2026-11-21T11:00:00Z');
    let now = deadline - 60000;
    app.utils.now = () => now;
    app.appState.events = [{ id: 11, is_next: true, deadline_time: '2026-11-21T11:00:00Z' }];
    app.appState.squadMode = 'rating';
    app.teamRating.render(lineupRating({ bank: null }));
    app.teamRating.toggleLineup();
    app.dashboardRenderer.startCountdown('2026-11-21T11:00:00Z');
    assert.equal(shownPlayer(app, 13).role, 'captain');

    now = deadline + 60000;
    tick();
    assert.equal(app.document.getElementById('lineup-toggle').disabled, true);
    assert.equal(app.document.getElementById('lineup-note').hidden, true);
    assert.equal(shownPlayer(app, 10).role, 'captain');
});

test('the deadline closes the optimizer without replacing the AI squad on screen', () => {
    let tick = null;
    const app = loadApp(async () => response({}), { setInterval: callback => { tick = callback; return 1; } });
    const deadline = Date.parse('2026-11-21T11:00:00Z');
    let now = deadline - 60000;
    app.utils.now = () => now;
    app.appState.events = [{ id: 11, is_next: true, deadline_time: '2026-11-21T11:00:00Z' }];
    app.appState.currentGameweek = 11;
    app.appState.currentData = squad;
    app.appState.squadMode = 'rating';
    app.teamRating.render(lineupRating());
    app.teamRating.toggleLineup();
    app.teamRating.setMode('scout');
    app.dashboardRenderer.startCountdown('2026-11-21T11:00:00Z');
    const toggle = app.document.getElementById('lineup-toggle');
    assert.equal(app.appState.squadMode, 'scout');
    assert.equal(toggle.disabled, false);
    const scoutSquad = app.appState.shownSquad;
    assert.equal(scoutSquad.players, squad.scout_team);

    now = deadline + 60000;
    tick();
    assert.equal(app.appState.shownSquad, scoutSquad);
    assert.equal(toggle.disabled, true);
    assert.equal(toggle.textContent, 'Lineup optimizer closed');
});

test('a rating shown again after the AI squad keeps its team in the address bar and in the shared link', async () => {
    let shared = null;
    const navigator = { clipboard: { writeText: async url => { shared = url; } } };
    const { app, location } = plannerApp('https://openfpl.kassem.dev/', [], { navigator });
    // Keep the Share button's click handler, which the fake DOM would drop.
    const shareButton = app.document.getElementById('share-rating');
    shareButton.addEventListener = (type, handler) => { shareButton[`on${type}`] = handler; };
    app.interactions.init();
    await app.app.start();
    await app.gameweekManager.load(3);

    app.teamRating.setMode('rating');
    await app.teamRating.rate(123);
    app.teamRating.setMode('scout');
    assert.equal(location.search, '?gw=3');
    app.teamRating.setMode('rating');
    assert.equal(location.search, '?gw=3&team=123');

    // The Share button links the rating on screen, whatever the address bar says.
    location.href = 'https://openfpl.kassem.dev/';
    shareButton.onclick();
    await until(() => shared);
    assert.equal(shared, 'https://openfpl.kassem.dev/?team=123&gw=3');
});

function listPlayers() {
    return [
        { id: 1, web_name: 'Bowen', element_type: 'Midfielder', price: 7.5, selected_by_percent: 20, expected_points: 5 },
        { id: 2, web_name: 'Areola', element_type: 'Goalkeeper', price: null, selected_by_percent: 3, expected_points: 3 },
        { id: 3, web_name: 'Cash', element_type: 'Defender', price: 4.5, selected_by_percent: 9, expected_points: 6 }
    ];
}

const rowNames = html => Array.from(html.matchAll(/<strong>(\w+)/g), match => match[1]);

test('the list sorts by column, keeps each xPts rank, and puts missing values last', () => {
    const app = loadApp(async () => response({}));
    const body = app.document.getElementById('squad-table-body');
    app.dashboardRenderer.squad(listPlayers());

    assert.deepEqual(rowNames(body.innerHTML), ['Cash', 'Bowen', 'Areola']);

    app.tableSorting.sortBy('price');
    assert.deepEqual(rowNames(body.innerHTML), ['Bowen', 'Cash', 'Areola']);
    app.tableSorting.sortBy('price');
    assert.deepEqual(rowNames(body.innerHTML), ['Cash', 'Bowen', 'Areola']);
    assert.equal(app.appState.tableSort.direction, 'asc');

    app.tableSorting.sortBy('player');
    assert.deepEqual(rowNames(body.innerHTML), ['Areola', 'Bowen', 'Cash']);
    // Bowen is still ranked second by xPts.
    assert.match(body.innerHTML, /table-rank">02<\/span>\s*<span><strong>Bowen/);

    app.tableSorting.sortBy('position');
    assert.deepEqual(rowNames(body.innerHTML), ['Areola', 'Cash', 'Bowen']);

    // A new squad keeps the chosen order.
    app.dashboardRenderer.squad(listPlayers().reverse());
    assert.deepEqual(rowNames(body.innerHTML), ['Areola', 'Cash', 'Bowen']);
});

test('cards carry a short key, and the briefing opens the player it names', () => {
    const app = loadApp(async () => response({}));
    app.dashboardRenderer.squad(listPlayers());

    const pitch = app.document.getElementById('pitch').innerHTML;
    assert.doesNotMatch(pitch, /data-player="\{/);
    const key = pitch.match(/data-player="(\d+)"[^>]*aria-label="Cash/)[1];

    app.interactions.showPlayer({ dataset: { player: key } });
    assert.equal(app.document.getElementById('dialog-player-name').textContent, 'Cash');

    // A key from an earlier squad no longer opens anything.
    app.dashboardRenderer.squad(listPlayers().slice(0, 1));
    app.document.getElementById('dialog-player-name').textContent = '';
    app.interactions.showPlayer({ dataset: { player: '3' } });
    assert.equal(app.document.getElementById('dialog-player-name').textContent, '');
});

test('sorting the list never adds player entries beyond the squad on screen', () => {
    const app = loadApp(async () => response({}));
    app.dashboardRenderer.squad(listPlayers());
    assert.equal(app.appState.shownPlayers.size, 3);

    for (let sort = 0; sort < 100; sort++) app.tableSorting.sortBy(sort % 2 ? 'price' : 'player');

    assert.equal(app.appState.shownPlayers.size, 3);
    assert.deepEqual(Array.from(app.appState.shownPlayers.keys()).sort(), ['1', '2', '3']);
});

test('loading shows placeholder cards in formation under its status', () => {
    const app = loadApp(async () => response({}));

    app.dashboardRenderer.loading('Running local AI for Gameweek 2…');

    const pitch = app.document.getElementById('pitch').innerHTML;
    assert.match(pitch, /role="status"[^>]*>[\s\S]*Running local AI for Gameweek 2…/);
    assert.equal((pitch.match(/player-card placeholder/g) || []).length, 15);
    assert.equal((pitch.match(/aria-hidden="true"><span class="player-card/g) || []).length, 4);
});

test('transfer suggestions close when the deadline passes on an open page, and a saved rating is fetched again', async () => {
    const deadline = Date.parse('2026-11-21T11:00:00Z');
    const gameweeks = [
        { id: 10, is_current: true, finished: true, deadline_time: '2026-11-07T11:00:00Z' },
        { id: 11, is_next: true, deadline_time: '2026-11-21T11:00:00Z' },
        { id: 12, deadline_time: '2026-11-28T11:00:00Z' }
    ];
    const transfer = {
        out: { web_name: 'Gonzalo', team_name: 'Fulham', price: 5.9, expected_points: 2.75 },
        in: { web_name: 'Evanilson', team_name: 'Bournemouth', price: 6.5, expected_points: 6.84 },
        gain: 4.04
    };
    let open = true;
    let tick = null;
    const ratingRequests = [];
    const app = loadApp(async url => {
        const params = new URL(url, 'http://localhost').searchParams;
        if (url.startsWith('/api/scout/team-rating')) {
            ratingRequests.push(url);
            // The server decides from the real deadline on every request.
            return response({
                entry_id: 123, team_name: 'Mine', gameweek: 11, picks_gameweek: 10, rating: 80,
                squad: squad.scout_team.map(player => ({ ...player, pick_position: 1 })),
                bank: 0.5, transfers_open: open, transfers: open ? [transfer] : []
            });
        }
        if (url.startsWith('/api/scout?')) return response({ ...squad, gameweek: Number(params.get('gameweek')) });
        if (url === '/api/scout/sync-results') return response({ status: 'throttled' });
        if (url.startsWith('/api/fpl/fixtures')) return response({ results: [] });
        throw new Error('Unexpected endpoint: ' + url);
    }, { setInterval: callback => { tick = callback; return 1; } });
    app.appState.events = gameweeks;
    app.appState.eventsCache = gameweeks;
    let now = deadline - 60000;
    app.utils.now = () => now;
    const panel = app.document.getElementById('rating-transfers');

    const toggle = app.document.getElementById('transfers-toggle');

    await app.app.start();
    app.teamRating.setMode('rating');
    await app.teamRating.rate(123);
    assert.equal(toggle.disabled, false);
    assert.equal(panel.hidden, true);
    app.teamRating.toggleTransfers();
    assert.equal(panel.hidden, false);
    // Before the deadline the saved rating is reused.
    await app.teamRating.rate(123);
    assert.equal(ratingRequests.length, 1);

    // A minute after the deadline, the next countdown tick closes the panel.
    now = deadline + 60000;
    open = false;
    tick();
    assert.equal(app.document.getElementById('deadline-countdown').textContent, 'Deadline passed');
    assert.equal(panel.hidden, true);
    assert.equal(toggle.disabled, true);
    assert.equal(toggle.textContent, 'Suggested transfers closed');
    // The disabled button cannot reopen them.
    app.teamRating.toggleTransfers();
    assert.equal(panel.hidden, true);

    // Showing the saved rating again keeps it closed.
    app.teamRating.setMode('scout');
    app.teamRating.setMode('rating');
    assert.equal(panel.hidden, true);
    assert.equal(toggle.disabled, true);

    // Rating the same team asks the server again instead of reusing it.
    await app.teamRating.rate(123);
    assert.equal(ratingRequests.length, 2);
    assert.equal(app.appState.ratingData.transfers_open, false);
    assert.equal(panel.hidden, true);
});

const livePayload = players => response({ source: 'official-fpl', data: { gameweek: 1, players } });
const cardFor = (html, name) => html.split('<button').find(card => card.includes(`aria-label="${name},`)) || '';

test('live points show for players who have played, and nothing, not 0, for the rest', async () => {
    const app = loadApp(async url => {
        if (url === '/api/fpl/gameweeks/1/live-points') {
            return livePayload([
                { id: 1, points: 9, minutes: 90 },
                // Played and scored nothing: a real 0.
                { id: 3, points: 0, minutes: 20 }
            ]);
        }
        throw new Error('Unexpected endpoint: ' + url);
    });
    app.appState.currentGameweek = 1;

    await app.liveScores.load(1);
    app.dashboardRenderer.squad(listPlayers());

    const pitch = app.document.getElementById('pitch').innerHTML;
    assert.match(cardFor(pitch, 'Bowen'), /class="live-points"[^>]*>9<small> pts/);
    assert.match(cardFor(pitch, 'Bowen'), /9 live points/);
    assert.match(cardFor(pitch, 'Cash'), /class="live-points"[^>]*>0<small> pts/);
    // Areola has not played: his price stays, and no score is shown.
    assert.doesNotMatch(cardFor(pitch, 'Areola'), /live-points|live points/);
    assert.match(cardFor(pitch, 'Areola'), /card-price/);

    const table = app.document.getElementById('squad-table-body').innerHTML;
    assert.deepEqual(Array.from(table.matchAll(/class="table-live"[^>]*>(-?\d+) pts/g), match => match[1]), ['0', '9']);

    app.interactions.showPlayer({ dataset: { player: '1' } });
    assert.equal(app.document.getElementById('dialog-live').hidden, false);
    assert.equal(app.document.getElementById('dialog-live-points').textContent, '9');
    app.interactions.showPlayer({ dataset: { player: '2' } });
    assert.equal(app.document.getElementById('dialog-live').hidden, true);
});

test('a player whose match is in play is lit up apart from one whose match is over', async () => {
    const app = loadApp(async () => livePayload([
        { id: 1, points: 9, minutes: 90, playing: false },
        { id: 3, points: 2, minutes: 34, playing: true }
    ]));
    app.appState.currentGameweek = 1;

    await app.liveScores.load(1);
    app.dashboardRenderer.squad(listPlayers());

    const pitch = app.document.getElementById('pitch').innerHTML;
    // Cash's match is in play: his card is lit, and its score carries a dot.
    assert.match(cardFor(pitch, 'Cash'), /class="player-card[^"]*has-live is-playing"/);
    assert.match(cardFor(pitch, 'Cash'), /2 live points, playing now/);
    assert.match(cardFor(pitch, 'Cash'), /class="live-points"[^>]*><i class="live-dot"[^>]*><\/i>2<small> pts/);
    // Bowen's match is over: his score shows, unlit.
    assert.match(cardFor(pitch, 'Bowen'), /class="player-card[^"]*has-live"/);
    assert.doesNotMatch(cardFor(pitch, 'Bowen'), /is-playing|playing now|live-dot/);
    // Areola has not played: still nothing.
    assert.doesNotMatch(cardFor(pitch, 'Areola'), /is-playing|live-points/);

    const table = app.document.getElementById('squad-table-body').innerHTML;
    assert.deepEqual(Array.from(table.matchAll(/class="table-live( is-playing)?"/g), match => Boolean(match[1])), [true, false]);

    const dialogLive = app.document.getElementById('dialog-live');
    app.interactions.showPlayer({ dataset: { player: '3' } });
    assert.equal(dialogLive.classList.contains('is-playing'), true);
    app.interactions.showPlayer({ dataset: { player: '1' } });
    assert.equal(dialogLive.classList.contains('is-playing'), false);
});

test('live points arriving redraw the squad on screen, keeping its subtitle', async () => {
    const app = loadApp(async () => livePayload([{ id: 2, points: 6, minutes: 90 }]));
    app.appState.currentGameweek = 1;
    app.dashboardRenderer.squad(listPlayers(), { subtitle: 'Test XI · AI score 80/100' });
    assert.doesNotMatch(app.document.getElementById('pitch').innerHTML, /live-points/);

    await app.liveScores.load(1);

    assert.match(cardFor(app.document.getElementById('pitch').innerHTML, 'Areola'), />6<small> pts/);
    assert.equal(app.document.getElementById('squad-subtitle').textContent, 'Test XI · AI score 80/100');
});

test('live points of another Gameweek, or a failed live read, show nothing', async () => {
    let fail = false;
    const app = loadApp(async () => (fail
        ? response({ detail: 'Upstream unavailable' }, 400)
        : livePayload([{ id: 1, points: 9, minutes: 90 }])));
    await app.liveScores.load(1);
    app.appState.currentGameweek = 2;
    app.dashboardRenderer.squad(listPlayers());
    assert.doesNotMatch(app.document.getElementById('pitch').innerHTML, /live-points/);

    fail = true;
    await app.liveScores.load(2);
    assert.equal(app.appState.livePoints.has(2), false);
});

test('the live total scores the projected best XI and doubles the armband once a player has played', async () => {
    const positions = ['Goalkeeper', ...Array(4).fill('Defender'), ...Array(4).fill('Midfielder'), 'Forward', 'Forward'];
    const players = positions.map((position, index) => ({
        id: index + 1, web_name: `P${index + 1}`, element_type: position,
        // Player 6, a midfielder, projects highest and wears the armband.
        expected_points: index === 5 ? 9 : 4
    }));
    // A twelfth player, outside the best XI, scores but does not count.
    players.push({ id: 12, web_name: 'P12', element_type: 'Forward', expected_points: 1 });
    let live = [];
    const app = loadApp(async () => livePayload(live));
    app.appState.currentGameweek = 1;
    app.appState.currentData = { scout_team: players };

    app.dashboardRenderer.statistics(players);
    assert.equal(app.document.getElementById('live-total').hidden, true);

    live = [
        { id: 6, points: 8, minutes: 90 },
        { id: 2, points: 2, minutes: 60 },
        { id: 12, points: 13, minutes: 90 }
    ];
    await app.liveScores.load(1);

    assert.equal(app.document.getElementById('live-total').hidden, false);
    assert.equal(app.document.getElementById('live-total-points').textContent, '18');
});

test('live points are read only after the deadline, and checked each minute until the Gameweek finishes', async () => {
    const requested = [];
    const intervals = [];
    const app = loadApp(async url => {
        requested.push(url);
        return livePayload([]);
    }, { setInterval: (callback, delay) => intervals.push(delay) });
    app.appState.events = [
        { id: 1, finished: true, deadline_time: '2026-11-07T10:00:00Z' },
        { id: 2, is_current: true, deadline_time: '2026-11-14T10:00:00Z' },
        { id: 3, is_next: true, deadline_time: '2099-11-21T10:00:00Z' }
    ];
    app.utils.now = () => Date.parse('2026-11-15T12:00:00Z');

    app.liveScores.start(3);
    assert.deepEqual(requested, []);
    assert.deepEqual(intervals, []);

    app.liveScores.start(1);
    assert.deepEqual(requested, ['/api/fpl/gameweeks/1/live-points']);
    assert.deepEqual(intervals, []);

    app.liveScores.start(2);
    assert.deepEqual(requested.slice(1), ['/api/fpl/gameweeks/2/live-points']);
    assert.deepEqual(intervals, [60000]);
});

function railFixtures() {
    const team = (id, name, short_name, score = null) => ({ id, name, short_name, score, difficulty: 3 });
    return [
        {
            id: 153, gameweek: 16, kickoff_time: '2026-12-19T12:30:00Z', started: true, finished: false,
            minutes: 67, home_team: team(14, 'Newcastle United', 'NEW', 1), away_team: team(4, 'Brentford', 'BRE', 3)
        },
        {
            id: 157, gameweek: 16, kickoff_time: '2026-12-19T17:30:00Z', started: false, finished: false,
            minutes: 0, home_team: team(1, 'Arsenal', 'ARS'), away_team: team(7, 'Chelsea', 'CHE')
        }
    ];
}

function highlightsPayload(changes = {}) {
    const [fixture] = railFixtures();
    return {
        source: 'official-fpl',
        data: {
            fixture: { ...fixture, minutes: 71, ...changes },
            highlights: [
                { identifier: 'goals_scored', label: 'Goals', home: [{ player_id: 95, web_name: 'Woltemade', value: 1 }],
                    away: [{ player_id: 453, web_name: 'Barnes', value: 2 }, { player_id: 458, web_name: '<b>Thiago</b>', value: 1 }] },
                { identifier: 'saves', label: 'Saves', home: [{ player_id: 83, web_name: 'Pope', value: 1 }], away: [] }
            ]
        }
    };
}

test('fixture cards open their match summary, naming each side\'s scorers safely', async () => {
    const requested = [];
    const app = loadApp(async url => {
        requested.push(url);
        return response(highlightsPayload());
    });
    const dialog = app.document.getElementById('fixture-dialog');
    let opened = 0;
    dialog.showModal = () => { opened++; dialog.open = true; };
    app.dashboardRenderer.fixtures(railFixtures());

    const rail = app.document.getElementById('fixture-rail').innerHTML;
    assert.match(rail, /<button class="fixture-card" type="button" data-fixture="153"/);
    assert.match(rail, /aria-label="Newcastle United v Brentford: FPL match summary"/);

    await app.fixtureSummary.open('153');

    assert.equal(opened, 1);
    assert.deepEqual(requested, ['/api/fpl/fixtures/153/highlights']);
    // The summary's newer score and minute replace the rail's.
    assert.equal(app.document.getElementById('fixture-dialog-title').textContent, 'NEW 1 – 3 BRE');
    assert.equal(app.document.getElementById('fixture-dialog-kicker').textContent, 'GW16 · 71′ · Live');
    const body = app.document.getElementById('fixture-highlights').innerHTML;
    assert.match(body, /<h3>Goals<\/h3>/);
    // Two goals read as a count; a single goal does not.
    assert.match(body, /<span>Barnes<\/span><b>2<\/b>/);
    assert.match(body, /<span>Woltemade<\/span><\/li>/);
    // Saves always show their number, and a side with none shows a dash.
    assert.match(body, /<span>Pope<\/span><b>1<\/b>/);
    assert.match(body, /highlight-none/);
    assert.doesNotMatch(body, /<b>Thiago<\/b>/);
    assert.match(body, /&lt;b&gt;Thiago&lt;\/b&gt;/);
});

test('a match yet to start says when it kicks off, without a request', async () => {
    const requested = [];
    const app = loadApp(async url => { requested.push(url); return response({}); });
    app.dashboardRenderer.fixtures(railFixtures());

    await app.fixtureSummary.open('157');

    assert.deepEqual(requested, []);
    assert.equal(app.document.getElementById('fixture-dialog-title').textContent, 'ARS v CHE');
    assert.match(app.document.getElementById('fixture-highlights').innerHTML, /once the match kicks off/);
});

test('a summary is read again after a minute while live, never once finished, and a failure says so', async () => {
    let fail = false;
    let finished = false;
    let requests = 0;
    const app = loadApp(async () => {
        requests++;
        if (fail) return response({ detail: 'Upstream unavailable' }, 400);
        return response(highlightsPayload({ finished }));
    });
    app.dashboardRenderer.fixtures(railFixtures());
    const body = () => app.document.getElementById('fixture-highlights').innerHTML;

    await app.fixtureSummary.open('153');
    await app.fixtureSummary.open('153');
    assert.equal(requests, 1);

    app.appState.fixtureSummaries.get('153').at -= app.CONFIG.fixtureSummaryMaxAgeMs;
    finished = true;
    await app.fixtureSummary.open('153');
    assert.equal(requests, 2);

    app.appState.fixtureSummaries.get('153').at -= app.CONFIG.fixtureSummaryMaxAgeMs;
    await app.fixtureSummary.open('153');
    assert.equal(requests, 2);
    assert.match(body(), /Barnes/);

    app.appState.fixtureSummaries.clear();
    fail = true;
    await app.fixtureSummary.open('153');
    assert.match(body(), /unavailable right now/);
});

test('a slower summary never fills the sheet of a match opened after it', async () => {
    const slow = deferred();
    const app = loadApp(async () => slow.promise);
    app.dashboardRenderer.fixtures(railFixtures());

    const first = app.fixtureSummary.open('153');
    await app.fixtureSummary.open('157');
    slow.resolve(response(highlightsPayload()));
    await first;

    assert.equal(app.document.getElementById('fixture-dialog-title').textContent, 'ARS v CHE');
    assert.match(app.document.getElementById('fixture-highlights').innerHTML, /once the match kicks off/);
});

// Arrays made inside the app's sandbox compare as plain data.
const plain = value => JSON.parse(JSON.stringify(value));

// A published 4-4-2: picks 1–11 start, 12 (GK) and 13–15 are the bench in
// order. Each player has his own club, numbered like his pick. Pick 6
// captains, pick 7 is vice.
function ratedSquad() {
    const positions = ['Goalkeeper', 'Defender', 'Defender', 'Defender', 'Defender',
        'Midfielder', 'Midfielder', 'Midfielder', 'Midfielder', 'Forward', 'Forward',
        'Goalkeeper', 'Defender', 'Midfielder', 'Forward'];
    return positions.map((position, index) => ({
        id: index + 1, web_name: `P${index + 1}`, element_type: position, team_id: index + 1,
        pick_position: index + 1, expected_points: 4,
        role: index === 5 ? 'captain' : index === 6 ? 'vice' : ''
    }));
}

function liveRating(app, { points = {}, finished = [], ...rating } = {}) {
    app.appState.livePoints.set(1, new Map(Object.entries(points)
        .map(([id, value]) => [Number(id), { points: value, minutes: 90 }])));
    app.appState.liveFinishedTeams.set(1, new Set(finished));
    return { gameweek: 1, picks_gameweek: 1, squad: ratedSquad(), ...rating };
}

test('a rated team scores its XI live, with the armband doubled and the bench left out', () => {
    const app = loadApp(async () => response({}));
    const rating = liveRating(app, { points: { 1: 2, 6: 10, 8: 3, 13: 9 }, transfer_cost: 4 });

    const live = app.managerLive.score(rating);
    assert.equal(live.total, 2 + 10 * 2 + 3);
    assert.equal(live.net, 21);
    assert.equal(live.subs.length, 0);

    app.teamRating.live(rating);
    assert.equal(app.document.getElementById('rating-live').hidden, false);
    assert.equal(app.document.getElementById('rating-live-points').textContent, '25');
    assert.equal(app.document.getElementById('rating-live-note').textContent, '21 after the −4 transfer hit');
});

test('auto-subs follow bench order and formation, and wait for a bench player yet to play', () => {
    const app = loadApp(async () => response({}));
    // Picks 2 (DEF) and 10 (FWD) are done without playing. Bench: 13 (DEF)
    // and 14 (MID) played.
    let live = app.managerLive.score(liveRating(app, {
        points: { 13: 6, 14: 5 }, finished: [2, 10]
    }));
    assert.deepEqual(plain(live.subs.map(sub => [sub.out.id, sub.in.id])), [[2, 13], [10, 14]]);
    assert.equal(live.total, 11);

    // The goalkeeper is replaced only by the bench goalkeeper.
    live = app.managerLive.score(liveRating(app, { points: { 12: 3, 13: 6 }, finished: [1] }));
    assert.deepEqual(plain(live.subs.map(sub => [sub.out.id, sub.in.id])), [[1, 12]]);

    // Bench player 13 has still to play, so 14, who has, waits behind him.
    live = app.managerLive.score(liveRating(app, { points: { 14: 5 }, finished: [3] }));
    assert.deepEqual(plain(live.subs), []);

    // With three defenders, one who didn't play can only make way for a
    // defender: bench 13 didn't play either, and 14 and 15 would leave two.
    const squad = ratedSquad();
    squad[4] = { ...squad[4], element_type: 'Midfielder' };
    let rating = liveRating(app, { points: { 14: 5, 15: 7 }, finished: [2, 13] });
    rating.squad = squad;
    assert.deepEqual(plain(app.managerLive.score(rating).subs), []);
    // With four, the first bench player who played comes on, whatever his position.
    rating = liveRating(app, { points: { 14: 5, 15: 7 }, finished: [2, 13] });
    assert.deepEqual(plain(app.managerLive.score(rating).subs.map(sub => sub.in.id)), [14]);
});

test('the vice-captain takes the armband once the captain cannot play, and chips change the count', () => {
    const app = loadApp(async () => response({}));
    let live = app.managerLive.score(liveRating(app, { points: { 7: 5 }, finished: [6] }));
    assert.equal(live.viceCaptain, true);
    assert.equal(live.total, 10);

    // A captain whose club still plays keeps the armband.
    live = app.managerLive.score(liveRating(app, { points: { 7: 5 } }));
    assert.equal(live.viceCaptain, false);
    assert.equal(live.total, 5);

    live = app.managerLive.score(liveRating(app, { points: { 6: 4 }, active_chip: '3xc' }));
    assert.equal(live.total, 12);

    // Bench Boost counts all 15 and makes no substitutions.
    live = app.managerLive.score(liveRating(app, {
        points: { 2: 1, 13: 6, 15: 2 }, finished: [3], active_chip: 'bboost'
    }));
    assert.equal(live.total, 9);
    assert.deepEqual(plain(live.subs), []);
    app.teamRating.live(liveRating(app, { points: { 13: 6 }, active_chip: 'bboost' }));
    assert.equal(app.document.getElementById('rating-live-note').textContent, 'Bench Boost');
});

test('a squad picked for an earlier Gameweek, or before anyone plays, shows no live score', () => {
    const app = loadApp(async () => response({}));
    assert.equal(app.managerLive.score(liveRating(app, { points: { 6: 10 }, picks_gameweek: 0 })), null);

    app.teamRating.live(liveRating(app, { points: { 13: 6 } }));
    assert.equal(app.document.getElementById('rating-live').hidden, true);

    app.appState.livePoints.clear();
    assert.equal(app.managerLive.score({ gameweek: 1, picks_gameweek: 1, squad: ratedSquad() }), null);
});

test('live points that arrive also score the rated team on screen', async () => {
    const app = loadApp(async () => response({
        data: { gameweek: 1, players: [{ id: 6, points: 7, minutes: 90 }], finished_teams: [] }
    }));
    app.appState.currentGameweek = 1;
    app.appState.ratingData = { gameweek: 1, picks_gameweek: 1, squad: ratedSquad() };

    await app.liveScores.load(1);

    assert.equal(app.document.getElementById('rating-live-points').textContent, '14');
    assert.deepEqual([...app.appState.liveFinishedTeams.get(1)], []);
});

function seasonFixtures() {
    const clubs = {
        ARS: { id: 1, name: 'Arsenal', short_name: 'ARS' },
        BRE: { id: 2, name: 'Brentford', short_name: 'BRE' },
        CHE: { id: 3, name: 'Chelsea', short_name: 'CHE' },
        DER: { id: 4, name: 'Derby & Co', short_name: 'DER' }
    };
    const fixture = (id, gameweek, home, away, homeDifficulty, awayDifficulty) => ({
        id, gameweek, kickoff_time: `2026-08-${10 + id}T15:00:00Z`, started: false, finished: false,
        home_team: { ...clubs[home], difficulty: homeDifficulty },
        away_team: { ...clubs[away], difficulty: awayDifficulty }
    });
    return [
        fixture(1, 1, 'ARS', 'BRE', 2, 4),
        fixture(2, 1, 'CHE', 'DER', 3, 3),
        // Chelsea and Derby blank in Gameweek 2.
        fixture(3, 2, 'BRE', 'ARS', 2, 5),
        // Arsenal play twice in Gameweek 3, at home first.
        fixture(5, 3, 'DER', 'ARS', 4, 2),
        fixture(4, 3, 'ARS', 'CHE', 1, 5),
        // Outside the six-Gameweek window from Gameweek 1.
        fixture(6, 7, 'ARS', 'DER', 1, 1)
    ];
}

const gridClubs = html => Array.from(html.matchAll(/<th scope="row"><strong>(\w+)/g), match => match[1]);

test('the fixture grid shows six Gameweeks of each club, blanks and doubles, easiest run first', async () => {
    const requested = [];
    const app = loadApp(async url => {
        requested.push(url);
        return response({ results: seasonFixtures() });
    });
    app.appState.currentGameweek = 1;
    const shell = app.document.getElementById('fixture-grid-shell');

    await app.fixtureGrid.show('grid');

    assert.deepEqual(requested, ['/api/fpl/fixtures']);
    assert.equal(app.document.getElementById('fixture-grid').hidden, false);
    assert.equal(app.document.getElementById('fixture-rail').hidden, true);
    const html = shell.innerHTML;
    assert.deepEqual(Array.from(html.matchAll(/<th scope="col">GW(\d+)/g), match => Number(match[1])), [1, 2, 3, 4, 5, 6]);
    // Average FDR, a blank counting 5: ARS 25/7, BRE 26/6, DER 27/6, CHE 28/6.
    assert.deepEqual(gridClubs(html), ['ARS', 'BRE', 'DER', 'CHE']);
    const arsenal = html.split('<tr>').find(row => row.includes('<strong>ARS'));
    assert.match(arsenal, /data-fixture="4"[\s\S]*>CHE<small>H<\/small>[\s\S]*data-fixture="5"[\s\S]*>DER<small>A<\/small>/);
    assert.match(arsenal, /fdr-cell fdr-5[^>]*data-fixture="3"/);
    assert.match(arsenal, /<td class="fdr-average">3\.6<\/td>/);
    assert.doesNotMatch(html, /data-fixture="6"/);
    const chelsea = html.split('<tr>').find(row => row.includes('<strong>CHE'));
    assert.equal((chelsea.match(/fdr-blank/g) || []).length, 4);
    assert.match(html, /Derby &amp; Co/);

    app.fixtureGrid.sortBy('club');
    assert.deepEqual(gridClubs(shell.innerHTML), ['ARS', 'BRE', 'CHE', 'DER']);

    // Back to the rail and again: the season's fixtures are read once.
    await app.fixtureGrid.show('rail');
    assert.equal(app.document.getElementById('fixture-rail').hidden, false);
    await app.fixtureGrid.show('grid');
    assert.equal(requested.length, 1);
});

test('the grid follows the Gameweek on screen, and its cells open the match sheet', async () => {
    const app = loadApp(async () => response({ results: seasonFixtures() }));
    app.appState.currentGameweek = 2;
    await app.fixtureGrid.show('grid');
    const shell = app.document.getElementById('fixture-grid-shell');
    assert.deepEqual(Array.from(shell.innerHTML.matchAll(/<th scope="col">GW(\d+)/g), match => Number(match[1])), [2, 3, 4, 5, 6, 7]);
    assert.match(shell.innerHTML, /data-fixture="6"/);

    // Fixture 6 is not in this Gameweek's rail, but the grid knows it.
    app.dashboardRenderer.fixtures([]);
    await app.fixtureSummary.open('6');
    assert.equal(app.document.getElementById('fixture-dialog-title').textContent, 'ARS v DER');
});

test('a fixture grid that cannot load says so, and the rail is not touched', async () => {
    const app = loadApp(async () => response({ detail: 'Upstream unavailable' }, 400));
    const rail = app.document.getElementById('fixture-rail');
    rail.innerHTML = 'rail';

    await app.fixtureGrid.show('grid');

    assert.match(app.document.getElementById('fixture-grid-shell').innerHTML, /could not load/);
    assert.equal(rail.innerHTML, 'rail');
});
