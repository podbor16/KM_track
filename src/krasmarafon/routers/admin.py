"""
Admin API роутер — управление конфигами событий и загрузчиком результатов.
Все endpoints требуют авторизации через cookie-сессию.
"""

import asyncio
import json
import logging
import pickle
import secrets
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

import yaml
from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from src.krasmarafon.models.startlist import (
    LeadPatch, LeadAdminItem, LeadsAdminResponse,
    LeadImportPreviewRow, LeadImportPreviewResponse, LeadImportApplyResponse,
    LeadImportFailedRow, LeadImportDeleteRow,
)
from src.krasmarafon.models.age_groups import AgeGroupBulkSave, AgeGroupConfig, AgeGroupCreate, AgeGroupMode, AgeGroupPatch
from src.krasmarafon.models.participant_photos import DbEvent, ParticipantPhoto, ParticipantPhotoUpsert

from src.config import settings
from src.config.event_loader import (
    get_active_event,
    get_athlete_cabinet_enabled,
    get_history_enabled,
    get_maintenance_enabled,
    invalidate_events_cache,
    load_events_cached,
    set_active_event_override,
    set_athlete_cabinet_enabled,
    set_history_enabled,
    set_maintenance_enabled,
)
from src.core.auth import api_require_auth
from src.krasmarafon.services import athlete_claims, athlete_requests

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Admin"])

BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent
EVENTS_DIR = BASE_DIR / "config" / "events"
PRESETS_DIR = BASE_DIR / "config" / "copernico"
LOADERS_DIR = BASE_DIR / "config" / "loader"

# Pending-файлы bulk-импорта Tilda — общий для всех воркеров gunicorn,
# как аналогичный паттерн у Siberman-загрузчика (src/siberman/router.py:52)
_LEADS_IMPORT_PENDING_DIR = Path(tempfile.gettempdir()) / "leads_import_pending"
_LEADS_IMPORT_PENDING_DIR.mkdir(exist_ok=True)


# ---------------------------------------------------------------------------
# Хелперы
# ---------------------------------------------------------------------------


def _systemctl(action: str, name: str) -> tuple[bool, str]:
    """sudo systemctl {action} km_race_loader@{name}.service"""
    try:
        r = subprocess.run(
            ["sudo", "systemctl", action, f"km_race_loader@{name}.service"],
            capture_output=True, text=True, timeout=10,
        )
        return r.returncode == 0, (r.stdout + r.stderr).strip()
    except Exception as e:
        return False, str(e)


