

def test_parse_due_today_synonyms():
    from datetime import datetime
    from todo_match import parse_due
    n = datetime(2026, 12, 10, 21, 0)
    assert parse_due("今日24:00前", n) == datetime(2026, 12, 10, 23, 59)
    assert parse_due("当天", n) == datetime(2026, 12, 10, 23, 59)
    assert parse_due("当日18点前", n) == datetime(2026, 12, 10, 18, 0)
