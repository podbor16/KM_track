"""
Жеребьёвка Siberman: снимки состояния (админка/публика), операции записи, кэш, фиды vMix.

Каждая запись — в транзакции под блокировкой строки draw_config года (SELECT … FOR UPDATE):
операции года идут строго по очереди, двойной клик не создаст дубль. Каждая запись
увеличивает draw_config.version; публичный снимок пересобирается при смене версии,
а сама версия читается из БД не чаще раза в CACHE_TTL_S на воркер.
"""
import csv
import datetime
import hashlib
import hmac
import io
import logging
import re
import threading
import time
from collections import Counter, defaultdict

import mysql.connector
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from src.config import settings
from src.siberman.db import get_siberman_connection
from src.siberman.draw import db as ddb
from src.siberman.draw.chances import (
    build_workbook as build_chances_workbook, external_start_bonus, form_reported, load_localities,
    local_value, next_accumulated,
)
from src.siberman.draw.importer import (
    diff_applicants, fio_key, import_report, parse_applicants, parse_contacts, source_contact_rows,
)
from src.siberman.draw.logic import (
    CATEGORIES, CATEGORY_LABELS, ROUND_LABELS, build_lists, category_of, check_pick,
    in_round_pool, placement, round_counters,
)
from src.siberman.draw.payments import PAYMENT_ICONS, auto_invite_allowed, next_invitee
from src.siberman.draw.simulation import win_probabilities
from src.siberman.entries import db as edb
from src.siberman.entries import identity
from src.siberman.external_starts import load_protocol
from src.siberman.hall import data as hall_data
from src.siberman.hall import service as hall_service
from src.siberman.hall.service import HallUnavailable
from src.siberman.persons.linking import plain_key
from src.siberman.persons import db as pdb


log = logging.getLogger(__name__)


class DrawError(Exception):
    """Ошибка, которую оператор видит как есть."""


class DrawUnavailable(DrawError):
    """БД недоступна: роутер отвечает 503 (а не 409), vMix/страница повторят запрос."""


CACHE_TTL_S = 1.0
RECENT_PICK_SECONDS = 30
# 2000 прогонов: на VPS (3 ядра EPYC) ~0,9 с вместо ~2,2 с при 5000 — пересчёт идёт в каждом
# из 3 воркеров и под GIL тормозит их ответы; погрешность ±1 п.п. (замер 2026-10-14).
SIMS = 2000
FEEDS = ("men", "women", "relay", "wildcard", "last")
FEED_COLUMNS = {
    "men": ("num", "name", "city", "section"),          # оплаты в эфире нет: счета — после трансляции
    "women": ("num", "name", "city", "section"),
    "relay": ("num", "name", "city", "section"),
    "wildcard": ("num", "name", "city", "category"),
    "last": ("name", "city", "category", "num", "round"),
}
SECTION_LABELS = {"winner": "Победитель", "waitlist": "Лист ожидания", None: ""}
AQUARIUM_GROUPS = {"relay": ("Эстафеты", "blue"), "repeat": ("Повторные", "black"),
                   "novice": ("Новички", "black"), "individual": ("Личники", "black")}

_cache: dict[int, tuple[int, float, dict]] = {}
_state_cache: dict[int, tuple[tuple, dict]] = {}  # готовый public_state: (ключ версий, ответ)
_host_cache: dict[int, tuple[int, dict]] = {}     # готовый host_state: (версия снимка, ответ)
_probs: dict[int, tuple[int, dict | None]] = {}
_probs_running: set[int] = set()
_lock = threading.Lock()
_year_locks: dict[int, threading.Lock] = {}


def clear_cache() -> None:
    with _lock:
        _cache.clear()
        _state_cache.clear()
        _host_cache.clear()
        _probs.clear()


def _connect():
    conn = get_siberman_connection()
    if conn is None:
        raise DrawUnavailable("БД недоступна")
    return conn


def _year_lock(year: int) -> threading.Lock:
    with _lock:
        return _year_locks.setdefault(year, threading.Lock())


def _empty_config() -> dict:
    cfg = {f: None for f in ddb.CONFIG_INT_FIELDS}
    return {**cfg, "current_round": 0, "version": 0, "auto_invite_until": None, "imported_at": None}


def _snapshot(conn, year: int, create: bool = True) -> dict:
    """create=False — путь публичного чтения: без INSERT, для года без строки — пустое состояние."""
    if create:
        config = ddb.load_config(conn, year)
    else:
        config = ddb.get_config(conn, year)
        if config is None:
            return {"year": year, "config": _empty_config(), "applicants": [], "picks": [],
                    "lists": build_lists({}, [], _empty_config())}
    apps = ddb.load_applicants(conn, year)
    picks = ddb.load_picks(conn, year)
    lists = build_lists({a["id"]: a for a in apps}, picks, config)
    return {"year": year, "config": config, "applicants": apps, "picks": picks, "lists": lists}


def _applicant(snap: dict, applicant_id: int) -> dict:
    a = next((x for x in snap["applicants"] if x["id"] == applicant_id), None)
    if a is None:
        raise DrawError("нет такой заявки")
    return a


def _active_pick(snap: dict, pick_id: int) -> dict:
    p = next((x for x in snap["picks"] if x["id"] == pick_id), None)
    if p is None or p["cancelled_at"] is not None:
        raise DrawError("запись не найдена или уже отменена")
    return p


def _fio(a: dict) -> str:
    return f"{a['surname']} {a['name']}".strip()


def _write(year: int, op):
    """op(conn, snap) в транзакции под блокировкой строки года; version += 1."""
    conn = _connect()
    try:
        ddb.ensure_config(conn, year)
        conn.start_transaction()
        ddb.lock_config(conn, year)
        result = op(conn, _snapshot(conn, year))
        ddb.bump_version(conn, year)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ── Записи ──────────────────────────────────────────────────────────────────

def pick(year: int, applicant_id: int, user: str = "") -> dict:
    def op(conn, snap):
        a = _applicant(snap, applicant_id)
        rnd = snap["config"]["current_round"]
        reason = check_pick(a, rnd, snap["lists"], snap["config"], {x["id"]: x for x in snap["applicants"]})
        if reason:
            raise DrawError(f"{_fio(a)}: {reason}")
        category = category_of(a)
        pick_id = ddb.insert_pick(conn, year, a["id"], rnd, category)
        return {"pick_id": pick_id, "category": category, "position": len(snap["lists"][category]) + 1}
    return _write(year, op)


def _reset_payment(conn, year: int, snap: dict, applicant_id: int, user: str) -> None:
    """Вытесненный/отменённый участник больше не в списке — его статус оплаты не должен висеть."""
    a = next((x for x in snap["applicants"] if x["id"] == applicant_id), None)
    if a and a["payment_status"] != "none":
        ddb.update_payment_status(conn, applicant_id, "none")
        ddb.audit(conn, year, applicant_id, "payment", a["payment_status"], "none", None, user)


def cancel(year: int, pick_id: int, user: str = "") -> dict:
    def op(conn, snap):
        p = _active_pick(snap, pick_id)
        ddb.cancel_pick(conn, pick_id)
        ddb.audit(conn, year, p["applicant_id"], "cancel_pick", str(pick_id), "", None, user)
        _reset_payment(conn, year, snap, p["applicant_id"], user)
        return {"ok": True}
    return _write(year, op)