def _event_file(code: str) -> Optional[Path]:
    """Находит YAML-файл события по code (имя файла может не совпадать с code)."""
    exact = EVENTS_DIR / f"{code}.yaml"
    if exact.exists():
        return exact
    for f in EVENTS_DIR.glob("*.yaml"):
        try:
            data = yaml.safe_load(f.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("code") == code:
                return f
        except Exception:
            pass
    return None


def _loader_for_event(event_code: str) -> Optional[str]:
    """Ищет config/loader/*.env, чей LOADER_CONFIG указывает на YAML с данным code."""
    for f in LOADERS_DIR.glob("*.env"):
        for line in f.read_text(encoding="utf-8").splitlines():
            if not line.startswith("LOADER_CONFIG="):
                continue
            yaml_path = BASE_DIR / line.split("=", 1)[1].strip()
            try:
                data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if isinstance(data, dict) and data.get("code", yaml_path.stem) == event_code:
                return f.stem
    return None


def _loader_autostart_enabled(loader_name: str) -> bool:
    """По умолчанию запускать загрузчик при активации события; разрешать отказ в .env."""
    env_file = LOADERS_DIR / f"{loader_name}.env"
    for line in env_file.read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip() == "LOADER_AUTOSTART":
            return value.strip().strip('"\'').lower() not in {"0", "false", "no", "off"}
    return True


def _loader_event_code(loader_name: str) -> Optional[str]:
    """Извлекает event_code из config/loader/{loader_name}.env, читая поле code из YAML."""
    env_file = LOADERS_DIR / f"{loader_name}.env"
    if not env_file.exists():
        return None
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if line.startswith("LOADER_CONFIG="):
            yaml_path = BASE_DIR / line.split("=", 1)[1].strip()
            try:
                data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("code"):
                    return data["code"]
            except Exception:
                pass
            return yaml_path.stem
    return None


def _reload_settings() -> None:
    invalidate_events_cache()
    events = load_events_cached()
    active = get_active_event(events)
    settings.EVENTS = events
    if active:
        settings.CURRENT_EVENT = active.code


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class YamlBody(BaseModel):
    yaml: str


# ---------------------------------------------------------------------------
# История участия (/history, /athlete-profile) — временный переключатель
# ---------------------------------------------------------------------------


@router.get("/api/admin/history-status")
async def get_history_status(user: str = Depends(api_require_auth)) -> dict:
    return {"enabled": get_history_enabled()}


@router.post("/api/admin/history-toggle")
async def toggle_history(enabled: bool, user: str = Depends(api_require_auth)) -> dict:
    set_history_enabled(enabled)
    return {"enabled": enabled}


# ---------------------------------------------------------------------------
# Личный кабинет спортсмена (/me) — до анонса виден только вошедшим в админку
# ---------------------------------------------------------------------------


@router.get("/api/admin/athlete-cabinet-status")
async def get_athlete_cabinet_status(user: str = Depends(api_require_auth)) -> dict:
    return {"enabled": get_athlete_cabinet_enabled()}


@router.post("/api/admin/athlete-cabinet-toggle")
async def toggle_athlete_cabinet(enabled: bool, user: str = Depends(api_require_auth)) -> dict:
    set_athlete_cabinet_enabled(enabled)
    return {"enabled": enabled}


@router.get("/api/admin/athlete-cabinet-duplicates")
async def get_athlete_cabinet_duplicates(user: str = Depends(api_require_auth)) -> dict:
    return {"accounts": await run_in_threadpool(athlete_claims.duplicate_accounts)}


class AthleteRequestResolve(BaseModel):
    action: str
    answer: str = ""
    client_id: Optional[int] = None


@router.get("/api/admin/athlete-requests")
async def list_athlete_requests(status: str = "new", user: str = Depends(api_require_auth)) -> dict:
    return {"requests": await run_in_threadpool(athlete_requests.list_requests, status)}


@router.get("/api/admin/athlete-requests/count")
async def count_athlete_requests(user: str = Depends(api_require_auth)) -> dict:
    return {"count": await run_in_threadpool(athlete_requests.count_new)}


@router.post("/api/admin/athlete-requests/{request_id}/resolve")
async def resolve_athlete_request(
    request_id: int, body: AthleteRequestResolve, background: BackgroundTasks,
    user: str = Depends(api_require_auth),
) -> dict:
    try:
        info = await run_in_threadpool(
            athlete_requests.resolve, request_id, body.action, user, body.answer, body.client_id)
    except athlete_requests.RequestError as e:
        raise HTTPException(status_code=400, detail=e.code)
    background.add_task(athlete_requests.notify_resolved, info)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Заглушка технических работ (все публичные URL кроме админки) — см.
# app.py::maintenance_mode_middleware
# ---------------------------------------------------------------------------


@router.get("/api/admin/maintenance-status")
async def get_maintenance_status(user: str = Depends(api_require_auth)) -> dict:
    return {"enabled": get_maintenance_enabled()}


@router.post("/api/admin/maintenance-toggle")
async def toggle_maintenance(enabled: bool, user: str = Depends(api_require_auth)) -> dict:
    set_maintenance_enabled(enabled)
    return {"enabled": enabled}


# ---------------------------------------------------------------------------
# Events API
# ---------------------------------------------------------------------------


@router.get("/api/admin/events")
async def list_events(user: str = Depends(api_require_auth)) -> list[dict]:
    result = []
    for code, ev in settings.EVENTS.items():
        db_event_ids = [
            {"db_event_id": d.db_event_id, "distance": d.distance}
            for d in ev.distances
            if d.db_event_id is not None
        ]
        result.append({
            "code": code,
            "name": ev.name,
            "is_active": (code == settings.CURRENT_EVENT),
            "db_event_ids": db_event_ids,
        })
    return result


@router.get("/api/admin/events/{code}/yaml")
async def get_event_yaml(code: str, user: str = Depends(api_require_auth)) -> dict:
    path = _event_file(code)
    if not path:
        raise HTTPException(status_code=404, detail=f"Конфиг события '{code}' не найден")
    return {"yaml": path.read_text(encoding="utf-8")}


@router.put("/api/admin/events/{code}/yaml")
async def save_event_yaml(
    code: str, body: YamlBody, user: str = Depends(api_require_auth)
) -> dict:
    path = _event_file(code)
    if not path:
        raise HTTPException(status_code=404, detail=f"Конфиг события '{code}' не найден")
    try:
        yaml.safe_load(body.yaml)
    except yaml.YAMLError as e:
        raise HTTPException(status_code=400, detail=f"Невалидный YAML: {e}")
    path.write_text(body.yaml, encoding="utf-8")
    _reload_settings()
    return {"status": "ok"}


@router.post("/api/admin/events/{code}/activate")
async def activate_event(code: str, user: str = Depends(api_require_auth)) -> dict:
    if code not in settings.EVENTS:
        raise HTTPException(status_code=404, detail=f"Событие '{code}' не найдено")

    # Остановить старый загрузчик
    old_code = settings.CURRENT_EVENT
    old_loader = _loader_for_event(old_code)
    if old_loader:
        _systemctl("stop", old_loader)

    # Активное событие хранится вне git (config/active_event.local), а не в самих
    # YAML — иначе очередной деплой (git checkout) затирал бы переключение из /admin.
    set_active_event_override(code)
    _reload_settings()

    # Запустить новый загрузчик
    new_loader = _loader_for_event(code)
    loader_started = False
    loader_output = ""
    if new_loader and _loader_autostart_enabled(new_loader):
        ok, loader_output = _systemctl("start", new_loader)
        loader_started = ok
    elif new_loader:
        loader_output = "Автозапуск загрузчика отключён в его конфиге"

    return {
        "status": "ok",
        "active_event": code,
        "loader_started": loader_started,
        "loader_name": new_loader,
        "loader_output": loader_output,
    }


# ---------------------------------------------------------------------------
# Presets API
# ---------------------------------------------------------------------------


@router.get("/api/admin/presets")
async def list_presets(user: str = Depends(api_require_auth)) -> list[str]:
    return sorted(f.stem for f in PRESETS_DIR.glob("*.yaml") if not f.stem.startswith("tri_"))


@router.get("/api/admin/presets/{name}/yaml")
async def get_preset_yaml(name: str, user: str = Depends(api_require_auth)) -> dict:
    path = PRESETS_DIR / f"{name}.yaml"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Пресет '{name}' не найден")
    return {"yaml": path.read_text(encoding="utf-8")}


@router.put("/api/admin/presets/{name}/yaml")
async def save_preset_yaml(
    name: str, body: YamlBody, user: str = Depends(api_require_auth)
) -> dict:
    path = PRESETS_DIR / f"{name}.yaml"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Пресет '{name}' не найден")
    try:
        yaml.safe_load(body.yaml)
    except yaml.YAMLError as e:
        raise HTTPException(status_code=400, detail=f"Невалидный YAML: {e}")
    path.write_text(body.yaml, encoding="utf-8")
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Loader API
# ---------------------------------------------------------------------------


@router.get("/api/admin/loader")
async def loader_status(user: str = Depends(api_require_auth)) -> list[dict]:
    result = []
    for env_file in sorted(LOADERS_DIR.glob("*.env")):
        name = env_file.stem
        if name.startswith("tri_"):  # tri loaders управляются через /tri/admin
            continue
        event_code = _loader_event_code(name)
        event_name = settings.EVENTS.get(event_code, None)
        ok, _ = _systemctl("is-active", name)
        result.append({
            "name": name,
            "event_code": event_code,
            "event_name": event_name.name if event_name else event_code,
            "status": "active" if ok else "inactive",
        })
    return result


@router.post("/api/admin/loader/{name}/start")
async def loader_start(name: str, user: str = Depends(api_require_auth)) -> dict:
    ok, output = _systemctl("start", name)
    return {"status": "ok" if ok else "error", "output": output}


@router.post("/api/admin/loader/{name}/stop")
async def loader_stop(name: str, user: str = Depends(api_require_auth)) -> dict:
    ok, output = _systemctl("stop", name)
    return {"status": "ok" if ok else "error", "output": output}


@router.post("/api/admin/loader/{name}/init")
async def loader_init(name: str, user: str = Depends(api_require_auth)) -> dict:
    """Запустить загрузчик в режиме --init (первичный INSERT участников из Copernico)."""
    import sys

    env_file = LOADERS_DIR / f"{name}.env"
    if not env_file.exists():
        raise HTTPException(status_code=404, detail=f"Конфиг загрузчика '{name}' не найден")

    config_path, distance = None, None
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if line.startswith("LOADER_CONFIG="):
            config_path = line.split("=", 1)[1].strip()
        elif line.startswith("LOADER_DISTANCE="):
            distance = line.split("=", 1)[1].strip().strip('"')

    if not config_path or not distance:
        raise HTTPException(status_code=400, detail="Не найдены LOADER_CONFIG или LOADER_DISTANCE в .env файле")

    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(BASE_DIR / "load_race_results.py"),
            "--config", config_path,
            "--distance", distance,
            "--init",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(BASE_DIR),
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=180)
        output = (stdout + stderr).decode("utf-8", errors="replace")

        inserted = 0
        orphaned = []
        for line in output.splitlines():
            if "Вставлено:" in line:
                try:
                    inserted = int(line.split("Вставлено:")[1].split()[0])
                except Exception:
                    pass
            if "ОСИРОТЕВШИЙ:" in line:
                orphaned.append(line.split("ОСИРОТЕВШИЙ:")[1].strip())

        success = proc.returncode == 0
        return {
            "status": "ok" if success else "error",
            "inserted": inserted,
            "orphaned": orphaned,
            "output": output[-3000:],
        }
    except asyncio.TimeoutError:
        return {"status": "error", "inserted": 0, "orphaned": [], "output": "Timeout: Copernico API не ответил за 3 минуты"}
    except Exception as e:
        return {"status": "error", "inserted": 0, "orphaned": [], "output": str(e)}


