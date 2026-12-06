// legacy/static/analytics-results.js
// Javascript для страницы результатов забега
let allRunners = [];
let filteredRunners = [];
let sortState = { column: 'time_gun', direction: 'asc' }; // Дефолт: по официальному времени
let currentEvent = 'night_run';
let currentYear = new Date().getFullYear();
// Предпочтительная дистанция для дефолтного выбора на /results — ближайшая
// по event_date к сегодня (красноярское время), как на трекере. Известна
// только для АКТИВНОГО события (только для него приходит cfg.distances с
// датами из /api/current-event) — используется в populateDistances()
// только пока currentEvent совпадает с событием, для которого посчитана.
let _preferredDefaultDistance = null; // { event, distance } | null
// Конфиг дистанций активного события (с checkpoints[].distance_km) — нужен
// только чтобы показать "последняя отметка" вместо "-" у ещё бегущих (см.
// _lastCheckpointLabel()). Бегущие участники по определению существуют
// только у ТЕКУЩЕГО активного события, поэтому не нужно сверять с
// currentEvent на каждый рендер, как для _preferredDefaultDistance выше.
let _liveEventDistances = null;
let _liveEventConfig = null; // { event, year } для безопасного fallback на текущий YAML
// Точные КТ каждого event_id из /api/event-results, включая архивные годы.
const _eventCheckpointDistances = new Map();
const timeMode = 'gun'; // фиксировано для сегментных функций
const runnerDataMap = new Map(); // resultId → runner object

// Раздел /athlete-profile временно скрыт (решение пользователя,
// 2026-08-21) — кнопка "Профиль" в панели деталей до его возвращения не
// показывается. Один флаг вместо закомментированного кода — включить
// обратно: PROFILE_BUTTON_ENABLED = true.
const PROFILE_BUTTON_ENABLED = false;

const eventNameMap = KMUtils.EVENT_NAMES;
const eventColorMap = KMUtils.EVENT_COLORS;

// ──────────────── Состояние в URL (прямая ссылка на конкретный
// событие+год+дистанцию+фильтры, напр. чтобы прислать ссылку на результаты
// конкретного забега) — тот же приём, что на /start-list, см.
// analytics-start-list.js readStateFromUrl()/syncUrlFromState().
// distance/ageGroup применяются "один раз" при первой загрузке данных — их
// селекты в момент чтения URL ещё пустые (заполняются позже из реальных
// данных события в populateDistances()/populateAgeGroups()), поэтому
// напрямую задать select.value здесь бесполезно (браузер игнорирует
// значение без совпадающей <option>). Флаги обнуляются после первого
// успешного применения, чтобы не перебивать дальнейший ручной выбор
// пользователя при каждом ре-рендере фильтров.
let _urlEvent = null;
let _urlYear = null;
let _urlDistance = null;
let _urlAgeGroup = null;

function readStateFromUrl() {
    const params = new URLSearchParams(location.search);
    const event = params.get('event');
    _urlEvent = event && eventNameMap[event] ? event : null;
    const yearParam = parseInt(params.get('year'), 10);
    _urlYear = Number.isFinite(yearParam) ? yearParam : null;
    _urlDistance = params.get('distance') || null;
    _urlAgeGroup = params.get('ageGroup') || null;
    const gender = params.get('gender');
    if (gender === 'Мужчина' || gender === 'Женщина') {
        document.getElementById('genderFilter').dataset.value = gender;
    }
    const search = params.get('search');
    if (search) document.getElementById('surnameSearch').value = search;
    if (params.get('elite') === '1') document.getElementById('eliteFilter')?.classList.add('active');
}

// Пишет текущие фильтры в query-параметры при каждом применении фильтров
// (history.replaceState — НЕ pushState, иначе каждый клик фильтра добавлял
// бы шаг в историю браузера вместо осмысленных переходов).
function syncUrlFromState() {
    const params = new URLSearchParams();
    params.set('event', currentEvent);
    params.set('year', currentYear);
    const distance = document.getElementById('distanceFilter').value;
    if (distance) params.set('distance', distance);
    const gender = getGenderFilterValue();
    if (gender) params.set('gender', gender);
    const ageGroup = isSnow7Event() ? '' : document.getElementById('ageGroupFilter').value;
    if (ageGroup) params.set('ageGroup', ageGroup);
    const search = document.getElementById('surnameSearch').value;
    if (search) params.set('search', search);
    if (document.getElementById('eliteFilter')?.classList.contains('active')) params.set('elite', '1');
    const qs = params.toString();
    const newUrl = qs ? `${location.pathname}?${qs}` : location.pathname;
    if (newUrl !== location.pathname + location.search) history.replaceState(null, '', newUrl);
}

// «Жара» награждает по чистому времени, а не по официальному (решение
// оргкомитета, действует с 2026 года и далее) — единственное исключение
// среди событий Красмарафона. Сравниваем по внутреннему ключу события
// (не по отображаемому имени) — он не зависит от года.
function isZharaEvent() {
    return currentEvent === 'zhara';
}

function isSnow7Event() {
    return currentEvent === 'snow7';
}

// Протоколы с одной колонкой времени (большинство 2024) — только официальное
// время, чистого нет (решение пользователя 2026-10-06): колонка «Чистое время»
// скрыта, основное время и места — официальные, в т.ч. у Жары. До первых
// финишей (живая гонка) чистое время считается имеющимся.
function hasCleanTimes() {
    return !allRunners.some(r => r.time_gun_finish) || allRunners.some(r => r.time_clear_finish);
}

function cleanIsPrimary() {
    return isZharaEvent() && hasCleanTimes();
}

// Расставляет заголовки+сортировку двух колонок времени в зависимости от
// события: для Жары чистое время идёт первым, для остальных — официальное.
function updateTimeColumnHeaders() {
    const th1 = document.getElementById('thTimeCol1');
    const th2 = document.getElementById('thTimeCol2');
    if (!th1 || !th2) return;
    const gun  = { label: 'Офиц. время',  key: 'time_gun' };
    const net  = { label: 'Чистое время', key: 'time_net' };
    const [first, second] = cleanIsPrimary() ? [net, gun] : [gun, net];
    th1.textContent = first.label;
    th1.setAttribute('onclick', `sortTable('${first.key}')`);
    th2.textContent = second.label;
    th2.setAttribute('onclick', `sortTable('${second.key}')`);
    th2.classList.add('km-th--sort');
    th2.style.display = hasCleanTimes() ? '' : 'none';
}

// Дефолтная сортировка при смене события — чистое время для Жары,
// официальное для остальных. Сбрасывается при каждой смене события/года,
// пользователь может дальше сортировать вручную кликом по заголовку.
function resetSortStateForEvent() {
    sortState = { column: isZharaEvent() ? 'time_net' : 'time_gun', direction: 'asc' };
    updateTimeColumnHeaders();
}

// Годы с результатами и их event_id — из БД (/api/results-years), кэш по
// событию: {event: [{year, event_ids}], …}. Раньше была хардкод-таблица
// event_id — в неё попадали годы без результатов и чужие event_id.
const resultsYearsCache = {};

async function fetchResultsYears(event) {
    if (resultsYearsCache[event]) return resultsYearsCache[event];
    const eventName = KMUtils.eventDbName(event);
    if (!eventName) return [];
    try {
        const data = await KMUtils.fetchFresh(`/api/results-years?event_name=${encodeURIComponent(eventName)}`).then(r => r.json());
        resultsYearsCache[event] = Array.isArray(data.years) ? data.years : [];
    } catch {
        return [];
    }
    return resultsYearsCache[event];
}

// event_id дистанций события за год (пусто — результатов нет)
function eventIdsFor(event, year) {
    const hit = (resultsYearsCache[event] || []).find(y => y.year === Number(year));
    return hit ? hit.event_ids : [];
}

// Последний год, в котором у события есть результаты (кэш fetchResultsYears) —
// дефолт при первой загрузке страницы и при смене события в селекторе.
function latestResultsYearForEvent(event) {
    const years = resultsYearsCache[event] || [];
    return years.length ? years[0].year : null;
}

// Инициализация страницы — дефолт: активный забег + последний год с
// данными, переопределяется параметрами URL, если открыли по прямой
// ссылке. Именованная функция (не анонимная в addEventListener) — чтобы её
// можно было вызвать напрямую из тестов (см. analytics-start-list.js).
async function initResultsPage() {
    readStateFromUrl();
    try {
        const cfg = await KMUtils.fetchFresh('/api/current-event').then(r => r.json());
        currentEvent = _urlEvent || cfg.event || 'night_run';
        const cfgYear = cfg.year || new Date().getFullYear();
        await fetchResultsYears(currentEvent);
        const urlYearOk = _urlYear && eventIdsFor(currentEvent, _urlYear).length;
        currentYear = (urlYearOk ? _urlYear : null) || latestResultsYearForEvent(currentEvent) || cfgYear;

        // Дефолтная дистанция по дате — только для события, которое сейчас
        // реально активно (cfg.distances — данные именно про cfg.event, не
        // про currentEvent, если он подставлен из URL и отличается).
        const preferred = cfg.event && cfg.distances
            ? KMUtils.pickDefaultDistance(cfg.distances)
            : null;
        _preferredDefaultDistance = preferred ? { event: cfg.event, distance: preferred.distance } : null;
        _liveEventDistances = cfg.distances || null;
        _liveEventConfig = { event: cfg.event, year: cfg.year };
    } catch {
        currentEvent = _urlEvent || 'night_run';
        await fetchResultsYears(currentEvent);
        currentYear  = _urlYear || latestResultsYearForEvent(currentEvent) || (new Date().getFullYear() - 1);
    }
    populateYearSelector((resultsYearsCache[currentEvent] || []).map(y => y.year));
    document.getElementById('eventResultsSelector').value = currentEvent;
    document.getElementById('yearResultsSelector').value  = currentYear;
    updateEventThemeColor();
    updateEventBanner();
    updatePageTitle();
    resetSortStateForEvent();
    loadRunnersData();

    new SSEClient('/api/sse/notify', {
        results_updated: (msg) => {
            const ids = eventIdsFor(currentEvent, currentYear);
            if (!msg.event_id || ids.includes(msg.event_id)) loadRunnersData(true);
        },
        pd_refused_changed: (msg) => {
            const ids = eventIdsFor(currentEvent, currentYear);
            if (!msg.event_id || ids.includes(msg.event_id)) loadRunnersData(true);
        }
    });
}
document.addEventListener('DOMContentLoaded', initResultsPage);

document.addEventListener('click', e => {
    const tab = e.target.closest('.detail-tab');
    if (!tab) return;
    const panel = tab.closest('td');
    panel.querySelectorAll('.detail-tab').forEach(t => t.classList.toggle('active', t === tab));
    panel.querySelectorAll('.detail-tab-pane').forEach(p =>
        p.classList.toggle('active', p.dataset.pane === tab.dataset.tab)
    );
});

// Функция обновления цвета темы в зависимости от события
function updateEventThemeColor() {
    const color = eventColorMap[currentEvent] || '#EE2D62';
    document.documentElement.style.setProperty('--primary-color', color);
}