def replace(year: int, pick_id: int, applicant_id: int, user: str = "") -> dict:
    """Исправить: другой участник на ту же точку хода жеребьёвки (раунд и очерёдность исходной записи).
    Зачёт может быть другим (ввели женщину вместо вытянутого мужчины): новый встаёт в свой зачёт так,
    будто его ввели сразу, соседи по зачётам сдвигаются. Кто из-за этого перешёл между победителями
    и листом ожидания — в ответе (shifted)."""
    def op(conn, snap):
        p = _active_pick(snap, pick_id)
        a = _applicant(snap, applicant_id)
        reason = check_pick(a, p["round"], snap["lists"])
        if reason:
            raise DrawError(f"{_fio(a)}: {reason}")
        category = category_of(a)
        new_id = ddb.insert_pick(conn, year, a["id"], p["round"], category, position_key=p["position_key"])
        ddb.cancel_pick(conn, pick_id, replaced_by=new_id)
        ddb.audit(conn, year, a["id"], "replace_pick", str(p["applicant_id"]), str(a["id"]), p["applicant_id"], user)
        _reset_payment(conn, year, snap, p["applicant_id"], user)
        picks = [{**x, "cancelled_at": "исправлено"} if x["id"] == pick_id else x for x in snap["picks"]]
        picks.append({"id": new_id, "applicant_id": a["id"], "round": p["round"], "category": category,
                      "position_key": p["position_key"], "created_at": None, "cancelled_at": None})
        after = build_lists({x["id"]: x for x in snap["applicants"]}, picks, snap["config"])
        before = {r["applicant_id"]: r["section"] for rows in snap["lists"].values() for r in rows}
        rows = [(c, r) for c, rows in after.items() for r in rows]
        shifted = [{"surname": r["surname"], "name": r["name"], "category": c, "position": r["position"],
                    "section": r["section"]}
                   for c, r in rows if r["applicant_id"] != a["id"] and before.get(r["applicant_id"]) != r["section"]]
        position = next(r["position"] for c, r in rows if r["applicant_id"] == a["id"])
        return {"pick_id": new_id, "category": category, "position": position, "shifted": shifted}
    return _write(year, op)


def set_round(year: int, rnd: int, user: str = "") -> dict:
    if rnd not in ROUND_LABELS:
        raise DrawError("нет такого раунда")

    def op(conn, snap):
        ddb.set_round(conn, year, rnd)
        return {"round": rnd}
    return _write(year, op)


def save_config(year: int, values: dict, user: str = "") -> dict:
    clean = {}
    for k in ddb.CONFIG_INT_FIELDS:
        if k not in values:
            continue
        v = values[k]
        if v is not None and (not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 1000):
            raise DrawError(f"{k}: нужно целое число от 0 до 1000")
        clean[k] = v
    if "auto_invite_until" in values:
        clean["auto_invite_until"] = values["auto_invite_until"]

    def op(conn, snap):
        ddb.save_config(conn, year, clean)
        return {"ok": True}
    return _write(year, op)


def _against(snap: dict, apps: list[dict]) -> dict:
    """Сравнение с загруженной таблицей (организаторы меняют шансы до самой жеребьёвки) и запрет записи."""
    loaded = snap["config"]["imported_at"] is not None
    return {"diff": diff_applicants(snap["applicants"], apps) if loaded else None, "blocked": bool(snap["picks"])}


def contact_for(applicant: dict, contacts: dict) -> dict | None:
    return contacts.get(applicant.get("entry_id"))


def _texts(a: dict, contacts: dict) -> dict:
    """Тексты «Почему wild card» и «О результатах» из заявки Тильды; нет заявки или текста — прежние."""
    c = contact_for(a, contacts) or {}
    return {k: c.get(k) or a[k] or "" for k in ("wildcard_reason", "results_text")}


def _bind_sources(conn, year: int, apps: list[dict]) -> list[str]:
    with_id = [a for a in apps if a.get("entry_id")]
    if not with_id:
        return []
    entries = edb.admitted_for_draw(conn, year + 1)
    by_id = {r["id"]: r for r in entries}
    identities = identity.decisions(conn, entries)
    errors = []
    seen = set()
    for a in with_id:
        entry_id = a["entry_id"]
        entry = by_id.get(entry_id)
        if not entry or identity.name_key(a) != identity.name_key(entry) or a["format"] != entry["format"]:
            errors.append(f"Заявка #{entry_id}: нужны совпадающие данные допущенной заявки на гонку {year + 1}")
            continue
        person_id = identities[entry_id]["person_id"]
        if person_id is None:
            errors.append(f"Заявка #{entry_id}: подтвердите личность в разделе «Заявки»")
        elif person_id in seen:
            errors.append(f"Заявка #{entry_id}: у этого человека уже есть строка в таблице")
        else:
            seen.add(person_id)
            a["person_id"] = person_id
    return errors


def import_applicants(year: int, file_bytes: bytes, dry_run: bool = True, user: str = "") -> dict:
    """Таблица заменяет заявки года целиком — можно перезаливать сколько угодно до первого вытянутого.
    Проверка (dry_run) ничего не пишет: отчёт, ошибки и что изменится относительно загруженной таблицы."""
    apps, errors = parse_applicants(file_bytes)
    report = import_report(apps)
    if dry_run or errors:
        conn = _connect()
        try:
            if not errors:
                errors = _bind_sources(conn, year, apps)
            snap = _snapshot(conn, year, create=False)
        finally:
            conn.close()
        return {"report": report, "errors": errors, "written": False, **_against(snap, apps)}

    def op(conn, snap):
        if snap["picks"]:
            raise DrawError("жеребьёвка уже началась — загрузка таблицы запрещена (сначала «Очистить журнал»)")
        errors = _bind_sources(conn, year, apps)
        if errors:
            return {"report": report, "errors": errors, "written": False, **_against(snap, apps)}
        result = {"report": report, "errors": [], "written": True, **_against(snap, apps)}
        contacts = ddb.entry_contacts(conn, year)
        ddb.replace_applicants(conn, year, [{**a, **_texts(a, contacts)} for a in apps])
        return result
    return _write(year, op)


def reset(year: int, confirm: str, user: str = "") -> dict:
    if confirm != str(year):
        raise DrawError(f"для очистки введите {year}")

    def op(conn, snap):
        ddb.reset_draw(conn, year)
        return {"ok": True}
    return _write(year, op)


def set_payment(year: int, applicant_id: int, status: str, comment: str = "", user: str = "",
                today: datetime.date | None = None) -> dict:
    if status not in PAYMENT_ICONS:
        raise DrawError("нет такого статуса оплаты")
    today = today or datetime.date.today()

    def op(conn, snap):
        a = _applicant(snap, applicant_id)
        placed = placement(snap["lists"], a["id"])
        if placed is None:
            raise DrawError(f"{_fio(a)}: ещё не вытянут")
        old, old_comment = a["payment_status"], a["payment_comment"] or ""
        ddb.update_payment(conn, a["id"], status, comment)
        if old != status:
            ddb.audit(conn, year, a["id"], "payment", old, status, None, user)
        elif old_comment != comment[:500]:
            ddb.audit(conn, year, a["id"], "payment_comment", old_comment[:200], comment[:200], None, user)
        result = {"auto_invited": None, "waitlist_empty": False, "suggest_revert": None, "already_invited": None}
        if status == "unpaid" and old != "unpaid" and auto_invite_allowed(snap["config"]["auto_invite_until"], today):
            rows = snap["lists"][placed[0]]
            for r in rows:
                if r["applicant_id"] == a["id"]:
                    r["payment_status"] = status
            prev_id = ddb.last_auto_invite(conn, year, a["id"])
            prev = next((x for x in snap["applicants"] if x["id"] == prev_id), None)
            nxt = next_invitee(rows)
            if prev and prev["payment_status"] == "pending":
                # цепочка ❌→✅→❌: приглашённый в прошлый раз ещё ждёт — второго не зовём
                result["already_invited"] = {"applicant_id": prev["id"], "surname": prev["surname"],
                                             "name": prev["name"]}
            elif nxt is None:
                result["waitlist_empty"] = True
            else:
                ddb.update_payment_status(conn, nxt["applicant_id"], "pending")
                ddb.audit(conn, year, nxt["applicant_id"], "auto_invite", "none", "pending", a["id"], user)
                result["auto_invited"] = {"applicant_id": nxt["applicant_id"], "surname": nxt["surname"],
                                          "name": nxt["name"], "category": placed[0], "position": nxt["position"]}
        if old == "unpaid" and status != "unpaid":
            invited_id = ddb.last_auto_invite(conn, year, a["id"])
            invited = next((x for x in snap["applicants"] if x["id"] == invited_id), None)
            if invited and invited["payment_status"] == "pending":
                result["suggest_revert"] = {"applicant_id": invited["id"], "surname": invited["surname"],
                                            "name": invited["name"]}
        return result
    return _write(year, op)


