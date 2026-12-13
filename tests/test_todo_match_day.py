from datetime import datetime

from todo_match import parse_due

N = datetime(2026, 12, 10, 20, 0)


def test_bare_day_and_next_month():
    assert parse_due("25号前", N) == datetime(2026, 12, 25, 23, 59)
    assert parse_due("下个月5号", N) == datetime(2027, 1, 5, 23, 59)
    assert parse_due("本月25日", N) == datetime(2026, 12, 25, 23, 59)
    assert parse_due("1号前", N) == datetime(2027, 1, 1, 23, 59)


def test_weekend():
    assert parse_due("周末", N) == datetime(2026, 12, 13, 23, 59)
    assert parse_due("下周末", N) == datetime(2026, 12, 20, 23, 59)


def test_not_a_date():
    for t in ("3号楼", "5号线", "2号门", "7号食堂"):
        assert parse_due(t, N) is None


def test_week_and_month_end():
    assert parse_due("本周内", N) == datetime(2026, 12, 13, 23, 59)
    assert parse_due("下周", N) == datetime(2026, 12, 20, 23, 59)
    assert parse_due("月底", N) == datetime(2026, 12, 31, 23, 59)
    assert parse_due("下月底", N) == datetime(2027, 1, 31, 23, 59)


def test_due_midnight24_relative_days_dotted():
    from datetime import datetime
    from todo_match import parse_due
    nd = datetime(2026, 12, 10, 20, 0)
    assert parse_due("明天24点前", nd) == datetime(2026, 12, 11, 23, 59)
    assert parse_due("三天内", nd) == datetime(2026, 12, 13, 23, 59)
    assert parse_due("3天后", nd) == datetime(2026, 12, 13, 23, 59)
    assert parse_due("12.20前", nd) == datetime(2026, 12, 20, 23, 59)


def test_dot_date_with_time_or_year():
    nd = datetime(2026, 12, 14, 10, 0)
    assert parse_due("12.20 18:00", nd) == datetime(2026, 12, 20, 18, 0)
    assert parse_due("2026.12.25前", nd) == datetime(2026, 12, 25, 23, 59)
    assert parse_due("v1.5发布", nd) is None


def test_due_clock_before_with_trailing_text():
    from datetime import datetime
    n = datetime(2026, 12, 14, 2, 0)
    assert parse_due("下午4点前提交", n) == datetime(2026, 12, 14, 16, 0)
    assert parse_due("17点30分前", n) == datetime(2026, 12, 14, 17, 30)  # 钟点后带「分」
    assert parse_due("晚上8点15分前交", n) == datetime(2026, 12, 14, 20, 15)
    assert parse_due("晚上8点前交表", n) == datetime(2026, 12, 14, 20, 0)
    assert parse_due("下午3点开会", n) is None
