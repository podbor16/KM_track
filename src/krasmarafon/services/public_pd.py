"""Публичный вид участника без согласия на публикацию ПД.

Номер, результат и абсолютное место сохраняются. Имя, пол, время старта,
зачёт и места по полу скрываются до публичных кешей; внутренние данные
для расчёта протокола не меняются.
"""

PLACEHOLDER = "Неизвестный атлет"

# Отказ относится к участнику этого события. Номер — основная связь;
# client_id закрывает случай повторной заявки без номера после выдачи.
PD_REFUSED_SQL = ("EXISTS (SELECT 1 FROM leads pl WHERE pl.event_id = r.event_id "
                  "AND pl.pd_refused = 1 AND (pl.start_number = r.start_number "
                  "OR (pl.client_id IS NOT NULL AND pl.client_id <> 0 "
                  "AND pl.client_id = r.client_id)))")
_FULL_NAME_KEYS = ("full_name", "fullName")
_HIDDEN_KEYS = (
    "birthday", "birthdate", "birth_year", "client_id", "city", "club",
    "sex", "gender", "gender_en", "category", "sex_label", "age_group",
    "time_gun_start", "time_clear_start", "time_clear_start_s",
)
_HIDDEN_RANK_PREFIXES = (
    "rank_sex", "rank_category", "sg_rank_sex", "sg_rank_category",
    "live_rank_sex", "live_rank_category",
)


def mask_runner(row: dict, refused) -> dict:
    """refused — копия строки со скрытыми ПД; иначе та же строка."""
    if not refused:
        return row
    out = dict(row)
    if "surname" in out:
        out["surname"] = PLACEHOLDER
    if "name" in out:
        out["name"] = ""
    for key in _FULL_NAME_KEYS:
        if key in out:
            out[key] = PLACEHOLDER
    for key in out:
        if key in _HIDDEN_KEYS or key.startswith(_HIDDEN_RANK_PREFIXES):
            out[key] = None
    return out


def invalidate_local_public_pd_caches() -> None:
    """Обновляет все локальные публичные снимки; Redis рассылает вызов воркерам."""
    from src.analytics import db_results
    from src.krasmarafon.services import results_service
    from src.krasmarafon.routers import api

    db_results.invalidate_public_pd_result_rows()
    results_service.invalidate_public_pd_results_cache()
    api._sse_initial_cache.clear()
