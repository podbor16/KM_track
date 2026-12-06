"""mask_runner — публичный вид участника без согласия на публикацию ПД."""
from src.krasmarafon.services.public_pd import PLACEHOLDER, mask_runner

ROW = {"surname": "Иванов", "name": "Иван", "full_name": "Иванов Иван", "birthday": "1990-01-01",
       "client_id": 5, "city": "Город", "club": "Клуб", "start_number": 101,
       "sex": "Мужчина", "gender": "Мужчина", "category": "М", "rank_absolute": 3,
       "rank_sex": 2, "rank_sex_clean": 1, "rank_sex_kt1": 1,
       "sg_rank_sex": 2, "sg_rank_sex_gun": 3,
       "time_clear_start_s": 362, "time_gun_start": "00:06:02",
       "time_gun_finish": "00:35:10"}


def test_refused_hides_name_birthday_card():
    out = mask_runner(ROW, True)
    assert (out["surname"], out["name"], out["full_name"]) == (PLACEHOLDER, "", PLACEHOLDER)
    assert all(out[key] is None for key in (
        "birthday", "client_id", "city", "club", "sex", "gender", "category",
        "rank_sex", "rank_sex_clean", "rank_sex_kt1", "sg_rank_sex", "sg_rank_sex_gun",
        "time_clear_start_s", "time_gun_start",
    ))
    assert (out["start_number"], out["rank_absolute"], out["time_gun_finish"]) == (101, 3, "00:35:10")


def test_not_refused_returns_row_as_is():
    assert mask_runner(ROW, False) is ROW
    assert mask_runner(ROW, None) is ROW


def test_source_row_not_modified_and_missing_keys_not_added():
    mask_runner(ROW, True)
    assert ROW["surname"] == "Иванов"
    assert mask_runner({"surname": "Петров", "time": "20:00"}, 1) == {"surname": PLACEHOLDER, "time": "20:00"}


def test_placeholder_text():
    assert PLACEHOLDER == "Неизвестный атлет"
