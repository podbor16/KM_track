#!/usr/bin/env python3
"""
🏃 KRASMARAFON RACE LOADER v3.4 - COPERNICO INTEGRATION (fixed)
Загружает и обновляет результаты забега из системы хронометража Copernico.
"""

import sys

# UTF-8 вывод в консоль на Windows — должен быть ДО любых других импортов
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
if hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')

import json
import time
import logging
import argparse
import re
import urllib.request
import urllib.parse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import date, datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from typing import Dict, List, Optional, Tuple, Any, Union
import os

try:
    import yaml
    _YAML_AVAILABLE = True
except ImportError:
    _YAML_AVAILABLE = False

# Добавляем src в PATH
project_root = Path(__file__).parent
sys.path.insert(0, str(project_root))

# Загружаем конфиг из .env
try:
    from dotenv import load_dotenv
    load_dotenv(project_root / ".env")
except ImportError:
    print("❌ Установите: pip install python-dotenv")
    sys.exit(1)

from src.analytics.db_connection_optimized import create_connection, calculate_age_group
from src.common.names import normalize_person_name
from src.analytics.elite import distance_label, is_elite, is_pacer, main_ranges
from src.common.categories import canonical_category, is_snow7_event, sex_standing_label

# === КОНСТАНТЫ ===
RACE_DATA_FILE = Path(os.getenv("RACE_DATA_FILE", "data/race_data.json"))   # тот же файл, что settings.RACE_DATA_FILE
LOG_DIR = Path(os.getenv("LOG_DIR", "logs"))
UPDATE_INTERVAL = int(os.getenv("CONTINUOUS_UPDATE_INTERVAL", "5"))
# Забег Икс 27.09.2026: успешный ответ Copernico — 0.3–0.6с, но ~половина запросов
# виснет на проблемном IP; короткий read-timeout + 3 попытки = быстрее к рабочему IP
API_READ_TIMEOUT = int(os.getenv("COPERNICO_READ_TIMEOUT", "8"))
API_ATTEMPTS = int(os.getenv("COPERNICO_ATTEMPTS", "3"))
BATCH_SIZE = 1000

# Синтетические start_number для участников без числового dorsal (напр. "Зам" —
# замыкающий, судья/сопровождающий в хвосте забега): максимальный реальный номер
# + этот сдвиг, дальше +1 на каждого следующего. Гарантированно не пересекается
# с реальными бибами (те в этих забегах не превышают пары тысяч).
SWEEPER_NUMBER_OFFSET = 1000

LOG_DIR.mkdir(exist_ok=True)


# === КОНФИГ СОБЫТИЙ ===
def _load_event_config(config_path: str, distance: str) -> Dict[str, Any]:
    """Загружает конфиг дистанции из YAML-файла события.

    Args:
        config_path: путь к YAML (напр. config/events/night_run.yaml)
        distance: строка дистанции (напр. "5 км")

    Returns:
        dict дистанции с полями: db_event_id, copernico, gpx_file, и т.д.
    """
    if not _YAML_AVAILABLE:
        raise ImportError("PyYAML не установлен. Выполните: pip install pyyaml")

    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"Конфиг не найден: {config_path}")

    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    distances = cfg.get("distances") or []
    for dist_cfg in distances:
        if dist_cfg.get("distance") == distance:
            # Добавляем поля верхнего уровня для удобства
            dist_cfg["event_name"] = cfg.get("name")
            dist_cfg["event_display_name"] = cfg.get("display_name") or cfg.get("name")
            dist_cfg["event_code"] = cfg.get("code")
            dist_cfg["event_year"] = cfg.get("year")
            return dist_cfg

    available = [d.get("distance") for d in distances]
    raise ValueError(
        f"Дистанция '{distance}' не найдена в {config_path}. "
        f"Доступные: {available}"
    )


# === АВТООСТАНОВКА ПОСЛЕ ГОНКИ ===
# Непрерывный режим без остановки крутился неделями после старта (Жара 21.1: 21.08–24.09.2026,
# перезапуск каждые ~3 мин, каждый запуск — свой пул соединений с БД). Решение пользователя
# 2026-10-03: через 5 дней после даты старта загрузчик выключается сам (выход 0;
# km_race_loader@.service — Restart=on-failure, штатный выход не перезапускается).
LOADER_STOP_AFTER_DAYS = 5


def loader_should_stop(event_date, today: date) -> bool:
    """True, если с даты старта прошло больше LOADER_STOP_AFTER_DAYS дней. Нет даты — False."""
    if not event_date:
        return False
    try:
        d = event_date if isinstance(event_date, date) else datetime.strptime(str(event_date)[:10], "%Y-%m-%d").date()
    except ValueError:
        return False
    return today > d + timedelta(days=LOADER_STOP_AFTER_DAYS)


def _today_krasnoyarsk() -> date:
    return datetime.now(ZoneInfo("Asia/Krasnoyarsk")).date()


# === МАРШРУТИЗАЦИЯ ===
def _setup_db_route(db_host: str, gateway: str) -> bool:
    """Добавляет Windows-маршрут для сервера БД в обход VPN."""
    import subprocess
    import ctypes
    if not ctypes.windll.shell32.IsUserAnAdmin():
        print("WARN: Нет прав администратора - маршрут не добавлен. Запустите от имени администратора.")
        return False
    result = subprocess.run(
        ["route", "add", db_host, "mask", "255.255.255.255", gateway],
        capture_output=True, text=True
    )
    if result.returncode == 0:
        print(f"INFO: Маршрут добавлен: {db_host} -> {gateway}")
        return True
    else:
        print(f"WARN: Не удалось добавить маршрут {db_host}: {result.stderr.strip()}")
        return False


def _cleanup_db_route(db_host: str) -> None:
    """Удаляет маршрут для сервера БД."""
    import subprocess
    subprocess.run(["route", "delete", db_host], capture_output=True)
    print(f"INFO: Маршрут удален: {db_host}")