// Селектор годов — только годы, в которых у события есть результаты
// (fetchResultsYears); нет ни одного — текущий год (пустая таблица).
function populateYearSelector(years) {
    const yearSelector = document.getElementById('yearResultsSelector');
    if (!yearSelector) return;
    yearSelector.innerHTML = '';
    const list = years && years.length ? years : [new Date().getFullYear()];
    list.forEach(year => {
        const option = document.createElement('option');
        option.value = year;
        option.textContent = year;
        yearSelector.appendChild(option);
    });
}

// Функция переключения события и года. trigger различает, какой селектор
// вызвал смену ('event'/'year') — год автоматически переключается на
// последний доступный ТОЛЬКО при смене события, ручной выбор года не
// перебивается.
async function switchEventResults(trigger) {
    currentEvent = document.getElementById('eventResultsSelector').value;
    const yearSel = document.getElementById('yearResultsSelector');

    if (trigger === 'event') {
        const years = await fetchResultsYears(currentEvent);
        populateYearSelector(years.map(y => y.year));
        const latestYear = latestResultsYearForEvent(currentEvent);
        currentYear = latestYear || new Date().getFullYear();
        yearSel.value = currentYear;
    } else {
        currentYear = parseInt(yearSel.value);
    }

    // Обновляем цвет темы
    updateEventThemeColor();

    // Меняем фоновую картинку баннера события
    updateEventBanner();

    // Обновляем заголовок страницы
    updatePageTitle();

    // Дефолтная сортировка + заголовки колонок под новое событие
    resetSortStateForEvent();

    // Перезагружаем данные
    loadRunnersData();
}

function updatePageTitle() {
    const title = document.getElementById('pageTitle');
    if (!title) return;
    const name = eventNameMap[currentEvent] || currentEvent;
    const distSel = document.getElementById('distanceFilter');
    const dist = distSel && distSel.value ? `, ${distSel.value}` : '';
    const subtitle = `${name} ${currentYear}${dist}`;
    const subtitleStyle = _eventBannerVisible ? ' style="display:none"' : '';
    title.innerHTML = `Результаты<br><span class="page-title-event"${subtitleStyle}>${subtitle}</span>`;
    const bannerTitle = document.getElementById('eventBannerTitle');
    if (bannerTitle) bannerTitle.textContent = subtitle;
}

// Видимость серого подзаголовка под h1 зависит от того, показан ли баннер
// (проверяется асинхронной загрузкой картинки — см. updateEventBanner).
// Флаг общий с updatePageTitle(): рендер результатов дёргает updatePageTitle()
// уже ПОСЛЕ завершения загрузки баннера (порядок не гарантирован), поэтому
// решение "показывать ли подзаголовок" нельзя принимать только в момент
// onload/onerror картинки — оно должно применяться и при каждой
// пересборке заголовка через innerHTML.
let _eventBannerVisible = false;

// Декоративный баннер события над тулбаром — показывается ТОЛЬКО если для
// события реально есть фото в static/images/events/ (не у всех событий оно
// есть). Наличие проверяется загрузкой картинки в браузере (Image()
// onload/onerror), а не хардкод-списком — новое фото подхватится само.
function updateEventBanner() {
    const banner = document.getElementById('eventBanner');
    if (!banner) return;
    const eventDisplayName = eventNameMap[currentEvent] || '';
    if (!eventDisplayName) {
        banner.style.display = 'none';
        _eventBannerVisible = false;
        _setPageTitleSubtitleVisible(true);
        return;
    }
    const imageUrl = KMUtils.versioned(`/static/images/events/${encodeURIComponent(KMUtils.eventDbName(currentEvent))}.png`);
    const img = new Image();
    img.onload = () => {
        banner.style.backgroundImage = `url('${imageUrl}')`;
        banner.style.display = '';
        _eventBannerVisible = true;
        _setPageTitleSubtitleVisible(false);
    };
    img.onerror = () => {
        banner.style.display = 'none';
        _eventBannerVisible = false;
        _setPageTitleSubtitleVisible(true);
    };
    img.src = imageUrl;
}

function _setPageTitleSubtitleVisible(visible) {
    const subtitle = document.querySelector('.page-title-event');
    if (subtitle) subtitle.style.display = visible ? '' : 'none';
}

// Функция загрузки данных
async function loadRunnersData(silent = false) {
    console.log(`Загрузка данных для результатов: ${currentEvent} ${currentYear}`);
    if (!silent) {
        allRunners = [];
        filteredRunners = [];
        document.getElementById('resultsTableBody').innerHTML = '';
        document.getElementById('resultsWrapper').style.display = 'none';
        showLoading(true);
    }

    try {
        let rawData = [];
        
        // event_id дистанций события за год — из /api/results-years
        const eventIds = eventIdsFor(currentEvent, currentYear);

        if (eventIds.length) {
            console.log('Загрузка результатов из БД через API');

            for (const eventId of eventIds) {
                const response = await KMUtils.fetchFresh(`/api/event-results?event_id=${eventId}`);
                
                if (!response.ok) {
                    throw new Error(`Ошибка загрузки результатов для event_id=${eventId}`);
                }
                
                const data = await response.json();
                console.log(`Загружено из БД (event_id=${eventId}):`, data.results ? data.results.length : 0, 'участников');
                if (Array.isArray(data.checkpoint_distances) && data.checkpoint_distances.length > 1) {
                    _eventCheckpointDistances.set(Number(eventId), data.checkpoint_distances);
                } else {
                    _eventCheckpointDistances.delete(Number(eventId));
                }
                // event_id не приходит в самих результатах (только в query
                // параметре запроса) — событий-групп с несколькими
                // дистанциями (Жара/Первомай/Достигая цели) объединяют
                // несколько event_id в один allRunners, поэтому привязку
                // нужно проставить здесь, до конкатенации, иначе после
                // merge её не восстановить (нужна для ссылки на диплом).
                rawData = rawData.concat((data.results || []).map(r => ({ ...r, event_id: eventId })));
            }
        } else {
            // Для неизвестных комбинаций загружаем из legacy API
            const eventName = KMUtils.eventDbName(currentEvent) || 'Ночной забег';
            const apiUrl = `/api/race-results?event_name=${encodeURIComponent(eventName)}&year=${currentYear}`;
            console.log('Запрос к ' + apiUrl);
            
            const response = await KMUtils.fetchFresh(apiUrl);
            console.log('Ответ от /api/race-results получен, статус:', response.status);
            const data = await response.json();
            
            rawData = Array.isArray(data) ? data : (data.runners || data.data || data.results || []);
        }
        
        console.log('rawData:', rawData.length, 'элементов');
        
        // Нормализуем данные в единый формат
        allRunners = normalizeRunnerData(rawData);
        _computeLiveRanks(allRunners);
        if (!hasCleanTimes() && sortState.column === 'time_net') sortState.column = 'time_gun';
        updateTimeColumnHeaders();

        console.log('allRunners после нормализации:', allRunners.length);
        if (allRunners.length > 0) {
            console.log('Пример первого элемента:', allRunners[0]);
        }
        
        // Заполняем фильтры
        populateGenderFilter(allRunners);
        populateAgeGroups(allRunners);
        populateDistances(allRunners);

        applyFilters();
        if (!silent) {
            showLoading(false);
            document.getElementById('resultsWrapper').style.display = '';
        }
    } catch (error) {
        if (!silent) {
            console.error('❌ Ошибка загрузки данных:', error);
            showError('Ошибка загрузки данных: ' + error.message);
            showLoading(false);
            document.getElementById('resultsWrapper').style.display = '';
        } else {
            console.warn('⚠️ Фоновое обновление результатов не удалось:', error.message);
        }
    }
}

// Функция нормализации данных из разных источников
function normalizeRunnerData(runners) {
    if (!Array.isArray(runners)) {
        console.warn('⚠️ Ожидается массив, получено:', typeof runners);
        return [];
    }
    
    return runners.map(runner => {
        // Если это уже нормализованные данные, возвращаем как есть
        if (runner.status !== undefined && runner.gender !== undefined) {
            return runner;
        }
        
        // Нормализуем данные из БД
        return {
            // ID результата (важно для загрузки сегментов!)
            id: runner.id || runner.client_id || '',
            client_id: runner.client_id,
            
            // Основная информация
            surname: runner.surname || '',
            name: runner.name || '',
            full_name: runner.full_name || `${runner.surname || ''} ${runner.name || ''}`,
            birthdate: runner.birthday || runner.birthdate || '',
            gender: convertSexToGender(runner.sex),  // Будет "Мужчина" или "Женщина"
            sex: runner.sex,
            category: KMUtils.normalizeCategory(runner.category || ''),

            // Статус и результаты
            status: convertRaceStatus(runner.race_status),
            race_status: runner.race_status,

            // Время и темп
            'times.official_:::finish:::': runner.time_clear_finish,
            time_clear_finish: runner.time_clear_finish,
            time_gun_finish: runner.time_gun_finish,
            finish_pace_avg: runner.finish_pace_avg,
            finish_pace_avg_gun: runner.finish_pace_avg_gun,
            finish_pace_avg_clean: runner.finish_pace_avg_clean,
            
            // Место и ранк (официальное время)
            rank_absolute: runner.rank_absolute,
            rank_sex: runner.rank_sex,
            rank_category: runner.rank_category,
            // Место по чистому времени
            rank_absolute_clean: runner.rank_absolute_clean,
            rank_sex_clean: runner.rank_sex_clean,
            rank_category_clean: runner.rank_category_clean,
            start_number: runner.start_number,
            is_elite: runner.is_elite,
            is_pacer: runner.is_pacer,
            event_id: runner.event_id,

            // Дистанция и событие - используем distance_from_event из БД если есть
            event: runner.event || runner.distance_from_event || 'Ночной забег',
            distance: runner.distance || runner.distance_from_event || '5 км',

            // Дополнительные поля
            checkpoints: runner.checkpoints || {},

            // Живая дистанция участника (та же calculate_live_position, что
            // двигает маркеры на трекере) — используется для живого "Места"
            // до финиша, см. _computeLiveRanks()/_liveRankTier().
            current_distance: runner.current_distance,
            // Метка ЕСТЬ только если реально пройдена хотя бы одна КТ (не
            // просто идёт оценка темпа до первой КТ) — именно это отличает
            // "ни у одного участника нет отметки" (алфавит) от "первая
            // отметка пришла" (живое место).
            last_kt_unix_ms: runner.last_kt_unix_ms
        };
    });
}

// Тир строки для сортировки/тай-брейка "Место" и колонок времени: 0=финишировал
// (официальное место), 1=бежит и прошёл хотя бы одну КТ (живое место по
// current_distance), 2=DNF/DSQ (отдельной группой после бегущих — решение
// пользователя 2026-08-23), 3=ещё не стартовал ИЛИ бежит, но КТ ещё нет
// (только алфавит — пока нет ни одной отметки, таблица целиком в этом тире).
function _liveRankTier(runner) {
    if (runner.status === 'finished') return 0;
    if (runner.status === 'running' && runner.last_kt_unix_ms) return 1;
    if (runner.status === 'dnf' || runner.status === 'dsq' || runner.status === 'disqualified') return 2;
    return 3;
}

