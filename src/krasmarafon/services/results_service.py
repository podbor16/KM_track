"""
Сервис для получения и расчёта результатов события.
Содержит бизнес-логику эндпоинта /api/event-results.
"""

import logging
import threading
import time
from typing import Optional
from datetime import datetime, date, timedelta

from src.common.cache import prune
from src.common.categories import is_snow7_event, sex_standing_label
from src.config.event_loader import EventConfig, get_event_by_name
from src.config.settings import KRASNOYARSK_TZ
from src.krasmarafon.models.analytics import RaceResultsResponse
from src.krasmarafon.services.public_pd import mask_runner

logger = logging.getLogger(__name__)


def _official_finish_ms(runner: dict) -> float:
    finish = runner.get('time_gun_finish')
    if not finish or str(runner.get('race_status', '')).casefold() != 'finished':
        return float('inf')
    recorded_ms = runner.get('time_gun_finish_ms')
    if recorded_ms is not None:
        return recorded_ms
    if isinstance(finish, timedelta):
        return finish.total_seconds() * 1000
    try:
        hours, minutes, seconds = map(float, str(finish).split(':'))
    except ValueError:
        return float('inf')
    return (hours * 3600 + minutes * 60 + seconds) * 1000


def _fmt_distance_label(event_distance) -> str:
    """'5.0' → '5 км', '21.1' → '21.1 км'"""
    if event_distance is None:
        return '5 км'
    try:
        f = float(event_distance)
        return f"{int(f)} км" if f == int(f) else f"{f} км"
    except (ValueError, TypeError):
        return str(event_distance)


# Кэш исторических данных (прошлый год)
_hist_cache: dict = {}
_hist_cache_ts: dict = {}
HIST_CACHE_TTL = 600

# Кэш категорийных темпов (исторические данные — не меняются)
_cat_speeds_cache: dict = {}
_cat_speeds_cache_ts: dict = {}
CAT_SPEEDS_TTL = 600

# Кэш финального ответа build_event_results (включает Python-обработку 1000+ участников)
_response_cache: dict = {}
_response_cache_ts: dict = {}
_json_cache: dict = {}      # pre-serialized JSON string to avoid per-request Pydantic cost
_public_pd_cache_epoch = 0
_public_pd_cache_lock = threading.Lock()
RESPONSE_CACHE_TTL = 5     # секунд до первого перестроения (live-режим: данные КТ должны быть свежими)
STALE_TTL = 30             # секунд до принудительного синхронного перестроения

# Singleflight: один поток пересчитывает при холодном кеше, остальные ждут
_build_locks: dict = {}
_build_locks_meta = threading.Lock()

# Фоновые перестроения: не запускать второй поток пока первый ещё работает
_rebuild_in_progress: set = set()
_rebuild_progress_lock = threading.Lock()


def _get_cached_category_speeds(ev_name, ev_distance, ev_year) -> dict:
    from src.analytics.db_connection_optimized import get_category_avg_paces
    key = f"{ev_name}|{ev_distance}|{ev_year}"
    _now = time.time()
    if key in _cat_speeds_cache and (_now - _cat_speeds_cache_ts.get(key, 0)) < CAT_SPEEDS_TTL:
        return _cat_speeds_cache[key]
    result = get_category_avg_paces(ev_name, ev_distance, ev_year) if ev_name else {}
    _cat_speeds_cache[key] = result
    _cat_speeds_cache_ts[key] = _now
    return result