# ── Чтение: админка ─────────────────────────────────────────────────────────

def admin_state(year: int) -> dict:
    conn = _connect()
    try:
        snap = _snapshot(conn, year)
        contacts = _billing_contacts(conn, year, snap["applicants"])
        contacts_count = sum(bool(c["email"] or c["phone"]) for c in contacts.values())
    finally:
        conn.close()
    cfg, rnd = snap["config"], snap["config"]["current_round"]
    by_id = {a["id"]: a for a in snap["applicants"]}
    positions = {r["pick_id"]: r["position"] for rows in snap["lists"].values() for r in rows}
    for a in snap["applicants"]:
        placed = placement(snap["lists"], a["id"])
        a["placed"] = {"category": placed[0], "position": placed[1]} if placed else None
        a["in_round"] = in_round_pool(a, rnd)
        a["category"] = category_of(a)
        a["block"] = check_pick(a, rnd, snap["lists"], cfg, by_id)
    journal = [{
        "pick_id": p["id"], "applicant_id": p["applicant_id"],
        "surname": by_id[p["applicant_id"]]["surname"], "name": by_id[p["applicant_id"]]["name"],
        "round": p["round"], "category": p["category"], "created_at": p["created_at"],
        "cancelled_at": p["cancelled_at"], "replaced_by": p["replaced_by"], "position": positions.get(p["id"]),
    } for p in sorted(snap["picks"], key=lambda p: p["id"], reverse=True)]
    return {"year": year, "config": cfg, "round_labels": ROUND_LABELS, "category_labels": CATEGORY_LABELS,
            "applicants": snap["applicants"], "lists": snap["lists"], "journal": journal,
            "counters": round_counters(snap["applicants"], snap["lists"], rnd),
            "host_link": f"/draw/{year}/host/{host_token(year)}", "contacts_count": contacts_count}


def applicant_summary(year: int, applicant_id: int) -> dict:
    conn = _connect()
    try:
        snap = _snapshot(conn, year)
        a = _applicant(snap, applicant_id)
        history = ddb.linked_histories(conn, [a])[applicant_id]
        clean_name = _legacy_name(a["name"])
        suggestions = pdb.search_persons(conn, f"{a['surname']} {clean_name}") if not a.get("entry_id") else []
        people = list(pdb.get_persons(conn, [p["id"] for p in suggestions]).values())
        audit = ddb.load_audit(conn, year, applicant_id)
        contact = _billing_contacts(conn, year, snap["applicants"]).get(applicant_id) or {}
        contacts = {"email": contact.get("email") or "", "phone": contact.get("phone") or ""}
    finally:
        conn.close()
    placed = placement(snap["lists"], applicant_id)
    where = None
    if placed:
        row = next(r for r in snap["lists"][placed[0]] if r["applicant_id"] == applicant_id)
        where = {"category": placed[0], "position": placed[1], "round": row["round"], "created_at": row["created_at"]}
    return {"applicant": a, "history": history, "placement": where, "audit": audit, "contacts": contacts,
            "people": people, "clean_name": clean_name}


def _legacy_name(name: str) -> str:
    """Old draw spreadsheets prefixed namesakes with (*YY). Strip only on explicit approval."""
    return re.sub(r"^\(\*\d{2,4}\)\s+", "", name)


def set_legacy_identity(year: int, applicant_id: int, mode: str, person_id: int | None,
                        birthdate: datetime.date | None, clean: bool, entry_id: int | None, user: str) -> dict:
    def op(conn, snap):
        a = _applicant(snap, applicant_id)
        if a.get("entry_id"):
            raise DrawError("Подтвердите личность в карточке исходной заявки")
        name = _legacy_name(a["name"])
        canonical = dict(a, name=name)
        if mode == "create":
            if a.get("person_id") is not None:
                raise DrawError("У этой строки уже есть связь с человеком")
            if not birthdate or not datetime.date(1900, 1, 1) < birthdate < datetime.date.today():
                raise DrawError("Укажите подтверждённую дату рождения")
            possible = pdb.search_persons(conn, _fio(canonical))
            candidates = pdb.get_persons(conn, [p["id"] for p in possible]).values()
            if any(identity.name_key(p) == identity.name_key(canonical) and p["birthdate"] == birthdate
                   for p in candidates):
                raise DrawError("Такая личность уже есть. Привяжите её карточку")
            target = identity.create_person(conn, dict(canonical, birthdate=birthdate))
        elif mode == "link":
            person = pdb.get_person(conn, person_id) if person_id is not None else None
            if not person or identity.name_key(person) != identity.name_key(canonical):
                raise DrawError("Выберите карточку с совпадающим именем и фамилией")
            target = person["id"]
        elif mode == "review" and not clean:
            target = None
        else:
            raise DrawError("Выберите действие для связи")
        if target is not None and any(row["id"] != applicant_id and row.get("person_id") == target
                                      for row in snap["applicants"]):
            raise DrawError("Этот человек уже привязан к другой строке жеребьёвки")
        if entry_id is not None:
            entry = edb.get(conn, entry_id)
            if not entry or entry["race_year"] != year + 1 or entry["format"] != a["format"] \
                    or identity.name_key(entry) != identity.name_key(canonical):
                raise DrawError("ID должен относиться к заявке того же имени, формата и сезона")
            decision = identity.decisions(conn, [entry])[entry_id]
            if target is None or decision["person_id"] != target:
                raise DrawError("Сначала подтвердите ту же личность в исходной заявке")
            if any(row["id"] != applicant_id and row.get("entry_id") == entry_id for row in snap["applicants"]):
                raise DrawError("Исходная заявка уже используется в этой жеребьёвке")
        with conn.cursor() as cur:
            cur.execute("UPDATE draw_applicants SET person_id=%s, name=%s, entry_id=%s WHERE id=%s AND draw_year=%s",
                        (target, name if clean else a["name"], entry_id, applicant_id, year))
        ddb.audit(conn, year, applicant_id, "identity", str(a.get("person_id") or ""),
                  str(target or ""), None, user)
        return {"ok": True}
    return _write(year, op)