// Живое "Место" для тех, кто ещё не финишировал, но уже прошёл хотя бы одну
// КТ — считается ОДИН раз на весь набор участников (не на каждую смену
// фильтра пол/возр. группа), ровно как официальные rank_absolute/rank_sex/
// rank_category с сервера: сами группы "по полу"/"по категории" не зависят
// от того, что сейчас выбрано в UI, только отображение выбирает нужное поле
// (см. getActiveLiveRankField()). current_distance приходит с сервера уже
// готовый (та же calculate_live_position, что двигает маркеры на трекере).
//
// Нумерация ПРОДОЛЖАЕТ официальный счёт финишировавших, а не начинается
// заново с 1 — иначе на экране одновременно два разных "1-х места" (баг,
// найденный пользователем на живых данных 2026-08-23: бегущие лидеры с
// медалями 1/2/3 показывались сразу под официальным 19-м местом). Та же
// модель непрерывной живой позиции, что уже работает на Siberman
// (racePos/raceSortKey) — там место тоже не начинается заново для тех,
// кто ещё не закончил гонку.
function _computeLiveRanks(runners) {
    // Официальные места Жары — по _clean-полям (награждение по чистому
    // времени), у остальных событий — обычные. Тот же суффикс, что и в
    // getActiveRankField(), но вычислен один раз здесь (cleanIsPrimary() не
    // зависит от текущего UI-фильтра, в отличие от выбора поля по scope).
    const officialSuffix = cleanIsPrimary() ? '_clean' : '';
    const finished = runners.filter(r => _liveRankTier(r) === 0);
    const running = runners.filter(r => _liveRankTier(r) === 1);
    const snow7 = isSnow7Event();

    const byProgressDesc = (a, b) => {
        const d = (b.current_distance || 0) - (a.current_distance || 0);
        if (d !== 0) return d;
        return (a.surname || '').localeCompare(b.surname || '', 'ru');
    };
    // У Снежной семёрки прогноз current_distance между КТ может обогнать
    // фактическую отметку. На одной КТ раньше отметившийся идёт выше.
    const lastCheckpointIndex = r => {
        for (let i = 7; i >= 1; i--) {
            if (r.checkpoints?.[`kt${i}`]?.time) return i;
        }
        return 0;
    };
    const bySnow7Checkpoint = (a, b) => {
        const checkpointDiff = lastCheckpointIndex(b) - lastCheckpointIndex(a);
        if (checkpointDiff) return checkpointDiff;
        const timeDiff = (a.last_kt_unix_ms || Infinity) - (b.last_kt_unix_ms || Infinity);
        if (timeDiff) return timeDiff;
        return (Number(a.start_number) || Infinity) - (Number(b.start_number) || Infinity);
    };
    // Плотная последовательная нумерация без пропусков гарантируется
    // _assign_ranks() на сервере — максимум официального места в группе
    // равен числу финишировавших в этой же группе.
    const maxField = (group, field) => group.reduce((m, r) => Math.max(m, r[field] || 0), 0);
    const assignContinuing = (group, offset, field) => {
        [...group].sort(snow7 ? bySnow7Checkpoint : byProgressDesc).forEach((r, i) => { r[field] = offset + i + 1; });
    };

    assignContinuing(running, maxField(finished, 'rank_absolute' + officialSuffix), 'live_rank_absolute');

    const groupBy = (list, keyField) => {
        const map = new Map();
        list.forEach(r => {
            const key = r[keyField];
            if (!key) return;
            if (!map.has(key)) map.set(key, []);
            map.get(key).push(r);
        });
        return map;
    };
    const runningBySex = groupBy(running, 'gender');
    const finishedBySex = groupBy(finished, 'gender');
    runningBySex.forEach((group, sex) => {
        assignContinuing(group, maxField(finishedBySex.get(sex) || [], 'rank_sex' + officialSuffix), 'live_rank_sex');
    });

    if (snow7) return;
    const runningByCategory = groupBy(running, 'category');
    const finishedByCategory = groupBy(finished, 'category');
    runningByCategory.forEach((group, cat) => {
        assignContinuing(group, maxField(finishedByCategory.get(cat) || [], 'rank_category' + officialSuffix), 'live_rank_category');
    });
}

// "10.55 км" — дистанция последней реально пройденной отметки участника,
// показывается вместо "-" в колонках времени, пока участник ещё бежит
// (запрос пользователя 2026-08-23). _liveEventDistances — конфиг активного
// события с checkpoints[].distance_km (см. initResultsPage()); бегущие
// участники есть только у активного события, поэтому матчить по
// currentEvent, как для _preferredDefaultDistance, не нужно.
function _lastCheckpointLabel(runner) {
    if (!_liveEventDistances || !runner.checkpoints) return null;
    const dist = _liveEventDistances.find(d => d.distance === runner.distance || d.distance === runner.event);
    if (!dist || !dist.checkpoints) return null;
    for (let i = 7; i >= 1; i--) {
        const cp = runner.checkpoints[`kt${i}`];
        if (cp && cp.time) {
            const km = dist.checkpoints[i]?.distance_km;
            return km != null ? `${km} км` : null;
        }
    }
    return null;
}

// Конвертируем пол из БД в формат приложения (сохраняем на русском)
function convertSexToGender(sex) {
    if (!sex) return '';
    const lowerSex = sex.toLowerCase();
    if (lowerSex.includes('муж') || lowerSex === 'male' || lowerSex === 'm') return 'Мужчина';
    if (lowerSex.includes('жен') || lowerSex === 'female' || lowerSex === 'f') return 'Женщина';
    return sex;  // Возвращаем исходное значение если не распознали
}

// Конвертируем статус из БД в формат приложения
function convertRaceStatus(raceStatus) {
    if (!raceStatus) return 'notstarted';
    const lowerStatus = raceStatus.toLowerCase();

    // DNF/DSQ (значения из convert_status() в load_race_results.py — ровно
    // "DNF"/"DSQ") раньше не матчились НИ ОДНИМ правилом ниже и молча
    // попадали в дефолт 'notstarted' — участник, сошедший с дистанции,
    // выглядел как не стартовавший вовсе.
    if (lowerStatus.includes('dnf')) return 'dnf';
    if (lowerStatus.includes('dsq')) return 'dsq';
    if (lowerStatus.includes('finish')) return 'finished';
    if (lowerStatus.includes('notstarted') || lowerStatus.includes('not start')) return 'notstarted';
    if (lowerStatus.includes('running') || lowerStatus.includes('started')) return 'running';
    if (lowerStatus.includes('withdraw')) return 'disqualified';
    if (lowerStatus.includes('disqualif')) return 'disqualified';

    return 'notstarted';
}


// Пилюли пола — только те, что реально встречаются у участников (напр. на
// "Женской семёрке" мужчин нет вообще, не показываем такой вариант).
// genderFilter — контейнер <div>, а не <select>: активное значение хранится
// в data-value, читается через getGenderFilterValue().
function populateGenderFilter(runners) {
    const container = document.getElementById('genderFilter');
    const savedValue = container.dataset.value || '';

    const snow7 = isSnow7Event();
    const genders = new Set();
    runners.forEach(runner => {
        if (runner.gender && (!snow7 || runner.gender === 'Женщина' || runner.gender === 'Мужчина')) {
            genders.add(runner.gender);
        }
    });

    // Женщина раньше Мужчины — соответствует порядку в остальном UI
    const order = { 'Женщина': 0, 'Мужчина': 1 };
    const sortedGenders = Array.from(genders).sort((a, b) => (order[a] ?? 99) - (order[b] ?? 99));
    const values = ['', ...sortedGenders];
    const newValue = values.includes(savedValue) ? savedValue : '';

    // Значение фильтра (data-value/сравнения с runner.gender) остаётся
    // "Мужчина"/"Женщина" — меняется только отображаемый текст пилюли,
    // тот же приём, что уже используется в tracker-api.js для кнопок пола.
    const labels = { 'Женщина': 'Женщины', 'Мужчина': 'Мужчины' };
    container.innerHTML = '';
    values.forEach(value => {
        const pill = document.createElement('button');
        pill.type = 'button';
        pill.className = 'km-pill' + (value === newValue ? ' active' : '');
        pill.textContent = value ? (labels[value] || value) : 'Все';
        pill.addEventListener('click', () => setGenderFilter(value));
        container.appendChild(pill);
    });
    container.dataset.value = newValue;
}

// Текущее значение пилюли пола: '' | 'Мужчина' | 'Женщина'
function getGenderFilterValue() {
    return document.getElementById('genderFilter').dataset.value || '';
}

// Переключает активную пилюлю пола — вызывается по клику (эквивалент
// прежнего onchange у <select>). Дальнейший ре-рендер пилюль (с уже
// правильным активным значением) происходит внутри applyFilters() →
// populateGenderFilter(allRunners), как и раньше для select.
function setGenderFilter(value) {
    document.getElementById('genderFilter').dataset.value = value;
    onGenderChange();
}

// Заполняем опции возрастных групп
function populateAgeGroups(runners) {
    const ageGroupSelect = document.getElementById('ageGroupFilter');
    const snow7 = isSnow7Event();
    document.getElementById('ageGroupFilterGroup').style.display = snow7 ? 'none' : '';
    if (snow7) {
        ageGroupSelect.innerHTML = '';
        _urlAgeGroup = null;
        return;
    }
    const genderFilter = getGenderFilterValue(); // Получаем выбранный пол
    const savedValue = ageGroupSelect.value;

    // Дистанция всегда выбрана (опции "Все" у distanceFilter нет — места по
    // категории считаются отдельно на каждый event_id). Схемы категорий у
    // разных дистанций одного события могут не совпадать (напр. "Жара":
    // 5 км — укрупнённая "50-59", 21.1 км — сплит "50-54"/"55-59"), поэтому
    // список категорий должен строиться только по runners текущей дистанции,
    // иначе в выпадашке остаются категории, для которых на этой дистанции
    // нет ни одного участника.
    const distanceFilter = document.getElementById('distanceFilter').value;
    const scopedRunners = distanceFilter
        ? runners.filter(r => (r.event || '') === distanceFilter)
        : runners;

    // Категория → множество полов, которым она реально встречается у участников.
    // Формат строки category не унифицирован между событиями ("Ж 49" / "женщины
    // до 49 лет" / "Мужчины 30-39"), поэтому определяем пол категории по факту
    // (runner.gender уже нормализован одинаково везде), а не парсингом строки.
    const categoryGenders = new Map();
    scopedRunners.forEach(runner => {
        const cat = runner.category || runner.age_group || runner['Возрастная категория'];
        if (!cat) return;
        if (!categoryGenders.has(cat)) categoryGenders.set(cat, new Set());
        if (runner.gender) categoryGenders.get(cat).add(runner.gender);
    });

    // Очищаем текущие опции
    ageGroupSelect.innerHTML = '';

    // Добавляем опцию "Все" первой
    const allOption = document.createElement('option');
    allOption.value = '';
    allOption.textContent = 'Все';
    ageGroupSelect.appendChild(allOption);

    // Фильтруем группы по выбранному полу
    let filteredGroups = Array.from(categoryGenders.keys());

    if (genderFilter) {
        filteredGroups = filteredGroups.filter(group => categoryGenders.get(group).has(genderFilter));
    }
    
    // Порядок возраста — первое число в названии категории, по возрастанию.
    // Раньше был список regex под конкретные диапазоны ("49"/"50-59"/...) —
    // не покрывал детские категории Жары ("Ж12-13"/"Ж14-15"/"Ж16-17", все
    // падали в один "прочее"-бакет и шли в произвольном порядке) и путал
    // "75-79"/"80+" (оба матчили одно и то же правило). Числовое извлечение
    // работает для любого формата без хардкода границ конкретного события —
    // тот же приём, что уже в KMUtils.categoryOrder() на /start-list.
    const ageGroupOrder = cat => {
        const m = cat.match(/\d+/);
        return m ? parseInt(m[0], 10) : 999;
    };

    // Сортируем группы в правильном порядке
    const sortedGroups = filteredGroups.sort((a, b) => {
        // Если пол не выбран - женские группы в начало, потом мужские
        if (!genderFilter) {
            const aIsFemale = categoryGenders.get(a).has('Женщина');
            const bIsFemale = categoryGenders.get(b).has('Женщина');

            if (aIsFemale && !bIsFemale) return -1;
            if (!aIsFemale && bIsFemale) return 1;
        }

        return ageGroupOrder(a) - ageGroupOrder(b);
    });
    
    sortedGroups.forEach(group => {
        const option = document.createElement('option');
        option.value = group;
        option.textContent = group;
        ageGroupSelect.appendChild(option);
    });
    
    // Восстанавливаем значение: приоритет — значение из URL при первой
    // загрузке (once, см. readStateFromUrl), иначе текущее выбранное,
    // иначе "Все"
    const optionValues = Array.from(ageGroupSelect.options).map(opt => opt.value);
    if (_urlAgeGroup && optionValues.includes(_urlAgeGroup)) {
        ageGroupSelect.value = _urlAgeGroup;
        _urlAgeGroup = null;
    } else if (savedValue && optionValues.includes(savedValue)) {
        ageGroupSelect.value = savedValue;
    } else {
        // Если выбранное значение больше не доступно, выбираем "Все"
        ageGroupSelect.value = '';
    }
}

