"""Тесты сервиса данных диплома — БД замокана, без реального соединения."""
import pytest
from datetime import timedelta
from unittest.mock import patch
from src.krasmarafon.services.diploma_service import get_diploma_data, format_finish_time


def _row(bib, sex, status='Finished', time_s=None, rank_abs=1, rank_sex=1, rank_cat=1, category='Ж45',
         rank_abs_gun=None, rank_sex_gun=None, rank_cat_gun=None, event_name='Ночной забег'):
    """rank_abs/rank_sex/rank_cat — чистые (_clean) места, по умолчанию
    используются и как официальные (gun), если *_gun не задан отдельно —
    большинству тестов разница не важна, только test_..._uses_official_rank...
    event_name по умолчанию — любое НЕ-«Жара» событие (у Жары место на
    дипломе берётся из _clean-полей, см. test_..._uses_clean_rank_for_zhara)."""
    return {
        'start_number': bib,
        'surname': 'Аристархова',
        'name': 'Наталья',
        'sex': sex,
        'race_status': status,
        'time_clear_finish': timedelta(seconds=time_s) if time_s is not None else None,
        'rank_absolute_clean': rank_abs,
        'rank_sex_clean': rank_sex,
        'rank_category_clean': rank_cat,
        'rank_absolute': rank_abs_gun if rank_abs_gun is not None else rank_abs,
        'rank_sex': rank_sex_gun if rank_sex_gun is not None else rank_sex,
        'rank_category': rank_cat_gun if rank_cat_gun is not None else rank_cat,
        'category': category,
        'event_name': event_name,
    }


def test_format_finish_time_under_hour():
    assert format_finish_time(timedelta(minutes=26, seconds=16)) == '26:16'


def test_format_finish_time_over_hour():
    assert format_finish_time(timedelta(hours=1, minutes=32, seconds=10)) == '1:32:10'


def test_format_finish_time_none_returns_dash():
    assert format_finish_time(None) == '-'


def test_get_diploma_data_finds_participant_by_bib():
    rows = [_row('101', 'female', time_s=1576), _row('102', 'female', time_s=1620)]
    with patch('src.krasmarafon.services.diploma_service.get_race_results_by_event_id', return_value=rows):
        data = get_diploma_data(event_id=1, bib='101')
    assert data is not None
    assert data['surname'] == 'Аристархова'
    assert data['time_display'] == '26:16'


def test_get_diploma_data_returns_none_for_missing_bib():
    rows = [_row('101', 'female', time_s=1576)]
    with patch('src.krasmarafon.services.diploma_service.get_race_results_by_event_id', return_value=rows):
        data = get_diploma_data(event_id=1, bib='999')
    assert data is None


def test_get_diploma_data_returns_none_if_not_finished():
    rows = [_row('101', 'female', status='DNF', time_s=None)]
    with patch('src.krasmarafon.services.diploma_service.get_race_results_by_event_id', return_value=rows):
        data = get_diploma_data(event_id=1, bib='101')
    assert data is None


def test_get_diploma_data_hides_sex_row_when_single_gender_event():
    rows = [_row('101', 'female', time_s=1576), _row('102', 'female', time_s=1620)]
    with patch('src.krasmarafon.services.diploma_service.get_race_results_by_event_id', return_value=rows):
        data = get_diploma_data(event_id=1, bib='101')
    assert data['show_sex_rank'] is False


def test_get_diploma_data_shows_sex_row_when_mixed_gender_event():
    rows = [_row('101', 'female', time_s=1576), _row('102', 'male', time_s=1500)]
    with patch('src.krasmarafon.services.diploma_service.get_race_results_by_event_id', return_value=rows):
        data = get_diploma_data(event_id=1, bib='101')
    assert data['show_sex_rank'] is True


def test_snow7_2026_shows_absolute_and_sex_without_category():
    rows = [_row('101', 'female', rank_abs=2, rank_sex=1,
                 rank_abs_gun=4, rank_sex_gun=2,
                 category='Ж40-44', event_name='Снежная семерка')]
    with patch('src.krasmarafon.services.diploma_service.get_race_results_by_event_id', return_value=rows):
        data = get_diploma_data(event_id=119, bib='101')
    assert data['rank_absolute'] == 4
    assert data['rank_sex'] == 2
    assert data['sex_label'] == 'Женщины'
    assert data['show_sex_rank'] is True
    assert data['show_category_rank'] is False


