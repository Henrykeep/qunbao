import os, sys, datetime as dt
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "digest"))
import expire


def test_defaults():
    assert expire.STALE_TODO_DAYS == 14 and expire.IMMEDIATE_HOURS == 6 and expire.OVERDUE_GRACE == 86400


def test_immediate_dead():
    nd = dt.datetime(2026, 10, 11, 12, 0)
    r = {"title": "马上来开会", "detail": "", "due": "", "quote": ""}
    assert expire.immediate_dead(r, nd)
    r2 = {"title": "交作业", "detail": "", "due": "", "quote": ""}
    assert not expire.immediate_dead(r2, nd)


def test_expired_windows_shared():
    import expire, app
    assert app.EXPIRED_VIEW_DAYS == expire.EXPIRED_VIEW_DAYS == 14
    assert app.EXPIRED_HINT_DAYS == expire.EXPIRED_HINT_DAYS == 3


def test_expired_api_total(tmp_path=None):
    import app as A
    from fastapi.testclient import TestClient
    src = open(A.__file__).read()
    assert '"total": total' in src and 'COUNT(*) FROM items WHERE " + EXPIRED_TODO_WHERE' in src


def test_restored_immediate_not_recollapsed():
    import app as A
    with A.db() as c:
        c.execute("DELETE FROM items")
        now = A._now()
        c.execute("INSERT INTO items(kind,title,detail,due,quote,status,pinned,first_ts,updated_ts,chat) VALUES('todo','马上来开会','','','','open',0,?,?,'g')",
                  (now - 10 * 3600, now - 10 * 3600))
    assert A.expire_items(now) == 1
    import base64
    from fastapi.testclient import TestClient
    TestClient(A.app).post("/api/expired/restore", json={}, headers={"Authorization": "Basic " + base64.b64encode(b"me:pw").decode()})
    assert A.expire_items(A._now()) == 0


def test_parse_due_relative_hours():
    from datetime import datetime
    from todo_match import parse_due
    now = datetime(2026, 12, 10, 21, 0)
    assert parse_due("2小时内", now) == datetime(2026, 12, 10, 23, 0)
    assert parse_due("半小时内", now) == datetime(2026, 12, 10, 21, 30)
    assert parse_due("三个小时后", now) == datetime(2026, 12, 11, 0, 0)
    assert parse_due("30分钟内", now) == datetime(2026, 12, 10, 21, 30)


def test_parse_due_chinese_numeral_dates():
    from datetime import datetime
    from todo_match import parse_due
    n = datetime(2026, 12, 13, 22, 55)
    assert parse_due("十五号之前", n).strftime("%m-%d") == "12-15"
    assert parse_due("十二月二十日前", n).strftime("%m-%d") == "12-20"
    assert parse_due("三号楼开会", n) is None and parse_due("一日游报名", n) is None


def test_parse_due_student_phrases():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from todo_match import parse_due
    n = datetime(2026, 12, 13, 23, 55, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert parse_due("后天早八", n).strftime("%m-%d %H:%M") == "12-15 08:00"
    assert parse_due("下周一到周五", n).strftime("%m-%d %H:%M") == "12-18 23:59"
    assert parse_due("周六日前", n).strftime("%m-%d") == "12-13"
    assert parse_due("三号楼", n) is None


def test_parse_due_morning_and_bare_small_hour():
    from datetime import datetime
    from todo_match import parse_due
    now = datetime(2026, 12, 14, 9, 0)
    assert parse_due("明早", now) == datetime(2026, 12, 15, 8, 0)  # 明早 = 早上 8 点，不是 12 点
    assert parse_due("五点前", now) == datetime(2026, 12, 14, 17, 0)  # 光说五点是下午
    assert parse_due("凌晨5点", now) == datetime(2026, 12, 14, 5, 0)