// Заполняем опции дистанций
function populateDistances(runners) {
    const distanceSelect = document.getElementById('distanceFilter');
    const savedValue = distanceSelect.value; // Сохраняем текущее выбранное значение
    const distances = new Set();
    
    runners.forEach(runner => {
        let distance = null;
        // Проверяем возможные названия полей для дистанции
        if (runner.event) {
            distance = runner.event;
        } else if (runner.distance) {
            distance = runner.distance;
        }
        if (distance) {
            distances.add(distance);
        }
    });
    
    // Очищаем текущие опции
    distanceSelect.innerHTML = '';

    // "Все" не даём выбрать: rank_absolute/rank_sex/rank_category считаются
    // отдельно на каждую дистанцию (event_id) — при смешении дистанций места
    // задваиваются и теряют смысл. Дистанция должна быть выбрана всегда.

    // Сортируем дистанции по возрастанию
    const sortedDistances = Array.from(distances).sort((a, b) => {
        // Извлекаем числовое значение для сортировки
        const numA = KMUtils.parseDistanceKm(a);
        const numB = KMUtils.parseDistanceKm(b);
        if (numA !== numB) {
            return numA - numB;
        }
        // Если значения одинаковые, сортируем по строке
        return a.localeCompare(b, 'ru');
    });

    sortedDistances.forEach(distance => {
        const option = document.createElement('option');
        option.value = distance;
        option.textContent = distance;
        distanceSelect.appendChild(option);
    });

    // Восстанавливаем значение: приоритет — значение из URL при первой
    // загрузке (once, см. readStateFromUrl), иначе текущее выбранное,
    // иначе дистанция ближайшая по дате к сегодня (только для активного
    // события — см. _preferredDefaultDistance), иначе первая по умолчанию
    const preferredDistance = _preferredDefaultDistance && _preferredDefaultDistance.event === currentEvent
        ? _preferredDefaultDistance.distance
        : null;
    if (_urlDistance && sortedDistances.includes(_urlDistance)) {
        distanceSelect.value = _urlDistance;
        _urlDistance = null;
    } else if (savedValue && sortedDistances.includes(savedValue)) {
        distanceSelect.value = savedValue;
    } else if (preferredDistance && sortedDistances.includes(preferredDistance)) {
        distanceSelect.value = preferredDistance;
    } else if (sortedDistances.length > 0) {
        distanceSelect.value = sortedDistances[0];
    }
}

// Обработчик изменения пола - обновляет доступные возрастные группы
function onGenderChange() {
    // Пересчитываем доступные возрастные группы в зависимости от выбранного пола
    populateAgeGroups(allRunners);
    // Затем применяем все фильтры
    applyFilters();
}

// Применяем фильтры к данным
function applyFilters() {
    const genderFilter = getGenderFilterValue();
    const ageGroupFilter = isSnow7Event() ? '' : document.getElementById('ageGroupFilter').value;
    const distanceFilter = document.getElementById('distanceFilter').value;
    const surnameSearch = KMUtils.searchNorm(document.getElementById('surnameSearch').value);
    
    console.log('Применение фильтров:', { genderFilter, ageGroupFilter, distanceFilter, surnameSearch, totalRunners: allRunners.length });
    
    // Числовой запрос — поиск по стартовому номеру, иначе — по фамилии с начала строки
    const isNumericSearch = /^\d+$/.test(surnameSearch);
    const eliteOnly = KMUtils.eliteFilterSync(
        distanceFilter ? allRunners.filter(r => (r.event || '') === distanceFilter) : allRunners);

    filteredRunners = allRunners.filter(runner => {
        if (eliteOnly && !runner.is_elite) return false;
        if (surnameSearch !== '') {
            if (isNumericSearch) {
                if (!String(runner.start_number).includes(surnameSearch)) {
                    return false;
                }
            } else {
                const runnerSurname = KMUtils.searchNorm(runner.surname);
                if (!runnerSurname.startsWith(surnameSearch)) {
                    return false;
                }
            }
        }
        
        // Ключевые данные для работы
        let runnerGender = (runner.gender || '').trim();
        
        // Фильтр по полу
        if (genderFilter !== '' && runnerGender !== genderFilter) {
            return false;
        }
        
        // Фильтр по возрастной группе
        let runnerCategory = runner.category || runner.age_group || '';
        
        if (ageGroupFilter !== '' && runnerCategory !== ageGroupFilter) {
            return false;
        }
        
        // Фильтр по дистанции
        let runnerDistance = runner.event || '';
        
        if (distanceFilter !== '' && runnerDistance !== distanceFilter) {
            return false;
        }
        
        return true;
    });
    
    console.log(`Результат фильтрации: ${filteredRunners.length} из ${allRunners.length} участников`);
    
    // Заполняем фильтры со ВСЕМИ данными (чтобы опции не исчезали)
    populateGenderFilter(allRunners);
    populateAgeGroups(allRunners);
    populateDistances(allRunners);
    
    document.getElementById('resultsWrapper').style.display = '';
    renderResultsTable(_sortArray(filteredRunners));

    // Обновляем заголовок (дистанция могла смениться)
    updatePageTitle();

    // Прямая ссылка на текущий вид (событие/год/дистанция/фильтры) в URL
    syncUrlFromState();
}

const formatTime = KMUtils.formatTime.bind(KMUtils);
const calculatePace = KMUtils.calculatePace.bind(KMUtils);

// Место должно пересчитываться под активные фильтры пол/возрастная группа —
// сервер уже присылает все три варианта (rank_absolute/rank_sex/rank_category),
// каждый посчитан отдельно на дистанцию (event_id). Возрастная группа в этой
// системе уже включает пол ("женщины до 49 лет"), поэтому при активном
// фильтре по группе rank_category достаточен сам по себе.
// Для Жары берём _clean-варианты — награждение там по чистому времени.
// prefix — 'live_' для живых мест (см. getActiveLiveRankField()), у них нет
// gun/clean-различия (считаются по дистанции, не по времени финиша).
function _rankFieldForScope(suffix, prefix = '') {
    const genderFilter = getGenderFilterValue();
    const ageGroupFilter = isSnow7Event() ? '' : document.getElementById('ageGroupFilter').value;
    if (ageGroupFilter !== '') return prefix + 'rank_category' + suffix;
    if (genderFilter !== '') return prefix + 'rank_sex' + suffix;
    return prefix + 'rank_absolute' + suffix;
}

function getActiveRankField() {
    return _rankFieldForScope(cleanIsPrimary() ? '_clean' : '');
}

function getActiveLiveRankField() {
    return _rankFieldForScope('', 'live_');
}

// Применяет текущий sortState к массиву, возвращает отсортированную копию
function _sortArray(arr, { column, direction } = sortState) {
    if (!column) return arr;
    return [...arr].sort((a, b) => {
        let valA, valB;
        switch (column) {
            case 'rank': {
                const tierA = _liveRankTier(a), tierB = _liveRankTier(b);
                if (tierA !== tierB) return tierA - tierB;
                if (tierA === 0) {
                    const rankField = getActiveRankField();
                    valA = a[rankField] || 9999;
                    valB = b[rankField] || 9999;
                } else if (tierA === 1) {
                    const liveField = getActiveLiveRankField();
                    valA = a[liveField] || 9999;
                    valB = b[liveField] || 9999;
                } else {
                    // до финишей (нет времени) — элита первой, по алфавиту; затем остальные
                    if (!!a.is_elite !== !!b.is_elite) return KMUtils.eliteFirst(a, b);
                    valA = (`${a.surname || ''} ${a.name || ''}`).toLowerCase();
                    valB = (`${b.surname || ''} ${b.name || ''}`).toLowerCase();
                }
                break;
            }
            case 'bib':
                valA = parseInt(a.start_number) || 9999;
                valB = parseInt(b.start_number) || 9999;
                break;
            case 'name':
                valA = (`${a.surname || ''} ${a.name || ''}`).toLowerCase();
                valB = (`${b.surname || ''} ${b.name || ''}`).toLowerCase();
                break;
            case 'time_gun': {
                const tierA = _liveRankTier(a), tierB = _liveRankTier(b);
                if (tierA !== tierB) return tierA - tierB;
                if (tierA === 0) {
                    valA = KMUtils.parseTimeToSeconds(a.time_gun_finish);
                    valB = KMUtils.parseTimeToSeconds(b.time_gun_finish);
                    if (valA === valB) {
                        // Внутри одной целой секунды (TIME-колонка без мс) официальный
                        // тай-брейк уже посчитан на сервере с точностью до мс (см.
                        // _recalculate_ranks() в load_race_results.py) — используем его
                        // вместо алфавита по фамилии, иначе видимый порядок строк
                        // расходится с местом, уже показанным в той же строке.
                        const rf = _rankFieldForScope('');
                        valA = a[rf] || 9999;
                        valB = b[rf] || 9999;
                        if (valA === valB) return (a.surname || '').localeCompare(b.surname || '', 'ru');
                    }
                } else if (tierA === 1) {
                    const liveField = getActiveLiveRankField();
                    valA = a[liveField] || 9999;
                    valB = b[liveField] || 9999;
                } else {
                    // до финишей (нет времени) — элита первой, по алфавиту; затем остальные
                    if (!!a.is_elite !== !!b.is_elite) return KMUtils.eliteFirst(a, b);
                    valA = (`${a.surname || ''} ${a.name || ''}`).toLowerCase();
                    valB = (`${b.surname || ''} ${b.name || ''}`).toLowerCase();
                }
                break;
            }
            case 'time_net': {
                const tierA = _liveRankTier(a), tierB = _liveRankTier(b);
                if (tierA !== tierB) return tierA - tierB;
                if (tierA === 0) {
                    valA = KMUtils.parseTimeToSeconds(a.time_clear_finish);
                    valB = KMUtils.parseTimeToSeconds(b.time_clear_finish);
                    if (valA === valB) {
                        const rf = _rankFieldForScope('_clean');
                        valA = a[rf] || 9999;
                        valB = b[rf] || 9999;
                        if (valA === valB) return (a.surname || '').localeCompare(b.surname || '', 'ru');
                    }
                } else if (tierA === 1) {
                    const liveField = getActiveLiveRankField();
                    valA = a[liveField] || 9999;
                    valB = b[liveField] || 9999;
                } else {
                    // до финишей (нет времени) — элита первой, по алфавиту; затем остальные
                    if (!!a.is_elite !== !!b.is_elite) return KMUtils.eliteFirst(a, b);
                    valA = (`${a.surname || ''} ${a.name || ''}`).toLowerCase();
                    valB = (`${b.surname || ''} ${b.name || ''}`).toLowerCase();
                }
                break;
            }
            default:
                return 0;
        }
        if (valA < valB) return direction === 'asc' ? -1 : 1;
        if (valA > valB) return direction === 'asc' ? 1 : -1;
        return 0;
    });
}

