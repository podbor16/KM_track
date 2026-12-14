"""
Запросы к БД: результаты забегов, статистика, сегменты, вспомогательные функции.
"""

import json
import logging
import time
import datetime
import threading
from typing import Optional, List, Dict, Any

from mysql.connector import Error

from .db_pool import (
    get_pooled_connection,
    find_table,
    get_table_row_count_fast,
    get_table_columns,
    get_cached_tables,
    _validate_table_name,
)
from src.common.cache import prune
from src.krasmarafon.services.tilda_webhook import is_name_suspicious
from src.krasmarafon.services.public_pd import mask_runner, PD_REFUSED_SQL
from src.krasmarafon.services.public_event_access import PUBLIC_EVENT_SQL, local_today

logger = logging.getLogger(__name__)


# ============================================================
# ПОЛУЧЕНИЕ РЕЗУЛЬТАТОВ ПО EVENT_ID
# ============================================================

_results_cache: dict = {}
_results_cache_ts: dict = {}
_pd_results_epoch = 0
_pd_results_cache_lock = threading.Lock()
RESULTS_CACHE_TTL = 5  # секунд — короткий TTL для live-данных КТ


def invalidate_public_pd_result_rows() -> None:
    """Сбрасывает сырые снимки; начатый до отказа SELECT не вернёт их в кеш."""
    global _pd_results_epoch
    with _pd_results_cache_lock:
        _pd_results_epoch += 1
        _results_cache.clear()
        _results_cache_ts.clear()
        _stats_cache.clear()
        _stats_cache_ts.clear()

_segments_cache: dict[int, list] = {}
_segments_cache_ts: dict[int, float] = {}
SEGMENTS_CACHE_TTL = 30  # секунд

# Кеш данных события (gun_time и т.д.) — с TTL, чтобы изменения в events отражались быстро
_event_info_cache: dict = {}
_event_info_cache_ts: dict = {}
EVENT_INFO_CACHE_TTL = 5  # секунд
_prev_year_cache: dict = {}    # get_prev_year_results — финиши прошлого года

_stats_cache: dict = {}
_stats_cache_ts: dict = {}
STATS_CACHE_TTL = 60  # секунд — статистика не требует real-time точности


def get_race_results_by_event_id(event_id: int) -> List[Dict[str, Any]]:
    """
    Результаты забега по event_id с JOIN к events.

    Returns:
        Список словарей с результатами, отсортированных по времени финиша.
    """
    _now = time.time()
    if event_id in _results_cache and (_now - _results_cache_ts.get(event_id, 0)) < RESULTS_CACHE_TTL:
        return _results_cache[event_id]
    epoch = _pd_results_epoch

    logger.info(f"🔍 Загрузка результатов для event_id={event_id}")

    connection = get_pooled_connection()
    if not connection:
        logger.error("❌ Не удалось установить соединение")
        return []

    try:
        cursor = connection.cursor(dictionary=True, buffered=True)

        results_table = find_table(["results", "Results", "RESULTS", "гонка", "забеги"])

        if not results_table:
            logger.error("❌ Таблица results не найдена")
            return []

        query = f"""
        SELECT
            r.id,
            r.surname,
            r.name,
            r.birthday,
            r.client_id,
            r.event_id,
            r.sex,
            r.start_number,
            r.is_elite,
            r.is_pacer,
            r.category,
            r.race_status,
            r.time_gun_start,
            r.time_clear_start,
            r.time_gun_finish,
            r.time_gun_finish_ms,
            r.time_clear_finish,
            r.rank_absolute,
            r.rank_sex,
            r.rank_category,
            r.finish_pace_avg,
            r.finish_pace_avg_gun,
            r.finish_pace_avg_clean,
            r.time_clear_kt1,
            r.time_clear_kt2,
            r.time_clear_kt3,
            r.time_clear_kt4,
            r.time_clear_kt5,
            r.time_clear_kt6,
            r.time_clear_kt7,
            r.pace_avg_kt1,
            r.pace_avg_kt2,
            r.pace_avg_kt3,
            r.pace_avg_kt4,
            r.pace_avg_kt5,
            r.pace_avg_kt6,
            r.pace_avg_kt7,
            r.rank_absolute_clean,
            r.rank_sex_clean,
            r.rank_category_clean,
            {PD_REFUSED_SQL} AS pd_refused,
            e.event_name,
            e.event_distance,
            e.event_year
        FROM `{results_table}` r
        LEFT JOIN events e ON r.event_id = e.id
        WHERE r.event_id = %s
        ORDER BY COALESCE(r.time_clear_finish, r.time_gun_finish) ASC
        """

        cursor.execute(query, (event_id,))
        results = cursor.fetchall()
        cursor.close()

        results_list = [dict(r) for r in results] if results else []
        logger.info(f"✅ Найдено {len(results_list)} результатов для event_id={event_id}")
        with _pd_results_cache_lock:
            if epoch == _pd_results_epoch:
                prune(_results_cache_ts, RESULTS_CACHE_TTL, _results_cache)
                _results_cache[event_id] = results_list
                _results_cache_ts[event_id] = time.time()
                return results_list
        return get_race_results_by_event_id(event_id)

    except Exception as e:
        logger.error(f"❌ Ошибка при получении результатов: {e}")
        return []
    finally:
        try:
            connection.close()
        except Exception:
            pass


def get_race_results_by_event_id_and_year(event_name: str, year: int) -> List[Dict[str, Any]]:
    """
    Результаты забега по названию события и году.

    Returns:
        Список словарей с результатами, отсортированных по рангу.
    """
    _cache_key = f"{event_name}|{year}"
    _now = time.time()
    if _cache_key in _results_cache and (_now - _results_cache_ts.get(_cache_key, 0)) < RESULTS_CACHE_TTL:
        return _results_cache[_cache_key]
    epoch = _pd_results_epoch

    logger.info(f"🔍 Загрузка результатов для {event_name} {year}")

    connection = get_pooled_connection()
    if not connection:
        logger.error("❌ Не удалось установить соединение")
        return []

    cursor = None
    try:
        cursor = connection.cursor(dictionary=True, buffered=True)

        query = f"""
        SELECT
            r.id,
            r.surname,
            r.name,
            r.birthday,
            r.client_id,
            r.event_id,
            r.sex,
            r.start_number,
            r.is_elite,
            r.is_pacer,
            r.category,
            r.race_status,
            r.time_gun_start,
            r.time_clear_start,
            r.time_gun_finish,
            r.time_gun_finish_ms,
            r.time_clear_finish,
            r.rank_absolute,
            r.rank_sex,
            r.rank_category,
            r.finish_pace_avg,
            r.finish_pace_avg_gun,
            r.finish_pace_avg_clean,
            r.time_clear_kt1,
            r.time_clear_kt2,
            r.time_clear_kt3,
            r.time_clear_kt4,
            r.time_clear_kt5,
            r.time_clear_kt6,
            r.time_clear_kt7,
            r.pace_avg_kt1,
            r.pace_avg_kt2,
            r.pace_avg_kt3,
            r.pace_avg_kt4,
            r.pace_avg_kt5,
            r.pace_avg_kt6,
            r.pace_avg_kt7,
            r.rank_absolute_clean,
            r.rank_sex_clean,
            r.rank_category_clean,
            {PD_REFUSED_SQL} AS pd_refused,
            e.event_name,
            e.event_distance,
            e.event_year
        FROM results r
        INNER JOIN events e ON r.event_id = e.id
        WHERE e.event_name = %s AND e.event_year = %s
        ORDER BY r.rank_absolute ASC
        """

        cursor.execute(query, (event_name, year))
        results = cursor.fetchall()

        if results:
            results_list = [dict(r) for r in results]
            logger.info(f"✅ Найдено {len(results_list)} результатов для {event_name} {year}")
            with _pd_results_cache_lock:
                if epoch == _pd_results_epoch:
                    prune(_results_cache_ts, RESULTS_CACHE_TTL, _results_cache)
                    _results_cache[_cache_key] = results_list
                    _results_cache_ts[_cache_key] = time.time()
                    return results_list
            return get_race_results_by_event_id_and_year(event_name, year)
        else:
            logger.warning(f"⚠️ Результаты не найдены для {event_name} {year}")
            return []

    except Exception as e:
        logger.error(f"❌ Ошибка при получении результатов: {e}")
        return []
    finally:
        try:
            if cursor:
                cursor.close()
        except Exception:
            pass
        connection.close()      # без close() соединение не возвращается в пул (утечка до рестарта воркера)


def get_checkpoint_distances(event_id: int) -> List[float]:
    """
    Дистанции контрольных точек для события из events.checkpoint_distances.

    Returns:
        Список дистанций в км, напр. [0.0, 2.5, 5.0]. При ошибке — пустой список.
    """
    connection = get_pooled_connection()
    if not connection:
        logger.error("❌ get_checkpoint_distances: нет соединения")
        return []

    try:
        cursor = connection.cursor(dictionary=True, buffered=True)
        cursor.execute(
            "SELECT checkpoint_distances, event_distance FROM events WHERE id = %s",
            (event_id,)
        )
        row = cursor.fetchone()
        cursor.close()

        if not row:
            logger.warning(f"⚠️ get_checkpoint_distances: event_id={event_id} не найден")
            return []

        raw = row.get("checkpoint_distances")
        if raw is None:
            total = float(row.get("event_distance") or 0)
            return [0.0, total] if total else []

        if isinstance(raw, list):
            return [float(x) for x in raw]
        if isinstance(raw, str):
            import json as _json
            return [float(x) for x in _json.loads(raw)]

        return []

    except Exception as e:
        logger.error(f"❌ get_checkpoint_distances error: {e}")
        return []
    finally:
        try:
            connection.close()
        except Exception:
            pass


def get_category_avg_paces(event_name: str, event_distance, year: int) -> Dict[str, float]:
    """
    Средняя скорость (км/ч) финишировавших по категориям для заданного события.
    Считает из time_clear_finish / event_distance (finish_pace_avg часто NULL); нет чистого
    (протокол с одной колонкой времени) — из официального.
    Fallback по приоритету: год+дистанция → все годы+дистанция → все годы.
    Один DB round-trip через UNION ALL с полем priority.

    Returns:
        Dict {category_str: avg_speed_kmh}
    """
    connection = get_pooled_connection()
    if not connection:
        logger.error("❌ get_category_avg_paces: нет соединения")
        return {}

    # Один запрос: приоритет 1=точный год+дистанция, 2=все годы+дистанция, 3=все годы
    UNION_SQL = """
        SELECT category, finish_secs, dist_km, priority FROM (
            SELECT r.category,
                   TIME_TO_SEC(COALESCE(r.time_clear_finish, r.time_gun_finish)) AS finish_secs,
                   CAST(e.event_distance AS DECIMAL(6,2)) AS dist_km,
                   1 AS priority
            FROM results r INNER JOIN events e ON r.event_id = e.id
            WHERE e.event_name = %s AND e.event_year = %s AND e.event_distance = %s
              AND r.race_status = 'Finished' AND COALESCE(r.time_clear_finish, r.time_gun_finish) IS NOT NULL
              AND r.category IS NOT NULL AND r.category != ''

            UNION ALL

            SELECT r.category,
                   TIME_TO_SEC(COALESCE(r.time_clear_finish, r.time_gun_finish)),
                   CAST(e.event_distance AS DECIMAL(6,2)),
                   2
            FROM results r INNER JOIN events e ON r.event_id = e.id
            WHERE e.event_name = %s AND e.event_distance = %s
              AND r.race_status = 'Finished' AND COALESCE(r.time_clear_finish, r.time_gun_finish) IS NOT NULL
              AND r.category IS NOT NULL AND r.category != ''

            UNION ALL

            SELECT r.category,
                   TIME_TO_SEC(COALESCE(r.time_clear_finish, r.time_gun_finish)),
                   CAST(e.event_distance AS DECIMAL(6,2)),
                   3
            FROM results r INNER JOIN events e ON r.event_id = e.id
            WHERE e.event_name = %s
              AND r.race_status = 'Finished' AND COALESCE(r.time_clear_finish, r.time_gun_finish) IS NOT NULL
              AND r.category IS NOT NULL AND r.category != ''
        ) AS combined
        ORDER BY priority ASC
    """

    try:
        cursor = connection.cursor(dictionary=True, buffered=True)
        cursor.execute(UNION_SQL, (
            event_name, year, str(event_distance),  # priority 1
            event_name, str(event_distance),          # priority 2
            event_name,                               # priority 3
        ))
        rows = cursor.fetchall()
        cursor.close()

        if not rows:
            logger.warning(f"⚠️ get_category_avg_paces: нет финишировавших для {event_name} {year} дист={event_distance}")
            return {}

        # Берём только строки с наименьшим priority среди тех, что нашлись
        min_priority = min(r["priority"] for r in rows)
        best_rows = [r for r in rows if r["priority"] == min_priority]

        from collections import defaultdict
        speeds_by_cat: Dict[str, list] = defaultdict(list)
        for row in best_rows:
            cat = (row.get("category") or "").strip()
            finish_secs = row.get("finish_secs")
            dist_km = float(row.get("dist_km") or 0)
            if cat and finish_secs and dist_km > 0:
                hours = float(finish_secs) / 3600.0
                kmh = dist_km / hours
                if 3.0 <= kmh <= 30.0:
                    speeds_by_cat[cat].append(kmh)

        result = {cat: sum(speeds) / len(speeds) for cat, speeds in speeds_by_cat.items()}
        logger.info(f"✅ get_category_avg_paces: {len(result)} категорий для {event_name} {year} (priority={min_priority})")
        return result

    except Exception as e:
        logger.error(f"❌ get_category_avg_paces error: {e}")
        return {}
    finally:
        try:
            connection.close()
        except Exception:
            pass