# ---------------------------------------------------------------------------
# Leads API
# ---------------------------------------------------------------------------

@router.get("/api/admin/leads/meta")
async def leads_meta(
    event_name: Optional[str] = None,
    event_year: Optional[int] = None,
    user: str = Depends(api_require_auth),
) -> dict:
    """Distinct значения для каскадных фильтров."""
    from src.analytics.db_results import get_leads_filter_options
    return await asyncio.get_event_loop().run_in_executor(
        None,
        lambda: get_leads_filter_options(event_name=event_name, event_year=event_year),
    )


@router.get("/api/admin/leads")
@router.post("/api/admin/leads")
async def list_leads(
    request: Request,
    event_id: Optional[int] = None,
    event_name: Optional[str] = None,
    event_year: Optional[int] = None,
    event_distance: Optional[str] = None,
    is_duplicate: Optional[bool] = None,
    is_name_suspicious: Optional[bool] = None,
    search: Optional[str] = None,
    refund: Optional[bool] = None,
    offset: int = 0,
    limit: int = Query(default=100, le=500),
    user: str = Depends(api_require_auth),
) -> dict:
    """Постраничный список лидов с фильтрацией и поиском."""
    from src.analytics.db_results import get_leads_admin, count_leads_admin

    if request.method == "POST":
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get("search"), str):
            raise HTTPException(status_code=422, detail="Ожидается строка поиска")
        search = body["search"]

    kw = dict(
        event_id=event_id, event_name=event_name, event_year=event_year,
        event_distance=event_distance, is_duplicate=is_duplicate,
        is_name_suspicious=is_name_suspicious, search=search, refund=refund,
    )
    # Последовательно — избегаем одновременного захвата двух соединений из пула
    rows = await asyncio.get_event_loop().run_in_executor(
        None, lambda: get_leads_admin(**kw, offset=offset, limit=limit)
    )
    total = await asyncio.get_event_loop().run_in_executor(
        None, lambda: count_leads_admin(**kw)
    )
    items = [LeadAdminItem.model_validate(r) for r in rows]
    return LeadsAdminResponse(items=items, count=len(items), total=total, offset=offset, limit=limit).model_dump()