// Функция сортировки таблицы
function sortTable(columnName) {
    if (isSnow7Event() && columnName === 'rank') columnName = 'time_gun';
    sortState.direction = sortState.column === columnName
        ? (sortState.direction === 'asc' ? 'desc' : 'asc')
        : 'asc';
    sortState.column = columnName;
    renderResultsTable(_sortArray(filteredRunners));
}

// Отрисовываем таблицу результатов
function renderResultsTable(runners) {
    const tbody = document.getElementById('resultsTableBody');
    tbody.innerHTML = '';

    const snow7 = isSnow7Event();
    const rankField = getActiveRankField();
    const liveRankField = getActiveLiveRankField();
    const withClean = hasCleanTimes();
    const cleanFirst = cleanIsPrimary();

    const showGroup = !snow7 && document.getElementById('ageGroupFilter').value === '';
    const thCategory = document.getElementById('thCategory');
    if (thCategory) {
        thCategory.textContent = 'Категория';
        thCategory.style.display = showGroup ? '' : 'none';
    }

    runners.forEach((runner, index) => {
        const row = document.createElement('tr');
        row.className = 'km-tr';
        const anonymousSnow7 = snow7 && !runner.gender;

        // До финиша, но с хотя бы одной пройденной КТ — показываем живое
        // место (для Снежной — по КТ, для остальных — по current_distance)
        // вместо "—".
        const rankTier = _liveRankTier(runner);
        const rank = rankTier === 0 ? runner[anonymousSnow7 ? 'rank_absolute' : rankField]
            : rankTier === 1 ? runner[anonymousSnow7 ? 'live_rank_absolute' : liveRankField]
            : null;
        let rankDisplay;
        if (rank === 1) rankDisplay = `<span class="km-rank-medal km-rank-medal--1">1</span>`;
        else if (rank === 2) rankDisplay = `<span class="km-rank-medal km-rank-medal--2">2</span>`;
        else if (rank === 3) rankDisplay = `<span class="km-rank-medal km-rank-medal--3">3</span>`;
        else rankDisplay = rank ? `<span class="km-rank-num">${rank}</span>` : '—';
        if (anonymousSnow7 && rank) rankDisplay += '<span class="km-rank-scope">абс.</span>';

        const fullName = `${runner.surname || ''} ${runner.name || ''}`.trim() || 'N/A';
        // Вместо времени — статус, если участник не финишировал (запрос
        // пользователя 2026-08-22): "Не стартовал"/DNF/DSQ вместо пустого
        // "—". convertRaceStatus() приводит 'notstarted'/'dnf'/'dsq'.
        const noTimeStatusLabels = { notstarted: 'Не стартовал', dnf: 'DNF', dsq: 'DSQ' };
        // Для Снежной отметка идёт под именем: в колонках времени до финиша
        // показываем статус. На остальных забегах сохраняем прежний вид.
        const checkpointLabel = snow7 && runner.status === 'running'
            ? _lastCheckpointLabel(runner) : null;
        const statusLabel = noTimeStatusLabels[runner.status]
            || (runner.status === 'running' ? (snow7 ? 'На трассе' : _lastCheckpointLabel(runner)) : null);
        const timeGunCell = statusLabel
            ? `<span class="km-time-status">${statusLabel}</span>`
            : `<span class="km-time-gun">${formatTime(runner.time_gun_finish) || '—'}</span>`;
        const timeNetCell = statusLabel
            ? `<span class="km-time-status">${statusLabel}</span>`
            : `<span class="km-time-net">${formatTime(runner.time_clear_finish) || '—'}</span>`;
        const [timeCol1, timeCol2] = cleanFirst ? [timeNetCell, timeGunCell] : [timeGunCell, timeNetCell];
        const rowBg = index % 2 === 0 ? 'km-td--even' : 'km-td--odd';
        const categoryCell = showGroup
            ? `<td class="km-td km-td--l ${rowBg}">${KMUtils.normalizeCategory(runner.category) || '—'}</td>`
            : '';

        row.innerHTML = `
            <td class="km-td ${rowBg}">${rankDisplay}</td>
            <td class="km-td ${rowBg}"><span class="km-bib">${KMUtils.bibLabel(runner.start_number, runner.is_elite, runner.is_pacer)}</span></td>
            <td class="km-td km-td--l ${rowBg}"><div class="km-name-main">${fullName}</div>${checkpointLabel ? `<div class="km-name-sub">Отметка ${checkpointLabel}</div>` : ''}</td>
            ${categoryCell}
            <td class="km-td ${rowBg}">${timeCol1}</td>
            ${withClean ? `<td class="km-td ${rowBg}">${timeCol2}</td>` : ''}
        `;

        const resultId = String(runner.id || '');
        row.dataset.resultId = resultId;

        if (resultId) {
            runnerDataMap.set(resultId, runner);
            row.addEventListener('click', function() {
                openDetailPanel(this, resultId);
            });
        }

        tbody.appendChild(row);
    });
}

// Показываем индикатор загрузки
function showLoading(show) {
    document.getElementById('loadingIndicator').style.display = show ? 'block' : 'none';
    document.getElementById('errorIndicator').style.display = 'none';
}

// Показываем ошибку
function showError(message) {
    document.getElementById('errorIndicator').textContent = message;
    document.getElementById('errorIndicator').style.display = 'block';
}

// ============================================================
// ФУНКЦИИ ДЛЯ РАБОТЫ С РАСКРЫВАЮЩЕЙСЯ ОБЛАСТЬЮ СЕГМЕНТОВ
// ============================================================

/**
 * Переименование кода сегмента в читаемый формат
 */
function formatSegmentName(code) {
    if (!code) return '-';
    
    const names = {
        'start': 'Старт',
        'kt1': 'КТ1',
        'kt2': 'КТ2',
        'kt3': 'КТ3',
        'kt4': 'КТ4',
        'kt5': 'КТ5',
        'kt6': 'КТ6',
        'kt7': 'КТ7',
        'finish': 'Финиш'
    };
    
    // Парсим код типа "start-kt1" или "kt1-finish"
    const parts = code.split('-');
    return parts.map(part => names[part] || part).join(' → ');
}

/**
 * Получает иконку для сегмента
 */
function getSegmentIcon(code) {
    const icons = {
        'start': '',
        'kt1': '',
        'kt2': '',
        'kt3': '',
        'kt4': '',
        'kt5': '',
        'kt6': '',
        'kt7': '',
        'finish': ''
    };

    const mainPart = code.split('-')[0];
    return icons[mainPart] || '';
}

/**
 * Получает цвет позиции (для фона кружка)
 */
function getRankColor(rank) {
    if (!rank || rank === '-') return 'var(--primary-color)';
    
    const rankNum = parseInt(rank);
    switch(rankNum) {
        case 1: return '#FFD700'; // золото
        case 2: return '#C0C0C0'; // серебро
        case 3: return '#CD7F32'; // бронза
        default: return 'var(--primary-color)';
    }
}

/**
 * Сравнивает темп между двумя сегментами
 * Возвращает объект с направлением и процентом изменения
 */
function compareSegments(currentPace, previousPace) {
    if (!currentPace || !previousPace || currentPace === '-' || previousPace === '-') {
        return null;
    }
    
    // Парсим темп (формат "08:38 мин/км" или "08:38")
    const parseMinutes = (paceStr) => {
        if (typeof paceStr !== 'string') return null;
        const match = paceStr.match(/(\d+):(\d+)/);
        if (!match) return null;
        return parseInt(match[1]) + parseInt(match[2]) / 60;
    };
    
    const current = parseMinutes(currentPace);
    const previous = parseMinutes(previousPace);
    
    if (current === null || previous === null) return null;
    
    const diff = current - previous; // отрицательное = улучшение
    const percent = Math.abs((diff / previous) * 100).toFixed(1);
    const isImproved = diff < 0;
    
    return {
        improved: isImproved,
        percent: percent,
        direction: isImproved ? '↓' : '↑'
    };
}

/**
 * Открывает/закрывает детальную панель под строкой участника
 */
async function openDetailPanel(runnerRow, resultId) {
    const existing = runnerRow.nextElementSibling;
    if (existing && existing.classList.contains('detail-panel-row')) {
        existing.remove();
        runnerRow.classList.remove('row-active');
        return;
    }
    // Закрываем все другие открытые панели
    document.querySelectorAll('.detail-panel-row').forEach(r => r.remove());
    document.querySelectorAll('.row-active').forEach(r => r.classList.remove('row-active'));
    runnerRow.classList.add('row-active');

    const runner = runnerDataMap.get(resultId);
    const panelRow = document.createElement('tr');
    panelRow.classList.add('detail-panel-row');
    const cell = document.createElement('td');
    // Число видимых колонок меняется (напр. "Категория" скрывается/
    // показывается — см. showGroup выше), фиксированное значение
    // оставляло панель уже таблицы, когда видимых колонок было 6.
    cell.colSpan = Array.from(document.querySelectorAll('#resultsTable thead th'))
        .filter(th => th.style.display !== 'none').length;
    cell.innerHTML = buildDetailPanelHTML(runner);
    panelRow.appendChild(cell);
    runnerRow.insertAdjacentElement('afterend', panelRow);

    cell.querySelector('.detail-panel-close').addEventListener('click', e => {
        e.stopPropagation();
        panelRow.remove();
        runnerRow.classList.remove('row-active');
    });

    loadSegmentsIntoPanel(cell, resultId, runner && _distanceLabelForConfigLookup(runner), runner?.event_id);
}

/**
 * Строит HTML детальной панели из данных участника
 */