# ============================================================
# ИНФОРМАЦИЯ О СОБЫТИИ
# ============================================================

def get_event_info(event_name: str, year: int) -> Dict[str, Any]:
    """
    Строка из таблицы events по названию и году.

    Returns:
        Словарь с полями id, event_name, event_distance, event_date, checkpoint_distances
        или пустой словарь если не найдено.
    """
    connection = get_pooled_connection()
    if not connection:
        return {}

    try:
        cursor = connection.cursor(dictionary=True, buffered=True)
        cursor.execute(
            "SELECT id, event_name, event_distance, event_date, checkpoint_distances, gun_time_utc "
            "FROM events WHERE event_name = %s AND event_year = %s LIMIT 1",
            (event_name, year)
        )
        row = cursor.fetchone()
        cursor.close()
        return row or {}
    except Exception as e:
        logger.error(f"❌ get_event_info error: {e}")
        return {}
    finally:
        try:
            connection.close()
        except Exception:
            pass


def get_event_info_by_id(event_id: int) -> Dict[str, Any]:
    """
    Строка из таблицы events по ID.

    Returns:
        Словарь с полями id, event_name, event_distance, event_date, checkpoint_distances
        или пустой словарь если не найдено.
    """
    _now = time.time()
    if event_id in _event_info_cache and (_now - _event_info_cache_ts.get(event_id, 0)) < EVENT_INFO_CACHE_TTL:
        return _event_info_cache[event_id]

    connection = get_pooled_connection()
    if not connection:
        return {}

    try:
        cursor = connection.cursor(dictionary=True, buffered=True)
        cursor.execute(
            "SELECT id, event_name, event_distance, event_date, checkpoint_distances, event_year, gun_time_utc "
            "FROM events WHERE id = %s LIMIT 1",
            (event_id,)
        )
        row = cursor.fetchone()
        cursor.close()
        result = dict(row) if row else {}
        prune(_event_info_cache_ts, EVENT_INFO_CACHE_TTL, _event_info_cache)
        _event_info_cache[event_id] = result
        _event_info_cache_ts[event_id] = _now
        return result
    except Exception as e:
        logger.error(f"❌ get_event_info_by_id error: {e}")
        return {}
    finally:
        try:
            connection.close()
        except Exception:
            pass


def get_prev_year_results(event_name: str, event_distance, year: int) -> List[Dict[str, Any]]:
    """Результаты финишировавших в предыдущем году для расчёта исторического темпа."""
    _key = f"{event_name}|{event_distance}|{year}"
    if _key in _prev_year_cache:
        return _prev_year_cache[_key]

    connection = get_pooled_connection()
    if not connection:
        return []
    try:
        cursor = connection.cursor(dictionary=True, buffered=True)
        cursor.execute(
            """
            SELECT r.surname, r.name, r.birthday, r.category,
                   COALESCE(r.finish_pace_avg_clean, r.finish_pace_avg_gun) AS finish_pace_avg_clean
            FROM results r
            INNER JOIN events e ON r.event_id = e.id
            WHERE e.event_name = %s
              AND e.event_distance = %s
              AND e.event_year = %s
              AND r.race_status = 'Finished'
              AND COALESCE(r.finish_pace_avg_clean, r.finish_pace_avg_gun) IS NOT NULL
            """,
            (event_name, str(event_distance), year),
        )
        rows = cursor.fetchall()
        if not rows:
            cursor.execute(
                """
                SELECT r.surname, r.name, r.birthday, r.category,
                   COALESCE(r.finish_pace_avg_clean, r.finish_pace_avg_gun) AS finish_pace_avg_clean
                FROM results r
                INNER JOIN events e ON r.event_id = e.id
                WHERE e.event_name = %s
                  AND e.event_year = %s
                  AND r.race_status = 'Finished'
                  AND COALESCE(r.finish_pace_avg_clean, r.finish_pace_avg_gun) IS NOT NULL
                """,
                (event_name, year),
            )
            rows = cursor.fetchall()
        cursor.close()
        result = [dict(r) for r in rows] if rows else []
        if result:  # не кешируем пустой список (мероприятие могло ещё не начаться)
            _prev_year_cache[_key] = result
        return result
    except Exception as e:
        logger.error(f"get_prev_year_results error: {e}")
        return []
    finally:
        try:
            connection.close()
        except Exception:
            pass


# ============================================================
# СТАТИСТИКА ЗАБЕГА
# ============================================================

def get_race_stats_from_db(event_name: str) -> Dict[str, Any]:
    """
    Статистика по забегу: лучший результат, средние темпы по полам, история по годам.
    Группировка по дистанции (поддержка мультидистанционных событий типа «Жара»).
    """
    _now = time.time()
    cache_key = (event_name, local_today())
    if cache_key in _stats_cache and (_now - _stats_cache_ts.get(cache_key, 0)) < STATS_CACHE_TTL:
        return _stats_cache[cache_key]
    epoch = _pd_results_epoch

    logger.info(f"🔍 Получение статистики забега: {event_name}")

    connection = get_pooled_connection()
    if not connection:
        logger.error("❌ Не удалось установить соединение")
        return {}

    cursor = None
    cursor = None
    try:
        cursor = connection.cursor(dictionary=True, buffered=True)

        cursor.execute(
            f"""
            SELECT r.surname, r.name, r.sex,
                   r.time_clear_finish, r.time_gun_finish,
                   r.finish_pace_avg_clean, r.finish_pace_avg_gun,
                   r.race_status, e.event_distance, e.event_year,
                   {PD_REFUSED_SQL} AS pd_refused
            FROM results r
            INNER JOIN events e ON r.event_id = e.id
            WHERE e.event_name = %s AND {PUBLIC_EVENT_SQL}
            ORDER BY e.event_distance, e.event_year DESC
            """,
            (event_name, local_today())
        )
        all_results = cursor.fetchall()
        cursor.close()
        cursor = None

        if not all_results:
            logger.warning(f"⚠️ Нет данных для '{event_name}'")
            return {}

        def _fmt_dist(dist) -> str:
            if dist is None:
                return 'N/A'
            n = float(dist)
            return f"{int(n)} км" if n == int(n) else f"{n} км"

        def _td_sec(val) -> Optional[int]:
            if val is None:
                return None
            if hasattr(val, 'total_seconds'):
                s = int(val.total_seconds())
                return s if s > 0 else None
            return None

        def _pace_str(sec) -> str:
            if not sec:
                return "N/A"
            return f"{int(sec // 60):02d}:{int(sec % 60):02d} мин/км"

        def _time_str(val) -> str:
            sec = _td_sec(val)
            if not sec:
                return str(val) if val else 'N/A'
            h = sec // 3600
            m = (sec % 3600) // 60
            s = sec % 60
            return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

        # Группируем: dist_data[dist_str][year] = [rows...]
        dist_data: Dict[str, Dict[int, list]] = {}
        for r in all_results:
            dist = _fmt_dist(r['event_distance'])
            year = r['event_year']
            dist_data.setdefault(dist, {}).setdefault(year, []).append(r)

        distances_out = []

        for dist_str, year_map in dist_data.items():
            years_data = []
            dist_best: Optional[Dict] = None
            dist_best_raw = None
            all_male_paces: list = []
            all_female_paces: list = []

            for year in sorted(year_map.keys(), reverse=True):
                rows = year_map[year]
                finished = [r for r in rows if r['race_status'] in ('Finished', 'finished')]

                male_count = 0
                female_count = 0
                male_paces: list = []
                female_paces: list = []

                for r in finished:
                    sex = (r.get('sex') or '').lower()
                    is_male = sex == 'мужчина'
                    is_female = sex == 'женщина'
                    if is_male:
                        male_count += 1
                    elif is_female:
                        female_count += 1

                    pace_sec = _td_sec(r.get('finish_pace_avg_clean') or r.get('finish_pace_avg_gun'))
                    if pace_sec:
                        if is_male:
                            male_paces.append(pace_sec)
                            all_male_paces.append(pace_sec)
                        elif is_female:
                            female_paces.append(pace_sec)
                            all_female_paces.append(pace_sec)

                    tc = r.get('time_clear_finish') or r.get('time_gun_finish')
                    tc_sec = _td_sec(tc)
                    if tc_sec:
                        if dist_best_raw is None or tc_sec < dist_best_raw:
                            dist_best_raw = tc_sec
                            pace_sec_best = _td_sec(r.get('finish_pace_avg_clean') or r.get('finish_pace_avg_gun'))
                            dist_best = mask_runner({
                                'surname': r.get('surname', ''),
                                'name': r.get('name', ''),
                                'time': _time_str(tc),
                                'pace': _pace_str(pace_sec_best),
                                'year': year,
                            }, r.get('pd_refused'))

                combined = male_paces + female_paces
                avg_all = sum(combined) / len(combined) if combined else None
                avg_m = sum(male_paces) / len(male_paces) if male_paces else None
                avg_f = sum(female_paces) / len(female_paces) if female_paces else None

                years_data.append({
                    'year': year,
                    'total_runners': len(rows),
                    'finished_runners': len(finished),
                    'male_count': male_count,
                    'female_count': female_count,
                    'average_pace': _pace_str(avg_all),
                    'male_avg_pace': _pace_str(avg_m),
                    'female_avg_pace': _pace_str(avg_f),
                })

            combined_all = all_male_paces + all_female_paces
            avg_all_ov = sum(combined_all) / len(combined_all) if combined_all else None
            avg_m_ov = sum(all_male_paces) / len(all_male_paces) if all_male_paces else None
            avg_f_ov = sum(all_female_paces) / len(all_female_paces) if all_female_paces else None

            distances_out.append({
                'distance': dist_str,
                'years_data': years_data,
                'best_result': dist_best,
                'average_paces': {
                    'all': _pace_str(avg_all_ov),
                    'male': _pace_str(avg_m_ov),
                    'female': _pace_str(avg_f_ov),
                },
            })

        logger.info(f"✅ Статистика загружена: {event_name}, дистанций: {len(distances_out)}")
        result = {'race_name': event_name, 'distances': distances_out}
        with _pd_results_cache_lock:
            if epoch == _pd_results_epoch:
                _stats_cache[cache_key] = result
                _stats_cache_ts[cache_key] = time.time()
                return result
        return get_race_stats_from_db(event_name)

    except Exception as e:
        logger.error(f"❌ Ошибка получения статистики: {e}\n{repr(e)}")
        return {}
    finally:
        try:
            if cursor:
                cursor.close()
        except Exception:
            pass
        connection.close()      # без close() соединение не возвращается в пул (утечка до рестарта воркера)


# ============================================================
# СЕГМЕНТЫ
# ============================================================

def get_result_segments(result_id: int) -> List[Dict[str, Any]]:
    """
    Сегменты результата из таблицы result_segments.

    Returns:
        Список словарей с данными сегментов (segment_code, sg_time_clear, sg_pace_avg, ранги).
    """
    _now = time.time()
    if result_id in _segments_cache and (_now - _segments_cache_ts.get(result_id, 0)) < SEGMENTS_CACHE_TTL:
        logger.debug(f"📦 Сегменты из кеша для result_id={result_id}")
        return _segments_cache[result_id]

    logger.info(f"🔍 Загрузка сегментов для result_id={result_id}")

    connection = get_pooled_connection()
    if not connection:
        logger.error("❌ Не удалось установить соединение")
        return []

    try:
        cursor = connection.cursor(dictionary=True, buffered=True)

        segments_table = find_table(["result_segments", "result_segment", "segments", "race_segments", "Сегменты результатов"])

        if not segments_table:
            logger.warning("⚠️ Таблица result_segments не найдена")
            return []

        columns = get_table_columns(segments_table)
        missing_cols = [col for col in ['result_id', 'segment_code'] if col not in columns]

        if missing_cols:
            logger.warning(f"⚠️ Отсутствуют требуемые колонки в {segments_table}: {missing_cols}")
            return []

        query = f"""
        SELECT *
        FROM `{segments_table}`
        WHERE result_id = %s
        ORDER BY
            CASE SUBSTRING_INDEX(segment_code, '-', 1)
                WHEN 'start' THEN 0
                WHEN 'kt1'   THEN 1
                WHEN 'kt2'   THEN 2
                WHEN 'kt3'   THEN 3
                WHEN 'kt4'   THEN 4
                WHEN 'kt5'   THEN 5
                ELSE 99
            END ASC,
            CASE SUBSTRING_INDEX(segment_code, '-', -1)
                WHEN 'kt1'    THEN 1
                WHEN 'kt2'    THEN 2
                WHEN 'kt3'    THEN 3
                WHEN 'kt4'    THEN 4
                WHEN 'kt5'    THEN 5
                WHEN 'finish' THEN 99
                ELSE 0
            END ASC
        """

        cursor.execute(query, (result_id,))
        segments = cursor.fetchall()
        cursor.close()

        logger.info(f"{'✅' if segments else 'ℹ️'} {'Найдено ' + str(len(segments)) + ' сегментов' if segments else 'Сегменты не найдены'} для result_id={result_id}")
        result = list(segments) if segments else []
        prune(_segments_cache_ts, SEGMENTS_CACHE_TTL, _segments_cache)
        _segments_cache[result_id] = result
        _segments_cache_ts[result_id] = time.time()
        return result

    except Exception as e:
        logger.error(f"❌ Ошибка при получении сегментов: {e}")
        return []
    finally:
        if connection.is_connected():
            connection.close()


