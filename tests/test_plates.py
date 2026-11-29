from datetime import datetime

from app.plates import check_plate, is_dirty, normalize_plate

BL = [{"plate": "А123ВС197", "camera_id": "A1", "event_time": datetime(2025, 1, 1, 12), "event_id": 1}]


def test_normalize_latin_to_cyrillic():
    assert normalize_plate(" a123bc-197 ") == "А123ВС197"
    assert normalize_plate("X 777 XX 77") == "Х777ХХ77"
    assert normalize_plate(None) == ""


def test_dirty():
    assert is_dirty("А123ВС1")  # короткий
    assert is_dirty("А123ВС19_")
    assert is_dirty("А123ВС19?")
    assert is_dirty("А123ВС197", 0.5)
    assert is_dirty("А123ВС197", 50)  # проценты
    assert not is_dirty("А123ВС197", 95)
    assert not is_dirty("А123ВС197", None)


def test_exact_red():
    r = check_plate("a123bc197", BL, set())
    assert r["status"] == "red" and r["match"]["matched_plate"] == "А123ВС197"


def test_dirty_fuzzy_yellow():
    r = check_plate("А123ВС19_", BL, set())
    assert r["status"] == "yellow"
    assert r["match"]["candidates"][0]["plate"] == "А123ВС197"


def test_clean_not_fuzzy_green():
    assert check_plate("А123ВС198", BL, set(), confidence=0.99)["status"] == "green"


def test_excluded_green():
    assert check_plate("А123ВС197", BL, {"А123ВС197"})["status"] == "green"
    assert check_plate("А123ВС19_", BL, {"А123ВС197"})["status"] == "green"