function buildDetailPanelHTML(runner) {
    if (!runner) return '<div style="padding:16px;color:#aaa">Нет данных</div>';
    const fullName = `${runner.surname || ''} ${runner.name || ''}`.trim();
    const genderShort = runner.gender === 'Мужчина' ? 'М' : runner.gender === 'Женщина' ? 'Ж' : '';
    const distance = runner.event || runner.distance || '';
    let birthYear = '';
    if (runner.birthdate) {
        const y = new Date(runner.birthdate).getFullYear();
        if (y > 1900) birthYear = y;
    }
    // Полное слово в шапке карточки ("Мужчина"/"Женщина") — сокращение
    // "М"/"Ж" (genderShort) оставлено для компактных мест по полу ниже
    // ("М 5"/"Ж 12"), там развёрнутое слово не поместится.
    // Категория — раньше нигде не показывалась в результатах, хотя место
    // по категории уже есть в самой карточке ("По кат." ниже). Длинная
    // категория (напр. Детский забег: "Мальчики 2015 г.р.") не помещалась
    // в одну строку со всем остальным — категория и статус вынесены на
    // отдельную строку (см. metaLine2 ниже).
    const metaParts = [distance, runner.gender || '', birthYear ? `${birthYear} г.р.` : '']
        .filter(Boolean);

    const timeGun = formatTime(runner.time_gun_finish) || '—';
    const timeNet = formatTime(runner.time_clear_finish) || '—';
    const paceGunRaw = KMUtils.parseDuration(runner.finish_pace_avg_gun || runner.finish_pace_avg);
    const paceNetRaw = KMUtils.parseDuration(runner.finish_pace_avg_clean || runner.finish_pace_avg);
    const paceGun = (paceGunRaw && paceGunRaw !== '#ЗНАЧ!') ? paceGunRaw + ' мин/км' : '—';
    const paceNet = (paceNetRaw && paceNetRaw !== '#ЗНАЧ!') ? paceNetRaw + ' мин/км' : '—';

    const statusMap = { finished: 'Финишировал', running: 'Бежит', notstarted: 'Не стартовал', disqualified: 'Нарушение' };
    const status = statusMap[runner.status] || runner.status || '—';

    // Ranks with X/N suffix when race is complete
    const { raceComplete } = getRaceStats();
    const nAll = raceComplete ? allRunners.filter(r => r.status === 'Finished').length : null;
    const nSex = raceComplete ? allRunners.filter(r => r.status === 'Finished' && r.gender === runner.gender).length : null;
    const nCat = raceComplete ? allRunners.filter(r => r.status === 'Finished' && r.category === runner.category).length : null;
    const fmtRank = (rank, total) => {
        if (!rank) return '—';
        return total ? `${rank}/${total}` : `#${rank}`;
    };
    const rankAbs      = fmtRank(runner.rank_absolute,       nAll);
    const rankSex      = runner.rank_sex      ? `${genderShort} ${fmtRank(runner.rank_sex,      nSex)}` : '—';
    const rankCat      = runner.rank_category ? fmtRank(runner.rank_category, nCat) : '—';
    const rankAbsClean = fmtRank(runner.rank_absolute_clean, nAll);
    const rankSexClean = runner.rank_sex_clean      ? `${genderShort} ${fmtRank(runner.rank_sex_clean,      nSex)}` : '—';
    const rankCatClean = runner.rank_category_clean ? fmtRank(runner.rank_category_clean, nCat) : '—';

    const profileUrl = `/athlete-profile?id=${encodeURIComponent(runner.client_id || '')}`;
    const profileBtn = (PROFILE_BUTTON_ENABLED && runner.client_id)
        ? `<a href="${profileUrl}" class="km-btn-profile" target="_blank">Профиль</a>`
        : '';

    // DIPLOMA_EVENT_IDS — глобальный Set из results.html (event_id, для
    // которых вообще настроен diploma-конфиг). event_id проставляется на
    // runner при загрузке (см. loadRunnersData) — без него, как и без
    // start_number, ссылка на /diploma/{event_id}/{bib} была бы битой.
    const hasDiploma = runner.status === 'finished' && runner.event_id && runner.start_number
        && typeof DIPLOMA_EVENT_IDS !== 'undefined' && DIPLOMA_EVENT_IDS.has(runner.event_id);
    const diplomaBtn = hasDiploma
        ? `<a href="/diploma/${runner.event_id}/${runner.start_number}" class="km-btn-profile" target="_blank">🏅 Диплом</a>`
        : '';

    const snow7 = isSnow7Event();
    const anonymous = !runner.gender;
    const timeCol = (title, time, cls, pace, absR, sexR, catR) => `
        <div class="detail-time-col detail-time-col--${cls}">
            <div class="detail-time-col-title">${title}</div>
            <div class="detail-time-big detail-time-big--${cls}">${time}</div>
            <div class="detail-rank-row"><span class="detail-rank-label">Темп</span><span class="detail-rank-val">${pace}</span></div>
            <div class="detail-rank-row"><span class="detail-rank-label">Место абс.</span><span class="detail-rank-val"><span class="detail-rank-num">${absR}</span></span></div>
            ${!anonymous ? `<div class="detail-rank-row"><span class="detail-rank-label">По полу</span><span class="detail-rank-val">${sexR}</span></div>` : ""}
            ${!snow7 && !anonymous ? `<div class="detail-rank-row"><span class="detail-rank-label">По кат.</span><span class="detail-rank-val">${catR}</span></div>` : ""}
        </div>`;

    return `
    <div class="detail-panel-header">
        <div>
            <div class="detail-name-row">
                <span class="detail-panel-name">${fullName}</span>
                ${profileBtn}
                ${diplomaBtn}
            </div>
            <div class="detail-panel-meta">${metaParts.join(' · ')}<br>${[runner.category || '', status].filter(Boolean).join(' · ')}</div>
        </div>
        <div class="detail-panel-actions">
            <button class="detail-panel-close" title="Закрыть">&times;</button>
        </div>
    </div>
    <div class="detail-tabs">
        <button class="detail-tab active" data-tab="times">Время и место</button>
        <button class="detail-tab" data-tab="pace">График темпа</button>
        <button class="detail-tab" data-tab="segments">Сегменты</button>
    </div>
    <div class="detail-tab-pane active" data-pane="times">
        <div class="detail-times-grid">
            ${!hasCleanTimes() ? `
            ${timeCol('ОФИЦИАЛЬНОЕ ВРЕМЯ', timeGun, 'gun', paceGun, rankAbs, rankSex, rankCat)}
            ` : cleanIsPrimary() ? `
            ${timeCol('ЧИСТОЕ ВРЕМЯ', timeNet, 'net', paceNet, rankAbsClean, rankSexClean, rankCatClean)}
            ${timeCol('ОФИЦИАЛЬНОЕ ВРЕМЯ', timeGun, 'gun', paceGun, rankAbs, rankSex, rankCat)}
            ` : `
            ${timeCol('ОФИЦИАЛЬНОЕ ВРЕМЯ', timeGun, 'gun', paceGun, rankAbs, rankSex, rankCat)}
            ${timeCol('ЧИСТОЕ ВРЕМЯ', timeNet, 'net', paceNet, rankAbsClean, rankSexClean, rankCatClean)}
            `}
        </div>
    </div>
    <div class="detail-tab-pane" data-pane="pace">
        <div class="detail-chart-section">
            <div class="detail-section-title">${snow7 && Number(currentYear) === 2026 ? 'График темпа и чистого времени по отрезкам' : 'График темпа по отрезкам'}</div>
            <div class="detail-chart-canvas-wrap"><canvas class="pace-chart-canvas"></canvas></div>
        </div>
    </div>
    <div class="detail-tab-pane" data-pane="segments">
        <div class="detail-splits-section">
            <div class="detail-section-title">Сегменты и сплиты</div>
            <div class="segments-placeholder segs-placeholder">Загрузка...</div>
        </div>
    </div>`;
}

/**
 * Загружает сегменты и вставляет таблицу вместо заглушки
 */
async function loadSegmentsIntoPanel(cell, resultId, distanceLabel, eventId) {
    const segPlaceholder = cell.querySelector('.segs-placeholder');
    try {
        const resp = await KMUtils.fetchFresh(`/api/result-segments?result_id=${resultId}`);
        if (!resp.ok) throw new Error(`Ошибка сервера: ${resp.status}`);
        const segments = await resp.json();

        if (!segments.length) {
            const paceCanvas = cell.querySelector('canvas.pace-chart-canvas');
            if (paceCanvas) paceCanvas.closest('.detail-chart-canvas-wrap').innerHTML =
                '<div style="color:#aaa;font-size:13px;padding:8px 0;text-align:center">Данные по отметкам не найдены</div>';
            if (segPlaceholder) segPlaceholder.textContent = 'Данные по отметкам не найдены';
            return;
        }

        const consecutive = filterConsecutiveSegments(segments);
        const splits       = filterSplitSegments(segments);
        const kmMap        = buildKmMap(segments, _configCheckpointsForDistance(distanceLabel, eventId));

        // Рендер графика темпа прямо на canvas, встроенный в HTML
        const paceCanvas = cell.querySelector('canvas.pace-chart-canvas');
        if (paceCanvas) renderPaceChart(consecutive, kmMap, paceCanvas);

        const segsPane = cell.querySelector('[data-pane="segments"] .detail-splits-section');
        if (segPlaceholder) segPlaceholder.remove();
        if (segsPane) {
            try {
                const anonymous = !runnerDataMap.get(String(resultId))?.gender;
                renderSegmentSection(segsPane, 'Отрезки', '#e63946', consecutive, kmMap, !anonymous);
                renderSegmentSection(segsPane, 'Сплиты от старта', '#4a9eff', splits, kmMap, !anonymous);
            } catch (segErr) {
                console.error('Ошибка renderSegmentSection:', segErr);
                segsPane.insertAdjacentHTML('beforeend',
                    `<div style="color:#c0392b;font-size:13px;padding:8px 0">Ошибка отрезков: ${segErr.message}</div>`);
            }
        }
    } catch (e) {
        console.error('Ошибка loadSegmentsIntoPanel:', e);
        const errMsg = `Ошибка загрузки отметок: ${e.message}`;
        const paceCanvas = cell.querySelector('canvas.pace-chart-canvas');
        if (paceCanvas) paceCanvas.closest('.detail-chart-canvas-wrap').innerHTML =
            `<div style="color:#c0392b;font-size:13px;padding:8px 0;text-align:center">${errMsg}</div>`;
        if (segPlaceholder) segPlaceholder.textContent = errMsg;
        else {
            const segsPane = cell.querySelector('[data-pane="segments"]');
            if (segsPane) segsPane.insertAdjacentHTML('beforeend',
                `<div style="color:#c0392b;font-size:13px;padding:8px 0">${errMsg}</div>`);
        }
    }
}

/**
 * Создаёт карточку с диаграммой для одного сегмента
 */
function formatSegmentPace(paceStr) {
    if (!paceStr || paceStr === '-') return '-';
    // PT format: PT5M46S → "5:46 мин/км"
    if (typeof paceStr === 'string' && paceStr.startsWith('PT')) {
        const m = paceStr.match(/PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?/);
        if (m) {
            const min = (parseInt(m[1] || 0) * 60) + parseInt(m[2] || 0);
            const sec = Math.floor(parseFloat(m[3] || 0));
            return `${min}:${sec.toString().padStart(2, '0')} мин/км`;
        }
    }
    // HH:MM:SS format: 00:05:46 → "5:46 мин/км"
    const parts = paceStr.split(':');
    if (parts.length === 3) {
        const min = parseInt(parts[0]) * 60 + parseInt(parts[1]);
        const sec = parseInt(parts[2]);
        return `${min}:${sec.toString().padStart(2, '0')} мин/км`;
    }
    return paceStr;
}