@router.patch("/api/admin/leads/{lead_id}")
async def patch_lead(
    lead_id: int,
    body: LeadPatch,
    user: str = Depends(api_require_auth),
) -> dict:
    """Частичное обновление лида по leads.id."""
    from src.analytics.db_results import update_lead

    fields = body.non_null_fields()
    if not fields:
        raise HTTPException(status_code=422, detail="Нет полей для обновления")
    try:
        updated = await asyncio.get_event_loop().run_in_executor(
            None, lambda: update_lead(lead_id, fields, user)
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Лид {lead_id} не найден")
    relink = updated.pop("relink", None)
    return {**LeadAdminItem.model_validate(updated).model_dump(), "relink": relink}


@router.post("/api/admin/leads/{lead_id}/relink-preview")
async def relink_preview(
    lead_id: int,
    body: LeadPatch,
    user: str = Depends(api_require_auth),
) -> dict:
    """Что сделает «Изменить» с карточкой заявки при новых ФИ/ДР (без записи): none | move | rename | new_card | skip."""
    from src.analytics.db_pool import get_pooled_connection
    from src.analytics.dq_actions import plan_relink

    def run():
        conn = get_pooled_connection()
        if not conn:
            raise RuntimeError("нет соединения с БД")
        try:
            return plan_relink(conn, "leads", lead_id, new=body.non_null_fields())
        finally:
            conn.close()

    try:
        return await asyncio.get_event_loop().run_in_executor(None, run)
    except ValueError as e:
        raise HTTPException(status_code=404 if "нет строки" in str(e) else 422, detail=str(e))


@router.post("/api/admin/leads/{lead_id}/main")
async def make_lead_main(lead_id: int, user: str = Depends(api_require_auth)) -> dict:
    """«Сделать основной»: остальные заявки человека на эту дистанцию становятся дублями."""
    from src.analytics.db_results import set_lead_main

    client_id = await asyncio.get_event_loop().run_in_executor(None, lambda: set_lead_main(lead_id))
    if client_id is None:
        raise HTTPException(status_code=404, detail=f"Заявка {lead_id} не найдена")
    return {"status": "ok"}


@router.post("/api/admin/leads/{lead_id}/refund")
async def mark_lead_refund(lead_id: int, refund: bool = True, user: str = Depends(api_require_auth)) -> dict:
    """«Возврат» / «Снять возврат» вручную (импорт ручную пометку не снимает)."""
    from src.analytics.db_results import set_lead_refund

    if not await asyncio.get_event_loop().run_in_executor(None, lambda: set_lead_refund(lead_id, refund)):
        raise HTTPException(status_code=404, detail=f"Заявка {lead_id} не найдена")
    return {"status": "ok"}


@router.post("/api/admin/leads/{lead_id}/elite")
async def mark_lead_elite(lead_id: int, elite: bool = True, user: str = Depends(api_require_auth)) -> dict:
    """«Элита» / «Снять элиту» (leads.is_elite): на сайте вместо номера — «Элита»."""
    from src.analytics.db_results import set_lead_elite

    if not await asyncio.get_event_loop().run_in_executor(None, lambda: set_lead_elite(lead_id, elite)):
        raise HTTPException(status_code=404, detail=f"Заявка {lead_id} не найдена")
    return {"status": "ok"}


@router.post("/api/admin/leads/{lead_id}/pd-refused")
async def mark_lead_pd_refused(lead_id: int, refused: bool = True, user: str = Depends(api_require_auth)) -> dict:
    """«Не согласен на ПД» / «Снять»: публичное имя — «Неизвестный атлет»."""
    from src.analytics.db_results import set_lead_pd_refused
    from src.krasmarafon.services.public_pd import invalidate_local_public_pd_caches

    scope = await asyncio.get_event_loop().run_in_executor(
        None, lambda: set_lead_pd_refused(lead_id, refused, user))
    if not scope:
        raise HTTPException(status_code=404, detail=f"Заявка {lead_id} не найдена")
    invalidate_local_public_pd_caches()
    try:
        import redis.asyncio as aioredis
        client = aioredis.Redis(host="127.0.0.1", port=6379, db=0, decode_responses=False)
        try:
            await client.publish("tracker:notification", json.dumps({
                "type": "pd_refused_changed", "event_id": scope["event_id"],
            }))
        finally:
            await client.aclose()
    except Exception as exc:
        logger.warning("Не удалось разослать изменение согласия: %s", exc)
    return {"status": "ok"}


@router.delete("/api/admin/leads/{lead_id}")
async def remove_lead(lead_id: int, user: str = Depends(api_require_auth)) -> dict:
    """«Удалить заявку»: копия строки — в журнале dq_actions."""
    from src.analytics.db_results import delete_lead

    if not await asyncio.get_event_loop().run_in_executor(None, lambda: delete_lead(lead_id, user)):
        raise HTTPException(status_code=404, detail=f"Заявка {lead_id} не найдена")
    return {"status": "ok"}


@router.post("/api/admin/leads/{lead_id}/name-ok")
async def mark_lead_name_ok(lead_id: int, user: str = Depends(api_require_auth)) -> dict:
    """«Имя в порядке»: снять флаг подозрительного ФИО (до следующей правки ФИО)."""
    from src.analytics.db_results import set_lead_name_ok

    if not await asyncio.get_event_loop().run_in_executor(None, lambda: set_lead_name_ok(lead_id)):
        raise HTTPException(status_code=404, detail=f"Заявка {lead_id} не найдена")
    return {"status": "ok"}


# --- Возрастные группы (age_group_configs) --------------------------------
# Границы для конкретных (event_name, event_distance) — переопределяют
# дефолтную формулу calculate_age_group() при отображении регистраций
# (/start_list, /admin → «Стартовый список»). Результаты после финиша
# (results.category, из Copernico) не затрагиваются — сознательно вне
# объёма этого API.

@router.get("/api/admin/age-groups")
async def list_age_groups_endpoint(
    event_name: Optional[str] = Query(None),
    event_distance: Optional[str] = Query(None),
    user: str = Depends(api_require_auth),
) -> dict:
    from src.analytics.db_results import get_age_group_mode, list_age_groups

    rows = await asyncio.get_event_loop().run_in_executor(
        None, lambda: list_age_groups(event_name, event_distance)
    )
    out = {"items": [AgeGroupConfig.model_validate(r).model_dump() for r in rows]}
    if event_name and event_distance:
        out["mode"] = await asyncio.get_event_loop().run_in_executor(
            None, lambda: get_age_group_mode(event_name, event_distance))
    return out


@router.put("/api/admin/age-groups/mode")
async def set_age_group_mode_endpoint(
    body: AgeGroupMode, user: str = Depends(api_require_auth)
) -> dict:
    from src.analytics.db_results import set_age_group_mode

    try:
        mode = await asyncio.get_event_loop().run_in_executor(
            None, lambda: set_age_group_mode(body.event_name, body.event_distance, body.mode))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "mode": mode}