def _td_to_str(val) -> Optional[str]:
    """Конвертирует datetime.timedelta (TIME из MySQL) в 'HH:MM:SS' строку."""
    import datetime as _dt
    if val is None:
        return None
    if isinstance(val, _dt.timedelta):
        total = int(val.total_seconds())
        h = total // 3600
        m = (total % 3600) // 60
        s = total % 60
        return f"{h:02d}:{m:02d}:{s:02d}"
    return str(val)


def get_event_segment_rankings(event_id: int, segment_code: str) -> List[Dict[str, Any]]:
    connection = get_pooled_connection()
    if not connection:
        logger.error("❌ Не удалось установить соединение для get_event_segment_rankings")
        return []
    try:
        cursor = connection.cursor(dictionary=True, buffered=True)
        query = f"""
        SELECT
            rs.result_id,
            rs.segment_code,
            rs.sg_time_clear, rs.sg_time_gun,
            rs.sg_pace_avg,   rs.sg_pace_avg_gun,
            rs.sg_rank_absolute,     rs.sg_rank_sex,     rs.sg_rank_category,
            rs.sg_rank_absolute_gun, rs.sg_rank_sex_gun, rs.sg_rank_category_gun,
            r.surname, r.name, r.start_number, r.sex, r.category,
            {PD_REFUSED_SQL} AS pd_refused
        FROM `result_segments` rs
        JOIN `results` r ON rs.result_id = r.id
        WHERE rs.event_id = %s AND rs.segment_code = %s
          AND rs.sg_time_clear IS NOT NULL
        ORDER BY rs.sg_time_clear ASC
        """
        cursor.execute(query, (event_id, segment_code))
        rows = cursor.fetchall()
        cursor.close()
        time_fields = ('sg_time_clear', 'sg_time_gun', 'sg_pace_avg', 'sg_pace_avg_gun')
        result = []
        for row in rows:
            for f in time_fields:
                if f in row:
                    row[f] = _td_to_str(row[f])
            result.append(mask_runner(row, row.pop('pd_refused', 0)))
        return result
    except Exception as e:
        logger.error(f"❌ Ошибка get_event_segment_rankings: {e}")
        return []
    finally:
        if connection.is_connected():
            connection.close()


def get_event_segment_codes(event_id: int) -> List[str]:
    connection = get_pooled_connection()
    if not connection:
        logger.error("❌ Не удалось установить соединение для get_event_segment_codes")
        return []
    try:
        cursor = connection.cursor(buffered=True)
        query = """
        SELECT DISTINCT segment_code,
            CASE SUBSTRING_INDEX(segment_code, '-', 1)
                WHEN 'start' THEN 0 WHEN 'kt1' THEN 1 WHEN 'kt2' THEN 2
                WHEN 'kt3'   THEN 3 WHEN 'kt4' THEN 4 WHEN 'kt5' THEN 5
                WHEN 'kt6'   THEN 6 WHEN 'kt7' THEN 7
                ELSE 99 END AS ord
        FROM `result_segments`
        WHERE event_id = %s AND sg_time_clear IS NOT NULL
        ORDER BY ord ASC
        """
        cursor.execute(query, (event_id,))
        rows = cursor.fetchall()
        cursor.close()
        return [row[0] for row in rows]
    except Exception as e:
        logger.error(f"❌ Ошибка get_event_segment_codes: {e}")
        return []
    finally:
        if connection.is_connected():
            connection.close()


def find_result_by_client_id(client_identifier) -> Optional[Dict[str, Any]]:
    """
    Строка результата в таблице `results` по client_id, start_number или id.

    Args:
        client_identifier: client_id, start_number или числовой id

    Returns:
        dict строки результата или None
    """
    logger.info(f"🔎 Поиск result по идентификатору: {client_identifier}")
    connection = get_pooled_connection()
    if not connection:
        logger.error("❌ Не удалось установить соединение для find_result_by_client_id")
        return None

    try:
        cursor = connection.cursor(dictionary=True, buffered=True)

        try:
            numeric = int(client_identifier)
        except Exception:
            numeric = None

        cursor.execute("SELECT * FROM results WHERE client_id = %s LIMIT 1", (str(client_identifier),))
        row = cursor.fetchone()
        if row:
            cursor.close()
            return dict(row)

        if numeric is not None:
            cursor.execute("SELECT * FROM results WHERE start_number = %s LIMIT 1", (numeric,))
            row = cursor.fetchone()
            if row:
                cursor.close()
                return dict(row)

            cursor.execute("SELECT * FROM results WHERE id = %s LIMIT 1", (numeric,))
            row = cursor.fetchone()
            if row:
                cursor.close()
                return dict(row)

        cursor.close()
        return None
    except Exception as e:
        logger.error(f"❌ Ошибка find_result_by_client_id: {e}")
        return None
    finally:
        try:
            if connection.is_connected():
                connection.close()
        except Exception:
            pass


# ============================================================
# DEBUG ENDPOINT
# ============================================================

def get_database_info_optimized() -> Dict[str, Any]:
    """Информация о БД для debug endpoint (использует INFORMATION_SCHEMA)."""
    debug_info = {
        "connection": "❌ Failed",
        "tables_list": [],
        "tables": [],
        "errors": []
    }

    connection = get_pooled_connection()
    if not connection:
        debug_info["errors"].append("Не удалось получить соединение")
        return debug_info

    debug_info["connection"] = "✅ Connected successfully"

    try:
        cursor = connection.cursor(dictionary=True, buffered=True)

        tables = get_cached_tables()
        debug_info["tables_list"] = tables

        for table_name in tables:
            table_info = {
                "name": table_name,
                "row_count": 0,
                "columns": [],
                "sample_rows": []
            }

            try:
                table_info["row_count"] = get_table_row_count_fast(table_name)
                table_info["columns"] = get_table_columns(table_name)
                cursor.execute(f"SELECT * FROM `{_validate_table_name(table_name)}` LIMIT 2")
                samples = cursor.fetchall()
                table_info["sample_rows"] = samples if samples else []
                debug_info["tables"].append(table_info)

            except Exception as table_error:
                debug_info["errors"].append(f"❌ Error reading table {table_name}: {str(table_error)}")
                logger.error(f"Error reading table {table_name}: {table_error}")

        cursor.close()

    except Exception as e:
        debug_info["errors"].append(f"❌ General error: {str(e)}")
        logger.error(f"Error in debug info: {e}")
    finally:
        if connection.is_connected():
            connection.close()

    return debug_info


# ============================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================================

def _parse_age_and_sex(birthdate_or_age, sex: str = None):
    """(age, is_male) из даты рождения/возраста/пола — общий разбор,
    переиспользуется calculate_age_group() и get_age_group_label().
    Возвращает (None, is_male), если возраст не удалось определить."""
    age = None

    if isinstance(birthdate_or_age, (datetime.date, datetime.datetime)):
        if birthdate_or_age.year == 1900:
            # Сентинел "дата рождения неизвестна" (leads.birthday NOT NULL
            # DEFAULT '1900-01-01', bulk_import_leads() — регистрация без
            # указанной даты) — не настоящий возраст 126 лет.
            age = None
        else:
            age = datetime.datetime.now().year - birthdate_or_age.year
    elif isinstance(birthdate_or_age, str):
        if birthdate_or_age[:4] == '1900':
            age = None
        else:
            try:
                birth_date = datetime.datetime.strptime(birthdate_or_age[:10], '%Y-%m-%d')
                age = datetime.datetime.now().year - birth_date.year
            except Exception:
                try:
                    age = int(birthdate_or_age)
                except Exception:
                    age = None
    elif isinstance(birthdate_or_age, int):
        age = birthdate_or_age

    is_male = True
    if sex:
        sex_lower = str(sex).lower().strip()
        if sex_lower in ['female', 'ж', 'женщина', 'women', 'f']:
            is_male = False

    return age, is_male


AGE_MODES = ("birth_year", "event_date")


def _age_for_group(birthdate_or_age, event_year=None, event_date=None, mode="birth_year"):
    """Возраст для возрастной группы — от СОБЫТИЯ, не от сегодняшнего дня (баг 2026-10-24:
    заявки на Жару 2027 считались от 2026 года, 2013 г.р. попадал в Ж12-13):
    birth_year — на 31.12 года забега (год забега − год рождения); event_date — полных лет
    на дату старта (даты нет — как birth_year). Без года события — от текущего года (старые
    вызовы). ДР-заглушка 1900 и пустое значение — None; готовый возраст (int) — как есть."""
    if isinstance(birthdate_or_age, int):
        return birthdate_or_age
    birth = birthdate_or_age
    if isinstance(birth, datetime.datetime):
        birth = birth.date()
    elif isinstance(birth, str):
        try:
            birth = datetime.datetime.strptime(birth[:10], "%Y-%m-%d").date()
        except ValueError:
            try:
                return int(birthdate_or_age)
            except ValueError:
                return None
    if not isinstance(birth, datetime.date) or birth.year == 1900:
        return None
    if mode == "event_date" and isinstance(event_date, datetime.date):
        return event_date.year - birth.year - ((event_date.month, event_date.day) < (birth.month, birth.day))
    return int(event_year or datetime.date.today().year) - birth.year


_age_group_cache: dict = {}
_age_group_cache_ts: float = 0.0
AGE_GROUP_CACHE_TTL = 60  # админ-конфиг — короткий TTL, правки видны быстро
AGE_GROUP_RETRY_S = 5     # БД/пул недоступны — повтор не раньше, чем через 5 с


def _get_age_group_configs() -> dict:
    """{(event_name, event_distance, 'M'|'F'): [(min_age, max_age, label), ...]}
    отсортировано по min_age, из age_group_configs. Кэш на весь процесс,
    TTL 60с — таблицу правят из /admin, изменения должны быть видны быстро,
    но не на каждый запрос."""
    global _age_group_cache, _age_group_cache_ts
    now = time.time()
    # свежесть — по времени, не по «непустоте»: пустой словарь (границ нет / БД не ответила)
    # иначе перезапрашивался на КАЖДУЮ заявку — 60 тыс. попыток взять соединение из
    # исчерпанного пула с паузой 0,1 с подвешивали стартовый список (найдено 2026-10-06)
    if (now - _age_group_cache_ts) < AGE_GROUP_CACHE_TTL:
        return _age_group_cache

    conn = get_pooled_connection()
    if not conn:
        _age_group_cache_ts = now - AGE_GROUP_CACHE_TTL + AGE_GROUP_RETRY_S
        return _age_group_cache
    try:
        cur = conn.cursor(dictionary=True, buffered=True)
        cur.execute(
            "SELECT event_name, event_distance, sex, min_age, max_age, label "
            "FROM age_group_configs ORDER BY event_name, event_distance, sex, min_age"
        )
        rows = cur.fetchall()
        cur.close()
        cache: dict = {}
        for r in rows:
            key = (r['event_name'], r['event_distance'], r['sex'])
            cache.setdefault(key, []).append((r['min_age'], r['max_age'], r['label']))
        _age_group_cache = cache
        _age_group_cache_ts = now
        return cache
    except Exception as e:
        logger.error(f"_get_age_group_configs error: {e}")
        _age_group_cache_ts = now - AGE_GROUP_CACHE_TTL + AGE_GROUP_RETRY_S
        return _age_group_cache
    finally:
        try:
            conn.close()
        except Exception:
            pass


_age_mode_cache: dict = {}
_event_date_cache: dict = {}
_age_mode_cache_ts: float = 0.0