// На гандикапной Снежной официальное время старт→КТ включает ожидание волны,
// но темп бега должен считаться по времени после личного старта. Загрузчик
// уже хранит это значение в sg_pace_avg; остальные забеги используют режим.
function segmentPaceForDisplay(segment) {
    if (isSnow7Event() && Number(currentYear) === 2026) return segment.sg_pace_avg;
    return timeMode === 'gun'
        ? (segment.sg_pace_avg_gun || segment.sg_pace_avg)
        : segment.sg_pace_avg;
}

function calcSegmentDistanceKm(timeStr, paceStr) {
    if (!timeStr || !paceStr || timeStr === '-' || paceStr === '-') return null;
    const tParts = timeStr.split(':');
    if (tParts.length !== 3) return null;
    const timeSec = parseInt(tParts[0]) * 3600 + parseInt(tParts[1]) * 60 + parseInt(tParts[2]);
    const paceMatch = paceStr.match(/(\d+):(\d+)/);
    if (!paceMatch) return null;
    const paceSec = parseInt(paceMatch[1]) * 60 + parseInt(paceMatch[2]);
    if (paceSec === 0) return null;
    return Math.round(timeSec / paceSec * 100) / 100;
}

const KT_ORDER = ['start', 'kt1', 'kt2', 'kt3', 'kt4', 'kt5', 'kt6', 'kt7', 'finish'];

/**
 * Разбирает сегментный код "start-kt1" → {from: 'start', to: 'kt1'}
 */
function parseSegmentCode(code) {
    const idx = code.lastIndexOf('-');
    if (idx < 0) return { from: code, to: '' };
    return { from: code.slice(0, idx), to: code.slice(idx + 1) };
}

/**
 * Конвертирует время/темп в секунды. Обрабатывает ISO 8601 PT-строки (timedelta от FastAPI),
 * HH:MM:SS строки, MM:SS строки и числа (float total_seconds).
 */
function toTotalSec(val) {
    if (!val && val !== 0) return null;
    if (typeof val === 'number') return val;
    if (typeof val !== 'string') return null;
    if (val.startsWith('PT')) {
        const m = val.match(/PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?/);
        if (!m) return null;
        return parseInt(m[1]||0)*3600 + parseInt(m[2]||0)*60 + Math.floor(parseFloat(m[3]||0));
    }
    const parts = val.split(':').map(Number);
    if (parts.length === 3) return parts[0]*3600 + parts[1]*60 + parts[2];
    if (parts.length === 2) return parts[0]*60 + parts[1];
    return null;
}

/**
 * Строит карту { 'start': 0, 'kt1': 3.0, 'kt2': 5.3, ..., 'finish': 21.1 }
 * Вычисляет to_km = time_sec / pace_sec_per_km.
 * Если данных нет — ключ отсутствует.
 */
// Дистанции КТ берём по event_id из ответа /api/event-results: так архивный
// забег получает свои реальные километры, даже если активно другое событие.
// Конфиг активного события оставлен для legacy-ответов без event_id.
// runner.event ("21.1 км") — тот же формат, что и cfg.distances[].distance
// из /api/current-event; runner.distance ("21.1", без "км") — сырое число
// из БД (event_distance), в конфиге такого значения нет. Реальный баг
// (2026-08-23): приоритет был перепутан (distance первым) — точные
// дистанции КТ из конфига не подхватывались, тихо падало на старую
// производную оценку по time/pace (5.0 км показывалось как 5.02 км).
function _distanceLabelForConfigLookup(runner) {
    return runner.event || runner.distance;
}

function _configCheckpointsForDistance(distanceLabel, eventId = null) {
    if (eventId != null) {
        const distances = _eventCheckpointDistances.get(Number(eventId));
        if (distances) return distances.map(distance_km => ({ distance_km }));
        if (_liveEventConfig?.event !== currentEvent || Number(_liveEventConfig.year) !== Number(currentYear)) return null;
    }
    if (!_liveEventDistances || !distanceLabel) return null;
    const dist = _liveEventDistances.find(d => d.distance === distanceLabel);
    return dist && dist.checkpoints ? dist.checkpoints : null;
}

function buildKmMap(segments, configCheckpoints) {
    const map = { start: 0 };

    // Реальные дистанции КТ из конфига события — точные (5.0, 14.65...),
    // в отличие от производной оценки по time/pace ниже, которая лишь
    // АППРОКСИМИРУЕТ километраж и давала, например, "5.02 км" вместо
    // реальных 5.0 (найдено пользователем 2026-08-23).
    if (configCheckpoints && configCheckpoints.length > 1) {
        const finishIdx = configCheckpoints.length - 1;
        for (let i = 1; i <= finishIdx; i++) {
            const cp = configCheckpoints[i];
            if (!cp || cp.distance_km == null) continue;
            map[i === finishIdx ? 'finish' : `kt${i}`] = cp.distance_km;
        }
        return map;
    }

    // Фоллбэк для событий без доступного конфига (не активное сейчас
    // событие) — прежняя оценка по фактическому времени/темпу участка.

    // Pass 1: km-позиции от 'start-*' сплитов
    for (const seg of segments) {
        const { from, to } = parseSegmentCode(seg.segment_code);
        if (from !== 'start') continue;
        const timeSec = toTotalSec(seg.sg_time_clear || seg.sg_time_gun);
        const paceSec = toTotalSec(seg.sg_pace_avg || seg.sg_pace_avg_gun);
        if (timeSec && paceSec) map[to] = Math.round((timeSec / paceSec) * 100) / 100;
    }

    // Pass 2: дополняем из последовательных сегментов
    let changed = true;
    while (changed) {
        changed = false;
        for (const seg of segments) {
            const { from, to } = parseSegmentCode(seg.segment_code);
            if (!(from in map) || to in map) continue;
            const timeSec = toTotalSec(seg.sg_time_clear || seg.sg_time_gun);
            const paceSec = toTotalSec(seg.sg_pace_avg || seg.sg_pace_avg_gun);
            if (timeSec && paceSec) {
                map[to] = Math.round((map[from] + timeSec / paceSec) * 100) / 100;
                changed = true;
            }
        }
    }

    return map;
}

/**
 * Линейная интерполяция зелёный→красный по ratio [0..1].
 * ratio=0 → #4caf50 (быстрый), ratio=1 → #ef5350 (медленный).
 */
function paceBarColor(ratio) {
    const r = Math.round(76  + ratio * (239 - 76));
    const g = Math.round(175 + ratio * (83  - 175));
    const b = 80;
    return `rgb(${r},${g},${b})`;
}

/**
 * Возвращает последовательные отрезки: start→kt1, kt1→kt2, ..., ktN→finish.
 * Только сегменты с данными (sg_time_clear или sg_time_gun не null).
 * Результат отсортирован по порядку маршрута.
 * Смежность определяется по фактическому набору КТ участника,
 * поэтому гонки с <7 КТ (например, 5 км с одним kt1) работают корректно.
 */
function filterConsecutiveSegments(segments) {
    // Собираем уникальные КТ, для которых есть данные
    const ktsWithData = new Set();
    for (const seg of segments) {
        if (!(seg.sg_time_clear || seg.sg_time_gun)) continue;
        const { from, to } = parseSegmentCode(seg.segment_code);
        if (KT_ORDER.includes(from)) ktsWithData.add(from);
        if (KT_ORDER.includes(to)) ktsWithData.add(to);
    }
    // Сортируем по позиции в KT_ORDER
    const sortedKts = [...ktsWithData].sort(
        (a, b) => KT_ORDER.indexOf(a) - KT_ORDER.indexOf(b)
    );
    // Сегмент считается последовательным, если from→to — соседи в фактическом наборе КТ
    return segments.filter(seg => {
        const { from, to } = parseSegmentCode(seg.segment_code);
        if (!(seg.sg_time_clear || seg.sg_time_gun)) return false;
        const fi = sortedKts.indexOf(from);
        const ti = sortedKts.indexOf(to);
        return fi >= 0 && ti === fi + 1;
    }).sort((a, b) => {
        const ai = sortedKts.indexOf(parseSegmentCode(a.segment_code).from);
        const bi = sortedKts.indexOf(parseSegmentCode(b.segment_code).from);
        return ai - bi;
    });
}

/**
 * Возвращает сплиты от старта: start→kt1, start→kt2, ..., start→finish.
 * Только сегменты с данными. Отсортированы по to_km (по to в KT_ORDER).
 */
function filterSplitSegments(segments) {
    return segments.filter(seg => {
        const { from } = parseSegmentCode(seg.segment_code);
        const hasData = seg.sg_time_clear || seg.sg_time_gun;
        return from === 'start' && hasData;
    }).sort((a, b) => {
        const ai = KT_ORDER.indexOf(parseSegmentCode(a.segment_code).to);
        const bi = KT_ORDER.indexOf(parseSegmentCode(b.segment_code).to);
        return ai - bi;
    });
}

/**
 * Рендерит бар-чарт темпа по последовательным отрезкам.
 * Цвет и высота — относительная шкала per-participant.
 * @param {Array} consecutive — результат filterConsecutiveSegments()
 * @param {Object} kmMap — результат buildKmMap()
 * @returns {HTMLElement|null} — контейнер чарта или null если нечего показать
 */
function renderPaceChart(consecutive, kmMap, canvas) {
    if (!consecutive || !consecutive.length) return null;
    if (typeof Chart === 'undefined') return null;
    const useGun = !isSnow7Event() || Number(currentYear) !== 2026
        ? (typeof timeMode !== 'undefined' ? timeMode === 'gun' : true)
        : false;
    const rangeLabels = [], values = [], colors = [], topLabels = [], paceStrs = [];

    consecutive.forEach(seg => {
        const paceStr = segmentPaceForDisplay(seg);
        if (!paceStr) return;
        const secs = toTotalSec(paceStr);
        if (!secs) return;

        const { from, to } = parseSegmentCode(seg.segment_code);
        const fromKm = kmMap && kmMap[from] !== undefined ? kmMap[from] : null;
        const toKm   = kmMap && kmMap[to]   !== undefined ? kmMap[to]   : null;
        const rangeLabel = (fromKm !== null && toKm !== null)
            ? `${fromKm.toFixed(2)}–${toKm.toFixed(2)} км`
            : (seg.segment_code || '?');

        const rawTime = useGun ? (seg.sg_time_gun || seg.sg_time_clear) : seg.sg_time_clear;
        const timeStr = formatTime(rawTime) || '—';

        const paceMin = secs / 60;
        const pm = Math.floor(paceMin);
        const ps = Math.round((paceMin - pm) * 60);

        rangeLabels.push(rangeLabel);
        values.push(parseFloat(paceMin.toFixed(2)));
        // .toFixed(2), не сырая разница float — иначе иногда показывало
        // "4.6000000000000001 км" вместо "4.60 км" (найдено пользователем).
        const segDist = (fromKm !== null && toKm !== null) ? toKm - fromKm : null;
        topLabels.push({ time: timeStr, dist: segDist !== null ? `${segDist.toFixed(2)} км` : '' });
        paceStrs.push(`${pm}:${String(ps).padStart(2, '0')} мин/км`);
    });
    if (!values.length) return null;

    const avg = values.reduce((a, b) => a + b, 0) / values.length;
    values.forEach(v => colors.push(v <= avg ? 'rgba(39,174,96,0.75)' : 'rgba(238,45,98,0.75)'));

    const target = canvas || document.createElement('canvas');
    Chart.getChart(target)?.destroy();

    const topLabelPlugin = {
        id: 'kmTopLabels',
        afterDatasetsDraw(chart) {
            const ctx = chart.ctx;
            const meta = chart.getDatasetMeta(0);
            ctx.save();
            ctx.textAlign = 'center';
            meta.data.forEach((bar, i) => {
                const x = bar.x;
                const top = bar.y;
                ctx.font = 'bold 11px "Courier New", monospace';
                ctx.fillStyle = '#222';
                ctx.fillText(topLabels[i].time, x, top - 14);
                ctx.font = '10px Arial, sans-serif';
                ctx.fillStyle = '#666';
                ctx.fillText(topLabels[i].dist, x, top - 3);
            });
            ctx.restore();
        }
    };

    new Chart(target, {
        type: 'bar',
        data: {
            labels: rangeLabels,
            datasets: [{
                data: values,
                backgroundColor: colors,
                borderColor: colors.map(c => c.replace('0.75', '1')),
                borderWidth: 2,
                borderRadius: 6
            }]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            layout: { padding: { top: 32 } },
            plugins: {
                legend: { display: false },
                tooltip: { callbacks: { label: ctx => {
                    const sec = Math.round(ctx.raw * 60);
                    const m = Math.floor(sec / 60);
                    const s = sec % 60;
                    return `Темп: ${m}:${String(s).padStart(2, '0')}/км`;
                }}}
            },
            scales: {
                y: {
                    ticks: { callback: val => {
                        const m = Math.floor(val);
                        const s = Math.round((val - m) * 60);
                        return `${m}:${String(s).padStart(2, '0')}`;
                    }, font: { size: 11 } },
                    grid: { color: '#f0f0f0' }
                },
                x: {
                    grid: { display: false },
                    ticks: {
                        callback: (val, idx) => [paceStrs[idx], rangeLabels[idx]],
                        font: { size: 10 }
                    }
                }
            }
        },
        plugins: [topLabelPlugin]
    });
    return canvas ? null : target;
}

function renderSegmentSection(container, title, color, rows, kmMap, showSex = true) {
    if (!rows.length) return;
    const snow7Net = isSnow7Event() && Number(currentYear) === 2026;
    const useGun = !snow7Net && timeMode === 'gun';
    const modeLabel = useGun ? 'офиц.' : 'чист.';
    const showCategory = !isSnow7Event();
    const segKmName = code => {
        const { from, to } = parseSegmentCode(code);
        const fk = kmMap && kmMap[from] != null ? kmMap[from] : null;
        const tk = kmMap && kmMap[to]   != null ? kmMap[to]   : null;
        return (fk !== null && tk !== null) ? `${fk.toFixed(2)}–${tk.toFixed(2)} км` : formatSegmentName(code);
    };

    const header = document.createElement('div');
    header.className = 'segment-section-header';
    header.style.color = color;
    header.textContent = title;
    container.appendChild(header);

    if (snow7Net && title === 'Отрезки') {
        const explanation = document.createElement('div');
        explanation.className = 'segment-time-explanation';
        explanation.textContent = 'Время бега, темп и места ниже — по чистому времени. Общий зачёт — по официальному времени.';
        container.appendChild(explanation);
    }

    const table = document.createElement('table');
    table.classList.add('segments-table');
    if (snow7Net) table.classList.add('segments-table--snow7-net');
    table.innerHTML = `
        <colgroup>
            <col width="30%"/><col width="18%"/><col width="24%"/>
            <col width="9%"/>${showSex ? `<col width="9%"/>` : ""}${showCategory ? `<col width="9%"/>` : ""}
        </colgroup>
        <thead>
            <tr>
                <th>Участок</th>
                <th>${snow7Net ? 'Время бега' : `Время <span class="seg-mode-label">${modeLabel}</span>`}</th>
                <th>${isSnow7Event() && Number(currentYear) === 2026 ? 'Темп бега' : 'Темп'}</th>
                <th title="${snow7Net ? 'Место на этом участке по чистому времени в абсолюте' : 'Место абсолют'}">Абс.</th>
                ${showSex ? `<th title="${snow7Net ? 'Место на этом участке по чистому времени среди участников того же пола' : 'Место по полу'}">Пол</th>` : ""}
                ${showCategory ? `<th title="Место в категории">Кат.</th>` : ""}
            </tr>
        </thead>
    `;

    const tbody = document.createElement('tbody');
    rows.forEach((segment, i) => {
        const prevSegment = i > 0 ? rows[i - 1] : null;
        const code = segment.segment_code || '-';
        const time = formatTime(useGun ? (segment.sg_time_gun || segment.sg_time_clear) : segment.sg_time_clear) || '-';
        const pace = formatSegmentPace(segmentPaceForDisplay(segment));
        const rankAbsolute = useGun ? (segment.sg_rank_absolute_gun || segment.sg_rank_absolute || '-') : (segment.sg_rank_absolute || '-');
        const rankSex      = useGun ? (segment.sg_rank_sex_gun      || segment.sg_rank_sex      || '-') : (segment.sg_rank_sex      || '-');
        const rankCategory = useGun ? (segment.sg_rank_category_gun || segment.sg_rank_category || '-') : (segment.sg_rank_category || '-');

        let paceHtml = pace;
        if (prevSegment) {
            const prevPace = formatSegmentPace(segmentPaceForDisplay(prevSegment));
            const cmp = compareSegments(pace, prevPace);
            if (cmp) {
                const clr = cmp.improved ? '#27ae60' : '#e74c3c';
                paceHtml += ` <span style="color:${clr};font-size:0.85em">${cmp.direction}${cmp.percent}%</span>`;
            }
        }

        const rankBadge = (rank) => {
            const clr = getRankColor(rank);
            // Забег Икс: тёмно-фиолетовый фон темы — тёмный текст не читается (призовые — светлые, их не трогаем)
            const txt = currentEvent === 'xtrailrun' && clr === 'var(--primary-color)' ? ';color:#fff' : '';
            return `<span class="seg-rank-badge" style="background:${clr}${txt}">${rank}</span>`;
        };

        const tr = document.createElement('tr');
        tr.innerHTML = `
            <td class="seg-name">${segKmName(code)}</td>
            <td class="seg-time">${time}</td>
            <td class="seg-pace">${paceHtml}</td>
            <td class="seg-rank">${rankBadge(rankAbsolute)}</td>
            ${showSex ? `<td class="seg-rank">${rankBadge(rankSex)}</td>` : ""}
            ${showCategory ? `<td class="seg-rank">${rankBadge(rankCategory)}</td>` : ""}
        `;
        tbody.appendChild(tr);
    });

    table.appendChild(tbody);
    container.appendChild(table);
}

// === Вспомогательные функции ===

function getRaceStats() {
    const finishers = allRunners.filter(r => r.status === 'Finished').length;
    const raceComplete = finishers > 0 && !allRunners.some(r => r.status === 'Running');
    return { finishers, raceComplete };
}

// Экспорт результатов в PDF через браузерный print
function exportResultsPdf() {
    if (!filteredRunners.length) { alert('Нет данных для экспорта'); return; }
    const title = document.getElementById('pageTitle').innerText.replace(/\n/g, ' ');
    const zhara = cleanIsPrimary();
    const withClean = hasCleanTimes();
    const snow7 = isSnow7Event();
    const primaryTimeField = zhara ? 'time_clear_finish' : 'time_gun_finish';

    // Сортировка: финишёры по возрастанию основного (для Жары — чистого,
    // иначе официального) времени, остальные в конце
    const sorted = snow7 ? _sortArray(filteredRunners, { column: 'time_gun', direction: 'asc' }) : [...filteredRunners].sort((a, b) => {
        const tA = KMUtils.parseTimeToSeconds(a[primaryTimeField]);
        const tB = KMUtils.parseTimeToSeconds(b[primaryTimeField]);
        const hasA = tA > 0;
        const hasB = tB > 0;
        if (hasA && hasB) return tA - tB;
        if (hasA) return -1;
        if (hasB) return 1;
        return 0;
    });

    const rows = sorted.map((r, i) => {
        const tGunCell   = `<td>${formatTime(r.time_gun_finish)   || '—'}</td>`;
        const tCleanCell = `<td>${formatTime(r.time_clear_finish) || '—'}</td>`;
        const timeCells = !withClean ? tGunCell : zhara ? tCleanCell + tGunCell : tGunCell + tCleanCell;
        const rankAbs = (zhara ? r.rank_absolute_clean : r.rank_absolute) ?? '—';
        const rankSex = (zhara ? r.rank_sex_clean      : r.rank_sex)      ?? '—';
        const rankCat = (zhara ? r.rank_category_clean : r.rank_category) ?? '—';
        const noFinish = !r[primaryTimeField];
        const rowStyle = noFinish ? ' style="color:#999"' : '';
        return `<tr${rowStyle}>
            <td>${snow7 ? (r.start_number || '—') : (noFinish ? '—' : i + 1)}</td>
            <td>${(r.surname||'')} ${(r.name||'')}</td>
            <td>${r.distance||r.event_distance||'—'}</td>
            ${snow7 ? '' : `<td>${r.category||'—'}</td>`}
            ${timeCells}
            ${snow7 ? `<td>${r.status === 'finished' ? rankAbs : '—'}</td><td>${r.status === 'finished' && r.gender ? rankSex : '—'}</td>` : `<td>${rankAbs}</td><td>${r.gender ? rankSex : '—'}</td><td>${r.gender ? rankCat : '—'}</td>`}
        </tr>`;
    }).join('');
    const timeHeaders = !withClean ? '<th>Офиц. время</th>' : zhara
        ? '<th>Чистое время</th><th>Офиц. время</th>'
        : '<th>Офиц. время</th><th>Чистое время</th>';
    const html = `<!DOCTYPE html><html><head><meta charset="UTF-8"><title>${title}</title>
<style>
  body{font-family:Arial,sans-serif;font-size:10px;margin:16px}
  h2{font-size:14px;margin:0 0 4px}
  p{font-size:9px;color:#666;margin:0 0 10px}
  table{border-collapse:collapse;width:100%}
  th,td{border:1px solid #bbb;padding:3px 6px;text-align:left}
  th{background:#222;color:#fff;font-size:9px;text-transform:uppercase;white-space:nowrap}
  tr:nth-child(even){background:#f7f7f7}
  @page{margin:15mm;size:landscape}
</style></head><body>
<h2>${title}</h2>
<p>${filteredRunners.length} участников · ${new Date().toLocaleDateString('ru-RU', { timeZone: 'Asia/Krasnoyarsk' })}</p>
<table><thead><tr>
  <th>№</th><th>Участник</th><th>Дистанция</th>${snow7 ? '' : '<th>Категория</th>'}
  ${timeHeaders}
  ${snow7 ? '<th>Место абс.</th><th>Место по полу</th>' : '<th>Место абс.</th><th>Место пол</th><th>Место кат.</th>'}
</tr></thead><tbody>${rows}</tbody></table>
<script>window.onload=()=>window.print();<\/script>
</body></html>`;
    const w = window.open('', '_blank');
    w.document.write(html);
    w.document.close();
}