def link_archive_draw(year: int, applicant_id: int, past_year: int, category: str, position: int, user: str) -> dict:
    if not 2016 <= past_year < year or category not in CATEGORIES or position < 1:
        raise DrawError("Проверьте год, зачёт и позицию архивной жеребьёвки")

    def op(conn, snap):
        person_id = _applicant(snap, applicant_id).get("person_id")
        if person_id is None:
            raise DrawError("Сначала привяжите эту строку к человеку")
        with conn.cursor(buffered=True) as cur:
            cur.execute("SELECT 1 FROM draw_applicants WHERE draw_year=%s LIMIT 1", (past_year,))
            if cur.fetchone():
                raise DrawError("Этот год есть в базе. Привяжите человека в записи самой жеребьёвки")
            cur.execute("""
                INSERT INTO siberman_draw_archive_links (draw_year,category,position,person_id)
                VALUES (%s,%s,%s,%s) ON DUPLICATE KEY UPDATE person_id=COALESCE(person_id,VALUES(person_id))
            """, (past_year, category, position, person_id))
            cur.execute("SELECT person_id FROM siberman_draw_archive_links "
                        "WHERE draw_year=%s AND category=%s AND position=%s", (past_year, category, position))
            if cur.fetchone()[0] != person_id:
                raise DrawError("Эта архивная позиция уже привязана к другому человеку")
            source_group = category
            if past_year == 2025:
                person = pdb.get_person(conn, person_id)
                cur.execute(
                    "SELECT source_group, participant_name FROM siberman_draw_archive_results "
                    "WHERE draw_year=2025 AND position=%s", (position,),
                )
                matching = [
                    row[0] for row in cur.fetchall()
                    if plain_key(*row[1].split()[:2]) == identity.name_key(person)
                ]
                if len(matching) != 1:
                    raise DrawError("Проверьте раунд и личность архивной записи 2025")
                source_group = matching[0]
            if past_year in (2025, 2026, 2027):
                cur.execute(
                    "UPDATE siberman_draw_archive_results SET person_id=%s "
                    "WHERE draw_year=%s AND source_group=%s AND position=%s "
                    "AND (person_id IS NULL OR person_id=%s)",
                    (person_id, past_year, source_group, position, person_id),
                )
                cur.execute(
                    "SELECT person_id FROM siberman_draw_archive_results "
                    "WHERE draw_year=%s AND source_group=%s AND position=%s",
                    (past_year, source_group, position),
                )
                archived = cur.fetchone()
                if not archived or archived[0] != person_id:
                    raise DrawError("Архивная строка отсутствует или связана с другим человеком")
        ddb.audit(conn, year, applicant_id, "archive_identity", "", f"{past_year}/{category}/{position}", None, user)
        return {"ok": True}
    return _write(year, op)


# ── Счета: контакты из заявок Тильды и Excel ───────────────────────────────

PAYMENT_LABELS = {"none": "—", "pending": "⏳ ожидает оплаты", "paid": "✅ оплачено", "unpaid": "❌ не оплачено"}
EXPORT_COLUMNS = (("category", "Зачёт", 12), ("position", "№", 5), ("section", "Раздел", 15),
                  ("fio", "Фамилия Имя", 28), ("city", "Город", 18), ("email", "E-mail", 30), ("phone", "Телефон", 18),
                  ("payment", "Оплата", 18), ("comment", "Комментарий", 30), ("wildcard", "Wild card", 10),
                  ("round", "Раунд", 14))


def _billing_contacts(conn, year: int, applicants: list[dict]) -> dict:
    """Контакты по ID строки. Для 2028 доступен архив CSV, загруженный до появления ID заявок."""
    entries = ddb.entry_contacts(conn, year)
    contacts = {a["id"]: entries[a["entry_id"]] for a in applicants if a.get("entry_id") in entries}
    if year != 2028 or not any(a.get("entry_id") is None for a in applicants):
        return contacts

    archive = ddb.load_contacts(conn, year)
    if not archive:
        return contacts

    keys_by_id = {
        a["id"]: {(a["format"], fio_key(a["surname"], a["name"])),
                  (a["format"], fio_key(a["name"], a["surname"]))}
        for a in applicants
    }
    counts = Counter(key for keys in keys_by_id.values() for key in keys)
    people = ddb.person_ids_by_key(conn)
    for a in applicants:
        if a.get("entry_id") is not None:
            continue
        person_keys = {plain_key(a["surname"], a["name"]), plain_key(a["name"], a["surname"])}
        person_ids = {people[key] for key in person_keys & people.keys()}
        if None in person_ids or len(person_ids) > 1:
            continue
        if a.get("person_id") is not None and person_ids and a["person_id"] not in person_ids:
            continue
        matches = keys_by_id[a["id"]] & archive.keys()
        if len(matches) == 1:
            key = next(iter(matches))
            if counts[key] == 1:
                contacts[a["id"]] = archive[key]
    return contacts


def import_contacts(year: int, file_bytes: bytes, user: str = "") -> dict:
    """Update contacts from Tilda only on existing source entries with the same tranid."""
    contacts, report = parse_contacts(file_bytes)
    if not contacts:
        raise DrawError("в файле нет заявок — нужна CSV-выгрузка заявок Тильды (столбцы surname, Name, Email, Phone, format)")
    by_tranid = source_contact_rows(file_bytes)

    def op(conn, snap):
        ddb.replace_contacts(conn, year, contacts)
        updated = 0
        for entry_id, entry in ddb.entry_contacts(conn, year).items():
            source = by_tranid.get(entry["tranid"])
            if source and source["format"] == entry["format"] and identity.name_key(source) == identity.name_key(entry):
                edb.update_source_contacts(conn, entry_id, source)
                updated += 1
        linked = ddb.entry_contacts(conn, year)
        ddb.update_texts(conn, [{**_texts(a, linked), "id": a["id"]} for a in snap["applicants"]])
        billing = _billing_contacts(conn, year, snap["applicants"])
        rows = _payment_rows(snap, billing)
        return {**report, "updated": updated, "matched": sum(bool(c["email"] or c["phone"]) for c in billing.values()),
                "applicants": len(snap["applicants"]),
                "missing": [r["fio"] for r in rows if not r["email"] and not r["phone"]]}
    return _write(year, op)


def _payment_rows(snap: dict, contacts: dict) -> list[dict]:
    """Кому выставлять счёт: победители (с wild card) и приглашённые из листа ожидания (⏳)."""
    by_id = {a["id"]: a for a in snap["applicants"]}
    out = []
    for c in CATEGORIES:
        for r in snap["lists"][c]:
            if r["section"] == "waitlist" and r["payment_status"] != "pending":
                continue
            a = by_id[r["applicant_id"]]
            ct = contacts.get(a["id"], {"email": "", "phone": ""})
            out.append({"category": CATEGORY_LABELS[c], "position": r["position"],
                        "section": SECTION_LABELS[r["section"]], "fio": _fio(a), "city": a["city"],
                        "email": ct["email"], "phone": ct["phone"], "payment": PAYMENT_LABELS[a["payment_status"]],
                        "comment": a["payment_comment"] or "", "wildcard": "да" if a["is_wildcard"] else "",
                        "round": ROUND_LABELS[r["round"]]})
    return out


def payment_rows(year: int) -> list[dict]:
    conn = _connect()
    try:
        snap = _snapshot(conn, year)
        contacts = _billing_contacts(conn, year, snap["applicants"])
    finally:
        conn.close()
    return _payment_rows(snap, contacts)