def _load_age_mode_data():
    """Режимы расчёта возраста (age_group_modes) и даты стартов (events.event_date) — одним
    заходом, кеш AGE_GROUP_CACHE_TTL. Нет таблицы/БД — режимов нет (все birth_year)."""
    global _age_mode_cache, _event_date_cache, _age_mode_cache_ts
    now = time.time()
    if (now - _age_mode_cache_ts) < AGE_GROUP_CACHE_TTL:
        return
    _age_mode_cache_ts = now - AGE_GROUP_CACHE_TTL + AGE_GROUP_RETRY_S   # ошибка — повтор через 5 с
    conn = get_pooled_connection()
    if not conn:
        return
    try:
        cur = conn.cursor(dictionary=True, buffered=True)
        cur.execute("SELECT event_name, event_distance, mode FROM age_group_modes")
        modes = {(r.get("event_name"), r.get("event_distance")): r.get("mode") for r in cur.fetchall()
                 if r.get("mode") in AGE_MODES}
        cur.execute("SELECT id, event_date FROM events WHERE event_date IS NOT NULL")
        dates = {r.get("id"): r.get("event_date") for r in cur.fetchall() if r.get("id") is not None}
        cur.close()
        _age_mode_cache, _event_date_cache, _age_mode_cache_ts = modes, dates, now
    except Exception as e:
        logger.error(f"_load_age_mode_data error: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _get_age_group_modes() -> dict:
    """{(event_name, event_distance): 'birth_year' | 'event_date'} — нет записи = birth_year."""
    _load_age_mode_data()
    return _age_mode_cache


def _get_event_dates() -> dict:
    """{event_id: event_date} для режима «на день старта»."""
    _load_age_mode_data()
    return _event_date_cache


def get_age_group_mode(event_name: str, event_distance: str) -> str:
    return _get_age_group_modes().get((event_name, event_distance), "birth_year")


def set_age_group_mode(event_name: str, event_distance: str, mode: str) -> str:
    """Режим расчёта возраста для события+дистанции (/admin → «Возрастные группы»)."""
    global _age_mode_cache_ts
    if mode not in AGE_MODES:
        raise ValueError(f"режим: {', '.join(AGE_MODES)}")
    conn = get_pooled_connection()
    if not conn:
        raise ValueError("нет соединения с БД")
    try:
        cur = conn.cursor()
        cur.execute("INSERT INTO age_group_modes (event_name, event_distance, mode) VALUES (%s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE mode = VALUES(mode)", (event_name, event_distance, mode))
        conn.commit()
        cur.close()
    finally:
        conn.close()
    _age_mode_cache_ts = 0.0
    return mode


def get_age_group_label(event_name: str, event_distance: str, birthdate_or_age, sex: str = None,
                         source: str = None, event_year=None, event_id=None) -> str:
    """Возрастная группа с учётом границ, заданных в /admin для конкретных
    (event_name, event_distance). Два разных случая "нет подходящего
    брекета" различаются осознанно:
    - для события/дистанции вообще не настроены границы (напр. "2 км" —
      единая группа без деления по возрасту) — пустая строка, тут просто
      нет понятия "категория";
    - границы настроены, но возраст КОНКРЕТНОГО участника не попадает ни в
      один из них (напр. регистрация младше официального минимального
      возраста дистанции, ещё не вычищенная организатором) — сигнал
      реальной проблемы данных. Для source='import' (обработанный
      организатором файл — считаем, что он уже разобрался с такими
      случаями) вместо "Ошибка возраста" присваиваем минимальную
      возрастную категорию дистанции. Для остальных источников (вебхук,
      source не передан) — по-прежнему "Ошибка возраста", требует ручной
      проверки организатором (2026-08-19).
    Возраст — от события (event_year, event_id), режим — age_group_modes, см. _age_for_group()."""
    _, is_male = _parse_age_and_sex(None, sex)
    mode = _get_age_group_modes().get((event_name, event_distance), "birth_year")
    event_date = _get_event_dates().get(event_id) if mode == "event_date" and event_id else None
    age = _age_for_group(birthdate_or_age, event_year, event_date, mode)
    if age is None:
        return 'Неизвестно'

    sex_key = 'M' if is_male else 'F'
    brackets = _get_age_group_configs().get((event_name, event_distance, sex_key))
    if brackets:
        for min_age, max_age, label in brackets:
            if age >= min_age and (max_age is None or age <= max_age):
                return label
        if source == 'import':
            return brackets[0][2]  # brackets отсортированы по min_age — [0] это минимальная категория
        return 'Ошибка возраста'

    return ''


def _invalidate_age_group_cache() -> None:
    global _age_group_cache_ts
    _age_group_cache_ts = 0.0


def list_age_groups(event_name: Optional[str] = None, event_distance: Optional[str] = None) -> List[Dict[str, Any]]:
    """Границы для /admin — без кеша, всегда актуальные (в отличие от
    _get_age_group_configs(), которым пользуется отображение стартового
    списка)."""
    conn = get_pooled_connection()
    if not conn:
        return []
    try:
        cur = conn.cursor(dictionary=True, buffered=True)
        conds, params = [], []
        if event_name is not None:
            conds.append("event_name = %s"); params.append(event_name)
        if event_distance is not None:
            conds.append("event_distance = %s"); params.append(event_distance)
        where = ("WHERE " + " AND ".join(conds)) if conds else ""
        cur.execute(
            f"SELECT * FROM age_group_configs {where} "
            "ORDER BY event_name, event_distance, sex, min_age",
            params,
        )
        rows = cur.fetchall()
        cur.close()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error(f"list_age_groups error: {e}")
        return []
    finally:
        try:
            conn.close()
        except Exception:
            pass


def create_age_group(event_name: str, event_distance: str, sex: str,
                      min_age: int, max_age: Optional[int], label: str) -> Optional[Dict[str, Any]]:
    conn = get_pooled_connection()
    if not conn:
        return None
    try:
        cur = conn.cursor(dictionary=True, buffered=True)
        cur.execute(
            "INSERT INTO age_group_configs (event_name, event_distance, sex, min_age, max_age, label) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (event_name, event_distance, sex, min_age, max_age, label),
        )
        conn.commit()
        new_id = cur.lastrowid
        cur.execute("SELECT * FROM age_group_configs WHERE id = %s", (new_id,))
        row = cur.fetchone()
        cur.close()
        _invalidate_age_group_cache()
        return dict(row) if row else None
    except Exception as e:
        logger.error(f"create_age_group error: {e}")
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


_AGE_GROUP_UPDATABLE = ('event_name', 'event_distance', 'sex', 'min_age', 'max_age', 'label')


def update_age_group(config_id: int, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    safe = {k: v for k, v in fields.items() if k in _AGE_GROUP_UPDATABLE}
    if not safe:
        return None
    conn = get_pooled_connection()
    if not conn:
        return None
    try:
        cur = conn.cursor(dictionary=True, buffered=True)
        set_clause = ", ".join(f"{col} = %s" for col in safe)
        cur.execute(
            f"UPDATE age_group_configs SET {set_clause} WHERE id = %s",
            list(safe.values()) + [config_id],
        )
        conn.commit()
        cur.execute("SELECT * FROM age_group_configs WHERE id = %s", (config_id,))
        row = cur.fetchone()
        cur.close()
        _invalidate_age_group_cache()
        return dict(row) if row else None
    except Exception as e:
        logger.error(f"update_age_group error: {e}")
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def delete_age_group(config_id: int) -> bool:
    conn = get_pooled_connection()
    if not conn:
        return False
    try:
        cur = conn.cursor(buffered=True)
        cur.execute("DELETE FROM age_group_configs WHERE id = %s", (config_id,))
        conn.commit()
        deleted = cur.rowcount > 0
        cur.close()
        if deleted:
            _invalidate_age_group_cache()
        return deleted
    except Exception as e:
        logger.error(f"delete_age_group error: {e}")
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass


def validate_age_groups(items: List[Dict[str, Any]]) -> List[str]:
    """Ошибки набора границ одной дистанции (пусто — можно сохранять)."""
    errors, seen = [], set()
    for it in items:
        sex_label = "Мужчины" if it["sex"] == "M" else "Женщины"
        if not str(it.get("label") or "").strip():
            errors.append(f"{sex_label}, от {it['min_age']}: не заполнена метка")
        if it["min_age"] < 0:
            errors.append(f"{sex_label}: «От» не может быть отрицательным")
        if it.get("max_age") is not None and it["max_age"] < it["min_age"]:
            errors.append(f"{sex_label}, {it['label']}: «До» меньше «От»")
        if (it["sex"], it["min_age"]) in seen:
            errors.append(f"{sex_label}: две границы начинаются с {it['min_age']}")
        seen.add((it["sex"], it["min_age"]))
    return errors


_AGE_TEMP_SHIFT = 1_000_000


def save_age_groups(event_name: str, event_distance: str, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Общая кнопка «Сохранить» вкладки «Возрастные группы»: правки существующих границ (с id)
    и новые (без id) — одной транзакцией, ошибка — ничего не записано. Существующие границы
    сначала сдвигаются за пределы возрастов: иначе обмен «От» между двумя строками упирается
    в uq_bracket посреди обновления. Пустое «До» записывается как NULL (без верхней границы)."""
    errors = validate_age_groups(items)
    if errors:
        raise ValueError("; ".join(errors))
    conn = get_pooled_connection()
    if not conn:
        raise RuntimeError("нет соединения с БД")
    cur = conn.cursor(dictionary=True, buffered=True)
    try:
        if conn.in_transaction:
            conn.commit()
        conn.start_transaction()
        existing = [it for it in items if it.get("id")]
        for it in existing:
            cur.execute(
                "UPDATE age_group_configs SET min_age = min_age + %s "
                "WHERE id = %s AND event_name = %s AND event_distance = %s",
                (_AGE_TEMP_SHIFT, it["id"], event_name, event_distance),
            )
            if cur.rowcount != 1:
                raise ValueError(f"граница {it['id']} не найдена — обновите страницу")
        for it in existing:
            cur.execute(
                "UPDATE age_group_configs SET sex = %s, min_age = %s, max_age = %s, label = %s WHERE id = %s",
                (it["sex"], it["min_age"], it.get("max_age"), it["label"].strip(), it["id"]),
            )
        for it in items:
            if not it.get("id"):
                cur.execute(
                    "INSERT INTO age_group_configs (event_name, event_distance, sex, min_age, max_age, label) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (event_name, event_distance, it["sex"], it["min_age"], it.get("max_age"), it["label"].strip()),
                )
        conn.commit()
    except Exception as e:
        conn.rollback()
        if getattr(e, "errno", None) == 1062:
            raise ValueError("граница с таким «От» уже есть у этой дистанции") from e
        raise
    finally:
        cur.close()
        conn.close()
    _invalidate_age_group_cache()
    return list_age_groups(event_name, event_distance)


def calculate_age_group(birthdate_or_age, sex: str = None) -> str:
    """
    Возрастная группа по дате рождения/возрасту и полу — дефолт, когда для
    события/дистанции не настроены свои границы (см. get_age_group_label()).

    Returns:
        Строка с названием возрастной группы.
    """
    if not birthdate_or_age:
        return 'Неизвестно'

    try:
        age, is_male = _parse_age_and_sex(birthdate_or_age, sex)
        if age is None:
            return 'Неизвестно'

        if is_male:
            if age < 49:
                return 'мужчины до 49 лет (1977 г.р. и младше)'
            elif age <= 59:
                return 'мужчины 50-59 лет (1967-1976 г.р.)'
            elif age <= 64:
                return 'мужчины 60-64 года (1962-1966 г.р.)'
            elif age <= 69:
                return 'мужчины 65-69 лет (1957-1961 г.р.)'
            elif age <= 74:
                return 'мужчины 70-74 года (1952-1956 г.р.)'
            else:
                return 'мужчины 75 лет и старше (1952-1956 г.р.)'
        else:
            if age < 49:
                return 'женщины до 49 лет (1977 г.р. и младше)'
            elif age <= 59:
                return 'женщины 50-59 лет (1967-1976 г.р.)'
            elif age <= 64:
                return 'женщины 60-64 года (1962-1966 г.р.)'
            else:
                return 'женщины 65 лет и старше (1961 г.р. и старше)'

    except Exception as e:
        logger.error(f"Ошибка при расчёте возрастной группы: {e}")
        return 'Неизвестно'


_start_list_cache: list = []
_start_list_cache_ts: float = 0.0
START_LIST_CACHE_TTL = 300  # 5 минут


def invalidate_start_list_cache() -> None:
    """Сбрасывает in-memory кеш get_test_table_data() (TTL 5 минут).

    Нужно дёргать сразу после ЛЮБОЙ прямой правки leads мимо обычного
    вебхука (bulk-импорт из Tilda) — иначе /api/registered-runners
    (/start_list) отдаёт данные "на момент последнего наполнения кеша" ещё
    до 5 минут после импорта, независимо от того, сколько раз организатор
    перезагружает страницу (реальная находка — 2026-08-20, стартовые номера
    не появлялись после переимпорта файла Детского забега до истечения TTL)."""
    global _start_list_cache, _start_list_cache_ts
    _start_list_cache = []
    _start_list_cache_ts = 0.0


def get_test_table_data() -> List[Dict[str, Any]]:
    """
    Данные участников из БД (стартовый список).
    При недоступности БД возвращает тестовые данные.
    """
    global _start_list_cache, _start_list_cache_ts
    _now_sl = time.time()
    if _start_list_cache and (_now_sl - _start_list_cache_ts) < START_LIST_CACHE_TTL:
        return _start_list_cache

    connection = get_pooled_connection()

    if connection:
        try:
            cursor = connection.cursor(dictionary=True, buffered=True)

            try:
                possible_tables = [
                    "Все заявки", "leads", "runners", "participants",
                    "entries", "registrations", "zajavki", "applications"
                ]

                target_table = find_table(possible_tables)

                if not target_table:
                    logger.error(f"❌ Таблица не найдена. Доступные таблицы: {get_cached_tables()}")
                    return get_test_data_fallback()

                cursor.execute(f"SELECT * FROM `{_validate_table_name(target_table)}`")
                records = cursor.fetchall()

                if not records:
                    logger.warning(f"⚠️ Таблица '{target_table}' пуста, возвращаем тестовые данные")
                    return get_test_data_fallback()
                logger.info(f"✅ Получено {len(records)} записей из таблицы '{target_table}'")

            except Error as e:
                logger.error(f"❌ Ошибка выполнения SQL запроса: {e}")
                return get_test_data_fallback()

            finally:
                cursor.close()

        finally:
            if connection.is_connected():
                connection.close()
                logger.info("📂 Соединение с БД закрыто")
    else:
        logger.error("❌ Не удалось установить соединение с БД, используем тестовые данные")
        return get_test_data_fallback()

    # категории — уже без своего соединения: get_age_group_label() может взять своё из пула
    for record in records:
        age_info = (
            record.get('birthday') or record.get('birthdate') or
            record.get('Дата рождения') or record.get('age') or
            record.get('Возраст')
        )
        sex_info = (
            record.get('sex') or record.get('Пол') or
            record.get('gender') or record.get('gender_en')
        )
        record['category'] = get_age_group_label(
            record.get('event_name'), record.get('event_distance'), age_info, sex_info,
            source=record.get('source'), event_year=record.get('event_year'), event_id=record.get('event_id'),
        ) if age_info else 'Неизвестно'
    _start_list_cache = records
    _start_list_cache_ts = time.time()
    return records


def get_test_data_fallback() -> List[Dict[str, Any]]:
    """Тестовые данные для режима стартового списка (когда БД недоступна)."""
    return [
        {'surname': 'Иванов', 'name': 'Иван', 'sex': 'male', 'city': 'Красноярск', 'club': 'КМ',
         'birthday': '1985-03-15', 'category': 'мужчины до 49 лет', 'event_distance': '10 км',
         'event_name': 'Ночной забег', 'event_year': 2026},
        {'surname': 'Петрова', 'name': 'Мария', 'sex': 'female', 'city': 'Красноярск', 'club': 'Спорт',
         'birthday': '1990-07-22', 'category': 'женщины до 49 лет', 'event_distance': '5 км',
         'event_name': 'Ночной забег', 'event_year': 2026},
        {'surname': 'Сидоров', 'name': 'Алексей', 'sex': 'male', 'city': 'Красноярск', 'club': 'Бег',
         'birthday': '1975-11-30', 'category': 'мужчины 50-59 лет', 'event_distance': '21 км',
         'event_name': 'Ночной забег', 'event_year': 2026},
        {'surname': 'Морозов', 'name': 'Игорь', 'sex': 'male', 'city': 'Енисейск', 'club': 'Олимп',
         'birthday': '1988-09-12', 'category': 'мужчины до 49 лет', 'event_distance': '10 км',
         'event_name': 'Ночной забег', 'event_year': 2026},
        {'surname': 'Волкова', 'name': 'Светлана', 'sex': 'female', 'city': 'Красноярск', 'club': 'Марафон',
         'birthday': '1960-05-20', 'category': 'женщины 60-64 года', 'event_distance': '5 км',
         'event_name': 'Ночной забег', 'event_year': 2026},
        {'surname': 'Белов', 'name': 'Сергей', 'sex': 'male', 'city': 'Красноярск', 'club': 'Спорт',
         'birthday': '1970-12-03', 'category': 'мужчины 50-59 лет', 'event_distance': '21 км',
         'event_name': 'Ночной забег', 'event_year': 2026},
        {'surname': 'Лебедева', 'name': 'Виктория', 'sex': 'female', 'city': 'Ачинск', 'club': 'Бегуны',
         'birthday': '1985-06-18', 'category': 'женщины до 49 лет', 'event_distance': '10 км',
         'event_name': 'Ночной забег', 'event_year': 2026},
    ]


# ============================================================
# СТАРТОВЫЙ СПИСОК / LEADS API
# ============================================================

_startlist_cache: dict = {}
_startlist_cache_ts: dict = {}
STARTLIST_CACHE_TTL = 60  # секунд


def get_leads_by_event(event_id: int, include_duplicates: bool = True) -> List[Dict[str, Any]]:
    """Лиды по event_id. Кеш 60с. include_duplicates=False → AND is_duplicate=0."""
    key = (event_id, include_duplicates)
    now = time.time()
    if key in _startlist_cache and (now - _startlist_cache_ts.get(key, 0)) < STARTLIST_CACHE_TTL:
        return _startlist_cache[key]
    conn = get_pooled_connection()
    if not conn:
        return []
    try:
        cur = conn.cursor(dictionary=True, buffered=True)
        sql = "SELECT * FROM leads WHERE event_id = %s AND refund = 0"
        if not include_duplicates:
            sql += " AND is_duplicate = 0"
        sql += " ORDER BY surname ASC, name ASC"
        cur.execute(sql, (event_id,))
        rows = cur.fetchall()
        cur.close()
        result = []
        for row in rows:
            d = dict(row)
            d['category'] = get_age_group_label(d.get('event_name'), d.get('event_distance'), d.get('birthday'), d.get('sex'),
                                            source=d.get('source'), event_year=d.get('event_year'), event_id=d.get('event_id'))
            result.append(d)
        prune(_startlist_cache_ts, STARTLIST_CACHE_TTL, _startlist_cache)
        _startlist_cache[key] = result
        _startlist_cache_ts[key] = time.time()
        return result
    except Exception as e:
        logger.error(f"get_leads_by_event error: {e}")
        return []
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _leads_where(
    event_id=None, event_name=None, event_year=None, event_distance=None,
    is_duplicate=None, is_name_suspicious=None, search=None, refund=None
):
    """Строит WHERE + params для leads-запросов."""
    conds: list = []
    params: list = []
    if event_id is not None:
        conds.append("event_id = %s"); params.append(event_id)
    if event_name is not None:
        conds.append("event_name = %s"); params.append(event_name)
    if event_year is not None:
        conds.append("event_year = %s"); params.append(event_year)
    if event_distance is not None:
        conds.append("event_distance = %s"); params.append(event_distance)
    if is_duplicate is not None:
        if is_duplicate:
            # вся группа человека на дистанцию — основная заявка рядом с дублями
            # (решение пользователя 2026-10-06); группа = та же, что у recompute_duplicates()
            conds.append("(client_id, event_id) IN (SELECT client_id, event_id FROM leads WHERE is_duplicate = 1)")
        else:
            conds.append("is_duplicate = %s"); params.append(0)
    if is_name_suspicious is not None:
        conds.append("is_name_suspicious = %s"); params.append(1 if is_name_suspicious else 0)
    if refund is not None:
        conds.append("refund > 0" if refund else "refund = 0")
    if search:
        like = "%" + search.replace("%", "\\%").replace("_", "\\_") + "%"
        conds.append("(surname LIKE %s OR name LIKE %s OR CONCAT_WS(' ', surname, name) LIKE %s OR email LIKE %s "
                     "OR CAST(order_id AS CHAR) LIKE %s OR transaction_id LIKE %s "
                     "OR DATE_FORMAT(birthday, '%%d.%%m.%%Y') LIKE %s "
                     "OR CAST(birthday AS CHAR) LIKE %s OR CAST(amount AS CHAR) LIKE %s)")
        params.extend([like] * 9)
    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    return where, params


def count_leads_admin(
    event_id=None, event_name=None, event_year=None, event_distance=None,
    is_duplicate=None, is_name_suspicious=None, search=None, refund=None
) -> int:
    """SELECT COUNT(*) с теми же фильтрами что get_leads_admin."""
    conn = get_pooled_connection()
    if not conn:
        return 0
    try:
        where, params = _leads_where(
            event_id=event_id, event_name=event_name, event_year=event_year,
            event_distance=event_distance, is_duplicate=is_duplicate,
            is_name_suspicious=is_name_suspicious, search=search, refund=refund,
        )
        cur = conn.cursor(buffered=True)
        cur.execute(f"SELECT COUNT(*) FROM leads {where}", params)
        row = cur.fetchone()
        cur.close()
        return int(row[0]) if row else 0
    except Exception as e:
        logger.error(f"count_leads_admin error: {e}")
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def get_leads_admin(
    event_id=None, event_name=None, event_year=None, event_distance=None,
    is_duplicate=None, is_name_suspicious=None,
    search=None, offset=0, limit=100, refund=None
) -> List[Dict[str, Any]]:
    """Лиды с фильтрами для admin. Без кеша."""
    conn = get_pooled_connection()
    if not conn:
        return []
    try:
        where, params = _leads_where(
            event_id=event_id, event_name=event_name, event_year=event_year,
            event_distance=event_distance, is_duplicate=is_duplicate,
            is_name_suspicious=is_name_suspicious, search=search, refund=refund,
        )
        cur = conn.cursor(dictionary=True, buffered=True)
        # дубликаты — группами по человеку и дистанции, внутри группы новые выше
        order = ("surname, name, client_id, event_id, created_at DESC, id DESC" if is_duplicate
                 else "id DESC")
        cur.execute(
            f"SELECT * FROM leads {where} ORDER BY {order} LIMIT %s OFFSET %s",
            params + [limit, offset],
        )
        rows = cur.fetchall()
        cur.close()
        result = []
        for row in rows:
            d = dict(row)
            d['category'] = get_age_group_label(d.get('event_name'), d.get('event_distance'), d.get('birthday'), d.get('sex'),
                                            source=d.get('source'), event_year=d.get('event_year'), event_id=d.get('event_id'))
            result.append(d)
        return result
    except Exception as e:
        logger.error(f"get_leads_admin error: {e}")
        return []
    finally:
        try:
            conn.close()
        except Exception:
            pass


def get_results_years(event_name: str) -> List[Dict[str, Any]]:
    """Годы, в которых у события есть хотя бы одна строка в results (после
    --init лоадера или импорта), по убыванию, с event_id дистанций по
    возрастанию дистанции: [{"year": 2026, "event_ids": [115, 116]}, …].
    Селектор года на /results — год без результатов выбрать нельзя."""
    conn = get_pooled_connection()
    if not conn:
        return []
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(
            """
            SELECT e.event_year, e.id FROM events e
            WHERE e.event_name = %s AND (e.event_date IS NOT NULL AND DATE_ADD(e.event_date, INTERVAL 30 YEAR) > %s)
              AND EXISTS (SELECT 1 FROM results r WHERE r.event_id = e.id)
            ORDER BY e.event_year DESC, e.event_distance ASC
            """,
            (event_name, local_today()),
        )
        years: Dict[int, List[int]] = {}
        for row in cur.fetchall():
            years.setdefault(int(row["event_year"]), []).append(int(row["id"]))
        cur.close()
        return [{"year": y, "event_ids": ids} for y, ids in years.items()]
    except Exception as e:
        logger.error(f"get_results_years error: {e}")
        return []
    finally:
        try:
            conn.close()
        except Exception:
            pass


def get_leads_filter_options(event_name: str = None, event_year: int = None, years_from_leads_only: bool = False) -> dict:
    """Distinct значения для каскадных фильтров (event_names, years, distances).

    event_names/years объединяются (UNION) с таблицей events — иначе только
    что сконфигурированное, но ещё ни разу не импортированное событие (0
    заявок в leads) не появлялось бы в фильтре вообще, хотя оно уже
    существует: курица-яйцо, событие есть, а выбрать его в дропдауне для
    самого ПЕРВОГО импорта (fallback event_name/event_year, см. докстринг
    upload_leads_import) — нельзя (реальный случай, Детский забег 2026,
    2026-08-19). distances НЕ объединяем — events.event_distance хранит
    число (км, напр. 1.0), а leads.event_distance — отформатированную
    строку ("1 км"), несовместимые форматы.

    years_from_leads_only — годы только с реальными заявками (стартовый
    список: год без заявок открыл бы пустую таблицу)."""
    conn = get_pooled_connection()
    if not conn:
        return {"event_names": [], "years": [], "distances": []}
    try:
        cur = conn.cursor(buffered=True)
        cur.execute(
            "SELECT event_name FROM leads WHERE event_name IS NOT NULL "
            "UNION SELECT event_name FROM events WHERE event_name IS NOT NULL "
            "ORDER BY event_name"
        )
        event_names = [r[0] for r in cur.fetchall()]
        if event_name is None:
            # список мероприятий — от ближайшего старта, как селектор /start_list (решение
            # пользователя 2026-10-06); события без дат в events — в конце по алфавиту
            cur.execute("SELECT event_name, event_year, MIN(event_date), MAX(event_date) FROM events "
                        "WHERE event_name IS NOT NULL GROUP BY event_name, event_year")
            dated = order_start_list_events(
                [{"event_name": n, "event_year": y, "first_date": f, "last_date": l} for n, y, f, l in cur.fetchall()],
                _krsk_today())
            rank = {e["event_name"]: i for i, e in enumerate(e for e in dated if e["date"])}
            event_names.sort(key=lambda n: (rank.get(n, len(rank)), n))

        years: list = []
        if event_name:
            if years_from_leads_only:
                cur.execute(
                    "SELECT DISTINCT event_year FROM leads WHERE event_name = %s AND event_year IS NOT NULL AND refund = 0 "
                    "ORDER BY event_year DESC",
                    (event_name,),
                )
            else:
                cur.execute(
                    "SELECT event_year FROM leads WHERE event_name = %s AND event_year IS NOT NULL "
                    "UNION SELECT event_year FROM events WHERE event_name = %s AND event_year IS NOT NULL "
                    "ORDER BY event_year DESC",
                    (event_name, event_name),
                )
            years = [r[0] for r in cur.fetchall()]

        distances: list = []
        if event_name:
            q = "SELECT DISTINCT event_distance FROM leads WHERE event_name = %s AND event_distance IS NOT NULL"
            p: list = [event_name]
            if event_year:
                q += " AND event_year = %s"
                p.append(event_year)
            q += " ORDER BY event_distance"
            cur.execute(q, p)
            distances = [r[0] for r in cur.fetchall()]

        cur.close()
        return {"event_names": event_names, "years": years, "distances": distances}
    except Exception as e:
        logger.error(f"get_leads_filter_options error: {e}")
        return {"event_names": [], "years": [], "distances": []}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _krsk_today() -> datetime.date:
    from zoneinfo import ZoneInfo
    return datetime.datetime.now(ZoneInfo("Asia/Krasnoyarsk")).date()


def order_start_list_events(rows: List[Dict[str, Any]], today: datetime.date) -> List[Dict[str, Any]]:
    """rows: (event_name, event_year, first_date, last_date) — пары с заявками на текущий год и позже.
    Одно событие — один пункт: ближайший ещё не прошедший старт, иначе последний прошедший.
    Порядок: предстоящие по дате, затем прошедшие (свежие выше), затем без даты в events."""
    best: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        upcoming = r["last_date"] is not None and r["last_date"] >= today
        item = {"event_name": r["event_name"], "year": r["event_year"], "date": r["first_date"], "upcoming": upcoming}
        cur = best.get(r["event_name"])
        if cur is None:
            best[r["event_name"]] = item
        elif item["upcoming"] != cur["upcoming"]:
            if item["upcoming"]:
                best[r["event_name"]] = item
        elif item["date"] is not None and (cur["date"] is None or
                                           (item["date"] < cur["date"]) == item["upcoming"]):
            best[r["event_name"]] = item

    def key(it):
        if it["date"] is None:
            return (2, 0, it["event_name"])
        if it["upcoming"]:
            return (0, it["date"].toordinal(), it["event_name"])
        return (1, -it["date"].toordinal(), it["event_name"])

    return [{"event_name": it["event_name"], "year": it["year"],
             "date": it["date"].isoformat() if it["date"] else None}
            for it in sorted(best.values(), key=key)]


def get_start_list_events(today: datetime.date) -> List[Dict[str, Any]]:
    """Селектор события на /start_list: события с хотя бы одной заявкой на текущий год или
    будущие (решение пользователя 2026-10-05), по дате ближайшего старта."""
    conn = get_pooled_connection()
    if not conn:
        return []
    try:
        cur = conn.cursor(dictionary=True, buffered=True)
        cur.execute(
            "SELECT l.event_name, l.event_year, MIN(e.event_date) AS first_date, MAX(e.event_date) AS last_date "
            "FROM (SELECT DISTINCT event_name, event_year FROM leads "
            "      WHERE event_year >= %s AND event_name IS NOT NULL AND refund = 0) l "
            "LEFT JOIN events e ON e.event_name = l.event_name AND e.event_year = l.event_year "
            "GROUP BY l.event_name, l.event_year",
            (today.year,),
        )
        rows = cur.fetchall()
        cur.close()
        return order_start_list_events(rows, today)
    except Exception as e:
        logger.error(f"get_start_list_events error: {e}")
        return []
    finally:
        try:
            conn.close()
        except Exception:
            pass


def update_lead(lead_id: int, fields: Dict[str, Any], user: str = "admin") -> Optional[Dict[str, Any]]:
    """Partial UPDATE leads по leads.id. Поля — только из whitelist. ФИ, ДР, дистанция и почта формы правятся через
    dq_actions.edit_record (запись «edit» в журнале, «lead:<id>», отменяется штатно; смена дистанции пересчитывает
    event_id и дубли; почта — strip().lower() и проверка формата); статус — без журнала. Смена ФИ/ДР — relink_row:
    заявка уезжает на верную карточку (журнал «relink:admin», user — кто правил); отменять в обратном порядке.
    -> строка заявки + 'relink' (итог перепривязки, None или {action: 'error', reason} — правка сохранена,
    карточку подобрать не удалось); None — заявки нет. ValueError — неверное значение (дистанция, почта, ДР)."""
    # is_duplicate не правится руками — его считает recompute_duplicates() (основная заявка
    # выбирается кнопкой «Сделать основной»); is_name_suspicious — триггер trg_leads_name_flag_bu;
    # ma_email (почта кабинета Tilda) не правится
    ALLOWED = {'surname', 'name', 'event_distance', 'birthday', 'email'}
    safe = {k: v for k, v in fields.items() if k in ALLOWED}
    if not safe:
        return None
    from src.analytics.dq_actions import EDITABLE, _clean_edit, edit_record, relink_row

    conn = get_pooled_connection()
    if not conn:
        return None
    try:
        cur = conn.cursor(dictionary=True, buffered=True)
        cols = EDITABLE['leads']
        cur.execute(f"SELECT {', '.join(cols)} FROM leads WHERE id = %s", (lead_id,))
        old = cur.fetchone()
        if not old:
            cur.close()
            return None
        edits = {k: v for k, v in safe.items() if k in cols}
        if edits:
            edits = _clean_edit('leads', edits)
        changed = {k: v for k, v in edits.items() if str(old[k]) != v}
        if changed:
            edit_record(conn, 'leads', lead_id, changed, user, f"lead:{lead_id}")
        invalidate_start_list_cache()
        relink = None
        if {'surname', 'name', 'birthday'} & set(changed):
            try:
                relink = relink_row(conn, 'leads', lead_id, user, 'admin')
            except Exception as e:      # правка уже сохранена: сбой подбора карточки — в ответ, а не ошибкой запроса
                logger.error(f"update_lead relink error (lead {lead_id}): {e}")
                relink = {"action": "error", "reason": str(e)}
            invalidate_start_list_cache()
        cur.execute("SELECT * FROM leads WHERE id = %s", (lead_id,))
        row = cur.fetchone()
        cur.close()
        if not row:
            return None
        d = dict(row)
        d['category'] = get_age_group_label(d.get('event_name'), d.get('event_distance'), d.get('birthday'), d.get('sex'),
                                            source=d.get('source'), event_year=d.get('event_year'), event_id=d.get('event_id'))
        d['relink'] = relink
        return d
    except ValueError:
        raise
    except Exception as e:
        logger.error(f"update_lead error: {e}")
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


# Основная заявка человека на дистанцию (группа client_id + event_id) — одна, остальные
# дубли (решение пользователя 2026-10-06): ручной выбор «Сделать основной» (dup_main),
# затем заявка с уже присвоенным номером, затем самая поздняя. То же правило —
# src/analytics/bibs.main_lead_key (номера, «Экспорт CSV»).
_MAIN_LEAD_ORDER = "dup_main DESC, (COALESCE(start_number, 0) > 0) DESC, created_at DESC, id DESC"


def recompute_duplicates(cur, client_ids=None) -> int:
    """Пересчитать is_duplicate: 0 — основной заявке группы, 1 — остальным. client_ids —
    только группы этих карточек (после вставки/склейки), None — вся таблица (ночная
    проверка). Меняются только строки, где флаг расходится. Коммит — за вызывающим."""
    cond = ""
    params: list = []
    if client_ids is not None:
        ids = sorted({int(i) for i in client_ids if i})
        if not ids:
            return 0
        cond = f" AND client_id IN ({','.join(['%s'] * len(ids))})"
        params = ids
    # возвраты вне групп: не основная заявка и не «Дубль» (бейдж «Возврат» в /admin)
    cur.execute(
        f"""UPDATE leads l JOIN (
                SELECT id, refund = 0 AND ROW_NUMBER() OVER (
                    PARTITION BY client_id, event_id, refund > 0 ORDER BY {_MAIN_LEAD_ORDER}) > 1 AS dup
                FROM leads WHERE client_id != 0 AND event_id != 0{cond}
            ) t ON t.id = l.id
            SET l.is_duplicate = t.dup
            WHERE l.is_duplicate <> t.dup""",
        params,
    )
    return cur.rowcount


def recompute_duplicate_flag(client_id: int, event_id: int = None) -> int:
    """recompute_duplicates() для одной карточки на своём соединении — после вставки
    заявки (вебхук, импорт)."""
    if not client_id:
        return 0
    conn = get_pooled_connection()
    if not conn:
        return 0
    try:
        cur = conn.cursor()
        updated = recompute_duplicates(cur, [client_id])
        conn.commit()
        cur.close()
        return updated
    except Exception as e:
        logger.error(f"recompute_duplicate_flag error (client_id={client_id}): {e}")
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def set_lead_main(lead_id: int) -> Optional[int]:
    """«Сделать основной»: выбор запоминается (dup_main), остальные заявки человека на эту
    дистанцию — дубли. -> client_id или None, если заявки нет."""
    conn = get_pooled_connection()
    if not conn:
        return None
    try:
        cur = conn.cursor()
        cur.execute("SELECT client_id, event_id FROM leads WHERE id = %s", (lead_id,))
        row = cur.fetchone()
        if not row:
            return None
        client_id, event_id = row
        if conn.in_transaction:
            conn.commit()
        conn.start_transaction()
        cur.execute("UPDATE leads SET dup_main = (id = %s) WHERE client_id = %s AND event_id = %s",
                    (lead_id, client_id, event_id))
        recompute_duplicates(cur, [client_id])
        conn.commit()
        cur.close()
        invalidate_start_list_cache()
        return client_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def set_lead_elite(lead_id: int, elite: bool) -> bool:
    """Кнопка «Элита»/«Снять элиту» (leads.is_elite): на сайте вместо номера «Элита»,
    «Присвоить номера» её пропускает (номер элите дают отдельно). Номер не трогается."""
    conn = get_pooled_connection()
    if not conn:
        return False
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM leads WHERE id = %s", (lead_id,))
        if cur.fetchone() is None:
            return False
        cur.execute("UPDATE leads SET is_elite = %s WHERE id = %s", (int(elite), lead_id))
        conn.commit()
        cur.close()
        invalidate_start_list_cache()
        return True
    finally:
        conn.close()


def set_lead_pd_refused(lead_id: int, refused: bool, user: str) -> dict | bool:
    """Кнопка «Не согласен на ПД» / «Снять» (leads.pd_refused): на публичных страницах этого события
    вместо ФИ — «Неизвестный атлет». Изменение — в журнал dq_actions."""
    conn = get_pooled_connection()
    if not conn:
        return False
    try:
        cur = conn.cursor()
        cur.execute("SELECT event_id FROM leads WHERE id = %s", (lead_id,))
        row = cur.fetchone()
        if row is None:
            return False
        cur.execute("UPDATE leads SET pd_refused = %s WHERE id = %s", (int(refused), lead_id))
        cur.execute("INSERT INTO dq_actions (action, finding_key, details, done_by) VALUES (%s, %s, %s, %s)",
                    ("pd_refused", f"lead:{lead_id}", json.dumps({"pd_refused": int(refused)}), user or ""))
        conn.commit()
        cur.close()
        invalidate_start_list_cache()
        return {"event_id": row[0]}
    finally:
        conn.close()


def _import_bib(raw: str):
    """Колонка «Номер» файла импорта: число — номер; «Элита» — отметка элиты (номера нет)."""
    raw = (raw or "").strip()
    return int(raw) if raw.isdigit() else None


def _import_is_elite(raw: str) -> bool:
    return (raw or "").strip().lower() == "элита"


def _import_is_pacer(raw: str) -> bool:
    return (raw or "").strip().lower() in ("пейсер", "пейсмейкер")


def set_lead_refund(lead_id: int, refund: bool) -> bool:
    """Ручная пометка «Возврат» (refund=1 — импорт её не снимает) / «Снять возврат»."""
    conn = get_pooled_connection()
    if not conn:
        return False
    try:
        cur = conn.cursor()
        cur.execute("SELECT client_id FROM leads WHERE id = %s", (lead_id,))
        row = cur.fetchone()
        if not row:
            return False
        cur.execute("UPDATE leads SET refund = %s WHERE id = %s", (1 if refund else 0, lead_id))
        recompute_duplicates(cur, [row[0]])
        conn.commit()
        cur.close()
        invalidate_start_list_cache()
        return True
    finally:
        conn.close()


def delete_lead(lead_id: int, user: str) -> bool:
    """«Удалить заявку»: строка целиком — в журнал dq_actions (восстановить можно оттуда),
    затем удаление и пересчёт основной заявки человека. Карточка клиента остаётся."""
    conn = get_pooled_connection()
    if not conn:
        return False
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT * FROM leads WHERE id = %s", (lead_id,))
        row = cur.fetchone()
        if not row:
            return False
        if conn.in_transaction:
            conn.commit()
        conn.start_transaction()
        cur.execute("INSERT INTO dq_actions (action, finding_key, details, done_by) VALUES (%s, %s, %s, %s)",
                    ("delete_lead", f"lead:{lead_id}", json.dumps(row, default=str, ensure_ascii=False), user or ""))
        cur.execute("DELETE FROM leads WHERE id = %s", (lead_id,))
        recompute_duplicates(cur, [row["client_id"]])
        conn.commit()
        cur.close()
        invalidate_start_list_cache()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def set_lead_name_ok(lead_id: int) -> bool:
    """«Имя в порядке»: снимает флаг подозрительного ФИО (триггер trg_leads_name_flag_bu);
    смена ФИО заявки сбрасывает отметку."""
    conn = get_pooled_connection()
    if not conn:
        return False
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM leads WHERE id = %s", (lead_id,))
        found = cur.fetchone() is not None
        if found:
            cur.execute("UPDATE leads SET name_ok = 1 WHERE id = %s", (lead_id,))
            conn.commit()
        cur.close()
        return found
    finally:
        conn.close()


_IMPORT_UPDATABLE = ('surname', 'name', 'sex', 'city', 'club', 'email', 'phone', 'event_distance', 'is_name_suspicious', 'birthday')
# club/phone — NULLable в схеме leads, пустое значение из файла осознанно
# стирает старое (организатор убрал контакт). surname/name/sex/city/email —
# NOT NULL: подстановка None вместо '' роняла UPDATE с ошибкой MySQL 1048
# "Column 'x' cannot be null", а поскольку commit() один на весь импорт —
# откатывался ВЕСЬ файл целиком, включая уже обработанные строки других
# дистанций (реальный инцидент, Жара 2026, 2026-08-18: "Column 'city'
# cannot be null" и "Column 'email' cannot be null" в логах — из-за одной
# такой строки не применился весь стартовый номер для 5 км/2 км).
# birthday — тоже NOT NULL, но НЕ в _IMPORT_NULLABLE_ON_EMPTY: пустое
# значение из файла подставляет тот же sentinel '1900-01-01', что и при
# INSERT (см. ниже), а не стирает реальную дату на NULL/''.
_IMPORT_NULLABLE_ON_EMPTY = {'club', 'phone'}


def _row_order_id(row):
    """Номер заказа строки импорта; 0/пусто — заглушка Tilda, не номер."""
    raw = (row.order_id or '').strip()
    return int(raw) if raw.isdigit() and raw != '0' else None


def _find_lead_matches(cur, row) -> list:
    """Список совпавших leads (dict-строк, курсор должен быть
    dictionary=True) для row — двухуровневый поиск, общий для
    bulk_import_leads()/preview_leads_import_matches():
    1. По order_id (переживает правку фамилии/имени в CRM Tilda задним
       числом) — order_id=0/NULL исключён, это заглушка Tilda для
       бесплатных/незавершённых заявок, а не настоящий номер заказа.
    2. Фоллбэк — surname+name+birthday+event_name+event_year+event_distance
       (для заявок без order_id: бесплатные события, старые данные)."""
    row_order_id = _row_order_id(row)

    if row_order_id:
        cur.execute(
            "SELECT id, client_id, surname, name, birthday FROM leads WHERE order_id=%s "
            "AND event_name=%s AND event_year=%s AND event_distance=%s",
            (row_order_id, row.event_name, row.event_year, row.event_distance),
        )
        matches = cur.fetchall()
        if matches:
            return matches

    # birthday NOT NULL в схеме, '' невалиден как DATE для MySQL (ошибка 1525
    # "Incorrect DATE value") — тот же сентинел '1900-01-01', что и при INSERT
    # в bulk_import_leads(), иначе сравнение в WHERE падает при пустой дате
    # (дата рождения необязательна при импорте с 2026-08-18).
    row_birthday = row.birthday or '1900-01-01'
    # У строки с номером заказа фоллбэк — только на заявки без номера: заявка с другим номером — отдельный заказ
    # того же человека (возврат + новый заказ, Снежная 2026), а не та же заявка.
    no_order_only = " AND (order_id IS NULL OR order_id = 0)" if row_order_id else ""
    cur.execute(
        "SELECT id, client_id, surname, name, birthday FROM leads WHERE surname=%s AND name=%s AND birthday=%s "
        "AND event_name=%s AND event_year=%s AND event_distance=%s" + no_order_only,
        (row.surname, row.name, row_birthday, row.event_name, row.event_year, row.event_distance),
    )
    return cur.fetchall()


def _leads_to_delete_context(rows: list, failed_rows: list, scope: tuple = None) -> tuple:
    """(event_pairs, protected_names) — общий расчёт для превью и apply
    реконсиляции "файл — источник истины" (см. _find_leads_to_delete()).
    event_pairs — (event_name, event_year) всех успешно разобранных строк
    (границы, в которых вообще ищем "пропавших"). protected_names —
    (surname, name) из ВСЕХ строк файла, включая не разобранные (failed_rows)
    — если строка не распозналась (не пустая, а сломанная), мы не знаем,
    что с человеком, и не должны его удалять только из-за бага парсинга."""
    event_pairs = {(r.event_name, r.event_year) for r in rows}
    # scope — событие/год, выбранные в /admin: удаляем только в них. Строки,
    # распознанные в другой год (продукт «…забеге 2026 (kids2027…»), не должны
    # удалять заявки чужого года (превью Детского 2027 -> «удалится 910» из 2026).
    if scope and all(scope):
        event_pairs = {p for p in event_pairs if p == tuple(scope)}
    protected_names = {(r.surname, r.name) for r in rows}
    protected_names |= {
        (fr.get('surname', ''), fr.get('name', '')) for fr in (failed_rows or [])
        if fr.get('surname') or fr.get('name')
    }
    return event_pairs, protected_names


def _find_leads_to_delete(cur, event_pairs: set, present_ids: set, protected_names: set) -> list:
    """leads в БД для каждой (event_name, event_year) из event_pairs, которых
    НЕТ среди present_ids (совпали/только что созданы в этом импорте) И чьё
    (surname, name) не в protected_names (защита строк с ошибкой парсинга —
    см. _leads_to_delete_context()). Реконсиляция "файл — источник истины":
    заявка, пропавшая из файла (организатор её удалил/перенёс), удаляется
    из БД, а не остаётся зависшей навсегда (реальный запрос, 2026-08-18)."""
    to_delete = []
    for event_name, event_year in event_pairs:
        cur.execute(
            "SELECT id, surname, name, event_distance, start_number FROM leads "
            "WHERE event_name = %s AND event_year = %s",
            (event_name, event_year),
        )
        for lead in cur.fetchall():
            if lead['id'] in present_ids:
                continue
            if (lead['surname'], lead['name']) in protected_names:
                continue
            to_delete.append(lead)
    return to_delete


def _fio_changed(old: dict, new: dict) -> bool:
    """Изменились ли ФИ/ДР заявки: old — строка БД из _find_lead_matches, new — значения из файла."""
    return any(k in old and str(old[k]) != str(new[k]) for k in ('surname', 'name', 'birthday'))


def bulk_import_leads(rows: list, failed_rows: list = None, scope: tuple = None, user: str = "import") -> Dict[str, Any]:
    """Сопоставляет rows (list[ImportRow] из tilda_import_parser) с leads.

    Сопоставление — см. _find_lead_matches() (двухуровневое: order_id, затем
    фоллбэк на surname+name+birthday+событие). Без order_id-поиска:
    организатор правит "Kazakov Oleg" на "Казаков Олег" в Tilda,
    переимпортирует — поиск по (уже устаревшим) фамилии/имени не находит
    старую строку, создаётся дубль вместо исправления существующей записи
    (реальный инцидент, Жара 2026, 2026-08-17).

    Совпавшие строки — UPDATE (ВСЕ строки группы, если их несколько — если
    группа уже была дублем, обе строки должны отразить правку организатора).
    Несовпавшие — INSERT новой заявки (trg_leads_before_insert сам резолвит
    client_id/event_id — не переизобретаем это в Python), затем
    recompute_duplicate_flag() на случай пересечения с уже живой группой.

    birthday — в whitelist апдейта (с 2026-08-21): организатор переиспользует
    стартовый номер для другого участника (старый снялся, номер отдали
    новому), правит ФИО+дату рождения в одной строке Excel с тем же
    order_id — если не обновлять birthday, возрастная категория остаётся от
    прежнего человека (реальный инцидент, Жара 2026, дистанция 5 км: номер
    4291 — "Подборский Лев 1948 г.р." заменён на "Подборский Иван 2011
    г.р.", категория осталась от 1948 г.р.). Пустое значение в файле не
    стирает существующую дату — см. _IMPORT_NULLABLE_ON_EMPTY и sentinel
    '1900-01-01' при INSERT.
    client_id/event_id/платёжные поля не трогаются — не про правки
    ФИО/контактов.

    Файл — источник истины (2026-08-18): после обработки всех rows, для
    каждой затронутой (event_name, event_year) удаляются заявки, которых
    нет в rows И не защищены совпадением с failed_rows (см.
    _leads_to_delete_context()/_find_leads_to_delete()) — organizer убрал
    человека из файла, значит его больше не должно быть в БД. Безвозвратное
    удаление — сознательный выбор пользователя (не soft-delete): при ошибке
    можно повторно экспортировать из Tilda и переимпортировать. Каждая удалённая заявка — снимком в журнал
    dq_actions (как delete_lead()).

    Исправленные ФИ/ДР совпавшей строки (организатор правил заявку в Tilda) — relink_row(..., 'import'): заявка
    уезжает на верную карточку (журнал «relink:import», user — кто применил импорт); в ответе relinked/
    relinked_orders. Соединение пула — autocommit: правки и перепривязки фиксируются сразу, по одной."""
    conn = get_pooled_connection()
    if not conn:
        return {"updated": 0, "created": 0, "deleted": 0, "relinked": 0, "relinked_orders": [],
                "errors": ["Нет соединения с БД"]}
    updated = created = deleted = 0
    relinked_orders: list = []
    errors: list = []
    present_ids: set = set()
    touched_clients: set = set()        # их основная заявка могла смениться (возврат, новая заявка)
    from src.krasmarafon.services.tilda_import_parser import parse_tilda_datetime
    from src.analytics.dq_actions import relink_row
    try:
        cur = conn.cursor(dictionary=True, buffered=True)
        for row in rows:
            matches = _find_lead_matches(cur, row)
            present_ids.update(m['id'] for m in matches)
            touched_clients.update(m.get('client_id') for m in matches)

            # Момент подачи заявки из колонки "Date" выгрузки Tilda. Пишется
            # в leads.created_at: без него у импортных строк created_at =
            # DEFAULT CURRENT_TIMESTAMP = момент импорта, что ломает чарты
            # динамики регистраций в DataLens (найдено 2026-09-10).
            reg_dt = parse_tilda_datetime(getattr(row, 'registered_at', ''))

            if matches:
                values = {
                    c: (getattr(row, c) or None) if c in _IMPORT_NULLABLE_ON_EMPTY else (getattr(row, c) or '')
                    for c in _IMPORT_UPDATABLE
                }
                values['event_distance'] = row.event_distance  # не-NULL поле, всегда непустое (см. parse_tilda_export)
                # is_name_suspicious — bool/int, а не текстовое поле: "or None"
                # выше превратил бы False/0 в NULL, хотя False — валидное
                # значение (имя чистое), а не "данных нет".
                values['is_name_suspicious'] = int(row.is_name_suspicious)
                # birthday NOT NULL в схеме — тот же sentinel, что при INSERT
                # (см. ниже): "or ''" из generic-конструкции values выше дал
                # бы невалидную DATE-строку для MySQL при пустой дате в файле.
                values['birthday'] = row.birthday or '1900-01-01'
                # source='import' — намеренно и для СОВПАВШИХ (уже существующих)
                # заявок, не только для новых: подавляющее большинство заявок,
                # которые вообще попадают в этот файл, изначально пришли через
                # вебхук (оплата на сайте) и лишь ПОТОМ организатор вручную
                # разобрал/проставил номера в Excel — если не помечать их
                # source='import' при апдейте, get_age_group_label() для них
                # так и остаётся на "Ошибка возраста" (source не менялся с
                # DEFAULT 'webhook'), хотя организатор их уже вручную
                # проверил в этом самом файле (реальный вопрос пользователя,
                # 2026-08-19: "я импортировал файл... всё ещё вижу «Ошибка
                # возраста»" — фикс из прошлого коммита применялся только к
                # НОВЫМ заявкам, не к обновлённым существующим).
                set_clause = ", ".join(f"{c} = %s" for c in _IMPORT_UPDATABLE) + ", source = 'import'"
                # created_at — только НАЗАД к дате из файла: реальную раннюю
                # дату вебхук-заявки LEAST не двигает, поздний импорт-штамп
                # (created_at = момент прошлого импорта) чинит. Колонка NOT NULL
                # → COALESCE не нужен. Без reg_dt поле не трогаем вовсе.
                created_at_frag = ""
                if reg_dt is not None:
                    created_at_frag = ", created_at = LEAST(created_at, %s)"
                # start_number — намеренно ВНЕ _IMPORT_UPDATABLE/блока "or None"
                # выше: та логика на пустом значении из файла тихо стирает
                # существующее значение в БД (годится для club/phone и т.п. —
                # "этот импорт теперь источник истины", но не для номера,
                # который может быть проставлен только в одном из нескольких
                # файлов, гуляющих между организатором/оператором). Обновляем
                # только когда в ЭТОЙ строке номер реально есть.
                start_number = _import_bib(row.start_number)
                for m in matches:
                    cur.execute(
                        f"UPDATE leads SET {set_clause}{created_at_frag} WHERE id = %s",
                        [values[c] for c in _IMPORT_UPDATABLE]
                        + ([reg_dt] if created_at_frag else [])
                        + [m['id']],
                    )
                    if start_number is not None:
                        cur.execute(
                            "UPDATE leads SET start_number = %s WHERE id = %s",
                            [start_number, m['id']],
                        )
                    cur.execute("UPDATE leads SET refund = %s WHERE id = %s AND refund <> 1",
                                [2 if row.refund else 0, m['id']])
                    if _row_order_id(row):  # найдена по ФИ+ДР заявка без номера — теперь это заявка этого заказа
                        cur.execute("UPDATE leads SET order_id = %s WHERE id = %s AND (order_id IS NULL OR order_id = 0)",
                                    [_row_order_id(row), m['id']])
                    # Состав заказа — только если в БД пусто: у вебхук-заявки он полный, а в файле
                    # организатор мог его укоротить (2026-11-11: импорт products не писал вовсе).
                    if getattr(row, 'products', ''):
                        cur.execute("UPDATE leads SET products = %s WHERE id = %s AND (products = '' OR products IS NULL)",
                                    [row.products, m['id']])
                    if _import_is_elite(row.start_number) or getattr(row, 'elite', False):
                        cur.execute("UPDATE leads SET is_elite = 1 WHERE id = %s", [m['id']])
                    if _import_is_pacer(row.start_number):
                        cur.execute("UPDATE leads SET is_pacer = 1 WHERE id = %s", [m['id']])
                    updated += 1
                    if _fio_changed(m, values):
                        try:
                            plan = relink_row(conn, 'leads', m['id'], user, 'import')
                        except Exception as e:
                            logger.error(f"bulk_import_leads: перепривязка заявки #{m['id']}: {e}")
                            errors.append(f"перепривязка заявки #{m['id']}: {e}")
                            continue
                        if plan['action'] not in ('none', 'skip'):
                            relinked_orders.append(str((row.order_id or '').strip() or f"lead:{m['id']}"))
                            touched_clients.update((plan['from_card'], plan['to_card']))
            else:
                def _float_or_zero(v):
                    try:
                        return float(v) if v else 0.0
                    except (TypeError, ValueError):
                        return 0.0

                order_id_raw = (row.order_id or '').strip()
                cur.execute(
                    """
                    INSERT INTO leads (
                        surname, name, sex, city, club, birthday, email, phone,
                        event_name, event_distance, event_year, products,
                        amount, promocode, discount, order_id, transaction_id, payment_system,
                        is_name_suspicious, start_number, client_id, event_id, is_duplicate,
                        is_new, is_new_event, source, created_at, refund, is_elite, is_pacer
                    ) VALUES (
                        %(surname)s, %(name)s, %(sex)s, %(city)s, %(club)s, %(birthday)s,
                        %(email)s, %(phone)s, %(event_name)s, %(event_distance)s,
                        %(event_year)s, %(products)s,
                        %(amount)s, %(promocode)s, %(discount)s, %(order_id)s, %(transaction_id)s, %(payment_system)s,
                        %(is_name_suspicious)s, %(start_number)s, 0, 0, 0, 0, 0, 'import', %(created_at)s,
                        %(refund)s, %(is_elite)s, %(is_pacer)s
                    )
                    """,
                    {
                        'surname': row.surname, 'name': row.name, 'sex': row.sex or '',
                        'city': row.city or '', 'club': row.club or '',
                        # birthday NOT NULL в схеме — '1900-01-01' тот же сентинел
                        # "дата неизвестна", что уже подразумевает DEFAULT колонки;
                        # задаём явно, а не полагаемся на DEFAULT (сработал бы,
                        # только если колонку вообще не передавать в INSERT).
                        'birthday': row.birthday or '1900-01-01',
                        # created_at — реальная дата подачи из файла Tilda;
                        # при отсутствии/мусоре — now() (колонка NOT NULL,
                        # тот же эффект что DEFAULT CURRENT_TIMESTAMP).
                        'created_at': reg_dt or datetime.datetime.now(),
                        'email': row.email or 'example@mail.ru', 'phone': row.phone or None,
                        'event_name': row.event_name, 'event_distance': row.event_distance,
                        'event_year': row.event_year,
                        'amount': _float_or_zero(row.amount),
                        'promocode': row.promocode or '',
                        'discount': _float_or_zero(row.discount),
                        'order_id': int(order_id_raw) if order_id_raw.isdigit() else None,
                        'transaction_id': row.transaction_id or '',
                        'payment_system': row.payment_system or '',
                        'is_name_suspicious': int(row.is_name_suspicious),
                        'start_number': _import_bib(row.start_number),
                        'refund': 2 if getattr(row, 'refund', False) else 0,
                        'products': getattr(row, 'products', '') or '',
                        'is_elite': int(_import_is_elite(row.start_number) or getattr(row, 'elite', False)),
                        'is_pacer': int(_import_is_pacer(row.start_number)),
                    },
                )
                new_id = cur.lastrowid
                present_ids.add(new_id)
                cur.execute("SELECT client_id, event_id FROM leads WHERE id = %s", (new_id,))
                new_row = cur.fetchone()
                if new_row:
                    recompute_duplicate_flag(client_id=new_row['client_id'], event_id=new_row['event_id'])
                created += 1

        event_pairs, protected_names = _leads_to_delete_context(rows, failed_rows, scope)
        to_delete = _find_leads_to_delete(cur, event_pairs, present_ids, protected_names)
        if to_delete:
            ids = [lead['id'] for lead in to_delete]
            ph = ','.join(['%s'] * len(ids))
            cur.execute(f"SELECT * FROM leads WHERE id IN ({ph})", ids)
            for snap in cur.fetchall():
                cur.execute(
                    "INSERT INTO dq_actions (action, finding_key, details, done_by) VALUES (%s, %s, %s, %s)",
                    ("delete_lead", f"lead:{snap['id']}", json.dumps(snap, default=str, ensure_ascii=False), user or ""),
                )
            cur.execute(f"DELETE FROM leads WHERE id IN ({ph})", ids)
            deleted = len(to_delete)
        # возврат/снятие возврата меняет основную заявку человека — пересчёт по затронутым
        recompute_duplicates(cur, touched_clients)

        conn.commit()
        cur.close()
        invalidate_start_list_cache()
        return {"updated": updated, "created": created, "deleted": deleted, "errors": errors,
                "relinked": len(relinked_orders), "relinked_orders": relinked_orders}
    except Exception as e:
        logger.error(f"bulk_import_leads error: {e}")
        try:
            conn.rollback()
        except Exception:
            pass
        return {"updated": updated, "created": created, "deleted": 0, "errors": [str(e)],
                "relinked": len(relinked_orders), "relinked_orders": relinked_orders}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def preview_leads_import_matches(rows: list, failed_rows: list = None, scope: tuple = None) -> dict:
    """Только чтение — для каждой row возвращает matched_count (0 = будет
    создана новая заявка при bulk_import_leads), используется для превью
    перед подтверждением импорта в admin UI. Плюс to_delete — заявки,
    которых нет в файле и которые bulk_import_leads() удалит (см. её
    докстринг и _find_leads_to_delete()) — та же реконсиляция, что и apply,
    только read-only, чтобы организатор видел удаления ДО подтверждения."""
    conn = get_pooled_connection()
    if not conn:
        return {
            "rows": [
                {"row_number": r.row_number, "surname": r.surname, "name": r.name,
                 "birthday": r.birthday, "event_name": r.event_name, "event_distance": r.event_distance,
                 "matched_count": 0, "will": "unknown"}
                for r in rows
            ],
            "to_delete": [],
        }
    try:
        cur = conn.cursor(dictionary=True, buffered=True)
        out = []
        present_ids: set = set()
        for row in rows:
            matches = _find_lead_matches(cur, row)
            present_ids.update(m['id'] for m in matches)
            cnt = len(matches)
            out.append({
                "row_number": row.row_number, "surname": row.surname, "name": row.name,
                "birthday": row.birthday, "event_name": row.event_name, "event_distance": row.event_distance,
                "matched_count": cnt, "will": "update" if cnt >= 1 else "create",
            })

        event_pairs, protected_names = _leads_to_delete_context(rows, failed_rows, scope)
        to_delete = _find_leads_to_delete(cur, event_pairs, present_ids, protected_names)

        cur.close()
        return {"rows": out, "to_delete": to_delete}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def create_connection():
    """УСТАРЕВШАЯ функция — используйте get_pooled_connection()."""
    logger.warning("⚠️ create_connection() устаревшая, используйте get_pooled_connection()")
    return get_pooled_connection()


def list_db_events() -> List[Dict[str, Any]]:
    """Список событий из таблицы events (числовой id + человекочитаемые
    поля) — для выбора конкретного event_id в админке (напр. вкладка «Фото
    участников»), где нужен именно ID, а не event_name/event_distance
    строки, как в age_group_configs."""
    conn = get_pooled_connection()
    if not conn:
        return []
    try:
        cur = conn.cursor(dictionary=True, buffered=True)
        cur.execute(
            "SELECT id, event_name, event_distance, event_year FROM events "
            "ORDER BY event_year DESC, event_name, event_distance"
        )
        rows = cur.fetchall()
        cur.close()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error(f"list_db_events error: {e}")
        return []
    finally:
        try:
            conn.close()
        except Exception:
            pass


def list_participant_photos(event_id: int) -> List[Dict[str, Any]]:
    conn = get_pooled_connection()
    if not conn:
        return []
    try:
        cur = conn.cursor(dictionary=True, buffered=True)
        cur.execute(
            "SELECT * FROM participant_photos WHERE event_id = %s ORDER BY start_number",
            (event_id,),
        )
        rows = cur.fetchall()
        cur.close()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error(f"list_participant_photos error: {e}")
        return []
    finally:
        try:
            conn.close()
        except Exception:
            pass


def upsert_participant_photo(event_id: int, start_number: int, photo_url: str) -> Optional[Dict[str, Any]]:
    """INSERT ... ON DUPLICATE KEY UPDATE — форма в /admin всегда просто
    "сохраняет", не важно, новая это запись или правка существующей."""
    conn = get_pooled_connection()
    if not conn:
        return None
    try:
        cur = conn.cursor(dictionary=True, buffered=True)
        cur.execute(
            "INSERT INTO participant_photos (event_id, start_number, photo_url) "
            "VALUES (%s, %s, %s) "
            "ON DUPLICATE KEY UPDATE photo_url = VALUES(photo_url)",
            (event_id, start_number, photo_url),
        )
        conn.commit()
        cur.execute(
            "SELECT * FROM participant_photos WHERE event_id = %s AND start_number = %s",
            (event_id, start_number),
        )
        row = cur.fetchone()
        cur.close()
        return dict(row) if row else None
    except Exception as e:
        logger.error(f"upsert_participant_photo error: {e}")
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def delete_participant_photo(photo_id: int) -> bool:
    conn = get_pooled_connection()
    if not conn:
        return False
    try:
        cur = conn.cursor(buffered=True)
        cur.execute("DELETE FROM participant_photos WHERE id = %s", (photo_id,))
        conn.commit()
        deleted = cur.rowcount > 0
        cur.close()
        return deleted
    except Exception as e:
        logger.error(f"delete_participant_photo error: {e}")
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass
