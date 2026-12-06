// Тест для static/js/analytics-results.js: дистанции КТ в графике темпа
// по отрезкам / таблице сплитов на /results теперь берутся из реального
// конфига события (checkpoints[].distance_km), а не из производной оценки
// по time/pace. Найдено пользователем 2026-08-23: отметка KT1, ровно 5.0 км
// по конфигу, показывалась как "5.02 км" — оценка по темпу лишь
// АППРОКСИМИРУЕТ километраж, конфиг даёт точное значение.
// В проекте нет JS-тест-фреймворка — используется node:vm.
// Запуск: node tests/js/test_analytics_results_segment_km_from_config.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const ROOT = path.resolve(__dirname, '..', '..');
const utilsJs = fs.readFileSync(path.join(ROOT, 'static/js/utils.js'), 'utf-8');
const scriptJs = fs.readFileSync(path.join(ROOT, 'static/js/analytics-results.js'), 'utf-8');

function makeSimpleElement() {
    return {
        value: '', dataset: {}, style: {}, children: [], innerHTML: '', textContent: '',
        classList: {add() {}}, appendChild(child) { this.children.push(child); return child; },
    };
}
const elementsById = {};
function domStub(id) {
    if (!elementsById[id]) elementsById[id] = makeSimpleElement();
    return elementsById[id];
}