def payment_export(year: int) -> bytes:
    """Excel для счетов (Коле): шапка закреплена, фильтры, у кого нет контакта — подсвечено."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Счета"
    ws.append([title for _, title, _ in EXPORT_COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    keys = [k for k, _, _ in EXPORT_COLUMNS]
    contact_columns = [keys.index(k) + 1 for k in ("email", "phone")]
    missing = PatternFill("solid", fgColor="FFF3C4")
    for r in payment_rows(year):
        ws.append([r[k] for k in keys])
        for column in contact_columns:
            cell = ws.cell(row=ws.max_row, column=column)
            cell.data_type = "s"
            if not r["email"] and not r["phone"]:
                cell.fill = missing
    for i, (_, _, width) in enumerate(EXPORT_COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _chance_count(raw: dict, key: str) -> int | None:
    return form_reported(raw, key)


def _yes_no(raw: dict, key: str) -> int | None:
    value = raw.get(key)
    if isinstance(value, bool):
        return int(value)
    value = str(value or "").strip().lower()
    if value in {"да", "yes", "true", "1", "есть"}:
        return 1
    if value in {"нет", "no", "false", "0", "не было"}:
        return 0
    return None


def _known_duathlon_starts() -> list[dict] | None:
    """Legacy-shaped started rows from the shared 222 protocol reader."""
    return load_protocol("duathlon_222")


def _known_24h_starts() -> list[dict] | None:
    """Preserve legacy member expansion for the chance calculator."""
    rows = load_protocol("race_24h")
    if rows is None:
        return None
    starts = []
    for row in rows:
        if not row["is_team"]:
            starts.append(row)
            continue
        # Keep the original result addressable even if protocol spelling cannot be split into two names.
        starts.append(row)
        for member in row["roster"]:
            parts = member.split()
            if len(parts) != 2:
                continue
            surname, name = parts
            # Team rows do not establish which athlete owns any stored birth date.
            starts.append(dict(row, surname=surname, name=name, birthdate=None, relay_member=True))
            starts.append(dict(row, surname=name, name=surname, birthdate=None, relay_member=True))
    return starts


def _accumulated_for(history: dict, person_id: int | None, *, is_new: bool,
                     archived_draws: list[int], started: set[tuple], archive_years: set[int]) -> tuple:
    if person_id is None:
        return None, "личность заявки на проверке", ["подтвердите личность в разделе «Заявки»"]
    previous = []
    for draw_year, batch in history.items():
        found = [a for a in batch["applicants"] if a.get("person_id") == person_id]
        if len(found) > 1:
            return None, "история жеребьёвок неоднозначна", ["несколько записей с одним ID человека"]
        if found:
            previous.append((int(draw_year), found[0], batch))
    if not previous:
        if is_new and not archived_draws:
            return 0, "организатор подтвердил новую личность", []
        return None, "нет исходного значения накопленных шансов", [
            "нет подтверждённой предыдущей жеребьёвки с известным итогом"]

    if archived_draws and max(archived_draws) > max(row[0] for row in previous):
        return None, f"есть более поздняя архивная жеребьёвка {max(archived_draws)}", ["уточните её исход и оплату"]

    issues = []
    draw_year, applicant, batch = max(previous, key=lambda row: row[0])
    current_value = int(applicant["draw_accumulated"])
    source = f"Жеребьёвка {draw_year} (Siberman {draw_year + 1}). Накоплено до неё — {current_value}."
    by_id = {a["id"]: a for a in batch["applicants"]}
    lists = build_lists(by_id, batch["picks"], batch["config"])
    placed = placement(lists, applicant["id"])
    section = None
    if placed:
        row = next(r for r in lists[placed[0]] if r["applicant_id"] == applicant["id"])
        section = row["section"]
        if section is None:
            return None, source, ["нельзя определить победителя без ёмкости зачёта"]
    invited = applicant["id"] in batch["offered"] or (
        section == "waitlist" and applicant["payment_status"] in ("pending", "unpaid", "paid"))
    paid_started = None
    if (section == "winner" or invited) and applicant["payment_status"] == "paid":
        event_year = draw_year + 1
        if event_year not in archive_years or person_id is None:
            return None, source, [
                f"нет достоверных данных о старте Siberman {event_year} после оплаты"]
        paid_started = (person_id, event_year) in started
    value, reason = next_accumulated(current_value, section, invited, applicant["payment_status"], paid_started)
    if value is None:
        issues.append(reason)
    source += f" {reason}."
    if paid_started is not None:
        source += f" Проверен протокол Siberman {draw_year + 1}."
    return value, source, issues


def _archived_accumulated(person_id: int, rows: list[dict], started: set[tuple],
                          archive_years: set[int]) -> tuple[int | None, str, list[str]]:
    """Rebuild a balance from the first draw in 2025 when all outcomes are known."""
    personal = [row for row in rows if row["person_id"] == person_id]
    if not personal:
        return None, "нет подтверждённой архивной жеребьёвки", [
            "нет подтверждённой предыдущей жеребьёвки с известным итогом"]
    by_year = defaultdict(list)
    for row in personal:
        by_year[int(row["draw_year"])].append(row)
    if any(len(items) != 1 for items in by_year.values()):
        return None, "несколько записей одного человека за год", [
            "история архивных жеребьёвок неоднозначна"]
    balance = 0
    sources = ["До первой жеребьёвки 2025 накопленных шансов — 0."]
    for year, items in sorted(by_year.items()):
        outcome = items[0]["outcome"]
        if outcome == "no_offer":
            balance += 1
            sources.append(f"Жеребьёвка {year}: слот не предложен, +1.")
        elif outcome == "unpaid":
            sources.append(f"Жеребьёвка {year}: не оплатил, без изменения.")
        elif year not in archive_years:
            return None, " ".join(sources), [f"нет результата Siberman {year} после оплаты"]
        elif (person_id, year) in started:
            balance = 0
            sources.append(f"Жеребьёвка {year}: оплатил и стартовал, обнуление.")
        else:
            balance += 1
            sources.append(f"Жеребьёвка {year}: оплатил и не стартовал, +1.")
    return balance, " ".join(sources), []


def chance_draft(year: int) -> bytes:
    """Excel-черновик для допущенных заявок race year N+1; ничего не записывает в draw_* таблицы."""
    conn = _connect()
    try:
        applicants = edb.admitted_for_draw(conn, year + 1)
        balance_decisions = ddb.load_balance_decisions(conn, [entry["id"] for entry in applicants])
        chance_reviews = ddb.load_entry_chance_reviews(conn, [entry["id"] for entry in applicants])
        current = ddb.load_applicants(conn, year)
        history = ddb.load_chance_history(conn, year)
        archive_results = ddb.load_archive_results(conn, year)
        identities = identity.decisions(conn, applicants, include_candidates=True)
        people = pdb.get_persons(
            conn, [result["person_id"] for result in identities.values() if result["person_id"] is not None]
        )
        external_links = ddb.load_external_start_links(conn)
        archived_draws = ddb.archive_draw_years(conn, year)
        archive = hall_data.load_entries(conn)
    finally:
        conn.close()
    if not applicants:
        raise DrawError(f"нет допущенных заявок на Siberman {year + 1}")
    duathlon_rows = _known_duathlon_starts()
    race24_rows = _known_24h_starts()

    started = {(r.person_id, r.year) for r in archive if r.person_id is not None and hall_data.is_start(r)}
    archive_years = {race.year for race in archive if race.year <= year}
    regions = load_localities()
    assigned_starts = defaultdict(set)
    for person_links in external_links.values():
        for field, refs in person_links.items():
            assigned_starts[field].update(refs)
    admission_keys = Counter(res["person_id"] for res in identities.values() if res["person_id"] is not None)
    rows = []
    for entry in applicants:
        fio = f"{entry['surname']} {entry['name']}".strip()
        key = plain_key(entry["surname"], entry["name"])
        raw = entry.get("raw") or {}
        issues, sources, reported, field_issues, review_notes = [], {}, {}, {}, {}
        resolved = identities[entry["id"]]
        person_id = resolved["person_id"]
        if person_id is None:
            issues.append("подтвердите личность в разделе «Заявки»")
        elif admission_keys[person_id] > 1:
            issues.append("несколько допущенных заявок одного человека")

        own_starts = defaultdict(set)
        if person_id is not None:
            for race in archive:
                if race.year <= year and race.person_id == person_id and hall_data.is_start(race):
                    own_starts[race.format].add(race.year)
        # Count a year once even when both formats appear in the archive.
        own_starts["relay"].difference_update(own_starts["individual"])
        counts = {}
        for fmt, field, form_key in (
            ("individual", "starts_individual", "siberman_individual_starts"),
            ("relay", "starts_relay", "siberman_relay_starts"),
        ):
            if person_id is not None:
                value = len(own_starts[fmt])
                category = "личный зачёт" if fmt == "individual" else "эстафета"
                years = ", ".join(map(str, sorted(own_starts[fmt])))
                sources[field] = (
                    f"Архив Siberman, {category}. Зачтены старты за {years}."
                    if years else f"Архив Siberman, {category}. Зачтённых стартов нет."
                )
            else:
                value = None
                possible_years = sorted({
                    race.year for race in archive
                    if race.year <= year and race.format == fmt and hall_data.is_start(race)
                    and plain_key(race.surname, race.name) == key
                })
                sources[field] = "нужна проверка личности по ФИО и дате рождения"
                if possible_years:
                    sources[field] += "; возможные годы по ФИО: " + ", ".join(map(str, possible_years))
            counts[field] = value
            reported[field] = _chance_count(raw, form_key)
            if value is None:
                issues.append(f"не удалось подтвердить историю стартов Siberman ({fmt})")
            elif reported[field] is not None and reported[field] != value:
                review = chance_reviews.get((entry["id"], field))
                if review and int(review["confirmed_value"]) == value:
                    review_notes[field] = review["note"]
                else:
                    reason = f"ответ формы по {field} не совпал с архивом"
                    field_issues[field] = reason
                    issues.append(reason)

        current_matches = [a for a in current if person_id is not None and a.get("person_id") == person_id
                           and a["format"] == entry["format"] and a.get("entry_id") in (None, entry["id"])]
        current_row = current_matches[0] if len(current_matches) == 1 else None
        if current_row:
            acc_value = int(current_row["draw_accumulated"])
            sources["draw_accumulated"] = (
                f"Загруженная таблица жеребьёвки {year} (Siberman {year + 1}). "
                f"В таблице указано {acc_value} накопленных шансов одной суммой."
            )
        else:
            acc_value, source, acc_issues = _accumulated_for(
                history, person_id, is_new=resolved["state"] == "new",
                archived_draws=archived_draws.get(person_id, []), started=started, archive_years=archive_years)
            if acc_value is None and person_id is not None and not any(
                a.get("person_id") == person_id for batch in history.values() for a in batch["applicants"]
            ):
                archived_value, archived_source, archived_issues = _archived_accumulated(
                    person_id, archive_results, started, archive_years)
                if archived_value is not None or any(r["person_id"] == person_id for r in archive_results):
                    acc_value, source, acc_issues = archived_value, archived_source, archived_issues
            decision = balance_decisions.get(entry["id"])
            if decision:
                acc_value = int(decision["balance"])
                source = f"Подтверждено организатором: {decision['reason']}"
                acc_issues = []
            sources["draw_accumulated"] = source
            if acc_issues:
                field_issues["draw_accumulated"] = "; ".join(acc_issues)
            issues.extend(acc_issues)
        past_draws = _chance_count(raw, "siberman_draw")
        if past_draws is not None:
            sources["draw_accumulated"] += f"; число участий в жеребьёвках по анкете: {past_draws}"

        confirmed_city = (people.get(person_id) or {}).get("city_manual") or ""
        city = confirmed_city or entry.get("city") or ""
        local, local_source = local_value(city, regions)
        if confirmed_city:
            local_source += "; город подтверждён в карточке участника"
        sources["is_local"] = local_source
        reported["is_local"] = _chance_count(raw, "is_local")
        if local is None:
            issues.append(f"город «{city or '—'}» требует классификации")

        person = next((candidate for candidate in resolved["candidates"] if candidate["id"] == person_id), None)
        birthdate = (person["birthdate"] or entry.get("birthdate")) if person else None
        external = {}
        for field, race, form_key, protocol in (
            ("duathlon_222", "Дуатлон 222", "222_starts", duathlon_rows),
            ("race_24h", "Суточная велогонка", "24h_starts", race24_rows),
        ):
            reported[field] = _chance_count(raw, form_key)
            links = external_links.get(person_id, {}).get(field, frozenset())
            external[field], sources[field], issue = external_start_bonus(
                protocol, race=race, name_key=key, birthdate=birthdate, reported=reported[field], through_year=year,
                links=links, assigned_elsewhere=assigned_starts[field] - links,
            )
            if issue:
                field_issues[field] = issue
                issues.append(issue)

        tattoo = _yes_no(raw, "tattoo")
        if tattoo is None and current_row:
            tattoo = int(current_row["tattoo"])
            sources["tattoo"] = "загруженная таблица организаторов"
        else:
            sources["tattoo"] = {
                1: "В заявке указано, что есть тату Siberman.",
                0: "В заявке указано, что тату Siberman нет.",
                None: "Ответ о тату в заявке не указан.",
            }[tattoo]
        reported["tattoo"] = tattoo
        if tattoo is None:
            issues.append("нет подтверждённого ответа о тату Siberman")

        rows.append({
            "entry_id": entry["id"], "fio": fio, "format": entry["format"],
            "gender": entry.get("gender"), "city": city,
            "relay_swim": entry.get("relay_swim"), "relay_bike": entry.get("relay_bike"),
            "relay_run": entry.get("relay_run"),
            "extras": {**counts, **external, "draw_accumulated": acc_value, "is_local": local, "tattoo": tattoo},
            "sources": sources, "reported": reported, "issues": issues, "field_issues": field_issues,
            "review_notes": review_notes,
        })
    return build_chances_workbook(rows)


# ── Бэкап всей жеребьёвки в Excel ───────────────────────────────────────────

AUDIT_LABELS = {"replace_pick": "исправление", "cancel_pick": "отмена", "payment": "оплата",
                "payment_comment": "комментарий к оплате", "auto_invite": "приглашение из листа"}
CONFIG_LABELS = (("capacity_men", "Мест: мужчины"), ("capacity_women", "Мест: женщины"),
                 ("capacity_relay", "Мест: эстафеты"), ("quota_repeat", "Квота повторных"),
                 ("quota_novice", "Квота новичков"), ("auto_invite_until", "Автопередача до"),
                 ("current_round", "Текущий раунд"), ("imported_at", "Таблица загружена"))


def _sheet(wb: Workbook, title: str, columns: tuple, rows: list[list]) -> None:
    ws = wb.create_sheet(title)
    ws.append([t for t, _ in columns])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for r in rows:
        ws.append(r)
        for cell in ws[ws.max_row]:
            if cell.data_type == "f":   # «=…» из формы Тильды — текст, не формула
                cell.data_type = "s"
    for i, (_, width) in enumerate(columns, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions


def draw_backup(year: int) -> bytes:
    """Весь ход жеребьёвки: каждая запись по очерёдности вытягивания (исправление — сразу за исправленной,
    отменённые тоже), итоговые списки, журнал действий и параметры — чтобы восстановить картину без БД."""
    conn = _connect()
    try:
        snap = _snapshot(conn, year)
        audit = ddb.load_year_audit(conn, year)
        contacts = ddb.entry_contacts(conn, year)
    finally:
        conn.close()
    by_id = {a["id"]: a for a in snap["applicants"]}
    contact_of = lambda aid: contact_for(by_id[aid], contacts) or {"email": "", "phone": ""}  # noqa: E731
    pick_by_id = {p["id"]: p for p in snap["picks"]}
    placed = {r["pick_id"]: r for rows in snap["lists"].values() for r in rows}
    fio_of = lambda aid: _fio(by_id[aid]) if aid in by_id else ""  # noqa: E731

    def status(p):
        if p["replaced_by"]:
            return f"исправлено → {fio_of(pick_by_id[p['replaced_by']]['applicant_id'])}"
        return "отменено" if p["cancelled_at"] else "в списке"

    course = []
    for i, p in enumerate(sorted(snap["picks"], key=lambda p: (p["position_key"], p["id"])), start=1):
        a, row = by_id[p["applicant_id"]], placed.get(p["id"])
        course.append([i, p["created_at"], ROUND_LABELS[p["round"]], _fio(a), a["city"],
                       CATEGORY_LABELS[p["category"]], row["position"] if row else "",
                       SECTION_LABELS[row["section"]] if row else "", "да" if a["is_wildcard"] else "",
                       status(p), p["cancelled_at"] or ""])
    final = [[CATEGORY_LABELS[c], r["position"], SECTION_LABELS[r["section"]], f"{r['surname']} {r['name']}".strip(),
              r["city"], contact_of(r["applicant_id"])["email"], contact_of(r["applicant_id"])["phone"],
              "да" if r["is_wildcard"] else "", ROUND_LABELS[r["round"]], r["created_at"],
              PAYMENT_LABELS[r["payment_status"]], by_id[r["applicant_id"]]["payment_comment"] or ""]
             for c in CATEGORIES for r in snap["lists"][c]]
    log_rows = []
    for x in audit:
        old, new = x["old_value"], x["new_value"]
        if x["action"] == "replace_pick":
            old, new = fio_of(int(old)) if old.isdigit() else old, fio_of(int(new)) if new.isdigit() else new
        elif x["action"] in ("payment", "auto_invite"):
            old, new = PAYMENT_LABELS.get(old, old), PAYMENT_LABELS.get(new, new)
        log_rows.append([x["created_at"], AUDIT_LABELS.get(x["action"], x["action"]), fio_of(x["applicant_id"]),
                         old, new, fio_of(x["ref_applicant_id"]) if x["ref_applicant_id"] else "", x["admin_user"]])
    cfg = snap["config"]
    params = [[label, ROUND_LABELS.get(cfg[k], cfg[k]) if k == "current_round" else cfg.get(k)]
              for k, label in CONFIG_LABELS]
    params.append(["Выгружено", datetime.datetime.now().replace(microsecond=0)])

    wb = Workbook()
    wb.remove(wb.active)
    _sheet(wb, "Ход жеребьёвки", (("№", 6), ("Время", 20), ("Раунд", 14), ("Фамилия Имя", 28), ("Город", 18),
                                  ("Зачёт", 11), ("Место", 7), ("Раздел", 15), ("Wild card", 10), ("Статус", 34),
                                  ("Отменено / исправлено", 20)), course)
    _sheet(wb, "Итог", (("Зачёт", 11), ("№", 5), ("Раздел", 15), ("Фамилия Имя", 28), ("Город", 18),
                        ("E-mail", 28), ("Телефон", 18), ("Wild card", 10), ("Раунд", 14), ("Время", 20), ("Оплата", 18), ("Комментарий", 30)), final)
    _sheet(wb, "Журнал действий", (("Время", 20), ("Действие", 22), ("Участник", 28), ("Было", 28),
                                   ("Стало", 28), ("Связан с", 28), ("Кто", 14)), log_rows)
    _sheet(wb, "Параметры", (("Параметр", 22), ("Значение", 22)), params)
    for ws in wb.worksheets:
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                if isinstance(cell.value, datetime.datetime):
                    cell.number_format = "DD.MM.YYYY HH:MM:SS"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ── Страница ведущих (секретная ссылка) ──────────────────────────────────────

HOST_FIELDS = ("id", "format", "surname", "name", "gender", "city", "pool", "is_wildcard", "chances",
               "starts_individual", "starts_relay", "draw_accumulated", "is_local", "duathlon_222", "race_24h",
               "tattoo", "relay_swim", "relay_bike", "relay_run", "wildcard_reason", "results_text")


def host_token(year: int) -> str:
    """Ключ ссылки ведущих: HMAC от SECRET_KEY — не хранится в БД, у каждого года свой."""
    return hmac.new(settings.SECRET_KEY.encode(), f"draw-host:{year}".encode(), hashlib.sha256).hexdigest()[:32]


def host_token_ok(year: int, token: str) -> bool:
    return hmac.compare_digest(token or "", host_token(year))


def match_person(a: dict, by_key: dict):
    """Человек реестра по ФИ заявки (в любом порядке); тёзки в реестре или нет такого — None."""
    for key in (plain_key(a["surname"], a["name"]), plain_key(a["name"], a["surname"])):
        if key in by_key:
            return by_key[key]
    return None


def _athlete_brief(person_id) -> dict | None:
    """Со страницы спортсмена: финиши, лучший результат гонки, рейтинг, действующие рекорды."""
    if person_id is None:
        return None
    try:
        page = hall_service.athlete(person_id)
    except HallUnavailable:
        return None
    if not page:
        return None
    best = next((b for b in page["best"] if b["seg"] == "race"), None)
    return {"id": person_id, "slug": page["person"]["slug"], "summary": page["summary"], "best_race": best,
            "best_place": page["best_place"], "rating": page["rating"]}


def _build_host_state(year: int, snap: dict) -> dict:
    by_id = {a["id"]: a for a in snap["applicants"]}
    drawn = [by_id[r["applicant_id"]] for rows in snap["lists"].values() for r in rows]
    conn = _connect()
    try:
        histories = ddb.linked_histories(conn, drawn)
    finally:
        conn.close()
    people = {a["id"]: {**{k: a[k] for k in HOST_FIELDS}, "history": histories[a["id"]],
                        "athlete": _athlete_brief(a.get("person_id"))} for a in drawn}
    active = [p for p in snap["picks"] if p["cancelled_at"] is None]
    return {
        "year": year, "current_round": snap["config"]["current_round"], "round_labels": ROUND_LABELS,
        "category_labels": CATEGORY_LABELS,
        "lists": {c: [{k: r[k] for k in ("applicant_id", "position", "section", "round", "is_wildcard")}
                      for r in rows] for c, rows in snap["lists"].items()},
        "people": people,
        "last": max(active, key=lambda p: p["id"])["applicant_id"] if active else None,
    }


def host_state(year: int) -> dict:
    """Страница ведущих: зачёты, карточки всех вытянутых (заявка, история Siberman, страница спортсмена),
    последний вытянутый. Пересчитывается только при изменении жеребьёвки (версия снимка)."""
    snap = _cached_snapshot(year)
    hit = _host_cache.get(year)
    if hit and hit[0] == snap["version"]:
        return hit[1]
    state = _build_host_state(year, snap)
    with _lock:
        _host_cache[year] = (snap["version"], state)
    return state


# ── Чтение: публика (кэш) ───────────────────────────────────────────────────

def _fresh(hit, now: float) -> bool:
    return bool(hit) and now - hit[1] < CACHE_TTL_S


def _store(year: int, version: int, snap: dict) -> None:
    """Не затираем более новую версию более старой (запись из соседнего потока/воркера)."""
    with _lock:
        cur = _cache.get(year)
        if cur is None or cur[0] <= version:
            _cache[year] = (version, time.monotonic(), snap)


def _cached_snapshot(year: int) -> dict:
    hit = _cache.get(year)
    if _fresh(hit, time.monotonic()):
        return hit[2]
    lock = _year_lock(year)  # single-flight: на промах кэша — один запрос в БД на воркер
    if not lock.acquire(blocking=False):
        if hit:  # кто-то уже обновляет — не ждём, отдаём прошлый снимок
            return hit[2]
        lock.acquire()
    try:
        hit = _cache.get(year)
        if _fresh(hit, time.monotonic()):
            return hit[2]
        try:
            conn = _connect()
            try:
                if hit and hit[0] == ddb.get_version(conn, year):
                    snap = hit[2]
                else:
                    snap = _snapshot(conn, year, create=False)
                    snap["version"] = snap["config"]["version"]
            finally:
                conn.close()
        except (DrawError, mysql.connector.Error) as e:
            if hit:
                log.warning("draw %s: БД недоступна, отдаём прошлый снимок: %s", year, e)
                _store(year, hit[0], hit[2])  # отметка времени — не долбим БД чаще CACHE_TTL_S
                return hit[2]
            if isinstance(e, DrawError):
                raise
            raise DrawUnavailable("БД недоступна") from e
        _store(year, snap["version"], snap)
    finally:
        lock.release()
    _ensure_probabilities(snap)
    return snap


def _ensure_probabilities(snap: dict) -> None:
    """Пересчёт вероятностей в фоне при смене версии; публика видит последний готовый."""
    year, version = snap["year"], snap["version"]
    with _lock:
        done = _probs.get(year)
        if (done and done[0] == version) or year in _probs_running:
            return
        _probs_running.add(year)

    def run():
        try:
            probs = win_probabilities(snap["applicants"], snap["lists"], snap["config"],
                                      snap["config"]["current_round"], sims=SIMS)
        except Exception:
            log.exception("draw %s: расчёт вероятностей упал (версия %s)", year, version)
            probs = None  # (version, None): не перезапускаем каждую секунду
        with _lock:
            done = _probs.get(year)
            if done is None or done[0] <= version:
                _probs[year] = (version, probs)
            _probs_running.discard(year)

    threading.Thread(target=run, daemon=True).start()


def _last_row(snap: dict) -> dict | None:
    active = [p for p in snap["picks"] if p["cancelled_at"] is None]
    if not active:
        return None
    last_pick = max(active, key=lambda p: p["id"])
    for c, rows in snap["lists"].items():
        for r in rows:
            if r["pick_id"] == last_pick["id"]:
                return {**r, "category": c, "created_at_epoch": last_pick.get("created_at_epoch")}
    return None


def _aquarium_group(a: dict, rnd: int) -> str:
    if a["format"] == "relay":
        return "relay"
    if rnd >= 4:
        return "individual"
    if a["is_wildcard"]:  # необъявленный WC выглядит как обычный участник своей группы
        return "repeat" if a["starts_individual"] > 0 else "novice"
    return a["pool"]


def public_state(year: int) -> dict:
    """Публично: без признака wild card. Необъявленные WC в аквариуме как обычные участники своей
    группы; вероятности скрыты у всех, пока объявлены не все WC (иначе WC вычислялись бы по цифре).
    Готовый ответ кэшируется по (версия снимка, версия вероятностей) — вызывающий его не меняет."""
    snap = _cached_snapshot(year)
    done = _probs.get(year)
    key = (snap["version"], done[0] if done else None)
    with _lock:
        hit = _state_cache.get(year)
    if hit and hit[0] == key:
        return hit[1]
    state = _build_public_state(year, snap, done)
    with _lock:
        _state_cache[year] = (key, state)
    return state


def _build_public_state(year: int, snap: dict, done) -> dict:
    cfg, rnd = snap["config"], snap["config"]["current_round"]
    probs = done[1] if done else None
    placed = {r["applicant_id"] for rows in snap["lists"].values() for r in rows}
    people = [a for a in snap["applicants"] if a["id"] not in placed]
    if any(a["is_wildcard"] for a in people):
        probs = None
    group_keys = ["relay"] + (["individual"] if rnd >= 4 else ["repeat", "novice"])
    groups = []
    for key in group_keys:
        members = [a for a in people if _aquarium_group(a, rnd) == key]
        label, color = AQUARIUM_GROUPS[key]
        groups.append({"key": key, "label": label, "color": color, "people": len(members),
                       "balls": sum(a["chances"] for a in members)})
    order = {k: i for i, k in enumerate(group_keys)}
    people.sort(key=lambda a: (order[_aquarium_group(a, rnd)], -a["chances"], a["surname"], a["name"]))
    last = _last_row(snap)
    picked_at = last.get("created_at_epoch") if last else None
    return {
        "year": year, "round": rnd, "round_label": ROUND_LABELS[rnd],
        "recent_pick_until_ms": (int(picked_at) + RECENT_PICK_SECONDS) * 1000 if picked_at is not None else None,
        "capacities": {c: cfg[f"capacity_{c}"] for c in CATEGORIES},
        "lists": {c: [{
            "position": r["position"], "surname": r["surname"], "name": r["name"], "city": r["city"],
            "section": r["section"], "status": PAYMENT_ICONS[r["payment_status"]],
            "is_last": last is not None and r["pick_id"] == last["pick_id"],
        } for r in rows] for c, rows in snap["lists"].items()},
        "aquarium": {"groups": groups, "people": [{
            "surname": a["surname"], "name": a["name"], "city": a["city"], "chances": a["chances"],
            "group": _aquarium_group(a, rnd), "probability": None if probs is None else probs.get(a["id"]),
        } for a in people]},
    }


# ── Фиды vMix ───────────────────────────────────────────────────────────────

def feed_rows(year: int, name: str) -> list[dict]:
    snap = _cached_snapshot(year)
    cfg = snap["config"]
    if name in CATEGORIES:
        cap = cfg[f"capacity_{name}"]
        rows = snap["lists"][name]
        out = [{"num": r["position"], "name": _fio(r), "city": r["city"], "section": SECTION_LABELS[r["section"]]}
               for r in rows]
        for i in range(len(rows) + 1, (cap or 0) + 1):
            out.append({"num": i, "name": "", "city": "", "section": SECTION_LABELS["winner"]})
        if not out:  # места не заданы и список пуст: одна пустая строка для настройки колонок в vMix
            out.append({"num": "", "name": "", "city": "", "section": ""})
        return out
    if name == "wildcard":
        wc = sorted(({**r, "category": c} for c, rows in snap["lists"].items() for r in rows if r["is_wildcard"]),
                    key=lambda r: r["position_key"])
        if not wc:
            return [{"num": "", "name": "", "city": "", "category": ""}]
        return [{"num": i, "name": _fio(r), "city": r["city"], "category": CATEGORY_LABELS[r["category"]]}
                for i, r in enumerate(wc, start=1)]
    if name == "last":
        last = _last_row(snap)
        if last is None:  # одна пустая строка: режиссёр настроит колонки Data Source в vMix до эфира
            return [{"name": "", "city": "", "category": "", "num": "", "round": ""}]
        return [{"name": _fio(last), "city": last["city"], "category": CATEGORY_LABELS[last["category"]],
                 "num": last["position"], "round": ROUND_LABELS[last["round"]]}]
    raise DrawError("нет такого фида")


# Оверлеи для vMix (готовая инфографика по макетам дизайнера): название зачёта на плашке слева.
OVERLAY_LABELS = {"men": "Индивидуальный зачёт. Мужчины", "women": "Индивидуальный зачёт. Женщины",
                  "relay": "Эстафетный зачёт", "wildcard": "Wild card"}


def overlay_rows(year: int, name: str) -> dict:
    """Строки оверлея: все номера сразу (эстафеты — по числу эстафетных заявок, но не меньше мест;
    wild card — по числу wild card), имя — когда вытянут; раздел — победитель / лист ожидания / wild card."""
    if name not in OVERLAY_LABELS:
        raise DrawError("нет такого оверлея")
    snap = _cached_snapshot(year)
    if name == "wildcard":
        drawn = sorted((r for rows in snap["lists"].values() for r in rows if r["is_wildcard"]),
                       key=lambda r: r["position_key"])
        rows = [{"num": i, "name": _fio(r), "section": "wildcard"} for i, r in enumerate(drawn, start=1)]
        total = sum(1 for a in snap["applicants"] if a["is_wildcard"])
        rows += [{"num": i, "name": "", "section": "wildcard"} for i in range(len(rows) + 1, total + 1)]
    else:
        cap = snap["config"][f"capacity_{name}"] or 0
        rows = [{"num": r["position"], "name": _fio(r), "section": r["section"] or "winner"} for r in snap["lists"][name]]
        total = max(cap, sum(1 for a in snap["applicants"] if category_of(a) == name))
        rows += [{"num": i, "name": "", "section": "winner" if i <= cap else "waitlist"}
                 for i in range(len(rows) + 1, total + 1)]
    return {"label": OVERLAY_LABELS[name], "rows": rows}


def to_csv(rows: list[dict], columns: tuple) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(columns), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return "\ufeff" + buf.getvalue()