@router.post("/api/admin/age-groups")
async def create_age_group_endpoint(
    body: AgeGroupCreate, user: str = Depends(api_require_auth)
) -> dict:
    from src.analytics.db_results import create_age_group

    created = await asyncio.get_event_loop().run_in_executor(
        None,
        lambda: create_age_group(
            body.event_name, body.event_distance, body.sex,
            body.min_age, body.max_age, body.label,
        ),
    )
    if created is None:
        raise HTTPException(status_code=400, detail="Не удалось создать границу (возможно, дубликат)")
    return AgeGroupConfig.model_validate(created).model_dump()


@router.put("/api/admin/age-groups")
async def save_age_groups_endpoint(
    body: AgeGroupBulkSave, user: str = Depends(api_require_auth)
) -> dict:
    from src.analytics.db_results import save_age_groups

    try:
        rows = await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: save_age_groups(body.event_name, body.event_distance,
                                    [it.model_dump() for it in body.items]),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"items": [AgeGroupConfig.model_validate(r).model_dump() for r in rows]}


@router.patch("/api/admin/age-groups/{config_id}")
async def patch_age_group_endpoint(
    config_id: int, body: AgeGroupPatch, user: str = Depends(api_require_auth)
) -> dict:
    from src.analytics.db_results import update_age_group

    fields = body.non_null_fields()
    if not fields:
        raise HTTPException(status_code=422, detail="Нет полей для обновления")
    updated = await asyncio.get_event_loop().run_in_executor(
        None, lambda: update_age_group(config_id, fields)
    )
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Граница {config_id} не найдена")
    return AgeGroupConfig.model_validate(updated).model_dump()