def test_get_diploma_data_status_check_accepts_typo_variant():
    """'fifnished' — реальное значение в данных (см. athlete-profile.html), должно приниматься как финишировавший."""
    rows = [_row('101', 'female', status='fifnished', time_s=1576)]
    with patch('src.krasmarafon.services.diploma_service.get_race_results_by_event_id', return_value=rows):
        data = get_diploma_data(event_id=1, bib='101')
    assert data is not None


def test_get_diploma_data_handles_finished_with_missing_time():
    """Помечен финишировавшим, но время почему-то не записано — не должно падать."""
    rows = [_row('101', 'female', status='Finished', time_s=None)]
    with patch('src.krasmarafon.services.diploma_service.get_race_results_by_event_id', return_value=rows):
        data = get_diploma_data(event_id=1, bib='101')
    assert data is not None
    assert data['time_display'] == '-'


def test_get_diploma_data_hides_category_row_when_category_is_just_gender():
    """У события без возрастных категорий (напр. 'Достигая цели') значение
    'category' в БД — буквально 'Мужчины'/'Женщины', т.е. то же самое
    разбиение, что и по полу. Показывать оба ряда ("Пол" и "Мужчины") с
    одинаковым местом — дублирование, строку категории нужно скрыть."""
    rows = [
        _row('101', 'male', rank_sex=1, rank_cat=1, category='Мужчины'),
        _row('102', 'male', rank_sex=2, rank_cat=2, category='Мужчины'),
    ]
    with patch('src.krasmarafon.services.diploma_service.get_race_results_by_event_id', return_value=rows):
        data = get_diploma_data(event_id=1, bib='101')
    assert data['show_category_rank'] is False


def test_get_diploma_data_sex_label_is_gender_name_not_generic():
    """Вместо нейтрального 'Пол' строка должна называться 'Мужчины'/
    'Женщины' — конкретный пол участника."""
    rows = [_row('101', 'female', time_s=1576), _row('102', 'male', time_s=1500)]
    with patch('src.krasmarafon.services.diploma_service.get_race_results_by_event_id', return_value=rows):
        data_f = get_diploma_data(event_id=1, bib='101')
        data_m = get_diploma_data(event_id=1, bib='102')
    assert data_f['sex_label'] == 'Женщины'
    assert data_m['sex_label'] == 'Мужчины'


def test_get_diploma_data_uses_official_rank_but_clean_time():
    """Дипломы не для награждения (там место объявляют по официальному
    gun-time), а для соцсетей участников — по решению пользователя
    показываем ЧИСТОЕ время (net/clean), но ОФИЦИАЛЬНОЕ место
    (rank_absolute/rank_sex/rank_category), а не _clean-варианты рангов,
    чтобы место на дипломе совпадало с тем, что объявляет судья/сайт."""
    rows = [_row(
        '101', 'female', time_s=1576,
        rank_abs=5, rank_sex=2, rank_cat=1,
        rank_abs_gun=7, rank_sex_gun=3, rank_cat_gun=2,
        category='мужчины до 49 лет',
    )]
    with patch('src.krasmarafon.services.diploma_service.get_race_results_by_event_id', return_value=rows):
        data = get_diploma_data(event_id=1, bib='101')
    assert data['time_display'] == '26:16'
    assert data['rank_absolute'] == 7
    assert data['rank_sex'] == 3
    assert data['rank_category'] == 2


def test_get_diploma_data_uses_clean_rank_for_zhara():
    """Исключение из общего правила: «Жара» с 2026 года награждает по
    чистому времени (решение оргкомитета) — на дипломе Жары должно быть
    место по _clean-варианту, а не официальное (gun-based), в отличие от
    остальных событий (см. test_..._uses_official_rank_but_clean_time)."""
    rows = [_row(
        '101', 'female', time_s=1576,
        rank_abs=5, rank_sex=2, rank_cat=1,
        rank_abs_gun=7, rank_sex_gun=3, rank_cat_gun=2,
        category='мужчины до 49 лет',
        event_name='Жара',
    )]
    with patch('src.krasmarafon.services.diploma_service.get_race_results_by_event_id', return_value=rows):
        data = get_diploma_data(event_id=1, bib='101')
    assert data['time_display'] == '26:16'
    assert data['rank_absolute'] == 5
    assert data['rank_sex'] == 2
    assert data['rank_category'] == 1