const sandbox = {
    console,
    fetch: () => Promise.resolve({ json: () => Promise.resolve({}) }),
    document: {
        getElementById: domStub,
        createElement: () => makeSimpleElement(),
        addEventListener: () => {},
        querySelectorAll: () => [],
    },
    URLSearchParams,
    location: { pathname: '/results', search: '', hash: '' },
    history: { replaceState: () => {} },
    window: {},
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(utilsJs, sandbox);
vm.runInContext(scriptJs, sandbox);

let failures = 0;
function check(name, fn) {
    try { fn(); console.log(`OK   ${name}`); }
    catch (e) { failures++; console.log(`FAIL ${name}: ${e.message}`); }
}

// Реальная схема Жары 21.1 км — KT1 РОВНО 5.0 км, не 5.02.
const DISTANCES_CFG = [
    {
        distance: '21.1 км',
        checkpoints: [
            { name: 'Старт', distance_km: 0 },
            { name: 'КТ1', distance_km: 5.0 },
            { name: 'КТ2', distance_km: 6.0 },
            { name: 'КТ3', distance_km: 10.55 },
            { name: 'КТ4', distance_km: 14.65 },
            { name: 'КТ5', distance_km: 15.65 },
            { name: 'КТ6', distance_km: 20.2 },
            { name: 'Финиш', distance_km: 21.1 },
        ],
    },
];
vm.runInContext('_liveEventDistances = ' + JSON.stringify(DISTANCES_CFG) + ';', sandbox);

check('_configCheckpointsForDistance() находит дистанцию по метке', () => {
    const cps = sandbox._configCheckpointsForDistance('21.1 км');
    assert.ok(cps, 'должен найти checkpoints для "21.1 км"');
    assert.strictEqual(cps[1].distance_km, 5.0);
});

check('_configCheckpointsForDistance() — null для неизвестной/неактивной дистанции', () => {
    assert.strictEqual(sandbox._configCheckpointsForDistance('100 км'), null);
    assert.strictEqual(sandbox._configCheckpointsForDistance(null), null);
});

// Реальный баг на живых данных 2026-08-23: runner.distance приходит как "21.1"
// (сырое число из БД, без "км"), runner.event — "21.1 км" (совпадает с
// конфигом). Приоритет был перепутан (distance первым) — конфиг тихо не
// находился, всё падало на старую производную оценку.
check('_distanceLabelForConfigLookup() — предпочитает runner.event, а не сырое runner.distance', () => {
    const runner = { distance: '21.1', event: '21.1 км' };
    assert.strictEqual(sandbox._distanceLabelForConfigLookup(runner), '21.1 км');
});
check('_distanceLabelForConfigLookup() — падает на runner.distance, если event не задан', () => {
    const runner = { distance: '21.1 км' };
    assert.strictEqual(sandbox._distanceLabelForConfigLookup(runner), '21.1 км');
});

check('buildKmMap() с конфигом — точное значение 5 (не 5.02) для KT1', () => {
    const configCps = sandbox._configCheckpointsForDistance('21.1 км');
    // Сегменты с сырыми временем/темпом, которые раньше давали НЕТОЧНОЕ 5.02
    // при делении time/pace — теперь конфиг должен победить целиком.
    const segments = [
        { segment_code: 'start-kt1', sg_time_clear: '0:16:25', sg_pace_avg: '3:17' },
    ];
    const map = sandbox.buildKmMap(segments, configCps);
    assert.strictEqual(map.kt1, 5.0);
    assert.strictEqual(map.kt6, 20.2);
    assert.strictEqual(map.finish, 21.1);
});

check('buildKmMap() без конфига (фоллбэк) — прежняя производная оценка по time/pace работает как раньше', () => {
    const segments = [
        { segment_code: 'start-kt1', sg_time_clear: '0:16:25', sg_pace_avg: '3:17' },
    ];
    const map = sandbox.buildKmMap(segments, null);
    assert.ok(map.kt1 > 4.9 && map.kt1 < 5.1, `ожидали значение около 5, получили ${map.kt1}`);
});

check('архивная Жара 2026 5 км — точки из event_id устраняют дрейф округлённого темпа', () => {
    const segments = [
        { segment_code: 'start-kt1', sg_time_clear: '00:08:01', sg_pace_avg: '00:03:12' },
        { segment_code: 'start-finish', sg_time_clear: '00:15:28', sg_pace_avg: '00:03:05' },
    ];
    const estimated = sandbox.buildKmMap(segments, null);
    assert.strictEqual(estimated.kt1, 2.51);
    assert.strictEqual(estimated.finish, 5.02);

    vm.runInContext('_eventCheckpointDistances.set(115, [0, 2.5, 5]);', sandbox);
    const checkpoints = sandbox._configCheckpointsForDistance('5 км', 115);
    const exact = sandbox.buildKmMap(segments, checkpoints);
    assert.strictEqual(exact.kt1, 2.5);
    assert.strictEqual(exact.finish, 5);
    assert.strictEqual(sandbox._configCheckpointsForDistance('5 км', 999999), null);
});

check('Snow7 2026 — чистые время, темп и места на отрезках', () => {
    vm.runInContext("currentEvent = 'snow7'; currentYear = 2026", sandbox);
    const segment = {
        segment_code: 'start-kt1', sg_time_gun: '00:17:53', sg_time_clear: '00:06:35',
        sg_pace_avg_gun: '00:10:13', sg_pace_avg: 'PT3M46S',
        sg_rank_absolute_gun: 21, sg_rank_sex_gun: 13,
        sg_rank_absolute: 4, sg_rank_sex: 3,
    };
    const kmMap = {start: 0, kt1: 1.75};
    const container = makeSimpleElement();
    sandbox.renderSegmentSection(container, 'Отрезки', '#e63946', [segment], kmMap);
    const table = container.children[2];
    const row = table.children[0].children[0].innerHTML;
    assert.ok(table.innerHTML.includes('Темп бега'));
    assert.ok(table.innerHTML.includes('Время бега'));
    assert.ok(container.children[1].textContent.includes('Общий зачёт — по официальному'));
    assert.ok(row.includes('6:35'));
    assert.ok(!row.includes('17:53'));
    assert.ok(row.includes('3:46 мин/км'));
    assert.ok(!row.includes('10:13 мин/км'));
    assert.ok(row.includes('>4</span>'));
    assert.ok(row.includes('>3</span>'));
    assert.ok(!row.includes('>21</span>'));
    assert.ok(!row.includes('>13</span>'));

    sandbox.Chart = function (_target, config) { sandbox.chartConfig = config; };
    sandbox.Chart.getChart = () => null;
    sandbox.renderPaceChart([segment], kmMap, {});
    assert.strictEqual(sandbox.chartConfig.data.datasets[0].data[0], 3.77);
    const labels = [];
    const ctx = { save() {}, restore() {}, fillText(value) { labels.push(value); } };
    sandbox.chartConfig.plugins[0].afterDatasetsDraw({
        ctx, getDatasetMeta: () => ({ data: [{ x: 10, y: 20 }] }),
    });
    assert.ok(labels.includes('6:35'));
    assert.ok(!labels.includes('17:53'));

    vm.runInContext("currentEvent = 'zhara'", sandbox);
    assert.strictEqual(sandbox.segmentPaceForDisplay(segment), '00:10:13');
    const otherContainer = makeSimpleElement();
    sandbox.renderSegmentSection(otherContainer, 'Отрезки', '#e63946', [segment], kmMap);
    assert.ok(otherContainer.children[1].children[0].children[0].innerHTML.includes('17:53'));
});

check('Snow7 2026 — место по полу видно и у чистого времени, анонимное скрыто', () => {
    vm.runInContext("currentEvent = 'snow7'; currentYear = 2026", sandbox);
    const runner = {
        surname: 'Тестов', name: 'Тест', gender: 'Мужчина', status: 'finished',
        time_gun_finish: '00:41:29', time_clear_finish: '00:26:07',
        rank_absolute: 414, rank_absolute_clean: 389,
        rank_sex: 7, rank_sex_clean: 2,
    };
    const html = sandbox.buildDetailPanelHTML(runner);
    assert.ok(html.includes('detail-time-col--net'));
    assert.ok(html.includes('М #2'));
    assert.ok(html.includes('М #7'));
    assert.ok(html.includes('>#414</span>'));
    assert.ok(html.includes('>#389</span>'));
    const anonymous = sandbox.buildDetailPanelHTML({
        ...runner, gender: '', rank_sex: null, rank_sex_clean: null,
    });
    assert.ok(anonymous.includes('detail-time-col--gun'));
    assert.ok(anonymous.includes('detail-time-col--net'));
    assert.ok(anonymous.includes('>#414</span>'));
    assert.ok(anonymous.includes('>#389</span>'));
    assert.ok(!anonymous.includes('По полу'));
});

console.log(failures === 0 ? '\nALL PASSED' : `\n${failures} FAILED`);
process.exit(failures === 0 ? 0 : 1);