def _kt_pace(kt_time_td, checkpoint_distances: list, kt_idx: int) -> Optional[str]:
    """On-the-fly расчёт темпа КТ если pace_avg_ktN = NULL в БД."""
    from datetime import timedelta
    if not isinstance(kt_time_td, timedelta):
        return None
    if kt_idx >= len(checkpoint_distances) or checkpoint_distances[kt_idx] <= 0:
        return None
    secs = kt_time_td.total_seconds()
    secs_per_km = secs / checkpoint_distances[kt_idx]
    m, s = int(secs_per_km // 60), int(secs_per_km % 60)
    return f"{m}:{s:02d}"


def _segment_pace(curr_td, prev_td, curr_dist: float, prev_dist: float) -> Optional[str]:
    """Интервальный темп на участке prev→curr (не кумулятивный)."""
    from datetime import timedelta
    if not isinstance(curr_td, timedelta):
        return None
    seg_dist = curr_dist - prev_dist
    if seg_dist <= 0:
        return None
    prev_secs = prev_td.total_seconds() if isinstance(prev_td, timedelta) else 0.0
    seg_time = curr_td.total_seconds() - prev_secs
    if seg_time <= 0:
        return None
    secs_per_km = seg_time / seg_dist
    m, s = int(secs_per_km // 60), int(secs_per_km % 60)
    return f"{m}:{s:02d}"


def _calc_last_kt_unix_ms(runner: dict, gun_start_dt) -> Optional[int]:
    """Unix ms реального времени когда участник прошёл последнюю КТ с данными."""
    from datetime import timedelta
    if gun_start_dt is None:
        return None
    for kt in reversed(['kt1', 'kt2', 'kt3', 'kt4', 'kt5', 'kt6', 'kt7']):
        kt_td = runner.get(f'time_clear_{kt}')
        if isinstance(kt_td, timedelta):
            kt_wall = gun_start_dt + kt_td
            return int(kt_wall.timestamp() * 1000)
    return None


def _find_prev_kt_td_and_dist(runner: dict, current_kt_1based_idx: int, checkpoint_distances: list):
    """Найти предыдущую КТ с данными (не обязательно kt{N-1}). Возвращает (timedelta|None, dist_km)."""
    from datetime import timedelta
    for prev_i in range(current_kt_1based_idx - 1, 0, -1):
        td = runner.get(f'time_clear_kt{prev_i}')
        if isinstance(td, timedelta):
            dist = checkpoint_distances[prev_i] if prev_i < len(checkpoint_distances) else 0.0
            return td, dist
    return None, checkpoint_distances[0] if checkpoint_distances else 0.0


def _checkpoint_paces(runner: dict, n: int, checkpoint_distances: list, handicap: bool) -> tuple:
    """Средний и интервальный темп: для гандикапа вычесть стартовую волну."""
    curr_td = runner.get(f'time_clear_kt{n}')
    prev_td, prev_dist = _find_prev_kt_td_and_dist(runner, n, checkpoint_distances)
    curr_dist = checkpoint_distances[n] if n < len(checkpoint_distances) else 0.0
    if handicap:
        start_td = runner.get('time_gun_start')
        if not isinstance(start_td, timedelta):
            start_td = None
        net_td = curr_td - start_td if isinstance(curr_td, timedelta) and start_td is not None and curr_td > start_td else None
        average_pace = _kt_pace(net_td, checkpoint_distances, n)
        interval_start = prev_td if prev_td is not None else start_td
        interval_pace = _segment_pace(curr_td, interval_start, curr_dist, prev_dist) if interval_start is not None else None
    else:
        average_pace = runner.get(f'pace_avg_kt{n}') or _kt_pace(curr_td, checkpoint_distances, n)
        interval_pace = _segment_pace(curr_td, prev_td, curr_dist, prev_dist)
    return average_pace, interval_pace


def _build_kt_checkpoints(runner: dict, checkpoint_distances: list, handicap: bool = False) -> dict:
    """Строит словарь kt2..kt7 с interval_pace от фактической предыдущей КТ с данными."""
    result = {}
    for n in range(2, 8):
        average_pace, interval_pace = _checkpoint_paces(runner, n, checkpoint_distances, handicap)
        result[f'kt{n}'] = {
            'time': runner.get(f'time_clear_kt{n}'),
            'pace': average_pace,
            'interval_pace': interval_pace,
        }
    return result


def _calc_lap_from_kts(runner: dict, num_laps: int) -> int:
    """
    Круг по наличию KT-времён. Достаточно любой КТ из пары (чётной или нечётной).
    kt2 или kt3 → круг 2; kt4 или kt5 → круг 3; kt6 или kt7 → круг 4.
    """
    if num_laps <= 1:
        return 1
    def has(n):
        return runner.get(f'time_clear_kt{n}') is not None
    if has(6) or has(7):
        return 4
    if has(4) or has(5):
        return 3
    if has(2) or has(3):
        return 2
    return 1


def load_hist_data(ev_name: str, ev_distance, ev_year: int) -> dict:
    """{'personal', 'category_avg', 'prev_year'} по результатам прошлого года, с TTL-кешем."""
    from datetime import timedelta as _td
    from src.analytics.db_connection_optimized import get_prev_year_results
    from src.krasmarafon.services.pace_calculator import parse_pace_to_kmh

    cache_key = f"{ev_name}|{ev_distance}|{ev_year}"
    _now_ts = time.time()
    _cache_stale = (_now_ts - _hist_cache_ts.get(cache_key, 0)) > HIST_CACHE_TTL
    if cache_key not in _hist_cache or not _hist_cache[cache_key].get('populated') or _cache_stale:
        prev_year = ev_year - 1
        prev_rows = get_prev_year_results(ev_name, str(ev_distance) if ev_distance is not None else '', prev_year) if ev_name else []
        personal: dict = {}
        cat_raw: dict = {}
        for row in prev_rows:
            bday = row.get('birthday')
            bday_str = bday.isoformat() if hasattr(bday, 'isoformat') else str(bday or '')
            key = f"{(row.get('surname') or '').strip()}|{(row.get('name') or '').strip()}|{bday_str}".upper()
            pace_val = row.get('finish_pace_avg_clean')
            if isinstance(pace_val, _td):
                _s = int(pace_val.total_seconds())
                pace_val = f"{_s // 60}:{_s % 60:02d}"
            spd = parse_pace_to_kmh(str(pace_val) if pace_val else '')
            if spd > 0:
                personal[key] = spd
            cat = (row.get('category') or '').strip().split(' (')[0].strip()
            if cat and spd > 0:
                cat_raw.setdefault(cat, []).append(spd)
        prune(_hist_cache_ts, HIST_CACHE_TTL, _hist_cache)
        _hist_cache[cache_key] = {
            'personal': personal,
            'category_avg': {c: sum(v) / len(v) for c, v in cat_raw.items()},
            'prev_year': prev_year,
            'populated': bool(prev_rows),
        }
        if prev_rows:
            _hist_cache_ts[cache_key] = _now_ts
        logger.info(
            f"Исторические данные загружены: {len(personal)} личных, "
            f"{len(cat_raw)} категорий за {prev_year} год"
        )
    return _hist_cache[cache_key]


def assemble_event_results(
    results_data: list,
    ev_info: dict,
    events: dict,
    category_speeds: dict,
    hist_data: dict,
    event_id: Optional[int] = None,
    event_name: Optional[str] = None,
    now: Optional[datetime] = None,
) -> RaceResultsResponse:
    """Чистая сборка ответа трекера из строк results (без обращений к БД).
    now — момент расчёта (naive local); None → текущее время (прод)."""
    import json as _json
    from datetime import timedelta as _td
    from src.krasmarafon.services.runners_service import _resolve_speed, calculate_live_position

    _now_dt = now or datetime.now()
    server_time_unix = int(_now_dt.timestamp() * 1000)
    current_year = _now_dt.year
    race_date = ev_info.get('event_date') or _now_dt.date()
    ev_name = ev_info.get('event_name', event_name or '')
    ev_distance = ev_info.get('event_distance')
    ev_year = ev_info.get('event_year') or current_year
    snow7 = is_snow7_event(ev_name)
    snow7_handicap = snow7 and str(ev_year) == '2026'
    if snow7:
        results_data = sorted(results_data, key=_official_finish_ms)

    # --- gun_start_dt из gun_time_utc в БД (приоритет) или gun_time в YAML (fallback,
    # напр. когда Copernico не отдаёт gunTime для wave-based расписаний) ---
    gun_start_dt = None
    race_gun_unix_ms = None
    _gun_utc = ev_info.get('gun_time_utc')
    if _gun_utc:
        try:
            _gun_aware = datetime.fromisoformat(_gun_utc.replace('Z', '+00:00'))
            race_gun_unix_ms = int(_gun_aware.timestamp() * 1000)
            gun_start_dt = _gun_aware.astimezone().replace(tzinfo=None)
        except Exception as _ge:
            logger.debug(f"gun_time_utc parse failed: {_ge}")

    if gun_start_dt is None:
        _event_cfg_for_gun = get_event_by_name(events, ev_name)
        if _event_cfg_for_gun and _event_cfg_for_gun.gun_time and race_date:
            try:
                # gun_time в YAML указан в красноярском времени — привязываем пояс
                # явно, чтобы не зависеть от пояса сервера.
                _rd = race_date if isinstance(race_date, date) else _now_dt.date()
                _gun_krat = datetime.combine(
                    _rd, datetime.strptime(_event_cfg_for_gun.gun_time, '%H:%M:%S').time(),
                    tzinfo=KRASNOYARSK_TZ,
                )
                race_gun_unix_ms = int(_gun_krat.timestamp() * 1000)
                gun_start_dt = _gun_krat.astimezone().replace(tzinfo=None)
            except Exception as _ge:
                logger.debug(f"gun_time YAML parse failed: {_ge}")

    # Контрольные точки: из БД или расчётные
    raw_cp = ev_info.get('checkpoint_distances')
    if raw_cp:
        checkpoint_distances = (
            [float(x) for x in raw_cp]
            if isinstance(raw_cp, list)
            else [float(x) for x in _json.loads(raw_cp)]
        )
    else:
        event_cfg_match = get_event_by_name(events, ev_name)
        if event_cfg_match:
            tracked = event_cfg_match.get_tracked()
            if tracked and tracked.checkpoint_distances:
                checkpoint_distances = tracked.checkpoint_distances
            else:
                total_km = float(ev_distance) if ev_distance else 5.0
                checkpoint_distances = [0.0, total_km]
        else:
            total_km = float(ev_distance) if ev_distance else 5.0
            checkpoint_distances = [0.0, total_km]

    # Количество кругов из YAML (для цветовой индикации круга на карте)
    num_laps = 1
    _ev_cfg = get_event_by_name(events, ev_name)
    if _ev_cfg:
        _tracked_d = _ev_cfg.get_tracked()
        if _tracked_d:
            num_laps = _tracked_d.route.laps or 1

    # --- Формирование результатов ---
    results = []
    for runner in results_data:
        bday = runner.get('birthday')
        bday_str = bday.isoformat() if hasattr(bday, 'isoformat') else str(bday or '')
        runner_key = f"{(runner.get('surname') or '').strip()}|{(runner.get('name') or '').strip()}|{bday_str}".upper()

        cat_norm = (runner.get('category') or '').strip().split(' (')[0].strip()
        # категории разных лет называются по-разному («М12-49» / «Мужчины до 49 лет») — через _CAT_MAP
        cat_hist_speed = _resolve_speed(cat_norm, hist_data['category_avg'], 0.0)
        if runner_key in hist_data['personal']:
            r_hist_speed = hist_data['personal'][runner_key]
            r_hist_source = 'personal'
        elif cat_hist_speed > 0:
            r_hist_speed = cat_hist_speed
            r_hist_source = 'category'
        else:
            r_hist_speed = None
            r_hist_source = None

        try:
            speed_kmh, current_dist, pace_str = calculate_live_position(
                runner, checkpoint_distances, race_date, category_speeds,
                hist_speed=r_hist_speed,
                gun_start_dt=gun_start_dt,
                now=now,
                checkpoint_times_from_gun=snow7_handicap,
            )
        except Exception as _e:
            logger.warning(f"calculate_live_position error for runner {runner.get('id')}: {_e}")
            speed_kmh, current_dist, pace_str = 10.0, 0.0, "6:00"

        if runner.get('time_clear_finish') or runner.get('time_gun_finish') or runner.get('time_clear_kt1'):
            pace_source = ''
        else:
            pace_source = r_hist_source or ''

        kt1_pace, kt1_interval_pace = _checkpoint_paces(runner, 1, checkpoint_distances, snow7_handicap)

        item = {
            'id': runner.get('id') or runner.get('client_id'),
            'client_id': runner.get('client_id'),
            'start_number': runner.get('start_number'),
            'is_elite': runner.get('is_elite'),
            'is_pacer': runner.get('is_pacer'),
            'surname': runner.get('surname', ''),
            'name': runner.get('name', ''),
            'full_name': f"{runner.get('surname', '')} {runner.get('name', '')}".strip(),
            'sex': runner.get('sex'),
            'category': sex_standing_label(runner.get('sex')) if snow7 else runner.get('category'),
            'birthday': runner.get('birthday'),
            'race_status': runner.get('race_status'),
            'status': runner.get('race_status'),
            'rank_absolute': runner.get('rank_absolute'),
            'rank_sex': runner.get('rank_sex'),
            'rank_category': None if snow7 else runner.get('rank_category'),
            'rank_absolute_clean': runner.get('rank_absolute_clean'),
            'rank_sex_clean': runner.get('rank_sex_clean'),
            'rank_category_clean': None if snow7 else runner.get('rank_category_clean'),
            'time_gun_finish': runner.get('time_gun_finish'),
            'time_clear_finish': runner.get('time_clear_finish'),
            'finish_pace_avg': runner.get('finish_pace_avg'),
            'finish_pace_avg_gun': runner.get('finish_pace_avg_gun'),
            'finish_pace_avg_clean': runner.get('finish_pace_avg_clean'),
            'distance': runner.get('event_distance') or runner.get('distance') or runner.get('distance_from_event') or '5 км',
            'event': _fmt_distance_label(runner.get('event_distance')),
            'checkpoints': {
                'kt1': {
                    'time': runner.get('time_clear_kt1'),
                    'pace': kt1_pace,
                    'interval_pace': kt1_interval_pace,
                },
                **_build_kt_checkpoints(runner, checkpoint_distances, snow7_handicap),
            },
            'speed': round(speed_kmh, 2),
            'current_distance': round(current_dist, 3),
            'current_pace': pace_str,
            'pace_source': pace_source,
            'prev_year': hist_data['prev_year'],
            'lap': _calc_lap_from_kts(runner, num_laps),
            'time_clear_start_s': (
                int(runner.get('time_gun_start').total_seconds())
                if isinstance(runner.get('time_gun_start'), _td) else None
            ),
            'last_kt_unix_ms': _calc_last_kt_unix_ms(runner, gun_start_dt),
        }
        results.append(mask_runner(item, runner.get('pd_refused')))

    return RaceResultsResponse(
        event=ev_name or f"event_{event_id}",
        total_results=len(results_data),
        results=results,
        timestamp=_now_dt.isoformat(),
        server_time_unix=server_time_unix,
        race_gun_unix_ms=race_gun_unix_ms,
        total_distance_km=float(checkpoint_distances[-1]) if checkpoint_distances else None,
        checkpoint_distances=checkpoint_distances if raw_cp else None,
    )


def _do_build(
    event_id: Optional[int],
    event_name: Optional[str],
    year: Optional[int],
    events: dict,
) -> "RaceResultsResponse":
    """Загрузка данных из БД + assemble_event_results. Без кеш-логики."""
    from src.analytics.db_connection_optimized import (
        get_race_results_by_event_id,
        get_race_results_by_event_id_and_year,
        get_event_info_by_id,
        get_event_info,
    )
    from fastapi import HTTPException

    _t0 = time.time()
    current_year = datetime.now().year
    if event_id:
        results_data = get_race_results_by_event_id(event_id)
        ev_info = get_event_info_by_id(event_id) or {}
    elif event_name and year:
        results_data = get_race_results_by_event_id_and_year(event_name, year)
        ev_info = get_event_info(event_name, year or current_year) or {}
    else:
        raise HTTPException(status_code=400, detail="Укажите event_id или event_name + year")
    _t_db = time.time() - _t0

    _t1 = time.time()
    ev_name = ev_info.get('event_name', event_name or '')
    ev_distance = ev_info.get('event_distance')
    ev_year = ev_info.get('event_year') or current_year
    category_speeds = _get_cached_category_speeds(ev_name, ev_distance, ev_year)
    hist_data = load_hist_data(ev_name, ev_distance, ev_year)
    _t_hist = time.time() - _t1

    _t2 = time.time()
    result = assemble_event_results(results_data, ev_info, events, category_speeds, hist_data,
                                    event_id=event_id, event_name=event_name)
    _t_loop = time.time() - _t2
    logger.info(
        f"build_event_results: db={_t_db:.2f}s hist={_t_hist:.2f}s loop={_t_loop:.2f}s "
        f"total={time.time() - _t0:.2f}s runners={len(results_data)}"
    )
    return result


def _background_rebuild(resp_key: str, event_id, event_name, year, events):
    """Фоновое перестроение кеша без блокировки вызывающего потока."""
    try:
        epoch = _public_pd_cache_epoch
        result = _do_build(event_id, event_name, year, events)
        with _public_pd_cache_lock:
            if epoch != _public_pd_cache_epoch:
                return
            prune(_response_cache_ts, STALE_TTL, _response_cache, _json_cache)
            _response_cache[resp_key] = result
            _response_cache_ts[resp_key] = time.time()
            _json_cache[resp_key] = result.model_dump_json()
        logger.info(f"Background rebuild done: {resp_key}")
    except Exception as e:
        logger.warning(f"Background rebuild error for {resp_key}: {e}")
    finally:
        with _rebuild_progress_lock:
            _rebuild_in_progress.discard(resp_key)


def build_event_results(
    event_id: Optional[int],
    event_name: Optional[str],
    year: Optional[int],
    events: dict,
) -> RaceResultsResponse:
    """
    Возвращает результаты события с live-позициями.

    Стратегия кеша:
    - Свежий (< RESPONSE_CACHE_TTL): мгновенный возврат
    - Устаревший (< STALE_TTL): возврат устаревших данных + фоновое перестроение
    - Холодный (нет данных / > STALE_TTL): синхронное построение с singleflight
    """
    _resp_key = f"{event_id}|{event_name}|{year}"
    _now = time.time()
    _cached = _response_cache.get(_resp_key)
    _age = _now - _response_cache_ts.get(_resp_key, 0)

    # Свежий кеш
    if _cached is not None and _age < RESPONSE_CACHE_TTL:
        return _cached

    # Устаревший, но в пределах STALE_TTL → отдаём сразу + перестраиваем в фоне
    if _cached is not None and _age < STALE_TTL:
        with _rebuild_progress_lock:
            if _resp_key not in _rebuild_in_progress:
                _rebuild_in_progress.add(_resp_key)
                threading.Thread(
                    target=_background_rebuild,
                    args=(_resp_key, event_id, event_name, year, events),
                    daemon=True,
                ).start()
        return _cached

    # Холодный кеш → синхронный билд с singleflight
    with _build_locks_meta:
        if _resp_key not in _build_locks:
            _build_locks[_resp_key] = threading.Lock()
        _key_lock = _build_locks[_resp_key]

    with _key_lock:
        # Двойная проверка: другой поток мог уже построить пока мы ждали
        _now2 = time.time()
        _cached2 = _response_cache.get(_resp_key)
        if _cached2 is not None and (_now2 - _response_cache_ts.get(_resp_key, 0)) < RESPONSE_CACHE_TTL:
            return _cached2

        while True:
            epoch = _public_pd_cache_epoch
            result = _do_build(event_id, event_name, year, events)
            with _public_pd_cache_lock:
                if epoch != _public_pd_cache_epoch:
                    continue
                prune(_response_cache_ts, STALE_TTL, _response_cache, _json_cache)
                _response_cache[_resp_key] = result
                _response_cache_ts[_resp_key] = time.time()
                _json_cache[_resp_key] = result.model_dump_json()
                return result


def invalidate_public_pd_results_cache() -> None:
    """Сброс публичных снимков после изменения согласия в этом воркере."""
    global _public_pd_cache_epoch
    with _public_pd_cache_lock:
        _public_pd_cache_epoch += 1
        _response_cache.clear()
        _response_cache_ts.clear()
        _json_cache.clear()