@router.delete("/api/admin/age-groups/{config_id}")
async def delete_age_group_endpoint(
    config_id: int, user: str = Depends(api_require_auth)
) -> dict:
    from src.analytics.db_results import delete_age_group

    deleted = await asyncio.get_event_loop().run_in_executor(
        None, lambda: delete_age_group(config_id)
    )
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Граница {config_id} не найдена")
    return {"status": "ok"}


# Числовой event_id для вкладки «Фото участников» — age_group_configs
# использует event_name+event_distance строки, но participant_photos
# ссылается на реальный results.event_id, поэтому нужен отдельный список
# с настоящими ID.

@router.get("/api/admin/db-events")
async def list_db_events_endpoint(user: str = Depends(api_require_auth)) -> dict:
    from src.analytics.db_results import list_db_events

    rows = await asyncio.get_event_loop().run_in_executor(None, list_db_events)
    return {"items": [DbEvent.model_validate(r).model_dump() for r in rows]}


@router.get("/api/admin/participant-photos")
async def list_participant_photos_endpoint(
    event_id: int = Query(...), user: str = Depends(api_require_auth)
) -> dict:
    from src.analytics.db_results import list_participant_photos

    rows = await asyncio.get_event_loop().run_in_executor(
        None, lambda: list_participant_photos(event_id)
    )
    return {"items": [ParticipantPhoto.model_validate(r).model_dump() for r in rows]}


@router.post("/api/admin/participant-photos")
async def upsert_participant_photo_endpoint(
    body: ParticipantPhotoUpsert, user: str = Depends(api_require_auth)
) -> dict:
    from src.analytics.db_results import upsert_participant_photo

    saved = await asyncio.get_event_loop().run_in_executor(
        None,
        lambda: upsert_participant_photo(body.event_id, body.start_number, body.photo_url),
    )
    if saved is None:
        raise HTTPException(status_code=400, detail="Не удалось сохранить фото")
    return ParticipantPhoto.model_validate(saved).model_dump()


@router.delete("/api/admin/participant-photos/{photo_id}")
async def delete_participant_photo_endpoint(
    photo_id: int, user: str = Depends(api_require_auth)
) -> dict:
    from src.analytics.db_results import delete_participant_photo

    deleted = await asyncio.get_event_loop().run_in_executor(
        None, lambda: delete_participant_photo(photo_id)
    )
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Фото {photo_id} не найдено")
    return {"status": "ok"}


def _resolve_import_years(rows, scope) -> None:
    """Название и slug товара расходятся по году («…забеге 2026 (kids2027…»):
    год, выбранный в /admin, если он среди кандидатов; иначе — по дате покупки
    из файла (resolve_event_year, как в вебхуке). Даты в файле бывают
    ненастоящими (пусто, время загрузки) — поэтому выбор в /admin первичен."""
    from datetime import datetime
    from src.krasmarafon.routers.webhook import first_race_date
    from src.krasmarafon.services.tilda_webhook import _kids_distance, resolve_event_year

    for r in rows:
        cands = getattr(r, "year_candidates", None) or []
        if len(cands) < 2:
            continue
        year = None
        if scope and r.event_name == scope[0] and int(scope[1]) in cands:
            year = int(scope[1])
        elif r.registered_at:
            try:
                bought = datetime.strptime(r.registered_at[:10], "%Y-%m-%d").date()
                year = resolve_event_year(r.event_name, cands, bought, first_race_date)
            except ValueError:
                pass
        if year and year != r.event_year:
            r.event_year = year
            if r.event_name == "Детский забег" and r.birthday:
                r.event_distance = _kids_distance(year, r.birthday) or r.event_distance