# === ЛОГИРОВАНИЕ ===
def setup_logging(event_id: int) -> logging.LoggerAdapter:
    """Подготовить логирование в файл и консоль"""
    log_file = LOG_DIR / f"race_loader_{event_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"

    logger = logging.getLogger("RaceLoader")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    formatter = logging.Formatter(
        '%(asctime)s [%(levelname)-8s] %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )

    # File handler
    fh = logging.FileHandler(log_file, encoding='utf-8')
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(formatter)
    logger.addHandler(fh)

    # Console handler (encoding='utf-8' чтобы кириллика не ломалась на Windows)
    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch.setFormatter(formatter)
    logger.addHandler(ch)

    return logging.LoggerAdapter(logger, {'event_id': event_id})


# === КОНВЕРТЕРЫ ===
def milliseconds_to_time(ms: Optional[int]) -> Optional[str]:
    """Конвертировать миллисекунды в HH:MM:SS с ведущими нулями"""
    if ms is None:
        return None
    if ms == 0:
        return '00:00:00'
    try:
        total_seconds = ms // 1000
        hours = total_seconds // 3600
        minutes = (total_seconds % 3600) // 60
        seconds = total_seconds % 60
        return f'{int(hours):02d}:{int(minutes):02d}:{int(seconds):02d}'
    except (TypeError, ValueError):
        return None


def convert_pace_format(pace_str: Optional[str]) -> Optional[str]:
    """Конвертировать темп из формата JSON (м'сс"/км) в ЧЧ:ММ:СС, где ЧЧ всегда 00"""
    if not pace_str or str(pace_str).lower() == 'null':
        return None
    try:
        match = re.search(r"(\d{1,2})'(\d{2})", str(pace_str))
        if match:
            minutes = int(match.group(1))
            seconds = int(match.group(2))
            return f"00:{minutes:02d}:{seconds:02d}"
    except (ValueError, AttributeError):
        pass
    return None


def compute_pace(seconds_km: float) -> Optional[str]:
    """Конвертирует секунды на километр в строку 'ЧЧ:ММ:СС' для MySQL TIME.
    Минуты переносятся в часы (>= 60 мин/км — редкий, но реальный случай на
    коротких детских дистанциях) — иначе "00:75:18" ловит MySQL strict mode
    как invalid time value и валит executemany() ЦЕЛИКОМ, а не только эту
    строку (найдено 2026-08-22 на Детском забеге, коммит после этого)."""
    if seconds_km is None or seconds_km <= 0:
        return None
    total = int(seconds_km)
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def convert_status(status: Optional[str]) -> str:
    """Конвертировать статус из JSON в БД формат"""
    if not status:
        return 'Not started'

    status_map = {
        'notstarted': 'Not started',
        'running': 'Running',
        'finished': 'Finished',
        'dnf': 'DNF',
        'retired': 'DNF',      # реальное значение Copernico для сошедших с дистанции
                                # (не 'dnf' — найдено на живых данных Жары 21.1км
                                # 2026-08-23, 15 участников тихо попадали в "Not started")
        'dsq': 'DSQ',
        'disqualified': 'DSQ',
        'withdrawn': 'Withdrawn'
    }
    return status_map.get(status.lower(), 'Not started')


def convert_gender(gender: Optional[str]) -> str:
    """Конвертировать пол из JSON"""
    if not gender:
        return 'Unknown'
    elif gender == 'male' or gender == 'Male':
        return "Мужчина"
    else:
        return "Женщина"


_BIRTHDATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def is_valid_dorsal(dorsal) -> bool:
    """True, если dorsal — реальный числовой номер. Copernico иногда присылает
    нечисловые значения (напр. 'Зам' — замыкающий без назначенного номера);
    такой участник не исключается, но в БД сохраняется под start_number=0
    (см. использование в init_mode: stored_number)."""
    if not dorsal:
        return False
    try:
        return int(dorsal) > 0
    except (TypeError, ValueError):
        return False


def normalize_birthdate(bd: Optional[str]) -> str:
    """Валидирует дату рождения из Copernico. Невалидные значения (пусто,
    '0000-00-00' и т.п.) заменяются на заглушку — иначе MySQL в strict mode
    отклоняет всю строку целиком, а executemany() роняет из-за неё весь батч."""
    if not bd or not _BIRTHDATE_RE.match(str(bd)) or str(bd).startswith('0000'):
        return '1900-01-01'
    return bd


def normalize_time(t: Optional[str]) -> Optional[str]:
    """Приводит строку времени HH:MM:SS к формату с ведущими нулями (02:05:36)"""
    if t is None:
        return None
    if isinstance(t, str):
        parts = t.split(':')
        if len(parts) == 3:
            try:
                return f"{int(parts[0]):02d}:{int(parts[1]):02d}:{int(parts[2]):02d}"
            except ValueError:
                pass
    return t


def _time_str_to_seconds(t) -> Optional[float]:
    """'HH:MM:SS' / timedelta / time → total seconds. None если невалидно или None.
    timedelta — кэш, загруженный из БД (mysql-connector отдаёт TIME так): раньше
    падало на .split(), лоадер Икса 2026 перезапускался по кругу с 27.09."""
    if t is None or t == '':
        return None
    if isinstance(t, timedelta):
        return t.total_seconds()
    if hasattr(t, 'hour') and hasattr(t, 'minute'):
        return t.hour * 3600 + t.minute * 60 + t.second
    parts = str(t).split(':')
    if len(parts) != 3:
        return None
    try:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    except (ValueError, TypeError):
        return None


def _seconds_to_pace(total_seconds: Optional[float], distance_km: Optional[float]) -> Optional[str]:
    """total_sec / dist_km → 'hh:mm:ss' темп для хранения в MySQL TIME —
    минуты переносятся в часы (см. compute_pace() выше, та же причина).
    None если данных нет."""
    if not total_seconds or not distance_km or distance_km <= 0:
        return None
    secs_per_km = int(total_seconds / distance_km)
    hours, rem = divmod(secs_per_km, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


# === КЛАСС ЗАГРУЗЧИКА ===
class RaceLoader:
    """Оптимизированный загрузчик результатов в двух режимах"""

    # Класс-дефолт: страхует объекты, созданные через __new__ в обход __init__
    # (см. tests/unit/test_bulk_upsert.py::make_loader) от AttributeError.
    broadcast_json_path: Optional[str] = None
    _snow7 = False

    def __init__(self, event_id: int, logger: logging.LoggerAdapter,
                 copernico_race_id: Optional[str] = None,
                 copernico_login: Optional[str] = None,
                 copernico_preset: Optional[str] = None,
                 copernico_event: Optional[Union[str, List[str]]] = None,
                 preset_cfg: Optional[Dict] = None,
                 broadcast_json_path: Optional[str] = None):
        self.event_id = event_id
        self.broadcast_json_path = broadcast_json_path
        self.logger = logger
        self.connection = None
        self.cursor = None
        self.existing_results: Dict[str, Dict] = {}
        self.existing_results_by_name: Dict[Tuple[str, str], Dict] = {}
        self._pd_refused_result_ids: set[int] = set()
        self._ambiguous_dorsals: set[str] = set()
        # Последние ФИ/ДР из ответа Copernico по номеру: (surname, name, birthdate). Перепривязка — только если
        # правку заметили МЕЖДУ двумя ответами Copernico. Сравнение со строкой БД/кэшем не годится: кэш
        # перезагружается из БД, а строки, исправленные в «Качестве данных», от Copernico отличаются.
        self._cp_fio: Dict[str, Tuple[str, str, str]] = {}
        self.inserted_count = 0
        self.updated_results_count = 0
        self.updated_segments_count = 0
        self.update_cycles = 0

        # Данные о событии (дистанция, массив дистанций КТ)
        self.event_distance_km: Optional[float] = None
        self.elite_ranges: list = []          # «Элита»: основные диапазоны номеров (src/analytics/elite.py)
        self.checkpoint_distances: Optional[List[float]] = None

        # Параметры Copernico API
        self.copernico_race_id = copernico_race_id
        self.copernico_login = copernico_login
        self.copernico_preset = copernico_preset
        self.copernico_event = copernico_event
        self.gun_time_utc: Optional[str] = None
        # True, если последний fetch_from_copernico() словил HTTP 429 хотя бы
        # на одном под-событии — continuous_mode() увеличивает backoff сильнее
        # обычного (не просто "нет данных", а явный rate-limit).
        self.rate_limited = False

        # Preset-конфиг: описание полей Copernico для этой дистанции
        self._preset_cfg: Dict = preset_cfg or {}

        # КТ-маппинг: список из 7 элементов — имя поля Copernico для kt1..kt7 (None если нет)
        # Заполняется один раз из preset_cfg при первом обновлении
        self._kt_fields: Optional[List[Optional[str]]] = None

        # Performance stats
        self._cycle_times: list = []
        self._kt_reads_per_cycle: list = []  # [(timestamp, count), ...]
        self._last_stats_log: float = time.time()

    def _result_category(self, runner: dict, sex: str) -> str:
        if self._snow7:
            return sex_standing_label(sex) or ''
        return canonical_category(runner.get('category') or '') or 'Unknown'

    def connect(self) -> bool:
        """Подключиться к БД и получить данные о событии"""
        self.logger.info("🔌 Подключение к БД...")

        try:
            self.connection = create_connection()
            self.cursor = self.connection.cursor(dictionary=True)

            # Проверить событие
            self.cursor.execute(
                "SELECT id, event_name, event_distance, checkpoint_distances FROM events WHERE id = %s",
                (self.event_id,)
            )
            event = self.cursor.fetchone()
            if not event:
                self.logger.error(f"❌ События ID {self.event_id} не найдено в БД")
                return False

            self._snow7 = is_snow7_event(event.get('event_name'))

            # Преобразуем дистанцию в число
            self.event_distance_km = float(event['event_distance']) if event['event_distance'] else None
            if self.event_distance_km is None or self.event_distance_km <= 0:
                self.logger.error(f"❌ Некорректная дистанция для события {self.event_id}")
                return False

            # Разбираем JSON checkpoint_distances
            if event['checkpoint_distances']:
                try:
                    self.checkpoint_distances = json.loads(event['checkpoint_distances'])
                    if not isinstance(self.checkpoint_distances, list):
                        self.logger.error("❌ checkpoint_distances не является списком")
                        return False
                except json.JSONDecodeError:
                    self.logger.error("❌ Ошибка разбора checkpoint_distances")
                    return False
            else:
                self.checkpoint_distances = [0.0, self.event_distance_km]

            # «Элита» — основные диапазоны номеров дистанции (src/analytics/elite.py)
            self.elite_ranges = main_ranges(self.cursor, event["event_name"],
                                            distance_label(self.event_distance_km))
            self.logger.info(f"✅ Подключено. Событие: {event['event_name']} ({self.event_distance_km} км)")
            self.logger.info(f"📌 Контрольные точки: {self.checkpoint_distances}")
            return True

        except Exception as e:
            self.logger.error(f"❌ Ошибка подключения: {e}")
            return False

    def _fetch_one_copernico_event(self, event: str) -> Tuple[List[Dict], Optional[str]]:
        """Один HTTP-запрос к Copernico за одно под-событие (с одним
        быстрым повтором при сетевой ошибке — см. ниже). Возвращает
        (runners, gun_time) — при ошибке/429 пустой список и None. При 429
        выставляет self.rate_limited = True (без исключения — вызывающий
        код per-событийно изолирует сбои, см. fetch_from_copernico())."""
        encoded_preset = urllib.parse.quote(self.copernico_preset)
        encoded_event = urllib.parse.quote(event)
        url = f"https://public-api.copernico.cloud/api/races/{self.copernico_race_id}/preset/{self.copernico_login}:::{encoded_preset}/{encoded_event}"
        import requests as _req

        # До 2 попыток подряд (без паузы) — диагностировано 2026-08-21/22:
        # public-api.copernico.cloud резолвится в 3 IP, и на один из них
        # (проблемный) регулярно попадает и requests, и обычный curl —
        # ~30% запросов вживую 22.08 во время старта Жары 5км. DNS
        # резолвится заново на каждый вызов requests.get(), поэтому
        # немедленный повтор той же попытки часто сразу попадает на
        # рабочий IP, а не ждёт следующего планового цикла (5-30с).
        for attempt in range(API_ATTEMPTS):
            suffix = " (повтор)" if attempt else ""
            self.logger.info(f"📡 Запрос к Copernico API: {url}{suffix}")
            try:
                # Read-timeout короткий (не 150с, как раньше) — тот же
                # проблемный IP открывает соединение, но не отвечает вовсе;
                # короткий таймаут даёт быстрее перейти к повтору/следующему
                # циклу вместо многоминутного ожидания мёртвого соединения.
                response = _req.get(url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=(5, API_READ_TIMEOUT))
                if response.status_code == 429:
                    retry_after = response.headers.get('Retry-After')
                    self.logger.warning(
                        f"⚠️ Copernico 429 Too Many Requests (event={event}"
                        f"{f', Retry-After={retry_after}s' if retry_after else ''})"
                    )
                    self.rate_limited = True
                    return [], None
                response.raise_for_status()
                data = response.json()
                self.logger.debug(f"Ответ API: тип={type(data).__name__}, размер={len(data) if isinstance(data, (list, dict)) else '?'}")
                if isinstance(data, dict) and 'data' in data:
                    runners = data['data']
                    gun_time = data.get('gunTime')
                    # Fallback: gunTime может быть per-runner полем
                    if not gun_time and runners:
                        gun_time = runners[0].get('gunTime')
                elif isinstance(data, list):
                    runners = data
                    gun_time = runners[0].get('gunTime') if runners else None
                else:
                    self.logger.error(f"❌ Неожиданный формат ответа для event={event}: {type(data)}")
                    return [], None
                self.logger.info(f"✅ Получено {len(runners)} участников из API (event={event})")
                return runners, gun_time
            except Exception as e:
                self.logger.error(f"❌ Ошибка при запросе к API (event={event}, попытка {attempt + 1}/{API_ATTEMPTS}): {e}")
                continue
        return [], None

    def fetch_from_copernico(self) -> List[Dict]:
        """Получить данные из Copernico API. copernico_event может быть
        строкой (один event) или списком строк (несколько event —
        сливаются в один плоский список участников, напр. несколько
        возрастных групп одной дистанции). При списке события опрашиваются
        ПАРАЛЛЕЛЬНО (ThreadPoolExecutor) — иначе для Детского забега (6
        событий) один цикл занимал бы 6-12+ секунд вместо 1-2.
        gun_time_utc обновляется ТОЛЬКО при одном event — при списке
        событий у каждого своё время старта, общее поле на event_id
        писать нечем (не искажаем реальность одним случайным значением)."""
        self.rate_limited = False
        if not all([self.copernico_race_id, self.copernico_login, self.copernico_preset, self.copernico_event]):
            self.logger.error("❌ Не заданы все параметры Copernico API")
            return []

        events = self.copernico_event if isinstance(self.copernico_event, list) else [self.copernico_event]
        all_runners: List[Dict] = []

        if len(events) == 1:
            runners, gun_time = self._fetch_one_copernico_event(events[0])
            if gun_time:
                self.gun_time_utc = gun_time
            all_runners.extend(runners)
        else:
            with ThreadPoolExecutor(max_workers=len(events)) as executor:
                for runners, _gun_time in executor.map(self._fetch_one_copernico_event, events):
                    all_runners.extend(runners)

        return all_runners

    def load_race_data(self) -> List[Dict]:
        """Получить данные (из API или из файла) и обновить JSON."""
        # Если указаны параметры Copernico, пытаемся получить из API
        if self.copernico_race_id and self.copernico_login and self.copernico_preset and self.copernico_event:
            try:
                runners = self.fetch_from_copernico()
                # Если запрос выполнился (даже пустой список) – используем результат
                if runners is not None:
                    # Сохраняем в файл для истории
                    try:
                        with open(RACE_DATA_FILE, 'w', encoding='utf-8') as f:
                            json.dump({"data": runners, "last_updated": datetime.now().isoformat()}, f,
                                      ensure_ascii=False, indent=2)
                        self.logger.info(f"💾 Данные сохранены в {RACE_DATA_FILE}")
                    except Exception as e:
                        self.logger.error(f"❌ Ошибка сохранения JSON: {e}")
                    if self.gun_time_utc and self.cursor:
                        try:
                            self.cursor.execute(
                                "UPDATE events SET gun_time_utc = %s WHERE id = %s",
                                (self.gun_time_utc, self.event_id)
                            )
                            self.connection.commit()
                            self.logger.info(f"🕐 gun_time_utc сохранён: {self.gun_time_utc}")
                        except Exception as e:
                            self.logger.warning(f"⚠️ Не удалось сохранить gun_time_utc: {e}")
                    return runners
            except Exception as e:
                self.logger.warning(f"⚠️ Не удалось получить данные из API: {e}, пробуем читать из файла...")
        # Читаем из файла (резервный вариант)
        if not RACE_DATA_FILE.exists():
            self.logger.error(f"❌ Файл не найден: {RACE_DATA_FILE}")
            return []
        try:
            with open(RACE_DATA_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
            runners = data.get('data', [])
            if not self.update_cycles:
                self.logger.info(f"📂 Загружено {len(runners)} участников из race_data.json")
            return runners
        except Exception as e:
            self.logger.error(f"❌ Ошибка JSON: {e}")
            return []

    def load_existing_results(self) -> None:
        """Загрузить существующие результаты в кэш с нормализацией времен"""
        if self.cursor is None:
            self.logger.error("❌ Нет курсора БД")
            return

        self.logger.info(f"⏳ Загрузка существующих результатов в кэш...")
        try:
            self.cursor.execute(
                """SELECT id, start_number, surname, name, birthday, sex, category,
                        race_status, time_gun_start, time_clear_start, time_gun_finish,
                        time_clear_finish, time_gun_finish_ms, time_clear_finish_ms,
                        rank_absolute, rank_sex, rank_category,
                        finish_pace_avg_gun, finish_pace_avg_clean,
                        time_clear_kt1, time_clear_kt2, time_clear_kt3,
                        time_clear_kt4, time_clear_kt5, time_clear_kt6, time_clear_kt7,
                        pace_avg_kt1, pace_avg_kt2, pace_avg_kt3, pace_avg_kt4, pace_avg_kt5,
                        pace_avg_kt6, pace_avg_kt7
                FROM results WHERE event_id = %s""",
                (self.event_id,)
            )
            rows = [dict(row) for row in self.cursor.fetchall()]
            self._pd_refused_result_ids = set()
            if self._snow7:
                self.cursor.execute(
                    """SELECT r.id FROM results r WHERE r.event_id = %s AND EXISTS (
                           SELECT 1 FROM leads pl WHERE pl.event_id = r.event_id
                             AND pl.pd_refused = 1
                             AND (pl.start_number = r.start_number OR
                                  (pl.client_id IS NOT NULL AND pl.client_id <> 0
                                   AND pl.client_id = r.client_id)))""",
                    (self.event_id,),
                )
                self._pd_refused_result_ids = {row['id'] for row in self.cursor.fetchall()}
            number_counts = Counter(str(row['start_number']) for row in rows if row.get('start_number') is not None)
            self._ambiguous_dorsals = {number for number, count in number_counts.items() if count > 1}
            self.existing_results = {}
            # Участники с синтетическим start_number (замыкающие и т.п. — см.
            # SWEEPER_NUMBER_OFFSET в init_mode) не имеют числового dorsal в
            # Copernico, поэтому в continuous_mode сопоставляются по имени.
            self.existing_results_by_name = {}
            for row_dict in rows:
                for field in ['time_gun_start', 'time_clear_start', 'time_gun_finish', 'time_clear_finish']:
                    row_dict[field] = normalize_time(row_dict.get(field))
                for kt in ['time_clear_kt1', 'time_clear_kt2', 'time_clear_kt3', 'time_clear_kt4', 'time_clear_kt5', 'time_clear_kt6', 'time_clear_kt7']:
                    if row_dict.get(kt) is not None:
                        row_dict[kt] = normalize_time(row_dict[kt])

                if row_dict.get('start_number') is not None:
                    dorsal = str(row_dict['start_number'])
                    self.existing_results[dorsal] = row_dict
                    if row_dict['start_number'] >= SWEEPER_NUMBER_OFFSET:
                        self.existing_results_by_name[(normalize_person_name(row_dict['surname']),
                                                       normalize_person_name(row_dict['name']))] = row_dict
                else:
                    self.logger.warning(f"⚠️ Пропущен участник {row_dict['surname']} {row_dict['name']} из-за отсутствия start_number")
            self.logger.info(f"✅ Кэш загружен: {len(self.existing_results)} результатов")
        except Exception as e:
            self.logger.error(f"❌ Ошибка кэша: {e}")

    def init_mode(self, runners: List[Dict]) -> bool:
        """РЕЖИМ INIT: Загрузить один раз всех участников с INSERT"""
        if self.cursor is None:
            self.logger.error("❌ Нет курсора БД")
            return False

        self.logger.info("\n" + "="*70)
        self.logger.info("🚀 РЕЖИМ ИНИЦИАЛИЗАЦИИ (--init)")
        self.logger.info("="*70)
        self.logger.info(f"Загрузка {len(runners)} участников в БД...")

        # Защита от дублей при повторном --init: в results нет UNIQUE(event_id,
        # start_number), поэтому INSERT IGNORE не спасает — не вставляем
        # участников, чей start_number уже есть в БД для этого события.
        self.cursor.execute(
            "SELECT start_number, surname, name FROM results WHERE event_id = %s", (self.event_id,)
        )
        existing_rows = self.cursor.fetchall()
        existing_numbers = {str(row['start_number']) for row in existing_rows}
        if existing_numbers:
            self.logger.info(f"ℹ️ Уже в БД: {len(existing_numbers)} участников — будут пропущены, добавятся только новые")

        # Участники без числового dorsal (замыкающие и т.п.) получают синтетический
        # start_number. Дедуп между запусками — по (surname, name): уже назначенные
        # ранее (start_number >= SWEEPER_NUMBER_OFFSET) переиспользуются, а не
        # плодятся заново при каждом повторном --init.
        numeric_dorsals = [int(r.get('dorsal')) for r in runners if is_valid_dorsal(r.get('dorsal'))]
        next_sweeper_number = (max(numeric_dorsals) if numeric_dorsals else 0) + SWEEPER_NUMBER_OFFSET
        assigned_sweepers = {
            (normalize_person_name(row['surname']), normalize_person_name(row['name'])): row['start_number']
            for row in existing_rows
            if row['start_number'] and row['start_number'] >= SWEEPER_NUMBER_OFFSET
        }
        if assigned_sweepers:
            next_sweeper_number = max(next_sweeper_number, max(assigned_sweepers.values()) + 1)

        # "Осиротевшие" номера: реальный (не синтетический) start_number в БД,
        # которого нет в текущей выгрузке Copernico — обычно бибы переназначили
        # (человек уже есть под новым номером) либо участника сняли. Не удаляем
        # автоматически — только подсвечиваем в отдельной метке лога, чтобы
        # /admin показал это во всплывающем окне и решение принял человек.
        current_numeric = {str(d) for d in numeric_dorsals}
        orphaned = [
            row for row in existing_rows
            if row['start_number'] is not None
            and row['start_number'] < SWEEPER_NUMBER_OFFSET
            and str(row['start_number']) not in current_numeric
        ]
        if orphaned:
            self.logger.warning(f"⚠️ ОСИРОТЕВШИЕ_НОМЕРА: {len(orphaned)}")
            for row in orphaned:
                self.logger.warning(f"   ОСИРОТЕВШИЙ: №{row['start_number']} {row['surname']} {row['name']}")

        batch = []
        start_time = time.time()

        try:
            for idx, runner in enumerate(runners, 1):
                dorsal = runner.get('dorsal')
                surname = normalize_person_name(runner.get('surname') or '')
                name = normalize_person_name(runner.get('name') or '')
                birthdate = normalize_birthdate(runner.get('birthdate'))

                if not dorsal or not surname or not name:
                    continue

                if is_valid_dorsal(dorsal):
                    stored_number = str(dorsal)
                    if stored_number in existing_numbers:
                        continue
                else:
                    key = (surname, name)
                    if key in assigned_sweepers:
                        continue
                    stored_number = str(next_sweeper_number)
                    assigned_sweepers[key] = next_sweeper_number
                    next_sweeper_number += 1

                sex = convert_gender(runner.get('gender'))
                batch.append((
                    self.event_id,
                    stored_number,
                    surname,
                    name,
                    birthdate,
                    sex,
                    self._result_category(runner, sex),
                    'Not started',
                    int(is_elite(dorsal, self.elite_ranges, surname)),
                    int(is_pacer(dorsal)),
                ))

                if len(batch) >= BATCH_SIZE:
                    count = self._bulk_insert(batch)
                    self.inserted_count += count
                    batch = []

                    elapsed = time.time() - start_time
                    self.logger.info(f"   ⏱️ {idx}/{len(runners)} участников ({elapsed:.1f}с)")

            # Финальный флаш остатка батча. Нельзя полагаться на "idx == len(runners)"
            # внутри цикла — если последние записи в API невалидны (пропускаются через
            # continue), эта проверка никогда не выполнится и хвост батча потеряется.
            if batch:
                count = self._bulk_insert(batch)
                self.inserted_count += count
                batch = []

            elapsed = time.time() - start_time
            self.logger.info(f"\n✅ INIT завершена")
            self.logger.info(f"   Вставлено: {self.inserted_count} участников")
            self.logger.info(f"   Время: {elapsed:.1f}с ({elapsed/len(runners):.3f}с/участник)")
            self.logger.info("="*70 + "\n")

            if self.connection:
                self.connection.commit()

            self._recalculate_ranks()
            self._recalculate_segment_ranks()
            return True

        except Exception as e:
            self.logger.error(f"❌ Ошибка INIT: {e}")
            if self.connection:
                self.connection.rollback()
            return False

    def continuous_mode(self, runners: List[Dict], interval: int, reset_cache_interval: int = 15,
                        event_date=None) -> None:
        """РЕЖИМ CONTINUOUS: Постоянное обновление до Ctrl+C"""
        self.logger.info("\n" + "="*70)
        self.logger.info("🔄 РЕЖИМ НЕПРЕРЫВНОГО ОБНОВЛЕНИЯ (CONTINUOUS)")
        self.logger.info(f"Интервал: {interval} сек")
        self.logger.info(f"Перезагрузка кэша: каждые {reset_cache_interval} сек")
        self.logger.info(f"Стоп: Нажмите Ctrl+C в терминале")
        self.logger.info("="*70 + "\n")

        last_cache_reload = time.time()
        # Таймауты к Copernico бывают регулярно (задокументировано ещё на
        # "Весне" 2026-05-17, docs/reports/2026-05-17-vesna-race-day-report.md,
        # п.3) — уточнённая причина найдена 2026-08-21: DNS
        # public-api.copernico.cloud резолвится в несколько IP, и
        # requests/urllib3 иногда первым пробует проблемный адрес, на
        # котором соединение открывается, но ответа не приходит вовсе (см.
        # короткий read-timeout в _fetch_one_copernico_event()). Повтор
        # почти сразу обычно попадает уже на другой IP (DNS резолвится
        # заново на каждый вызов) — растущий backoff с потолком в 30с не
        # даёт долбить впустую при пары неудачных попыток подряд.
        consecutive_failures = 0

        try:
            while True:
                if loader_should_stop(event_date, _today_krasnoyarsk()):
                    self.logger.info(f"🏁 Прошло больше {LOADER_STOP_AFTER_DAYS} дней после старта ({event_date}) — "
                                     f"загрузчик остановлен")
                    return
                self.update_cycles += 1
                cycle_start = time.time()

                if time.time() - last_cache_reload > reset_cache_interval:
                    self.logger.debug("🔄 Перезагрузка кэша из БД...")
                    self.load_existing_results()
                    last_cache_reload = time.time()

                t_fetch = time.time()
                runners = self.load_race_data()
                fetch_t = time.time() - t_fetch
                rate_limited_this_cycle = self.rate_limited

                if not runners:
                    consecutive_failures += 1
                    if rate_limited_this_cycle:
                        # Copernico явно просит притормозить (HTTP 429) —
                        # пауза заметно больше обычного backoff на "нет
                        # данных", чтобы не долбить API ещё быстрее вглубь
                        # того же окна лимита.
                        backoff = max(interval * 4, 20)
                        self.logger.warning(f"⚠️ Copernico rate-limit (429), пауза {backoff}с...")
                    else:
                        backoff = min(interval + 10 * consecutive_failures, 30)
                        self.logger.warning(
                            f"⚠️ Ошибка получения данных (подряд: {consecutive_failures}), "
                            f"повтор через {backoff}с..."
                        )
                    time.sleep(backoff)
                    continue
                consecutive_failures = 0

                t_calc = time.time()
                updated_r, updated_s, kt_reads = self._update_existing(runners)
                calc_t = time.time() - t_calc

                t_rank = time.time()
                if updated_r > 0:
                    self._recalculate_ranks()
                if updated_s > 0:
                    self._recalculate_segment_ranks()
                if self.broadcast_json_path and (updated_r > 0 or updated_s > 0):
                    self._maybe_write_broadcast_json()
                rank_t = time.time() - t_rank

                cycle_time = time.time() - cycle_start
                if updated_r > 0:
                    self.logger.info(
                        f"Цикл #{self.update_cycles}: "
                        f"fetch={fetch_t:.2f}s calc={calc_t:.2f}s ranks={rank_t:.2f}s "
                        f"total={cycle_time:.2f}s | updated={updated_r}r/{updated_s}s kt_reads={kt_reads}"
                    )
                else:
                    self.logger.debug(
                        f"Цикл #{self.update_cycles}: "
                        f"fetch={fetch_t:.2f}s calc={calc_t:.2f}s ranks={rank_t:.2f}s "
                        f"total={cycle_time:.2f}s | 0 изменений"
                    )

                # Performance stats: накапливаем для анализа
                self._cycle_times.append(cycle_time)
                self._kt_reads_per_cycle.append((time.time(), kt_reads))

                now_ts = time.time()
                if now_ts - self._last_stats_log >= 60:
                    recent_kt = sum(c for t, c in self._kt_reads_per_cycle if now_ts - t <= 10)
                    n = len(self._cycle_times)
                    avg_t = sum(self._cycle_times) / n
                    min_t = min(self._cycle_times)
                    max_t = max(self._cycle_times)
                    self.logger.info(
                        f"PERF [{n} циклов]: "
                        f"цикл avg={avg_t:.2f}s min={min_t:.2f}s max={max_t:.2f}s | "
                        f"chip reads/10s={recent_kt}"
                    )
                    stats = {
                        "ts": datetime.now().isoformat(),
                        "event_id": self.event_id,
                        "cycles": n,
                        "cycle_avg_s": round(avg_t, 3),
                        "cycle_min_s": round(min_t, 3),
                        "cycle_max_s": round(max_t, 3),
                        "kt_reads_last_10s": recent_kt,
                    }
                    stats_path = LOG_DIR / f"perf_stats_{self.event_id}.json"
                    with open(stats_path, "w", encoding="utf-8") as _sf:
                        json.dump(stats, _sf, ensure_ascii=False, indent=2)
                    self._last_stats_log = now_ts

                if rate_limited_this_cycle:
                    # Частичный rate-limit — часть событий прошла успешно
                    # (runners не пуст), но раз Copernico уже вернул 429 хотя
                    # бы на одном под-событии, следующий цикл всё равно стоит
                    # притормозить сильнее обычного.
                    backoff = max(interval * 4, 20)
                    self.logger.warning(f"⚠️ Copernico rate-limit (429) на части событий, пауза {backoff}с...")
                    time.sleep(backoff)
                else:
                    sleep_time = max(0, interval - cycle_time)
                    if sleep_time > 0:
                        time.sleep(sleep_time)

        except KeyboardInterrupt:
            self.logger.info("\n⛔ Остановка (Ctrl+C)...")
            self.logger.info("\n" + "="*70)
            self.logger.info(f"📊 ФИНАЛЬНАЯ СТАТИСТИКА")
            self.logger.info(f"   Циклов: {self.update_cycles}")
            self.logger.info(f"   Всего обновлено results: {self.updated_results_count} записей")
            self.logger.info(f"   Всего обновлено segments: {self.updated_segments_count} записей")
            self.logger.info("="*70 + "\n")

    def get_event_date(self):
        """Дата старта из events (для запуска без конфига события)."""
        self.cursor.execute("SELECT event_date FROM events WHERE id = %s", (self.event_id,))
        row = self.cursor.fetchone()
        return row["event_date"] if row else None

    def write_waiting_placeholder(self, distance_label: str, event_date: Optional[str]) -> None:
        """Пишет плейсхолдер "ждём старта" в broadcast_json_path, ЕСЛИ
        файла там ещё нет — то есть ни одного реального цикла с
        изменениями ещё не было. Режиссёр трансляции по тому же
        публичному URL видит "всё настроено, ждём старта в HH:MM" вместо
        404/пустого ответа. Как только пойдут реальные данные,
        _maybe_write_broadcast_json() перезапишет файл — этот плейсхолдер
        больше не трогается (проверка "файла ещё нет" защищает от того,
        чтобы рестарт загрузчика ПОСЛЕ старта гонки затёр уже накопленные
        реальные данные плейсхолдером)."""
        if not self.broadcast_json_path:
            return
        path = Path(self.broadcast_json_path)
        if path.exists():
            return

        when = None
        if self.gun_time_utc:
            try:
                gt = datetime.fromisoformat(self.gun_time_utc.replace('Z', '+00:00'))
                local = gt.astimezone(timezone(timedelta(hours=7)))  # Красноярск, UTC+7
                when = local.strftime('%d.%m в %H:%M')
            except Exception:
                when = None
        if not when and event_date:
            try:
                when = datetime.strptime(event_date, '%Y-%m-%d').strftime('%d.%m')
            except Exception:
                when = event_date
        if not when:
            when = "скоро"

        message = f"Данные на {distance_label} появятся после старта события {when}"
        payload = {
            "status": "waiting",
            "message": message,
            "distance": distance_label,
            "gun_time_utc": self.gun_time_utc,
            "updated_at": datetime.now().isoformat(),
        }
        try:
            tmp = str(path) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp, str(path))
            self.logger.info(f"📢 Плейсхолдер записан: {message}")
        except Exception as e:
            self.logger.error(f"⚠️ Не удалось записать плейсхолдер broadcast JSON: {e}")

    def _maybe_write_broadcast_json(self) -> None:
        """Обновляет live-JSON топ-10 по отметкам для трансляции (см.
        src/krasmarafon/services/live_top10_export.py). Ошибка здесь не
        должна останавливать continuous_mode() — тот же принцип изоляции,
        что уже применён для единичных сбоев пересчёта (см. урок про
        avg_speed_kmh на Siberman)."""
        try:
            from src.krasmarafon.services.live_top10_export import generate_top10_json
            generate_top10_json(self.connection, self.event_id, self.broadcast_json_path)
        except Exception as e:
            self.logger.error(f"⚠️ Не удалось обновить broadcast JSON: {e}")

    def _build_kt_field_map_from_preset(self) -> List[Optional[str]]:
        """Построить список КТ-полей (kt1..kt7) из preset-конфига."""
        cp_fields = self._preset_cfg.get("checkpoint_fields") or {}
        result = [cp_fields.get(f"kt{i + 1}") for i in range(7)]
        mapped = [(i + 1, f) for i, f in enumerate(result) if f]
        self.logger.info(f"📋 КТ-маппинг из preset: {mapped}")
        return result

    def _update_existing(self, runners: List[Dict]) -> Tuple[int, int, int]:
        """Обновить все поля существующих записей И их сегменты"""
        if self.cursor is None:
            self.logger.error("❌ Нет курсора БД")
            return 0, 0

        results_batch = []
        segments_batch = []
        updated_dorsals = []
        relink_rows = []          # (result_id, dorsal): в протоколе исправлены ФИ/ДР — карточку перепроверить
        kt_reads_this_cycle = 0
        incoming_numbers = Counter(str(r.get('dorsal')) for r in runners if is_valid_dorsal(r.get('dorsal')))

        # Лениво строим маппинг КТ-полей при первом вызове
        if self._kt_fields is None:
            self._kt_fields = self._build_kt_field_map_from_preset()
        kt_f = self._kt_fields

        for runner in runners:
            raw_dorsal = runner.get('dorsal')
            surname = normalize_person_name(runner.get('surname') or '')
            name = normalize_person_name(runner.get('name') or '')

            if is_valid_dorsal(raw_dorsal):
                dorsal = str(raw_dorsal)
                existing = self.existing_results.get(dorsal)
            else:
                # Замыкающий и т.п. — числового dorsal нет, сопоставляем по имени
                # с синтетическим номером, назначенным в init_mode.
                dorsal = str(raw_dorsal)
                existing = self.existing_results_by_name.get((surname, name))

            # У отказавшегося от публикации ПД Copernico может удалить ФИ.
            # Обновляем его времена по номеру только при однозначном совпадении
            # существующей записи; внутренние ФИ/ДР/пол из БД сохраняем.
            missing_fio = not surname or not name
            anonymous_by_bib = (
                self._snow7 and missing_fio and is_valid_dorsal(raw_dorsal)
                and existing is not None
                and existing['id'] in getattr(self, '_pd_refused_result_ids', set())
                and dorsal not in getattr(self, '_ambiguous_dorsals', set())
                and incoming_numbers[dorsal] == 1
                and existing.get('surname') and existing.get('name')
            )
            if missing_fio and not anonymous_by_bib:
                self.logger.warning(f"⚠️ Пропущено обновление №{raw_dorsal}: пустые surname/name или неоднозначный номер")
                continue
            if anonymous_by_bib:
                surname, name = existing['surname'], existing['name']

            if existing is None:
                self.logger.warning(f"⚠️ Участник с номером {dorsal} не найден в кэше (возможно, нет start_number в БД)")
                continue

            result_id = existing['id']

            birthdate = str(existing.get('birthday') or '1900-01-01') if anonymous_by_bib else normalize_birthdate(runner.get('birthdate'))
            sex = existing.get('sex') if anonymous_by_bib else convert_gender(runner.get('gender'))
            # Категория из Copernico — в едином кратком виде («М 49» → «М49», src/common/categories.py)
            category = existing.get('category') if anonymous_by_bib else self._result_category(runner, sex)
            race_status = convert_status(runner.get('status'))

            # Времена — поля из preset-конфига
            TF = self._preset_cfg.get("time_fields", {})
            gun_start_field   = TF.get("gun_start",   "times.official_:::start:::")
            gun_finish_field  = TF.get("gun_finish",  "times.official_:::finish:::")
            chip_start_field  = TF.get("chip_start")
            chip_finish_field = TF.get("chip_finish")

            # Copernico отдаёт times.official_:::start::: только пока участник
            # "running" — у финишировавших это поле пропадает из ответа целиком
            # (подтверждено живым сравнением running/finished записей 2026-08-22).
            # Без фолбэка новый цикл после финиша затирал бы уже сохранённое
            # значение на None, и чистое время навсегда схлопывалось с официальным.
            official_start_ms = runner.get(gun_start_field)
            if official_start_ms is None and race_status == 'Not started':
                # В Copernico смещение старта пусто до забега. Для событий
                # с расписанием волн берём его из текущего сезонного пресета.
                wave_field = self._preset_cfg.get('wave_field')
                wave_offsets = self._preset_cfg.get('wave_start_offsets_s') or {}
                wave_value = runner.get(wave_field) if wave_field else None
                try:
                    wave_number = int(wave_value)
                except (TypeError, ValueError):
                    wave_number = None
                if wave_number is not None and str(wave_number) == str(wave_value).strip():
                    wave_offset_s = wave_offsets.get(wave_number)
                    if wave_offset_s is not None:
                        official_start_ms = int(wave_offset_s) * 1000
            if official_start_ms is None:
                _prev_start_s = _time_str_to_seconds(existing.get('time_gun_start'))
                if _prev_start_s is not None:
                    official_start_ms = int(_prev_start_s * 1000)
            time_gun_start = milliseconds_to_time(official_start_ms)
            time_clear_start = milliseconds_to_time(runner.get(chip_start_field) if chip_start_field else None)
            official_finish_ms = runner.get(gun_finish_field)
            time_gun_finish = milliseconds_to_time(official_finish_ms)

            # Чистое время = chip-время из Copernico, либо official_finish - wave_start_offset
            chip_finish_ms = runner.get(chip_finish_field) if chip_finish_field else None
            if chip_finish_ms:
                net_finish_ms = chip_finish_ms
            elif official_finish_ms and official_start_ms:
                net_finish_ms = official_finish_ms - official_start_ms
                if net_finish_ms <= 0:
                    net_finish_ms = official_finish_ms
            else:
                net_finish_ms = official_finish_ms
            time_clear_finish = milliseconds_to_time(net_finish_ms)

            # Темпы финиша — вычисляются из времён и дистанции
            finish_pace_avg_gun = _seconds_to_pace(
                _time_str_to_seconds(time_gun_finish), self.event_distance_km
            )
            finish_pace_avg_clean = _seconds_to_pace(
                _time_str_to_seconds(time_clear_finish), self.event_distance_km
            )

            # Времена КТ — поля Copernico из динамического маппинга
            time_clear_kt1 = milliseconds_to_time(runner.get(kt_f[0]) if kt_f[0] else None)
            time_clear_kt2 = milliseconds_to_time(runner.get(kt_f[1]) if kt_f[1] else None)
            time_clear_kt3 = milliseconds_to_time(runner.get(kt_f[2]) if kt_f[2] else None)
            time_clear_kt4 = milliseconds_to_time(runner.get(kt_f[3]) if kt_f[3] else None)
            time_clear_kt5 = milliseconds_to_time(runner.get(kt_f[4]) if kt_f[4] else None)
            time_clear_kt6 = milliseconds_to_time(runner.get(kt_f[5]) if kt_f[5] else None)
            time_clear_kt7 = milliseconds_to_time(runner.get(kt_f[6]) if kt_f[6] else None)

            # Темпы КТ — вычисляются из чистого времени и дистанции до КТ
            kt_clear_times = [time_clear_kt1, time_clear_kt2, time_clear_kt3, time_clear_kt4, time_clear_kt5, time_clear_kt6, time_clear_kt7]
            pace_avg_kts = []
            for i, kt_time in enumerate(kt_clear_times):
                cp_idx = i + 1
                dist = self.checkpoint_distances[cp_idx] if self.checkpoint_distances and cp_idx < len(self.checkpoint_distances) else None
                pace_avg_kts.append(_seconds_to_pace(_time_str_to_seconds(kt_time), dist))
            pace_avg_kt1, pace_avg_kt2, pace_avg_kt3, pace_avg_kt4, pace_avg_kt5, pace_avg_kt6, pace_avg_kt7 = pace_avg_kts

            # === Сравнение всех полей ===
            changed_fields = []
            if surname != existing.get('surname'):
                changed_fields.append(f'surname: "{existing.get("surname")}" → "{surname}"')
            if name != existing.get('name'):
                changed_fields.append(f'name: "{existing.get("name")}" → "{name}"')
            # ДР: заглушка из Copernico (поле пустое) не считается правкой — настоящую ДР в БД не трогаем сравнением
            birthday_changed = birthdate != '1900-01-01' and str(existing.get('birthday')) != birthdate
            if birthday_changed:
                changed_fields.append(f'birthday: {existing.get("birthday")} → {birthdate}')
            fio_changed = (surname != existing.get('surname') or name != existing.get('name') or birthday_changed)
            # Правка ФИ/ДР в протоколе: ответ Copernico отличается от ПРЕДЫДУЩЕГО ответа (в первом ответе
            # сравнивать не с чем — отличие от БД может быть решением сотрудника из «Качества данных»)
            prev_cp = self._cp_fio.get(dorsal)
            protocol_fio_changed = prev_cp is not None and (
                surname != prev_cp[0] or name != prev_cp[1]
                or (birthdate != '1900-01-01' and birthdate != prev_cp[2]))
            self._cp_fio[dorsal] = (surname, name, birthdate if birthdate != '1900-01-01'
                                    else (prev_cp[2] if prev_cp else birthdate))
            if self._snow7 and (category != existing.get('category') or sex != existing.get('sex')):
                changed_fields.append('Обновился зачёт по полу')
            if race_status != existing.get('race_status'):
                changed_fields.append(f'race_status: "{existing.get("race_status")}" → "{race_status}"')
            if time_gun_finish != existing.get('time_gun_finish'):
                changed_fields.append(f'time_gun_finish: {existing.get("time_gun_finish")} → {time_gun_finish}')
            # Точные мс — нужны отдельно от time_gun_finish/time_clear_finish
            # (усечённых до целой секунды), т.к. Copernico может уточнить
            # мс-часть без пересечения границы секунды — тогда строковое
            # HH:MM:SS не поменяется, а тай-брейк мест (_recalculate_ranks)
            # всё равно должен подхватить новое значение.
            if official_finish_ms != existing.get('time_gun_finish_ms'):
                changed_fields.append(f'time_gun_finish_ms: {existing.get("time_gun_finish_ms")} → {official_finish_ms}')
            if net_finish_ms != existing.get('time_clear_finish_ms'):
                changed_fields.append(f'time_clear_finish_ms: {existing.get("time_clear_finish_ms")} → {net_finish_ms}')
            if finish_pace_avg_gun != existing.get('finish_pace_avg_gun'):
                changed_fields.append(f'finish_pace_avg_gun: {existing.get("finish_pace_avg_gun")} → {finish_pace_avg_gun}')
            if finish_pace_avg_clean != existing.get('finish_pace_avg_clean'):
                changed_fields.append(f'finish_pace_avg_clean: {existing.get("finish_pace_avg_clean")} → {finish_pace_avg_clean}')
            if time_gun_start != existing.get('time_gun_start'):
                changed_fields.append(f'time_gun_start: {existing.get("time_gun_start")} → {time_gun_start}')
            if time_clear_start != existing.get('time_clear_start'):
                changed_fields.append(f'time_clear_start: {existing.get("time_clear_start")} → {time_clear_start}')
            if time_clear_finish != existing.get('time_clear_finish'):
                changed_fields.append(f'time_clear_finish: {existing.get("time_clear_finish")} → {time_clear_finish}')

            # Chip reads: считаем участников с новыми временами на КТ
            kt_vals = [time_clear_kt1, time_clear_kt2, time_clear_kt3, time_clear_kt4, time_clear_kt5, time_clear_kt6, time_clear_kt7]
            kt_keys_list = ['time_clear_kt1', 'time_clear_kt2', 'time_clear_kt3', 'time_clear_kt4', 'time_clear_kt5', 'time_clear_kt6', 'time_clear_kt7']
            for v, k in zip(kt_vals, kt_keys_list):
                if v != existing.get(k) and v is not None:
                    kt_reads_this_cycle += 1
                    changed_fields.append(f'{k}: {existing.get(k)} → {v}')
                    break  # одного хватит для счётчика, остальные войдут через changed_fields

            if changed_fields:
                updated_dorsals.append(dorsal)
                if fio_changed and protocol_fio_changed:
                    relink_rows.append((result_id, dorsal))
                if len(updated_dorsals) <= 5:
                    self.logger.debug(f"📝 Dorsal #{dorsal} ({surname} {name}): {', '.join(changed_fields)}")
                # Добавляем в батч для UPDATE только если есть изменения
                # Ранги (rank_absolute/sex/category) управляются _recalculate_ranks()
                results_batch.append((
                    result_id,
                    surname, name, birthdate, sex, category, race_status,
                    time_gun_start, time_clear_start, time_gun_finish, time_clear_finish,
                    official_finish_ms, net_finish_ms,
                    finish_pace_avg_gun, finish_pace_avg_clean,
                    time_clear_kt1, time_clear_kt2, time_clear_kt3, time_clear_kt4, time_clear_kt5, time_clear_kt6, time_clear_kt7,
                    pace_avg_kt1, pace_avg_kt2, pace_avg_kt3, pace_avg_kt4, pace_avg_kt5, pace_avg_kt6, pace_avg_kt7,
                ))

                # === СЕГМЕНТЫ (пересчитываем только при реальных изменениях
                # у этого участника — иначе на каждый цикл переписывались бы
                # ВСЕ C(N,2) сегментов ВСЕХ участников независимо от того,
                # поменялось ли что-то. Для 21.1км (8 точек → 28 сегментов ×
                # ~1500 чел.) это до ~42000 upsert-строк впустую на цикл.
                # Корректность не страдает: _recalculate_segment_ranks()
                # всё равно пересчитывает места по ПОЛНОЙ таблице из БД, а
                # не только по тем, кто обновился в этом цикле.) ===
                segments = self._prepare_segments(result_id, runner, gun_offset_ms=official_start_ms)
                segments_batch.extend(segments)

            # Обновляем кэш
            self.existing_results[dorsal] = {
                'id': result_id,
                'surname': surname,
                'name': name,
                'birthday': birthdate,
                'sex': sex,
                'category': category,
                'race_status': race_status,
                'time_gun_start': time_gun_start,
                'time_clear_start': time_clear_start,
                'time_gun_finish': time_gun_finish,
                'time_clear_finish': time_clear_finish,
                'time_gun_finish_ms': official_finish_ms,
                'time_clear_finish_ms': net_finish_ms,
                'finish_pace_avg_gun': finish_pace_avg_gun,
                'finish_pace_avg_clean': finish_pace_avg_clean,
                'time_clear_kt1': time_clear_kt1,
                'time_clear_kt2': time_clear_kt2,
                'time_clear_kt3': time_clear_kt3,
                'time_clear_kt4': time_clear_kt4,
                'time_clear_kt5': time_clear_kt5,
                'time_clear_kt6': time_clear_kt6,
                'time_clear_kt7': time_clear_kt7,
            }

        # Выполнить bulk UPDATE results (один запрос вместо N)
        updated_results = 0
        if results_batch:
            try:
                self._bulk_update_join(
                    'results',
                    ['id'],
                    ['surname', 'name', 'birthday', 'sex', 'category', 'race_status',
                     'time_gun_start', 'time_clear_start', 'time_gun_finish', 'time_clear_finish',
                     'time_gun_finish_ms', 'time_clear_finish_ms',
                     'finish_pace_avg_gun', 'finish_pace_avg_clean',
                     'time_clear_kt1', 'time_clear_kt2', 'time_clear_kt3', 'time_clear_kt4',
                     'time_clear_kt5', 'time_clear_kt6', 'time_clear_kt7',
                     'pace_avg_kt1', 'pace_avg_kt2', 'pace_avg_kt3', 'pace_avg_kt4',
                     'pace_avg_kt5', 'pace_avg_kt6', 'pace_avg_kt7'],
                    results_batch,
                )
                if self.connection:
                    self.connection.commit()
                updated_results = len(results_batch)
                self.updated_results_count += updated_results
                if updated_dorsals:
                    self.logger.debug(f"📝 Обновлены: {', '.join(updated_dorsals[:5])} (всего {len(updated_dorsals)})")
            except Exception as e:
                self.logger.error(f"❌ UPDATE results: {e}")
                relink_rows = []          # данные не записаны — перепривязывать нечего
                if self.connection:
                    self.connection.rollback()

        # Выполнить bulk UPDATE/INSERT segments
        updated_segments = 0
        if segments_batch:
            try:
                self._bulk_upsert(
                    'result_segments',
                    ['result_id', 'event_id', 'segment_code', 'sg_time_clear', 'sg_time_gun',
                     'sg_pace_avg', 'sg_pace_avg_gun',
                     'sg_rank_absolute', 'sg_rank_sex', 'sg_rank_category',
                     'sg_rank_absolute_gun', 'sg_rank_sex_gun', 'sg_rank_category_gun'],
                    segments_batch,
                    ['sg_time_clear', 'sg_time_gun', 'sg_pace_avg', 'sg_pace_avg_gun', 'event_id'],
                )
                if self.connection:
                    self.connection.commit()
                updated_segments = len(segments_batch)
                self.updated_segments_count += updated_segments
            except Exception as e:
                self.logger.error(f"❌ INSERT/UPDATE segments: {e}")
                if self.connection:
                    self.connection.rollback()

        self._relink_corrected(relink_rows)
        return updated_results, updated_segments, kt_reads_this_cycle

    def _relink_corrected(self, rows: List[Tuple[int, str]]) -> None:
        """Результат с исправленными в протоколе ФИ/ДР — на верную карточку (dq_actions.relink_row, журнал
        «relink:loader», отменяемо в «Качестве данных»). Вызывается ПОСЛЕ коммитов пачек UPDATE: relink_row
        коммитит сам и открытой пачки не затронет. Соединение — из пула (autocommit). Сбой одной перепривязки
        — в лог, загрузка протокола продолжается."""
        if not rows or not self.connection:
            return
        from src.analytics.dq_actions import relink_row
        for result_id, dorsal in rows:
            try:
                plan = relink_row(self.connection, 'results', result_id, 'loader', 'loader')
            except Exception as e:
                self.logger.error(f"❌ Перепривязка результата #{result_id} (№{dorsal}): {e}")
                continue
            if plan['action'] == 'rename':
                self.logger.info(f"🔀 №{dorsal}: карточка №{plan['from_card']} переименована по протоколу (ФИ/ДР исправлены)")
            elif plan['action'] not in ('none', 'skip'):
                self.logger.info(f"🔀 №{dorsal}: результат #{result_id} перенесён с карточки №{plan['from_card']} "
                                 f"на №{plan['to_card']} ({plan['action']}) — исправлены ФИ/ДР в протоколе")

    @staticmethod
    def _assign_ranks(runners: List[Dict], time_key: str) -> Dict[int, int]:
        """
        Назначает места (RANK) по возрастанию времени.
        Одинаковые времена получают одинаковое место; следующее место пропускается.
        Возвращает {result_id: rank}.
        """
        valid = [(r['id'], r[time_key]) for r in runners if r.get(time_key)]
        valid.sort(key=lambda x: x[1])
        ranks: Dict[int, int] = {}
        for i, (rid, t) in enumerate(valid):
            if i == 0 or t != valid[i - 1][1]:
                ranks[rid] = i + 1
            else:
                ranks[rid] = ranks[valid[i - 1][0]]
        return ranks

    @staticmethod
    def _finish_sort_key(time_str: Optional[str], ms: Optional[int]) -> Optional[str]:
        """'HH:MM:SS.ммм' — ключ для _assign_ranks с тай-брейком внутри одной
        секунды. time_gun_finish/time_clear_finish хранят только целые секунды
        (TIME-колонка + округление в milliseconds_to_time), поэтому без этого
        тай-брейка двое финишировавших в одну секунду получали бы одно и то
        же место, хотя Copernico различает их с точностью до мс. ms=None
        (записи, ещё не обновлённые после этого фикса) → '.000' — то же
        поведение, что было раньше."""
        if not time_str:
            return None
        return f"{time_str}.{(ms % 1000) if ms is not None else 0:03d}"

    def _recalculate_ranks(self) -> None:
        """
        Пересчитывает все места для event_id:
        - Финишные места (official/clean) в таблице results
        - Места на КТ (clean) в таблице result_segments
        """
        if self.cursor is None:
            return

        try:
            # --- Финишные места ---
            self.cursor.execute(
                """SELECT id, sex, category, time_gun_finish, time_clear_finish,
                          time_gun_finish_ms, time_clear_finish_ms
                   FROM results
                   WHERE event_id = %s AND race_status = 'Finished'
                   AND time_gun_finish IS NOT NULL""",
                (self.event_id,)
            )
            finished = [dict(r) for r in self.cursor.fetchall()]

            if not finished:
                return

            # Тай-брейк по мс внутри одной и той же целой секунды: time_gun_finish/
            # time_clear_finish — TIME-колонки в MySQL, хранят только целые секунды
            # (см. milliseconds_to_time), поэтому двое финишировавших в пределах
            # одной секунды получали бы одинаковое место, хотя Copernico различает
            # их с точностью до мс. _gun_key/_clean_key — тот же формат "HH:MM:SS",
            # просто с добавленным ".ммм" — сравнение строкой работает как раньше,
            # ничего не ломает для строк без ms (используется ".000" — то же
            # поведение, что было до этого фикса).
            for r in finished:
                r['_gun_key'] = self._finish_sort_key(r['time_gun_finish'], r.get('time_gun_finish_ms'))
                if r.get('time_clear_finish'):
                    r['_clean_key'] = self._finish_sort_key(r['time_clear_finish'], r.get('time_clear_finish_ms'))

            # Официальные места (gun time)
            abs_gun = self._assign_ranks(finished, '_gun_key')
            sex_gun: Dict[str, Dict[int, int]] = {}
            cat_gun: Dict[str, Dict[int, int]] = {}
            abs_clean: Dict[int, int] = {}
            sex_clean: Dict[str, Dict[int, int]] = {}
            cat_clean: Dict[str, Dict[int, int]] = {}

            for sex_val in set(r['sex'] for r in finished if r.get('sex')):
                group = [r for r in finished if r.get('sex') == sex_val]
                sex_gun[sex_val] = self._assign_ranks(group, '_gun_key')

            gun_categories = set() if self._snow7 else {r['category'] for r in finished if r.get('category')}
            for cat_val in gun_categories:
                group = [r for r in finished if r.get('category') == cat_val]
                cat_gun[cat_val] = self._assign_ranks(group, '_gun_key')

            # Чистые места (clean time) — только если есть time_clear_finish
            with_clean = [r for r in finished if r.get('time_clear_finish')]
            abs_clean = self._assign_ranks(with_clean, '_clean_key')

            for sex_val in set(r['sex'] for r in with_clean if r.get('sex')):
                group = [r for r in with_clean if r.get('sex') == sex_val]
                sex_clean[sex_val] = self._assign_ranks(group, '_clean_key')

            clean_categories = set() if self._snow7 else {r['category'] for r in with_clean if r.get('category')}
            for cat_val in clean_categories:
                group = [r for r in with_clean if r.get('category') == cat_val]
                cat_clean[cat_val] = self._assign_ranks(group, '_clean_key')

            # Bulk UPDATE ranks (один запрос вместо N)
            rank_batch = []
            for r in finished:
                rid = r['id']
                sex_val = r.get('sex', '')
                cat_val = r.get('category', '')
                rank_batch.append((
                    rid,
                    abs_gun.get(rid),
                    sex_gun.get(sex_val, {}).get(rid),
                    cat_gun.get(cat_val, {}).get(rid),
                    abs_clean.get(rid),
                    sex_clean.get(sex_val, {}).get(rid),
                    cat_clean.get(cat_val, {}).get(rid),
                ))

            self._bulk_update_join(
                'results', ['id'],
                ['rank_absolute', 'rank_sex', 'rank_category',
                 'rank_absolute_clean', 'rank_sex_clean', 'rank_category_clean'],
                rank_batch,
            )

            # Затираем "призрачные" места у тех, кто больше НЕ в числе
            # финишировавших (напр. организатор в Copernico откатил
            # ошибочный финиш обратно на "не стартовал") — сами места
            # выставляются только для finished выше, но никогда явно не
            # сбрасываются при обратном переходе, из-за чего они оставались
            # в БД навсегда (найдено 2026-08-22, Жара 5км, id=109329:
            # race_status='Not started' + все времена NULL, но
            # rank_absolute=1394 сохранялся с более раннего цикла).
            self.cursor.execute(
                """UPDATE results
                   SET rank_absolute = NULL, rank_sex = NULL, rank_category = NULL,
                       rank_absolute_clean = NULL, rank_sex_clean = NULL, rank_category_clean = NULL
                   WHERE event_id = %s
                     AND rank_absolute IS NOT NULL
                     AND (race_status != 'Finished' OR time_gun_finish IS NULL)""",
                (self.event_id,)
            )
            self.connection.commit()
            self.logger.debug(f"🏆 Места пересчитаны: {len(rank_batch)} финишировавших")

            # --- Места на КТ ---
            kt_keys = ['kt1', 'kt2', 'kt3', 'kt4', 'kt5', 'kt6', 'kt7']
            for kt in kt_keys:
                time_col = f'time_clear_{kt}'
                self.cursor.execute(
                    f"""SELECT r.id, r.sex, r.category, r.{time_col}
                        FROM results r
                        WHERE r.event_id = %s AND r.{time_col} IS NOT NULL""",
                    (self.event_id,)
                )
                kt_runners = [dict(row) for row in self.cursor.fetchall()]
                if not kt_runners:
                    continue

                kt_abs = self._assign_ranks(kt_runners, time_col)
                kt_sex: Dict[str, Dict[int, int]] = {}
                kt_cat: Dict[str, Dict[int, int]] = {}

                for sex_val in set(r['sex'] for r in kt_runners if r.get('sex')):
                    group = [r for r in kt_runners if r.get('sex') == sex_val]
                    kt_sex[sex_val] = self._assign_ranks(group, time_col)

                kt_categories = set() if self._snow7 else {r['category'] for r in kt_runners if r.get('category')}
                for cat_val in kt_categories:
                    group = [r for r in kt_runners if r.get('category') == cat_val]
                    kt_cat[cat_val] = self._assign_ranks(group, time_col)

                # Обновляем колонки rank_*_kt{i} в таблице results (один запрос вместо N)
                kt_batch = []
                seg_batch = []
                seg_code = f'start-{kt}'
                for r in kt_runners:
                    rid = r['id']
                    sex_val = r.get('sex', '')
                    cat_val = r.get('category', '')
                    ra = kt_abs.get(rid)
                    rs = kt_sex.get(sex_val, {}).get(rid)
                    rc = kt_cat.get(cat_val, {}).get(rid)
                    kt_batch.append((rid, ra, rs, rc))
                    seg_batch.append((rid, seg_code, ra, rs, rc))

                self._bulk_update_join(
                    'results', ['id'],
                    [f'rank_absolute_{kt}', f'rank_sex_{kt}', f'rank_category_{kt}'],
                    kt_batch,
                )
                self._bulk_update_join(
                    'result_segments', ['result_id', 'segment_code'],
                    ['sg_rank_absolute', 'sg_rank_sex', 'sg_rank_category'],
                    seg_batch,
                )
                self.connection.commit()

        except Exception as e:
            self.logger.error(f"❌ _recalculate_ranks: {e}")
            if self.connection:
                self.connection.rollback()

    def _recalculate_segment_ranks(self) -> None:
        """Пересчитывает net и gun ранги для ВСЕХ сегментных комбинаций события."""
        if not self.cursor or not self.connection:
            return
        try:
            self.cursor.execute("""
                SELECT rs.id AS seg_id, rs.result_id, rs.segment_code,
                       rs.sg_time_clear, rs.sg_time_gun,
                       r.sex, r.category
                FROM result_segments rs
                JOIN results r ON rs.result_id = r.id
                WHERE rs.event_id = %s AND rs.sg_time_clear IS NOT NULL
            """, (self.event_id,))
            rows = [dict(row) for row in self.cursor.fetchall()]
            if not rows:
                return

            from collections import defaultdict
            by_code: Dict[str, list] = defaultdict(list)
            for row in rows:
                by_code[row['segment_code']].append({
                    'id':                    row['result_id'],
                    'seg_id':                row['seg_id'],
                    'sg_time_clear':         row['sg_time_clear'],
                    'sg_time_gun_effective': row['sg_time_gun'] or row['sg_time_clear'],
                    'sex':                   row['sex'],
                    'category':              None if self._snow7 else row['category'],
                })

            batch = []
            for seg_code, segs in by_code.items():
                # Net ranks
                abs_ranks = self._assign_ranks(segs, 'sg_time_clear')
                sex_ranks: Dict[str, Dict[int, int]] = {}
                for sex_val in set(s['sex'] for s in segs if s.get('sex')):
                    sex_ranks[sex_val] = self._assign_ranks(
                        [s for s in segs if s.get('sex') == sex_val], 'sg_time_clear'
                    )
                cat_ranks: Dict[str, Dict[int, int]] = {}
                for cat_val in set(s['category'] for s in segs if s.get('category')):
                    cat_ranks[cat_val] = self._assign_ranks(
                        [s for s in segs if s.get('category') == cat_val], 'sg_time_clear'
                    )

                # Gun ranks (fallback to sg_time_clear where sg_time_gun is NULL)
                abs_ranks_gun = self._assign_ranks(segs, 'sg_time_gun_effective')
                sex_ranks_gun: Dict[str, Dict[int, int]] = {}
                for sex_val in set(s['sex'] for s in segs if s.get('sex')):
                    sex_ranks_gun[sex_val] = self._assign_ranks(
                        [s for s in segs if s.get('sex') == sex_val], 'sg_time_gun_effective'
                    )
                cat_ranks_gun: Dict[str, Dict[int, int]] = {}
                for cat_val in set(s['category'] for s in segs if s.get('category')):
                    cat_ranks_gun[cat_val] = self._assign_ranks(
                        [s for s in segs if s.get('category') == cat_val], 'sg_time_gun_effective'
                    )

                for seg in segs:
                    rid = seg['id']
                    sex_val = seg.get('sex', '')
                    cat_val = seg.get('category', '')
                    batch.append((
                        seg['seg_id'],
                        abs_ranks.get(rid),
                        sex_ranks.get(sex_val, {}).get(rid),
                        cat_ranks.get(cat_val, {}).get(rid),
                        abs_ranks_gun.get(rid),
                        sex_ranks_gun.get(sex_val, {}).get(rid),
                        cat_ranks_gun.get(cat_val, {}).get(rid),
                    ))

            if batch:
                self._bulk_update_join(
                    'result_segments', ['id'],
                    ['sg_rank_absolute', 'sg_rank_sex', 'sg_rank_category',
                     'sg_rank_absolute_gun', 'sg_rank_sex_gun', 'sg_rank_category_gun'],
                    batch,
                )
                self.connection.commit()
                self.logger.debug(f"🏆 Ранги сегментов пересчитаны: {len(batch)} записей")
        except Exception as e:
            self.logger.error(f"❌ _recalculate_segment_ranks: {e}")
            if self.connection:
                self.connection.rollback()

    def _prepare_segments(self, result_id: int, runner_data: Dict, gun_offset_ms: Optional[int] = None) -> List[Tuple]:
        """Подготовить данные сегментов для всех пар точек из checkpoint_distances.
        gun_offset_ms: волновая задержка участника (мс от выстрела до пересечения
        старта). Copernico отдаёт times.official_:::start::: только пока участник
        "running" — у финишировавших поле пропадает из ответа, поэтому вызывающий
        код (_update_existing) передаёт уже восстановленное из кэша значение вместо
        того, чтобы брать его заново из runner_data (там будет None)."""
        if self.checkpoint_distances is None:
            return []

        num_kt = len(self.checkpoint_distances) - 2
        point_names = ['start'] + [f'kt{i}' for i in range(1, num_kt + 1)] + ['finish']

        if gun_offset_ms is None:
            gun_offset_ms = runner_data.get('times.official_:::start:::')
        if gun_offset_ms is None:
            gun_offset_ms = 0

        kt_f = self._kt_fields or [None] * 7
        times: Dict[str, Optional[int]] = {
            'start': gun_offset_ms,
            'finish': runner_data.get('times.official_:::finish:::'),
        }
        for i in range(1, num_kt + 1):
            field = kt_f[i - 1] if i - 1 < len(kt_f) else None
            times[f'kt{i}'] = runner_data.get(field) if field else None

        segments = []
        for i in range(len(point_names)):
            for j in range(i + 1, len(point_names)):
                from_point = point_names[i]
                to_point = point_names[j]
                from_ms = times.get(from_point)
                to_ms = times.get(to_point)
                if from_ms is None or to_ms is None:
                    continue
                segment_ms = to_ms - from_ms
                if segment_ms <= 0:
                    continue
                segment_time = milliseconds_to_time(segment_ms)
                if not segment_time:
                    continue

                from_dist = self.checkpoint_distances[i]
                to_dist = self.checkpoint_distances[j]
                seg_dist = to_dist - from_dist
                if seg_dist <= 0:
                    continue

                sg_pace = compute_pace((segment_ms / 1000.0) / seg_dist)
                segment_code = f"{from_point}-{to_point}"

                # Официальное время: для первого сегмента (start-*) добавляем волновую задержку;
                # для внутренних сегментов смещение сокращается, gun == net.
                if from_point == 'start' and gun_offset_ms > 0:
                    gun_ms = segment_ms + gun_offset_ms
                    sg_time_gun = milliseconds_to_time(gun_ms)
                    sg_pace_gun = compute_pace((gun_ms / 1000.0) / seg_dist)
                else:
                    sg_time_gun = segment_time
                    sg_pace_gun = sg_pace

                segments.append((
                    result_id,
                    self.event_id,
                    segment_code,
                    segment_time,
                    sg_time_gun,
                    sg_pace,
                    sg_pace_gun,
                    None, None, None,   # sg_rank_absolute, sg_rank_sex, sg_rank_category
                    None, None, None,   # sg_rank_absolute_gun, sg_rank_sex_gun, sg_rank_category_gun
                ))

        return segments

    def _bulk_insert(self, batch: List[Tuple]) -> int:
        """Bulk INSERT для новых результатов"""
        if not batch or self.cursor is None:
            return 0

        try:
            insert_query = """
                INSERT IGNORE INTO results (
                    event_id, start_number, surname, name, birthday,
                    sex, category, race_status, is_elite, is_pacer
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """
            self.cursor.executemany(insert_query, batch)
            return self.cursor.rowcount
        except Exception as e:
            self.logger.error(f"❌ INSERT: {e}")
            return 0

    def _bulk_upsert(self, table: str, col_names: list, batch: list, update_cols: list) -> int:
        """Один INSERT...ON DUPLICATE KEY UPDATE вместо N executemany-запросов.
        Требует все NOT NULL колонки в col_names (используется в _update_existing)."""
        if not batch or not self.cursor:
            return 0
        row_ph = "(" + ",".join(["%s"] * len(col_names)) + ")"
        all_rows = ",".join([row_ph] * len(batch))
        upd = ",".join(f"`{c}`=VALUES(`{c}`)" for c in update_cols)
        cols = ",".join(f"`{c}`" for c in col_names)
        sql = f"INSERT INTO `{table}` ({cols}) VALUES {all_rows} ON DUPLICATE KEY UPDATE {upd}"
        self.cursor.execute(sql, [v for row in batch for v in row])
        return len(batch)

    def _bulk_update_join(self, table: str, join_cols: list, update_cols: list, batch: list) -> int:
        """Один UPDATE ... JOIN (SELECT ... UNION ALL ...) вместо N executemany-запросов.
        Безопасен для частичных обновлений — не затрагивает NOT NULL колонки.
        join_cols: колонки для JOIN (первые в tuple), update_cols: что обновлять (остальные)."""
        if not batch or not self.cursor:
            return 0
        all_cols = join_cols + update_cols
        col_aliases = ", ".join(f"%s AS `{c}`" for c in all_cols)
        union_row = f"SELECT {col_aliases}"
        union_sql = " UNION ALL ".join([union_row] * len(batch))
        join_cond = " AND ".join(f"`{table}`.`{c}` = v.`{c}`" for c in join_cols)
        set_clause = ", ".join(f"`{table}`.`{c}` = v.`{c}`" for c in update_cols)
        sql = (
            f"UPDATE `{table}` "
            f"INNER JOIN ({union_sql}) v ON {join_cond} "
            f"SET {set_clause}"
        )
        self.cursor.execute(sql, [v for row in batch for v in row])
        return len(batch)

    def close(self):
        """Закрыть соединение с БД"""
        if self.cursor:
            self.cursor.close()
        if self.connection:
            self.connection.close()


# === MAIN ===
def main():
    parser = argparse.ArgumentParser(
        description='🏃 KRASMARAFON Race Loader v3.4',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""ПРИМЕРЫ ИСПОЛЬЗОВАНИЯ:
  Режим INIT (первоначальная загрузка всех участников):
  $ python load_race_results.py --init --event-id 104

  Режим CONTINUOUS (непрерывное обновление):
  $ python load_race_results.py --event-id 104 --interval 2 --reset-cache 60

ВАЖНО:
  • INIT режим: Загружает всех участников один раз с "Not started"
  • CONTINUOUS режим: Постоянно обновляет все поля, работает до Ctrl+C
  • Логи: logs/race_loader_*.log
  • Credentials: .env файл
        """
    )

    parser.add_argument(
        '--config',
        type=str,
        default=None,
        help='Путь к YAML-конфигу события (напр. config/events/night_run.yaml)'
    )

    parser.add_argument(
        '--distance',
        type=str,
        default=None,
        help='Дистанция из конфига (напр. "5 км"). Обязателен если задан --config'
    )

    parser.add_argument(
        '--event-id',
        type=int,
        required=False,
        default=None,
        help='ID события в БД. Обязателен если не задан --config'
    )

    parser.add_argument(
        '--init',
        action='store_true',
        help='Режим инициализации: загрузить всех участников один раз'
    )

    parser.add_argument(
        '--interval',
        type=int,
        default=UPDATE_INTERVAL,
        help=f'Интервал обновления в сек (по умолчанию {UPDATE_INTERVAL})'
    )

    parser.add_argument(
        '--reset-cache',
        type=int,
        default=300,
        help='Интервал для автоматической перезагрузки кэша из БД (сек, по умолчанию 300)'
    )

    parser.add_argument(
        '--broadcast-json',
        type=str,
        default=None,
        help='Путь для live-JSON топ-10 по отметкам (для трансляции); если не задан — не генерируется'
    )

    parser.add_argument(
        '--debug',
        action='store_true',
        help='Показывать DEBUG логи (какие поля изменяются)'
    )

    parser.add_argument(
        '--fix-routing',
        action='store_true',
        help='Добавить маршрут для БД в обход VPN (нужны права администратора)'
    )

    parser.add_argument(
        '--local-gateway',
        type=str,
        default=None,
        help='Локальный шлюз для --fix-routing (если не задан - читается из config/network.yaml)'
    )

    args = parser.parse_args()

    # Разрешаем параметры: --config имеет приоритет над --event-id + хардкодом
    if args.config:
        if not args.distance:
            parser.error("--distance обязателен при использовании --config (напр. --distance \"5 км\")")
        dist_cfg = _load_event_config(args.config, args.distance)
        event_id = dist_cfg.get("db_event_id") or args.event_id
        if not event_id:
            parser.error(
                f"db_event_id не задан в {args.config} для дистанции '{args.distance}' "
                "и не передан через --event-id"
            )
        cop = dist_cfg.get("copernico") or {}
        copernico_race_id = cop.get("race_id")
        copernico_login   = cop.get("login", "podbor250718@gmail.com")
        copernico_preset  = cop.get("preset", "km_analytics")
        copernico_event   = cop.get("event", args.distance)

        # Загружаем preset-конфиг из config/copernico/<preset>.yaml
        preset_config_path = project_root / "config" / "copernico" / f"{copernico_preset}.yaml"
        if not preset_config_path.exists():
            parser.error(
                f"Preset config не найден: {preset_config_path}\n"
                f"Создайте файл config/copernico/{copernico_preset}.yaml перед запуском."
            )
        preset_cfg = yaml.safe_load(preset_config_path.read_text(encoding="utf-8")) or {}
    else:
        # Обратная совместимость: --event-id + хардкод
        if not args.event_id:
            parser.error("Необходимо указать --config или --event-id")
        event_id          = args.event_id
        copernico_race_id = "--2026-67178"
        copernico_login   = "podbor250718@gmail.com"
        copernico_preset  = "km_analytics"
        copernico_event   = "5 км"
        preset_cfg = {}

    # Маршрутизация: обход VPN для доступа к БД
    if args.fix_routing:
        gateway = args.local_gateway
        if not gateway:
            net_cfg_path = Path("config/network.yaml")
            if net_cfg_path.exists() and _YAML_AVAILABLE:
                net_cfg = yaml.safe_load(net_cfg_path.read_text(encoding='utf-8'))
                gateway = net_cfg.get('local_gateway')
        if gateway:
            from src.config.settings import DB_HOST
            if _setup_db_route(DB_HOST, gateway):
                import atexit
                atexit.register(_cleanup_db_route, DB_HOST)
        else:
            print("WARN: --fix-routing задан, но local_gateway не найден. Добавьте в config/network.yaml.")

    # Подготовить логирование
    logger = setup_logging(event_id)

    if args.debug:
        logger.info("🔧 DEBUG режим: будут показаны детали изменений")
    if args.config:
        logger.info(f"📋 Конфиг: {args.config} | дистанция: {args.distance} | event_id: {event_id}")

    # Создать загрузчик
    loader = RaceLoader(
        event_id=event_id,
        logger=logger,
        copernico_race_id=copernico_race_id,
        copernico_login=copernico_login,
        copernico_preset=copernico_preset,
        copernico_event=copernico_event,
        preset_cfg=preset_cfg,
        broadcast_json_path=args.broadcast_json,
    )

    try:
        if not loader.connect():
            return 1

        event_date = dist_cfg.get("event_date") if args.config else loader.get_event_date()
        if not args.init and loader_should_stop(event_date, _today_krasnoyarsk()):
            logger.info(f"🏁 Прошло больше {LOADER_STOP_AFTER_DAYS} дней после старта ({event_date}) — "
                        f"непрерывный режим не запускается")
            return 0

        # Первая загрузка данных (из API или файла)
        runners = loader.load_race_data()
        if not runners and args.init:
            logger.error("❌ Нет данных для загрузки")
            return 1

        if args.init:
            if not loader.init_mode(runners):
                return 1
        else:
            loader.load_existing_results()
            if args.config:
                loader.write_waiting_placeholder(args.distance, dist_cfg.get("event_date"))
            loader.continuous_mode(runners or [], args.interval, args.reset_cache, event_date)

        return 0

    finally:
        loader.close()


if __name__ == '__main__':
    sys.exit(main())
