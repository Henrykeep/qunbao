

def test_parse_due_today_synonyms():
    from datetime import datetime
    from todo_match import parse_due
    n = datetime(2026, 12, 10, 21, 0)
    assert parse_due("今日24:00前", n) == datetime(2026, 12, 10, 23, 59)
    assert parse_due("当天", n) == datetime(2026, 12, 10, 23, 59)
    assert parse_due("当日18点前", n) == datetime(2026, 12, 10, 18, 0)


def test_due_weeks_and_month_phrases():
    from datetime import datetime
    from todo_match import parse_due
    now = datetime(2026, 12, 10, 22, 0)
    assert parse_due("一周内", now) == datetime(2026, 12, 17, 23, 59)
    assert parse_due("两周后", now) == datetime(2026, 12, 24, 23, 59)
    assert parse_due("本月内", now) == datetime(2026, 12, 31, 23, 59)
    assert parse_due("下月初", now) == datetime(2027, 1, 1, 23, 59)
    assert parse_due("月初交", now) == datetime(2027, 1, 1, 23, 59)
    assert parse_due("月下旬交", now) == datetime(2026, 12, 31, 23, 59)
    assert parse_due("下月上旬", now) == datetime(2027, 1, 10, 23, 59)
    assert parse_due("12月下旬前", now) == datetime(2026, 12, 31, 23, 59)
    assert parse_due("明天一早", now) == datetime(2026, 12, 11, 12, 0)


def test_due_mid_month():
    from datetime import datetime
    from todo_match import parse_due
    assert parse_due("月中前", datetime(2026, 12, 10, 22)) == datetime(2026, 12, 15, 23, 59)
    assert parse_due("月中", datetime(2026, 12, 20, 9)) == datetime(2027, 1, 15, 23, 59)
    assert parse_due("下月中", datetime(2026, 12, 10, 22)) == datetime(2027, 1, 15, 23, 59)