@router.post("/api/admin/leads/import/upload")
async def upload_leads_import(
    file: UploadFile = File(...),
    event_name: Optional[str] = Form(None),
    event_year: Optional[int] = Form(None),
    user: str = Depends(api_require_auth),
) -> dict:
    """Шаг 1 bulk-импорта заявок из выгрузки Tilda: парсит файл, строит
    превью совпадений (обновится/создастся), сохраняет разобранные строки
    во временный pending-файл — реальная запись в БД только на /apply.

    event_name/event_year — событие и год, выбранные в /admin перед
    загрузкой файла (фильтры вкладки «Стартовый список»). Используются
    ТОЛЬКО как фоллбэк — когда у строки нет полного текста продукта, а есть
    отдельная колонка "Дистанция" (см. tilda_import_parser._extract_event_info,
    реальный случай — организатор вручную укоротил product-текст при
    переносе участника на другую дистанцию, 2026-08-18)."""
    from src.krasmarafon.services.tilda_import_parser import parse_tilda_export
    from src.analytics.db_results import preview_leads_import_matches

    data = await file.read()
    try:
        parsed = await asyncio.get_event_loop().run_in_executor(
            None, lambda: parse_tilda_export(data, file.filename or "", event_name, event_year)
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    scope = (event_name, event_year) if event_name and event_year else None
    await asyncio.get_event_loop().run_in_executor(None, lambda: _resolve_import_years(parsed.rows, scope))
    parsed.delete_scope = scope          # apply удаляет в тех же границах, что показал превью
    other = sorted({(r.event_name, r.event_year) for r in parsed.rows} - ({scope} if scope else set()), key=str)
    if scope and other:
        parsed.errors.append(
            "Часть строк распознана не в выбранный старт/год: "
            + ", ".join(f"{n} {y}" for n, y in other)
            + " — они будут обновлены/созданы, но удаление по ним не выполняется."
        )
    preview = await asyncio.get_event_loop().run_in_executor(
        None, lambda: preview_leads_import_matches(parsed.rows, parsed.failed_rows, scope)
    )
    preview_rows = preview["rows"]
    to_delete = preview["to_delete"]

    token = secrets.token_urlsafe(16)
    with open(_LEADS_IMPORT_PENDING_DIR / f"{token}.pkl", "wb") as f:
        pickle.dump(parsed, f)

    return LeadImportPreviewResponse(
        token=token,
        total_rows=parsed.total_rows,
        to_update=sum(1 for r in preview_rows if r["will"] == "update"),
        to_create=sum(1 for r in preview_rows if r["will"] == "create"),
        to_delete=len(to_delete),
        to_refund=sum(1 for r in parsed.rows if getattr(r, "refund", False)),
        to_elite=sum(1 for r in parsed.rows if getattr(r, "elite", False)),
        parse_errors=parsed.errors,
        sample=[LeadImportPreviewRow(**r) for r in preview_rows[:50]],
        unknown_headers=parsed.unknown_headers,
        failed_rows=[LeadImportFailedRow(**r) for r in parsed.failed_rows],
        delete_sample=[LeadImportDeleteRow(**r) for r in to_delete[:50]],
    ).model_dump()


async def _notify_startlist_updated() -> None:
    """Публикует startlist_updated в Redis сразу после bulk-импорта.

    app.py::_startlist_watcher() тоже публикует это событие, но только
    когда меняется COUNT(*) заявок на событие — реимпорт файла, где строки
    UPDATE'ятся (напр. организатор доставил стартовые номера для уже
    существующих заявок), количество не меняет, и watcher никогда не
    заметит изменение. Прямая публикация сразу в месте самой правки —
    открытые вкладки /start_list подхватывают новые данные без ручной
    перезагрузки (тот же принцип живого обновления, что на Siberman).
    Redis недоступен — не страшно, сам импорт уже применён; молча логируем
    и продолжаем (тот же graceful-degradation, что и остальной SSE-стек)."""
    try:
        import redis.asyncio as aioredis
        client = aioredis.Redis(host="127.0.0.1", port=6379, db=0, decode_responses=False)
        await client.publish("tracker:notification", json.dumps({"type": "startlist_updated"}))
        await client.aclose()
    except Exception as e:
        logger.warning(f"[SSE] Не удалось опубликовать startlist_updated: {e}")


@router.post("/api/admin/leads/import/apply")
async def apply_leads_import(
    token: str,
    user: str = Depends(api_require_auth),
) -> dict:
    """Шаг 2 bulk-импорта: применяет ранее разобранный и подтверждённый
    файл (по token из /upload) — UPDATE совпавших заявок, INSERT
    несовпавших, DELETE заявок для тех же (event_name, event_year), которых
    нет в файле (файл — источник истины, см. docstring bulk_import_leads()).
    Очищает pending-файл после применения."""
    from src.analytics.db_results import bulk_import_leads

    path = _LEADS_IMPORT_PENDING_DIR / f"{token}.pkl"
    if not path.exists():
        raise HTTPException(status_code=400, detail="Нет данных для импорта — загрузите файл заново")
    with open(path, "rb") as f:
        parsed = pickle.load(f)

    summary = await asyncio.get_event_loop().run_in_executor(
        None, lambda: bulk_import_leads(parsed.rows, parsed.failed_rows, getattr(parsed, "delete_scope", None), user)
    )
    path.unlink(missing_ok=True)
    await _notify_startlist_updated()
    out = LeadImportApplyResponse(**summary).model_dump()
    events = {(r.event_name, int(r.event_year)) for r in parsed.rows if r.event_name and str(r.event_year).isdigit()}
    out["data_quality"] = await asyncio.get_event_loop().run_in_executor(None, lambda: _data_quality_after_import(events))
    return out


def _data_quality_after_import(events) -> Optional[dict]:
    """Проверка привязки к карточкам по импортированным событиям (новые двойники карточек,
    заявки на чужих карточках) — сколько находок ждёт решения во вкладке «Качество данных»."""
    from src.analytics import data_quality as dq
    from src.analytics.db_connection_optimized import get_pooled_connection

    if not events:
        return None
    conn = get_pooled_connection()
    if not conn:
        return None
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM events WHERE " + " OR ".join(["(event_name = %s AND event_year = %s)"] * len(events)),
                    [v for e in sorted(events) for v in e])
        ids = {row[0] for row in cur.fetchall()}
        cur.close()
        findings, _ = dq.pending_findings(conn, ids)
        return {"findings": len(findings), "high": sum(f.severity == "high" for f in findings)}
    except Exception as e:
        logger.warning(f"Проверка качества данных после импорта не выполнена: {e}")
        return None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# DataLens embeds (для вкладки Аналитика в /admin)