def test_get_diploma_data_official_only_protocol_zhara():
    """Протокол с одной колонкой времени (Жара 2024): чистого нет — время и
    место на дипломе официальные, даже у Жары."""
    row = _row('101', 'female', time_s=None, rank_abs=None, rank_sex=None, rank_cat=None,
               rank_abs_gun=7, rank_sex_gun=3, rank_cat_gun=2, event_name='Жара')
    row['time_gun_finish'] = timedelta(seconds=1576)
    with patch('src.krasmarafon.services.diploma_service.get_race_results_by_event_id', return_value=[row]):
        data = get_diploma_data(event_id=1, bib='101')
    assert data['time_display'] == '26:16'
    assert (data['rank_absolute'], data['rank_sex'], data['rank_category']) == (7, 3, 2)


def test_get_diploma_data_shows_category_row_when_real_age_category():
    """У события с настоящими возрастными категориями (напр. 'мужчины до
    49 лет') строка категории несёт данные, которых нет в строке "Пол" —
    показывать нужно."""
    rows = [
        _row('101', 'male', rank_sex=1, rank_cat=1, category='мужчины до 49 лет'),
        _row('102', 'male', rank_sex=2, rank_cat=1, category='мужчины 50+'),
    ]
    with patch('src.krasmarafon.services.diploma_service.get_race_results_by_event_id', return_value=rows):
        data = get_diploma_data(event_id=1, bib='101')
    assert data['show_category_rank'] is True


def test_participant_phrase_by_sex():
    from types import SimpleNamespace
    from src.krasmarafon.services.diploma_service import participant_phrase
    cfg = SimpleNamespace(participant_text_male="Бегал в лесу\nи понравилось",
                          participant_text_female="Бегала в лесу\nи понравилось")
    assert participant_phrase(cfg, "Женщина").startswith("Бегала")
    assert participant_phrase(cfg, "Мужчина").startswith("Бегал ")
    assert participant_phrase(cfg, "").startswith("Бегал ")      # пол не указан — мужская форма
    assert participant_phrase(SimpleNamespace(participant_text_male=None, participant_text_female=None), "Женщина") is None


def test_diploma_masks_refused():
    from datetime import timedelta
    from src.krasmarafon.services import diploma_service as ds
    rows = [{"start_number": 5, "surname": "Иванов", "name": "Иван", "race_status": "Finished", "sex": "Мужчина",
             "category": "М", "time_clear_finish": timedelta(minutes=25), "rank_absolute": 1, "rank_sex": 1,
            "rank_category": 1, "event_name": "Весна", "pd_refused": 1}]
    with patch.object(ds, "get_race_results_by_event_id", return_value=rows):
        d = ds.get_diploma_data(1, "5")
    assert (d["surname"], d["name"]) == ("Анонимный участник", "")
    assert d["rank_absolute"] == 1
    assert d["rank_sex"] is None
    assert d["rank_category"] is None
    assert d["sex_label"] is None
    assert d["show_sex_rank"] is False
    assert d["show_category_rank"] is False


def test_snow7_refused_diploma_keeps_only_absolute_place():
    row = _row('101', 'female', time_s=1576, rank_abs_gun=4, rank_sex_gun=2,
               event_name='Снежная семерка')
    row['pd_refused'] = 1
    with patch('src.krasmarafon.services.diploma_service.get_race_results_by_event_id', return_value=[row]):
        data = get_diploma_data(event_id=119, bib='101')
    assert data['rank_absolute'] == 4
    assert data['rank_sex'] is None
    assert data['sex_label'] is None
    assert data['show_sex_rank'] is False
    assert data['show_category_rank'] is False


def test_participant_diploma_masks_refused():
    from unittest.mock import MagicMock
    from src.krasmarafon.services import diploma_service as ds
    cur = MagicMock()
    cur.fetchone.return_value = {"surname": "Иванов", "name": "Иван", "sex": "Мужчина", "event_id": 1, "pd_refused": 1}
    conn = MagicMock()
    conn.cursor.return_value = cur
    with patch.object(ds, "get_pooled_connection", return_value=conn):
        d = ds.get_participant_diploma_data(10)
    assert (d["surname"], d["name"]) == ("Анонимный участник", "")
    assert d["sex"] is None
    assert "pd_refused" in cur.execute.call_args[0][0]
