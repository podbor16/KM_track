const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const code = fs.readFileSync(path.join(__dirname, '../../static/js/tracker-map.js'), 'utf8');
const gun = Date.UTC(2026, 11, 6, 4, 0, 0);
const sandbox = {
    CONFIG: {EVENT_NAME: 'snow7', EVENT_YEAR: 2026},
    raceGunUnixMs: gun,
    serverTimeUnix: gun + 23 * 60 * 1000,
    eventDistance: 7,
    eventCheckpoints: [{distance_km: 0}, {distance_km: 1.75}, {distance_km: 5.25}, {distance_km: 7}],
    getStatusColor: () => '#4caf50',
    getVisualLap: () => 1,
    escHtml: value => String(value),
    getLastCheckpoint: () => ({cpIdx: 1, code: 'kt1', name: 'КТ1', time: 'PT21M55S', pace: '3:44'}),
    getKtRanks: () => null,
    parseDuration: value => value === 'PT21M55S' ? '21:55' : value,
    durationToSeconds: value => value === 'PT21M55S' ? 1315 : 0,
    KMUtils: {formatTime: () => '', normalizeCategory: value => value},
};
vm.createContext(sandbox);
vm.runInContext(code, sandbox);
sandbox.getKtRanks = () => null;

const html = sandbox.buildPopupContent({
    status: 'running', start_number: 1, full_name: 'Тестовый участник', category: 'Мужчины',
    speed: 16.03, current_pace: '3:44', current_distance: 1.75,
    last_kt_unix_ms: gun + 1315 * 1000,
});
assert.ok(html.includes('Ср. темп: 3:44 мин/км'));
assert.ok(html.includes('Прогноз финиша'));
assert.ok(html.includes('41:34 (11:41:34)'));
assert.ok(!html.includes('1:27:40'));
console.log('Snow7 handicap ETA passed');