# ---------------------------------------------------------------------------

@router.get("/api/admin/datalens-embeds")
async def admin_datalens_embeds(user: str = Depends(api_require_auth)) -> dict:
    """Генерирует свежие JWT-токены для DataLens iframe."""
    from src.core.datalens import make_embed_token

    embeds = []
    if settings.DATALENS_KEY_SECRET:
        try:
            for cfg in settings.DATALENS_EMBEDS:
                token = make_embed_token(cfg["id"], settings.DATALENS_KEY_SECRET)
                embed_type = cfg.get("type", "dash")
                embeds.append({
                    "url": f"https://datalens.ru/embeds/{embed_type}#dl_embed_token={token}",
                    "title": cfg.get("title", ""),
                })
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"DataLens admin embed error: {e}")
    return {"embeds": embeds}


# ---------------------------------------------------------------------------
# Экспорт вкладки DataLens в Excel (src/analytics/dash_export.py)
# ---------------------------------------------------------------------------

@router.get("/api/admin/analytics-export/filters")
async def admin_analytics_export_filters(tab: str = Query(...), user: str = Depends(api_require_auth)) -> dict:
    """Вкладки дашборда и селекторы вкладки tab с вариантами — для панели «Скачать Excel»."""
    from src.analytics import dash_export

    try:
        return await run_in_threadpool(lambda: {"tabs": dash_export.tabs(), "filters": dash_export.filters(tab)})
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        logger.error(f"DataLens export filters error: {e}")
        raise HTTPException(502, "DataLens не ответил, попробуйте позже")


@router.get("/api/admin/analytics-export.xlsx")
async def admin_analytics_export_xlsx(request: Request, tab: str = Query(...),
                                      user: str = Depends(api_require_auth)) -> Response:
    """Excel вкладки tab; остальные query-параметры — значения селекторов (мультиселект — повтором)."""
    from urllib.parse import quote

    from src.analytics import dash_export

    params = {}
    for k, v in request.query_params.multi_items():
        if k != "tab" and v != "":
            params.setdefault(k, []).append(v)
    params = {k: v[0] if len(v) == 1 else v for k, v in params.items()}
    try:
        data, name = await run_in_threadpool(dash_export.build_xlsx, tab, params)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        logger.error(f"DataLens export error: {e}")
        raise HTTPException(502, "DataLens не ответил, попробуйте позже")
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="analytics_{tab}.xlsx"; '
                                                    f"filename*=UTF-8''{quote(name)}"})
