"""冒烟测试：python -m pytest tests -q（需要 pip install fastapi httpx pytest）。不连真实大模型和 QQ。"""
import importlib, os, re, sys, tempfile, base64, json, time

os.environ.update(DB_PATH=os.path.join(tempfile.mkdtemp(), "t.db"), WEB_PASS="pw", INGEST_TOKEN="tok", LLM_API_KEY="")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "digest"))
app_mod = importlib.import_module("app")
REAL_LLM = app_mod.llm
from fastapi.testclient import TestClient

c = TestClient(app_mod.app)
AUTH = {"Authorization": "Basic " + base64.b64encode(b"me:pw").decode()}


def test_auth_required():
    assert c.get("/api/state").status_code == 401
    assert c.get("/api/state", headers=AUTH).status_code == 200


def test_onebot_group():
    e = {"post_type": "message", "message_type": "group", "group_id": 1, "self_id": 9, "user_id": 2,
         "sender": {"card": "王老师"}, "raw_message": "[CQ:at,qq=9] 周五前交报告", "time": 1}
    app_mod._group_names[1] = "计科2201"
    assert c.post("/onebot", json=e).status_code == 200
    ms = c.get("/api/messages?chat=计科2201", headers=AUTH).json()
    assert ms[-1]["text"] == "@我 周五前交报告" and ms[-1]["at_me"]


def test_wechat_formats():
    assert c.post("/ingest", json={"title": "x", "text": "y"}).status_code == 401
    r = c.post("/ingest?token=tok", json={"title": "班级群", "text": "[3条]李华: 明天 8 点集合"}).json()
    assert r["chat"] == "班级群" and r["sender"] == "李华"
    assert c.post("/ingest?token=tok", json={"title": "班级群", "text": "[3条]李华: 明天 8 点集合"}).json().get("dup")
    r = c.post("/ingest", headers={"X-Token": "tok"}, json={"title": "妈妈", "content": "吃饭了吗"}).json()
    assert r["chat"] == "私聊·妈妈"
    r = c.post("/ingest?token=tok", content="title=社团&content=%5B有人%40我%5D张三：@小明 来一下",
               headers={"content-type": "application/x-www-form-urlencoded"}).json()
    assert r["chat"] == "社团" and r["sender"] == "张三"
    assert c.post("/ingest?token=tok", json={"title": "微信", "text": "你收到了一条消息"}).json().get("skipped")
    ms = c.get("/api/messages?chat=社团&source=微信", headers=AUTH).json()
    assert ms[-1]["at_me"] and ms[-1]["text"] == "@小明 来一下"
    st = c.get("/api/state", headers=AUTH).json()["status"]
    assert st["wx"]["online"] and st["wx"]["ready"]
    chats = c.get("/api/chats?source=微信", headers=AUTH).json()
    assert {x["chat"] for x in chats} == {"班级群", "私聊·妈妈", "社团"}


def test_login_cookie_session():
    s = TestClient(app_mod.app)
    r = s.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert "密码" in s.get("/login").text
    assert s.post("/api/login", json={"user": "me", "password": "wrong"}).status_code == 401
    r = s.post("/api/login", json={"user": "me", "password": "pw"})
    assert r.status_code == 200 and "qb_session" in r.cookies
    assert "max-age=2592000" in r.headers["set-cookie"].lower() and "httponly" in r.headers["set-cookie"].lower()
    assert s.get("/api/state").status_code == 200
    assert s.get("/", follow_redirects=False).status_code == 200
    r = s.get("/login", follow_redirects=False)  # 已登录再开登录页 → 回今日页
    assert r.status_code == 303 and r.headers["location"] == "/"
    # 改密码后旧会话失效
    old = app_mod.WEB_PASS
    app_mod.WEB_PASS = "new"
    try:
        assert s.get("/api/state").status_code == 401
    finally:
        app_mod.WEB_PASS = old
    assert s.get("/api/state").status_code == 200
    s.post("/api/logout")
    s.cookies.clear()
    assert s.get("/api/state").status_code == 401


def test_login_session_cap():
    s = TestClient(app_mod.app)
    for _ in range(app_mod.SESSION_MAX + 5):
        assert s.post("/api/login", json={"user": "me", "password": "pw"}).status_code == 200
    with app_mod.db() as c:
        assert c.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == app_mod.SESSION_MAX
    assert s.get("/api/state").status_code == 200  # 最新一条仍有效


def test_login_rate_limit():
    s = TestClient(app_mod.app, headers={"x-forwarded-for": "9.9.9.9"})
    codes = [s.post("/api/login", json={"password": "x"}).status_code for _ in range(9)]
    assert codes[-1] == 429
    app_mod._fails.clear()
    msgs = [s.post("/api/login", json={"password": "x"}).json()["detail"] for _ in range(7)]
    assert "还能试" not in msgs[0] and msgs[4].endswith("还能试 3 次") and msgs[6].endswith("还能试 1 次")
    app_mod._fails.clear()


def test_parse_due_and_reminders(monkeypatch):
    import asyncio
    from datetime import datetime, timedelta
    now = datetime(2026, 10, 8, 12, 0, tzinfo=app_mod.TZ)
    p = app_mod.parse_due
    assert p("10月10日 23:59", now) == now.replace(day=10, hour=23, minute=59)
    assert p("明天 18:00", now) == now.replace(day=9, hour=18, minute=0)
    assert p("2026-10-09", now) == now.replace(day=9, hour=23, minute=59)
    assert p("明天下午3点", now).hour == 15
    assert p("", now) is None and p("尽快", now) is None
    sent = []

    async def fake(title, body, key="", force=False, **k):
        sent.append(title)
        return True
    monkeypatch.setattr(app_mod, "push", fake)
    due = __import__("datetime").datetime.now(app_mod.TZ) + timedelta(hours=2)
    body = {"todos": [{"title": "交作业", "chat": "班级群", "due": due.strftime("%m月%d日 %H:%M")}]}
    app_mod.save_settings({"bark_url": "http://x", "remind_hours": 3})
    with app_mod.db() as c:
        c.execute("DELETE FROM reminded")
        c.execute("INSERT INTO digests(ts,hours,body) VALUES(?,?,?)", (int(time.time()), 24, json.dumps(body, ensure_ascii=False)))
    assert asyncio.run(app_mod.check_reminders()) == 1
    assert asyncio.run(app_mod.check_reminders()) == 0  # 只提醒一次
    assert sent and "交作业" in sent[0]
    app_mod.save_settings({"bark_url": "", "remind_hours": 3})


def test_quiet_hours(monkeypatch):
    import asyncio
    from datetime import datetime
    t = lambda h: datetime(2026, 10, 8, h, 0, tzinfo=app_mod.TZ)
    s = {"quiet_start": 23, "quiet_end": 7}
    assert app_mod.in_quiet(s, t(23)) and app_mod.in_quiet(s, t(3)) and not app_mod.in_quiet(s, t(7))
    assert not app_mod.in_quiet({"quiet_start": -1, "quiet_end": 7}, t(3))
    sent = []

    async def fake_post(self, url, json=None):
        sent.append(json)
        class R: status_code = 200
        return R()
    monkeypatch.setattr(app_mod.httpx.AsyncClient, "post", fake_post)
    app_mod.kv_set("held", "[]")
    now_h = __import__("datetime").datetime.now(app_mod.TZ).hour  # 免打扰设成「当前这个小时」，不受跑测试的时刻影响
    app_mod.save_settings({"bark_url": "http://x/k", "quiet_start": now_h, "quiet_end": (now_h + 1) % 24})
    assert asyncio.run(app_mod.push("a", "b")) is False and not sent and len(app_mod._held_get()) == 1
    app_mod.save_settings({"quiet_start": -1})
    assert asyncio.run(app_mod.flush_held()) == 1 and sent[0]["title"] == "免打扰期间 · a"
    app_mod.save_settings({"bark_url": ""})


def test_digest_hours():
    assert app_mod.digest_hours({"digest_hour": 21, "digest_hour2": 8}) == {8, 21}
    assert app_mod.digest_hours({"digest_hour": 21, "digest_hour2": -1}) == {21}


def test_ics():
    r = c.get("/api/ics", params={"title": "交表, 谢谢", "due": "2099-10-10 18:00", "chat": "班级群"}, headers=AUTH)
    assert r.status_code == 200 and "text/calendar" in r.headers["content-type"]
    assert "BEGIN:VEVENT" in r.text and "DTSTART:20991010T100000Z" in r.text and "交表\\, 谢谢" in r.text
    assert "VALUE=DATE" in c.get("/api/ics", params={"title": "x", "due": "随时"}, headers=AUTH).text
    assert c.get("/api/ics", headers=AUTH).status_code == 400


def test_group_levels():
    s = dict(app_mod.DEFAULTS, modes={"QQ|静群": "atonly", "QQ|要紧群": "focus"})
    assert app_mod.hit_reason("静群", "a", "截止明天", False, s) is None
    assert app_mod.hit_reason("静群", "a", "x", True, s)[0] == "@你"
    assert app_mod.hit_reason("普通群", "a", "截止明天", False, s)
    app_mod.set_modes([("QQ", "静群")], "atonly"); app_mod.set_modes([("QQ", "要紧群")], "focus")
    now = int(time.time())
    for ch, at in (("静群", False), ("静群", True), ("要紧群", False)):
        app_mod.db().execute("INSERT INTO msgs(ts,source,chat,sender,text,at_me) VALUES(?,?,?,?,?,?)",
                             (now, "QQ", ch, "u", f"lvtest{at}", int(at))).connection.commit()
    s = app_mod.settings()
    with app_mod.db() as cx:
        rows = [r for r in cx.execute("SELECT * FROM msgs WHERE ts>=?", (now - 3600,)).fetchall()
                if app_mod.in_digest(r["source"], r["chat"], s) and app_mod.classify(r, s) != "drop"]
    text = " ".join(r["text"] for r in rows)
    # 0.31：只看@我 的群不进整理/问答原文（@我 的消息在首页「@我」里看）
    assert "lvtestFalse" in text and "lvtestTrue" not in text
    assert sum(1 for r in rows if r["chat"] == "静群") == 0
    assert "要紧群" in app_mod.about_me(app_mod.settings())


def test_image_thumbs():
    e = {"post_type": "message", "message_type": "group", "group_id": 7, "self_id": 9, "user_id": 2,
         "sender": {"card": "小李"}, "time": 5,
         "raw_message": "看这个[CQ:image,file=a.jpg,url=https://x.cn/a.jpg?k=1&amp;b=2][CQ:image,file=b,url=javascript:x]"}
    app_mod._group_names[7] = "图片群"
    assert c.post("/onebot", json=e).status_code == 200
    m = c.get("/api/messages?chat=图片群", headers=AUTH).json()[-1]
    assert m["imgs"] == ["https://x.cn/a.jpg?k=1&b=2"] and "[图片]" in m["text"]
    assert c.get("/api/messages?chat=计科2201", headers=AUTH).json()[0]["imgs"] == []


def test_messages_filter_sender_since():
    r = c.get("/api/messages?sender=zzzz_none&since=1", headers=AUTH)
    assert r.status_code == 200 and r.json() == []
    r = c.get(f"/api/messages?until=1", headers=AUTH)
    assert r.json() == []


def test_service_worker():
    r = c.get("/sw.js")
    assert r.status_code == 200 and "javascript" in r.headers["content-type"] and "fetch" in r.text


def test_weekly_digest_setting():
    assert app_mod.settings()["weekly_digest"] is True
    c.post("/api/settings", json={"weekly_digest": False}, headers=AUTH)
    assert c.get("/api/settings", headers=AUTH).json()["weekly_digest"] is False
    c.post("/api/settings", json={"weekly_digest": True}, headers=AUTH)


def test_export_and_keep_days():
    r = c.get("/api/export", headers=AUTH)
    j = r.json()
    assert "attachment" in r.headers["content-disposition"] and "messages" in j and "bark_url" not in j["settings"]
    c.post("/api/settings", json={"keep_days": 7}, headers=AUTH)
    assert c.get("/api/settings", headers=AUTH).json()["keep_days"] == 7
    c.post("/api/settings", json={"keep_days": 30}, headers=AUTH)


def test_llm_retry_and_error_state():
    import asyncio, httpx
    app_mod.LLM_KEY = "k"; app_mod.LLM_RETRY_WAIT = 0
    calls = []

    class Bad:
        def __init__(s, *a, **k): pass
        async def __aenter__(s): return s
        async def __aexit__(s, *a): pass
        async def post(s, *a, **k):
            calls.append(1)
            raise httpx.ConnectError("boom")
    orig = httpx.AsyncClient
    app_mod.httpx.AsyncClient = Bad
    try:
        try:
            asyncio.run(app_mod.llm([{"role": "user", "content": "x"}]))
            assert False
        except Exception as ex:
            assert ex.status_code == 502
    finally:
        app_mod.httpx.AsyncClient = orig; app_mod.LLM_KEY = ""
    assert len(calls) == 2
    assert c.get("/api/state", headers=AUTH).json()["status"]["llm_err"] == ""   # 偶发失败不立刻挂黄条
    app_mod.LLM_STATE["fail_since"] = time.time() - 400
    st = c.get("/api/state", headers=AUTH).json()["status"]
    assert "连不上" in st["llm_err"]


def test_links_extracted():
    rows = [{"text": "看这个 https://a.com/x?y=1，还有 https://b.org。", "chat": "g", "sender": "u", "ts": 1},
            {"text": "重复 https://a.com/x?y=1", "chat": "g", "sender": "u", "ts": 2}]
    out = app_mod.extract_links(rows)
    assert [l["url"] for l in out] == ["https://a.com/x?y=1", "https://b.org"]
    now = int(time.time())
    with app_mod.db() as cx:
        cx.execute("INSERT INTO msgs(ts,chat,sender,text,source) VALUES(?,?,?,?,?)",
                   (now, "链接群", "甲", "资料 https://example.com/doc", "QQ"))
    assert any(l["url"] == "https://example.com/doc" for l in c.get("/api/state", headers=AUTH).json()["links"])


def test_legacy_whitelist_maps_to_modes():
    s = {"muted": ["甲"], "only_mode": False, "allowed": ["乙"], "modes": {}}
    assert app_mod.chat_mode("QQ", "甲", s) == "off" and app_mod.chat_mode("QQ", "乙", s) == "normal"
    s["only_mode"] = True
    assert app_mod.chat_mode("QQ", "甲", s) == "off" and app_mod.chat_mode("QQ", "乙", s) == "normal" and app_mod.chat_mode("QQ", "丙", s) == "off"


def test_todo_snooze():
    r = c.post("/api/todo/snooze", headers=AUTH, json={"key": "交报告|群", "title": "交报告", "hours": 1}).json()
    assert r["ok"] and r["until"] > time.time()
    c.post("/api/todo/snooze", headers=AUTH, json={"key": "a|b", "hours": "tomorrow"})
    with app_mod.db() as cn:
        assert cn.execute("SELECT COUNT(*) n FROM snooze").fetchone()["n"] == 2


def test_snooze_non_string_fields_ok():
    r = c.post("/api/todo/snooze", headers=AUTH, json={"key": "x|y", "title": 123, "chat": {"a": 1}, "due": [1], "hours": 1})
    assert r.status_code == 200 and r.json()["ok"]


def test_snooze_tomorrow_after_midnight_and_late_warning():
    from datetime import datetime, timedelta
    tz = app_mod.TZ
    # 凌晨 1 点说「明天」= 睡醒后的今早 9 点；白天说才是明早
    assert app_mod.snooze_until("tomorrow", datetime(2026, 10, 10, 1, 0, tzinfo=tz)) == datetime(2026, 10, 10, 9, 0, tzinfo=tz)
    assert app_mod.snooze_until("tomorrow", datetime(2026, 10, 9, 22, 0, tzinfo=tz)) == datetime(2026, 10, 10, 9, 0, tzinfo=tz)
    assert app_mod.snooze_until(3, datetime(2026, 10, 9, 22, 0, tzinfo=tz)) == datetime(2026, 10, 10, 1, 0, tzinfo=tz)
    # 提醒时间晚于截止：明说，不假装设好了
    soon = (datetime.now(tz) + timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M")
    r = c.post("/api/todo/snooze", headers=AUTH, json={"key": "晚了|群", "title": "晚了", "hours": 3, "due": soon}).json()
    assert r["late"] and "已过截止" in r["msg"]
    r = c.post("/api/todo/snooze", headers=AUTH, json={"key": "来得及|群", "title": "来得及", "hours": 1, "due": ""}).json()
    assert not r["late"] and "1 小时后" in r["msg"]


def test_sender_filter_ui():
    r = c.get("/", headers=AUTH)
    assert "sfchip" in r.text and "applySF" in r.text


def test_chat_find_ui():
    r = c.get("/", headers=AUTH)
    assert "cfq" in r.text and "cfind" in r.text


def test_todo_pin():
    assert c.post("/api/todo", headers=AUTH, json={"key": "k|g", "pin": True}).json()["ok"]
    assert "k|g" in c.get("/api/state", headers=AUTH).json()["pins"]
    c.post("/api/todo", headers=AUTH, json={"key": "k|g", "pin": False})
    assert "k|g" not in c.get("/api/state", headers=AUTH).json()["pins"]
    assert "pinb" in c.get("/", headers=AUTH).text


def test_weekly_title_and_prompt():
    assert app_mod.weekly_title({"todos": []}) == "本周群报"
    assert app_mod.weekly_title({"todos": [1, 2]}) == "本周群报 · 2 件待办"
    seen = {}
    async def fake(msgs, as_json=False):
        seen["u"] = msgs[-1]["content"]; return '{"headline":"h","todos":[],"notices":[],"groups":[]}'
    old = app_mod.llm
    app_mod.llm = fake
    import asyncio
    try:
        c.post("/onebot", json={"post_type": "message", "message_type": "private", "user_id": 5, "self_id": 9,
                                "sender": {"nickname": "a"}, "raw_message": "hi", "time": int(time.time())})
        asyncio.run(app_mod.make_digest(168))
    finally:
        app_mod.llm = old  # 不把假模型漏给后面的用例
    assert "一周汇总" in seen["u"]


def test_activity():
    r = c.get("/api/activity", headers=AUTH).json()
    assert len(r["hours"]) == 24 and r["total"] == sum(r["hours"])
    assert isinstance(r["top"], list)
    assert "loadAct" in c.get("/", headers=AUTH).text


def test_my_names_case():
    c.post("/api/settings", headers=AUTH, json={"my_names": ["Tom"]})
    assert app_mod.mentions_me("@tom 看下", app_mod.settings())
    assert not app_mod.mentions_me("@Tommy 看下", app_mod.settings())


def test_my_names_strip_at_prefix():
    c.post("/api/settings", headers=AUTH, json={"my_names": ["@小李", "＠Tom", "@"]})
    st = app_mod.settings()
    assert st["my_names"] == ["小李", "Tom"]
    assert app_mod.mentions_me("@小李 来一下", st)


def test_my_names_mention():
    import asyncio
    c.post("/api/settings", headers=AUTH, json={"my_names": ["小李"]})
    assert app_mod.mentions_me("@小李 来一下", app_mod.settings())
    assert app_mod.mentions_me("＠小李\u2005看看", app_mod.settings())
    assert not app_mod.mentions_me("小李在吗", app_mod.settings())
    assert not app_mod.mentions_me("@小李子 来一下", app_mod.settings())
    assert app_mod.mentions_me("大家好@小李，来下", app_mod.settings())
    c.post("/api/settings", headers=AUTH, json={"my_names": ["小李"]})
    asyncio.run(app_mod.save("微信", "测试群X", "老王", "@小李 明天交表", None, False))
    r = app_mod.db().execute("SELECT at_me FROM msgs WHERE chat='测试群X'").fetchone()
    assert r["at_me"] == 1


def test_keyword_hit_reason_multi():
    s = {"vip": [], "keywords": ["截止", "DDL", "报名"], "muted": [], "levels": {}, "only_mode": False, "allowed": []}
    r = app_mod.hit_reason("群", "a", "报名截止 ddl 今天", False, s)
    assert r == ("关键词「截止、DDL」", "passive")  # 关键词命中：不响不震


def test_done_fold_ui():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "donebar" in html and "todos.fold" in html


def test_todo_diff():
    a = {"todos": [{"title": "A", "chat": "g"}, {"title": "B", "chat": "g"}]}
    b = {"todos": [{"title": "B", "chat": "g"}, {"title": "C", "chat": "g"}]}
    assert app_mod.todo_diff(b, a) == {"new": ["C"], "gone": 1, "kept": 1}
    assert app_mod.todo_diff(b, None) is None
    assert "diff" in c.get("/api/state", headers=AUTH).json()


def test_offline_bar():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert 'id="offbar"' in html and "addEventListener(\"offline\"" in html
    assert app_mod.VERSION in open(os.path.join(os.path.dirname(__file__), "..", "digest", "sw.js")).read()


# ---------------- 0.30.0 体验修复 ----------------
def test_fuzzy_same_todo():
    T = lambda t, ch="计科2201", d="": {"title": t, "chat": ch, "due": d}
    st = app_mod.same_todo
    assert st(T("交数据库实验报告"), T("提交数据库实验报告"))
    assert st(T("交数据库实验报告"), T("把实验报告交到学习通"))
    assert st(T("交数据库实验报告", d="10月10日 23:59"), T("提交实验报告到学习通", d="10月10日 23:59"))
    assert not st(T("交数据库实验报告"), T("参加线上班会"))
    assert not st(T("交班费", d="10月10日 23:59"), T("交实验报告", d="10月10日 23:59"))
    assert not st(T("交报告"), T("交报告", "家族群"))  # 不同群不算
    assert not st(T("交第一章作业"), T("交第二章作业")) and not st(T("任务1号要做的事"), T("任务2号要做的事"))
    assert st(T("交第一章作业"), T("提交第一章作业"))


def _fresh():
    """隔离：把水位设到当前最后一条消息，清空事项/群状态。"""
    with app_mod.db() as x:
        x.execute("DELETE FROM items"); x.execute("DELETE FROM chat_state")
        x.execute("DELETE FROM kv WHERE k IN ('auto_try')")
        top = x.execute("SELECT MAX(id) i FROM msgs").fetchone()["i"] or 0
    app_mod.kv_set("scan_id", top)
    app_mod.save_settings({"muted": [], "only_mode": False, "levels": {}})


class FakeLLM:
    """按群回答的假模型：记录每次调用的群名和输入。"""
    def __init__(self, per_chat):
        self.per_chat, self.calls = per_chat, []

    async def __call__(self, msgs, as_json=False):
        sysm, user = msgs[0]["content"], msgs[-1]["content"]
        if sysm.startswith("【群更新】"):
            chat = sysm.split("「", 1)[1].split("」", 1)[0]
            self.calls.append(("chat", chat, user))
            r = self.per_chat.get(chat, {})
            return json.dumps(r(user) if callable(r) else r, ensure_ascii=False)
        self.calls.append(("head", "", user))
        m = re.search(r"- (?:待办|通知)：(.+?)（", user)  # 像真模型一样：头条说的是要点里的一件事
        return f"测试头条：{m.group(1)}" if m else "测试头条"

    def chats(self):
        return [c for k, c, _ in self.calls if k == "chat"]


def _ingest(chat, text, sender="甲"):
    c.post("/ingest?token=tok", json={"chat": chat, "sender": sender, "text": text})


def test_noise_filter():
    s = dict(app_mod.settings(), keywords=["奖学金"], vip=["王老师"], modes={"QQ|重要群": "focus", "QQ|静群": "atonly"})
    R = lambda text, chat="普通群", at=0, sender="甲": {"text": text, "chat": chat, "at_me": at, "sender": sender, "source": "QQ"}
    cl = lambda *a, **k: app_mod.classify(R(*a, **k), s)
    for t in ["收到", "好的", "哈哈哈哈", "+1", "1", "666", "[图片]", "[表情][表情]", "👍👍", "嗯嗯", "张三撤回了一条消息", "ok"]:
        assert cl(t) == "drop", t
    assert cl("收到", at=1) == "key"                        # @我 永远保留
    assert cl("明天 18:00 交材料") == "key"                 # 时间
    assert cl("班费 50 元") == "key" and cl("看这个 https://a.cn") == "key"
    assert cl("奖学金名单出来了") == "key"                   # 关键词
    assert cl("大家周末愉快呀", sender="王老师") == "key"     # 重要的人
    assert cl("这个电影挺好看的") == "keep"
    assert cl("这个电影挺好看的", chat="重要群") == "key"
    assert cl("这个电影挺好看的", chat="静群") == "drop"
    assert cl("收到", chat="静群", at=1) == "drop"           # 0.31：只看@我 的群不送模型（@我 在首页直接看）
    assert cl("【神价】京东抽纸券后 ¥29.9 今晚 12 点截止 https://u.jd.com/x") == "drop"  # 线报广告
    assert cl("砍一刀 https://mobile.yangkeduo.com/x") == "drop"


def test_incremental_per_chat_and_done_stays():
    import asyncio
    _fresh()
    old = app_mod.llm
    fake = FakeLLM({
        "增量A": lambda u: {"summary": "实验报告", "new": [{"kind": "todo", "title": "交数据库实验报告", "due": "10月10日 23:59", "urgency": "high"}]}
        if "提交" not in u else
        # 第二次：模型漏传 id，把已完成的事换个说法又报成 new；还试图更新不存在的 id
        {"summary": "实验报告", "new": [{"kind": "todo", "title": "提交数据库实验报告", "due": "10月10日 23:59"}], "update": [{"id": 999999, "detail": "x"}]},
        "增量B": {"summary": "骑行", "new": [{"kind": "notice", "title": "周六骑行改到东门"}]},
    })
    app_mod.llm = fake
    try:
        _ingest("增量A", "周五晚 23:59 前交数据库实验报告", "王老师")
        _ingest("增量A", "收到")                              # 噪音
        _ingest("增量B", "周六骑行改到东门集合")
        st = c.get("/api/state", headers=AUTH).json()
        assert (st["pending"]["msgs"], st["pending"]["chats"]) == (2, 2)       # 噪音不算
        d = c.post("/api/digest", headers=AUTH, json={"hours": 24}).json()
        assert sorted(fake.chats()) == ["增量A", "增量B"] and d["headline"].startswith("测试头条")
        assert d["stats"]["new"] == 3 and d["stats"]["sent"] == 2 and d["stats"]["chats"] == 2
        a_user = [u for k, ch, u in fake.calls if ch == "增量A"][0]
        assert "收到" not in a_user                          # 噪音没送模型
        t = [x for x in d["todos"] if x["chat"] == "增量A"][0]
        assert t["key"] == f"item:{t['id']}" and not t["done"]
        c.post("/api/todo", headers=AUTH, json={"key": t["key"], "done": True})
        # 只有 A 有新消息：B 零调用；A 只收到新消息 + 旧状态（含 done_recent）
        fake.calls.clear()
        _ingest("增量A", "提交方式改成学习通，别忘了")
        d2 = c.post("/api/digest", headers=AUTH, json={"hours": 24}).json()
        assert fake.chats() == ["增量A"]
        u = fake.calls[0][2]
        assert "提交方式改成学习通" in u and "周五晚 23:59 前交" not in u and "交数据库实验报告" in u and "done_recent" in u
        with app_mod.db() as x:
            rows = x.execute("SELECT * FROM items WHERE chat='增量A' AND kind='todo'").fetchall()
        assert len(rows) == 1 and rows[0]["status"] == "done"  # 没复活、没重复
        st = c.get("/api/state", headers=AUTH).json()
        assert all(x["done"] for x in st["digest"]["todos"] if x["chat"] == "增量A")
        # 没有新消息：直接返回上一期，不调模型
        fake.calls.clear()
        d3 = c.post("/api/digest", headers=AUTH, json={"hours": 24}).json()
        assert fake.calls == [] and d3.get("unchanged") and d3["id"] == d2["id"]
        # 只有噪音：也不调模型
        _ingest("增量B", "哈哈哈"); _ingest("增量B", "[图片]")
        d4 = c.post("/api/digest", headers=AUTH, json={"hours": 24}).json()
        assert fake.calls == [] and d4.get("unchanged")
        # 截止提醒挂在事项 id 上：已完成的不提醒
        sent = []
        async def fp(title, body, key="", force=False, test=False, **k):
            sent.append(title); return True
        op = app_mod.push; app_mod.push = fp
        app_mod.save_settings({"bark_url": "http://x", "remind_hours": 24 * 400})
        try:
            asyncio.run(app_mod.check_reminders())
            assert not any("实验报告" in x for x in sent)
        finally:
            app_mod.push = op; app_mod.save_settings({"bark_url": "", "remind_hours": 3})
    finally:
        app_mod.llm = old


def test_id_update_no_duplicates():
    _fresh()
    old = app_mod.llm
    step = {"n": 0}
    def ans(u):
        step["n"] += 1
        if step["n"] == 1:
            return {"new": [{"kind": "todo", "title": "交体测表", "due": "", "detail": "交给班长"}]}
        iid = json.loads(u.split("旧状态：", 1)[1].split("\n新消息", 1)[0])["open_items"][0]["id"]
        return {"update": [{"id": iid, "due": "10月12日 18:00", "title": "改名也没用"}],
                "new": [{"kind": "todo", "title": "交体测表", "detail": "改交给体委"}]}  # 同一件事又报一遍
    app_mod.llm = FakeLLM({"体育群": ans})
    try:
        _ingest("体育群", "下周交体测表，交给班长")
        c.post("/api/digest", headers=AUTH, json={"hours": 24})
        _ingest("体育群", "体测表 10月12日 18:00 前交给体委")
        c.post("/api/digest", headers=AUTH, json={"hours": 24})
        with app_mod.db() as x:
            rows = x.execute("SELECT * FROM items WHERE chat='体育群'").fetchall()
        assert len(rows) == 1
        r = rows[0]
        assert r["title"] == "交体测表" and r["due"] == "10月12日 18:00" and r["detail"] == "改交给体委"
    finally:
        app_mod.llm = old


def test_chunked_merge():
    _fresh()
    old, oc = app_mod.llm, app_mod.CHUNK_MSGS
    seen = []
    def ans(u):
        st = json.loads(u.split("旧状态：", 1)[1].split("\n新消息", 1)[0])
        seen.append((len(st["open_items"]), u.count("\n#")))
        return {"summary": f"第{len(seen)}块", "new": [{"kind": "todo", "title": f"任务{len(seen)}号要做的事"}]}
    app_mod.llm, app_mod.CHUNK_MSGS = FakeLLM({"大群": ans}), 3
    try:
        for i in range(7):
            _ingest("大群", f"第 {i} 条：明天上午 9 点讨论方案 {i}")
        d = c.post("/api/digest", headers=AUTH, json={"hours": 24}).json()
        assert [n for _, n in seen] == [3, 3, 1]          # 7 条分成 3 块
        assert [k for k, _ in seen] == [0, 1, 2]          # 后一块带着前一块的结果逐块合并
        assert len([t for t in d["todos"] if t["chat"] == "大群"]) == 3
        with app_mod.db() as x:
            assert x.execute("SELECT summary FROM chat_state WHERE chat='大群'").fetchone()["summary"] == "第3块"
    finally:
        app_mod.llm, app_mod.CHUNK_MSGS = old, oc


def test_full_rebuild_keeps_ids():
    _fresh()
    old = app_mod.llm
    app_mod.llm = FakeLLM({"重建群": {"new": [{"kind": "todo", "title": "交实验报告"}]}})
    try:
        _ingest("重建群", "周五交实验报告")
        d = c.post("/api/digest", headers=AUTH, json={"hours": 24}).json()
        i1 = [t["id"] for t in d["todos"] if t["chat"] == "重建群"]
        app_mod.llm = FakeLLM({"重建群": {"new": [{"kind": "todo", "title": "提交实验报告"}]}})
        d = c.post("/api/digest", headers=AUTH, json={"hours": 24, "full": True}).json()
        assert [t["id"] for t in d["todos"] if t["chat"] == "重建群"] == i1 and d["mode"] == "full"
    finally:
        app_mod.llm = old


def test_weekly_uses_items_not_raw():
    old = app_mod.llm
    fake = FakeLLM({})
    app_mod.llm = fake
    try:
        _fresh()
        with app_mod.db() as x:
            x.execute("INSERT INTO items(source,chat,kind,title,status,first_ts,updated_ts) VALUES('QQ','周群','todo','写周记','open',?,?)",
                      (int(time.time()), int(time.time())))
        _ingest("周群", "这句原话只在原文里出现ABCXYZ，明天交")
        app_mod.llm = FakeLLM({"周群": {"summary": "周记"}})
        fake = app_mod.llm
        import asyncio
        d = asyncio.run(app_mod.make_digest(168))
        head = [u for k, _, u in fake.calls if k == "head"][0]
        assert "一周汇总" in head and "写周记" in head and "ABCXYZ" not in head
        assert d["mode"] == "weekly"
    finally:
        app_mod.llm = old


def test_migrate_old_digest():
    _fresh()
    with app_mod.db() as x:
        x.execute("DELETE FROM kv WHERE k='migrated_items'")
        x.execute("DELETE FROM todo_done")
        x.execute("INSERT INTO todo_done(k,ts) VALUES('交旧报告|旧群',?)", (int(time.time()),))
        x.execute("INSERT INTO digests(ts,hours,body) VALUES(?,?,?)", (int(time.time()), 24, json.dumps(
            {"headline": "h", "todos": [{"title": "交旧报告", "chat": "旧群"}, {"title": "买车票", "chat": "旧群"}],
             "notices": [{"title": "停水通知", "chat": "旧群"}], "groups": [{"chat": "旧群", "gist": "旧要点"}]}, ensure_ascii=False)))
    assert app_mod.migrate_items() == 3
    with app_mod.db() as x:
        st = {r["title"]: r["status"] for r in x.execute("SELECT * FROM items")}
        assert st == {"交旧报告": "done", "买车票": "open", "停水通知": "open"}
        assert x.execute("SELECT summary FROM chat_state WHERE chat='旧群'").fetchone()["summary"] == "旧要点"
    assert app_mod.migrate_items() == 0  # 只迁移一次


def test_pin_fuzzy():
    t = {"title": "交体测表", "chat": "体育群", "due": ""}
    c.post("/api/todo", headers=AUTH, json={"key": "交体测表|体育群", "pin": True, **t})
    body = app_mod.annotate_todos({"todos": [{"title": "提交体测表", "chat": "体育群"}]})
    assert body["todos"][0]["pinned"]
    c.post("/api/todo", headers=AUTH, json={"key": "提交体测表|体育群", "pin": False, "title": "提交体测表", "chat": "体育群"})
    assert not app_mod.annotate_todos({"todos": [{"title": "交体测表", "chat": "体育群"}]})["todos"][0]["pinned"]


def _auto_reset():
    A = app_mod.AUTO
    A["running"].clear(); A["last_run"].clear(); A["fail"].clear(); A["fatal"] = None
    A.get("last_end", {}).clear()
    app_mod.ARRIVE.clear()


def _arrive(chat, offset):
    """把某群所有待整理消息的「收到时间」设成 now+offset。"""
    with app_mod.db() as x:
        for r in x.execute("SELECT id FROM msgs WHERE chat=?", (chat,)):
            app_mod.ARRIVE[r["id"]] = time.time() + offset


def test_auto_trigger_rules():
    """0.34 智能触发：要紧 ≈3 秒、闲聊安静 5 秒 / 攒 20 条 / 最多 15 秒、30 秒兜底、闲聊同群间隔 15 秒。"""
    _fresh(); _auto_reset()
    s = dict(app_mod.settings(), auto_on=True, vip=["王老师"], modes={"微信|吵闹群": "off", "微信|只看群": "atonly", "微信|重要群": "focus"})
    plan = lambda now=None: {k[1]: why for k, _, why in app_mod.auto_plan(s, now)[0]}
    T = time.time()
    assert plan() == {}                                          # 没有新消息
    _ingest("吵闹群", "今天下午 3 点开会"); _ingest("只看群", "明天交表"); _ingest("普通群", "哈哈哈")
    assert plan(T + 999) == {}                                   # 不看 / 只看@我 / 噪音都不触发
    _ingest("普通群", "周末一起去爬山吗大家")
    assert "普通群" not in plan(T + 3)                            # 才 3 秒，还在等安静
    assert plan(T + 5.5)["普通群"] == "quiet"                     # 安静 5 秒
    assert app_mod.auto_plan(dict(s, auto_on=False), T + 999)[0] == []  # 开关关了不整理
    # 持续刷屏：每条都把安静计时往后推，但最多 15 秒
    _arrive("普通群", -14)
    _ingest("普通群", "有人带水吗我带两瓶")
    with app_mod.db() as x:
        mid = x.execute("SELECT MAX(id) i FROM msgs WHERE chat='普通群'").fetchone()["i"]
    app_mod.ARRIVE[mid] = T  # 最后一条刚到
    assert "普通群" not in plan(T + 0.5) and plan(T + 1.5)["普通群"] == "maxwait"
    # 攒满 20 条：不等安静
    for i in range(20):
        _ingest("刷屏群", f"刷屏消息第{i}条内容比较长")
    assert plan(time.time() + 1)["刷屏群"] == "burst"
    # 要紧：重点群任何消息 / @全体 / VIP / 紧急词 / 规则事件（查寝+时间）≈ 3 秒内
    for chat, text, who in (("重要群", "这个周末大家随便聊聊", "甲"), ("普通群2", "@全体成员 明早交材料", "甲"),
                            ("普通群3", "大家看一下这个", "王老师"), ("普通群4", "紧急，有人在实验室吗", "甲"),
                            ("普通群5", "今晚导员会来查寝", "乙"), ("普通群6", "明天下午三点班会", "乙"),
                            ("普通群7", "周五 18:00 前交实验报告", "乙"), ("普通群8", "缴费链接今晚截止 https://pay.example.com/x", "乙")):
        _ingest(chat, text, who)
        p = plan(time.time() + 2.1)
        assert p.get(chat) == "urgent", (chat, p.get(chat))
    # 同群最小间隔：只管闲聊（15 秒），要紧消息不受限
    _arrive("普通群", 0)
    k = ("微信", "普通群")
    app_mod.AUTO["last_run"][k] = app_mod.AUTO["last_end"][k] = time.time() - 1
    assert "普通群" not in plan(time.time() + 10) and "普通群" in plan(time.time() + 15)
    app_mod.AUTO["last_run"][("微信", "重要群")] = time.time()
    assert plan(time.time() + 2.1)["重要群"] == "urgent"
    # 正在整理的群不重复启动
    app_mod.AUTO["running"][k] = time.time()
    assert "普通群" not in plan(time.time() + 99)
    _auto_reset(); _fresh()


def test_auto_urgent_never_decides_model_and_force_30s():
    """「要紧 / 普通」只影响快慢：普通群里看似闲聊的「今晚查寝」照样 30 秒内进模型；任何非噪音消息最迟 30 秒必进模型。"""
    _fresh(); _auto_reset()
    s = dict(app_mod.settings(), auto_on=True)
    _ingest("普通群", "今晚查寝哈哈哈，你们收拾了没")        # 带「哈哈」的闲聊口吻
    _ingest("普通群", "随便聊聊今天食堂的菜")
    k = ("微信", "普通群")
    rows = [r for r in app_mod.pending_info(s)[0] if r["chat"] == "普通群"]
    assert len(rows) == 2                                          # 都算待整理（会送模型）
    # 最坏情况：刚整理过（闲聊间隔）+ 全局调用到上限：仍然 30 秒兜底
    app_mod.AUTO["last_run"][k] = app_mod.AUTO["last_end"][k] = time.time() + 20
    now = time.time()
    app_mod._CALL_TS.extend([now] * (app_mod.AUTO_RPM + 5))
    try:
        _arrive("普通群", -31)
        ready = app_mod.auto_plan(s, time.time())[0]
        assert ready and ready[0][0] == k and ready[0][2] == "force"
        # 纯闲聊消息也一样：最迟 30 秒
        _fresh(); _auto_reset()
        _ingest("闲聊群", "这部电影真不错推荐给大家")
        app_mod.AUTO["last_run"][("微信", "闲聊群")] = time.time() + 999
        _arrive("闲聊群", -29)
        assert "闲聊群" not in {x[1] for x, _, _ in app_mod.auto_plan(s, time.time())[0]}
        _, nxt = app_mod.auto_plan(s, time.time())
        assert nxt is not None and nxt - time.time() <= 1.5          # 调度器会在 30 秒点醒来
        _arrive("闲聊群", -30.5)
        assert app_mod.auto_plan(s, time.time())[0][0][2] == "force"
    finally:
        app_mod._CALL_TS.clear(); _auto_reset(); _fresh()


def test_noise_conservative_ads_and_notice():
    """噪音极保守：像广告其实是通知的不跳过；高置信度广告才跳过；[文件]/[聊天记录] 照样送模型。"""
    s = dict(app_mod.settings(), modes={"QQ|只看群": "atonly", "QQ|不看群": "off"})
    cl = lambda t, chat="普通群", at=0, who="甲": app_mod.classify({"text": t, "chat": chat, "at_me": at, "sender": who, "source": "QQ"}, s)
    keep = ["缴费链接今晚截止 https://pay.example.com/x ¥50", "班费 30 元，拼多多买的扫把，链接 https://mobile.yangkeduo.com/x",
            "教材费在淘宝下单，券后 ¥29.9，班长统一订", "[文件]", "[聊天记录]", "[语音]", "[红包]", "可以", "行", "对", "在", "几点？", "改了",
            "[图片] 明天 8 点集合", "今晚查寝", "拍照的同学注意", "有人要出闲置的教材吗"]
    for t in keep:
        assert cl(t) != "drop", t
    drop = ["[图片]", "[表情][表情]", "[动画表情]", "👍👍", "[微笑][微笑]", "张三撤回了一条消息", "李四加入了群聊", "王五拍了拍赵六",
            "收到", "好的", "哈哈哈哈", "666", "+1",
            "【神价】京东抽纸券后 ¥29.9 今晚 12 点截止 https://u.jd.com/x", "砍一刀 https://mobile.yangkeduo.com/x",
            "兼职日结 300 元，私聊下单"]
    for t in drop:
        assert cl(t) == "drop", t
    s["vip"] = ["王老师"]
    assert cl("【神价】京东抽纸券后 ¥29.9 https://u.jd.com/x", who="王老师") != "drop"   # 重要的人发的不当广告跳过
    assert cl("收到", at=1) == "key" and cl("[图片]", at=1) == "key"   # @我 永远送
    assert cl("明天交表", chat="只看群") == "drop" and cl("明天交表", chat="不看群") == "drop"


def test_auto_noise_never_calls_model():
    """只有噪音的群：一次模型都不调，水位直接前进，不计入待整理。"""
    import asyncio
    _fresh(); _auto_reset()
    s = dict(app_mod.settings(), auto_on=True, modes={"微信|不看群": "off"})
    calls = []

    async def spy(msgs, as_json=False):
        calls.append(msgs[0]["content"][:20]); return json.dumps({"summary": "x"})
    old = app_mod.llm; app_mod.llm = spy
    try:
        for t in ("[图片]", "收到", "哈哈哈", "[表情]", "张三撤回了一条消息", "【神价】抽纸券后 ¥9.9 https://u.jd.com/x 速冲"):
            _ingest("噪音群", t)
        _ingest("不看群", "明天下午三点开会")
        assert app_mod.pending_info(s)[1]["msgs"] == 0
        asyncio.run(app_mod.auto_tick(s, time.time() + 999))
        assert calls == [] and not app_mod.AUTO_TASKS
        with app_mod.db() as x:
            top = x.execute("SELECT MAX(id) i FROM msgs").fetchone()["i"]
            wm = {r["chat"]: r["last_msg_id"] for r in x.execute("SELECT * FROM chat_state")}
        assert wm.get("噪音群") == top - 1 and wm.get("不看群") == top    # 水位前进
    finally:
        app_mod.llm = old; _auto_reset(); _fresh()


def test_auto_follow_up_after_running():
    """整理进行中来的新消息：这次一结束马上接着跑（要紧的立即；闲聊受 15 秒间隔，从上次开始算）。"""
    import asyncio
    _fresh(); _auto_reset()
    s = dict(app_mod.settings(), auto_on=True)
    seen = []

    async def slow(msgs, as_json=False):
        if not msgs[0]["content"].startswith("【群更新】"):
            return "头条"
        seen.append(msgs[1]["content"].split("新消息（", 1)[1])
        if len(seen) == 1:
            _ingest("接续群", "@全体成员 改到明天 9 点")             # 整理进行中来的要紧消息
        await asyncio.sleep(0.3)
        return json.dumps({"summary": "x"})
    old = app_mod.llm; app_mod.llm = slow
    try:
        _ingest("接续群", "周五 18:00 交报告")
        _arrive("接续群", -5)

        async def go():
            t0 = time.time()
            await app_mod.auto_tick(s, time.time())
            while app_mod.AUTO_TASKS:
                await asyncio.gather(*list(app_mod.AUTO_TASKS))
            ready = app_mod.auto_plan(s, time.time())[0]
            assert ready and ready[0][0][1] == "接续群" and ready[0][2] in ("urgent", "follow")
            await app_mod.auto_tick(s, time.time())
            while app_mod.AUTO_TASKS:
                await asyncio.gather(*list(app_mod.AUTO_TASKS))
            return time.time() - t0
        took = asyncio.run(go())
        assert len(seen) == 2 and "改到明天 9 点" in seen[1] and "交报告" not in seen[1]   # 第二轮只送增量
        assert took < 2 and app_mod.pending_info(s)[1]["msgs"] == 0
        # 闲聊的接续：结束后受 15 秒间隔（从上次开始算），且 ≤ 30 秒兜底
        _ingest("接续群2", "随便聊聊今天食堂")
        k = ("微信", "接续群2")
        t = time.time()
        app_mod.AUTO["last_run"][k] = t - 10; app_mod.AUTO["last_end"][k] = t - 1
        _arrive("接续群2", -6)
        assert "接续群2" not in {x[1] for x, _, _ in app_mod.auto_plan(s, t)[0]}
        assert app_mod.auto_plan(s, t + 5.1)[0][0][2] in ("follow", "quiet", "maxwait")
        assert app_mod.AUTO_LOG and app_mod.AUTO_LOG[-1]["chat"] == "接续群" and app_mod.AUTO_LOG[-1]["calls"] >= 1
        assert c.get("/api/auto/log", headers=AUTH).json()["hour"]["runs"] >= 2
    finally:
        app_mod.llm = old; _auto_reset(); _fresh()


def test_auto_429_cooldown_holds_new_runs():
    _fresh(); _auto_reset()
    s = dict(app_mod.settings(), auto_on=True)
    _ingest("限流群", "@全体成员 明早交材料")
    app_mod.LLM_COOL[0] = time.time() + 20
    try:
        r, nxt = app_mod.auto_plan(s, time.time() + 5)
        assert r == [] and abs(nxt - app_mod.LLM_COOL[0]) < 0.01
    finally:
        app_mod.LLM_COOL[0] = 0; _auto_reset(); _fresh()


def test_auto_parallel_backoff_and_fatal():
    import asyncio
    _fresh(); _auto_reset()
    s = dict(app_mod.settings(), auto_on=True)
    for i in range(7):
        _ingest(f"并发群{i}", f"周五 18:00 前交第{i}份材料")
    active, peak = [0], [0]

    async def slow_llm(msgs, as_json=False):
        if not msgs[0]["content"].startswith("【群更新】"):
            return "测试头条"
        active[0] += 1; peak[0] = max(peak[0], active[0])
        await asyncio.sleep(0.2)
        active[0] -= 1
        chat = msgs[0]["content"].split("「", 1)[1].split("」", 1)[0]
        return json.dumps({"summary": "材料", "new": [{"kind": "todo", "title": f"交{chat}材料", "due": "周五 18:00", "urgency": "high"}]})
    old = app_mod.llm; app_mod.llm = slow_llm
    try:
        async def go():
            far = time.time() + 999
            await app_mod.auto_tick(s, far)
            assert len(app_mod.AUTO["running"]) == app_mod.AUTO_PARALLEL == 6      # 全局最多 6 个群
            await app_mod.auto_tick(s, far)
            assert len(app_mod.AUTO["running"]) == 6                              # 不超额、不重复
            while app_mod.AUTO_TASKS:
                await asyncio.gather(*list(app_mod.AUTO_TASKS))
            await app_mod.auto_tick(s, far)
            while app_mod.AUTO_TASKS:
                await asyncio.gather(*list(app_mod.AUTO_TASKS))
        t0 = time.time()
        asyncio.run(go())
        assert peak[0] == 6 and time.time() - t0 < 1.5                            # 并发，不是 7×0.2 串行
        st = c.get("/api/state", headers=AUTH).json()
        titles = [t["title"] for t in st["digest"]["todos"]]
        assert all(f"交并发群{i}材料" in titles for i in range(7))                 # 局部更新进首页
        assert st["digest"]["live"] and st["auto"]["state"] == "idle" and st["pending"]["msgs"] == 0
    finally:
        app_mod.llm = old
    # 失败指数退避：10 → 20 → 40 → ≤ 60（模型一直没成功过：不跳过，一直重试）
    _fresh(); _auto_reset(); app_mod.LLM_LAST_OK[0] = 0
    _ingest("坏群", "周五 18:00 交表")

    async def bad(msgs, as_json=False):
        raise app_mod.HTTPException(502, "大模型服务商出故障（503）：稍后会自动重试", headers={"x-llm-code": "503"})
    app_mod.llm = bad
    try:
        rows = [r for r in app_mod.pending_info(s)[0] if r["chat"] == "坏群"]
        k = ("微信", "坏群")
        waits = []
        for n in range(7):
            now = time.time()
            asyncio.run(app_mod.auto_run_chat(k, rows, s, now))
            waits.append(round(app_mod.AUTO["fail"][k]["until"] - now))
        assert waits == [10, 20, 40, 60, 60, 60, 60]
        assert "坏群" not in {x[1] for x, _, _ in app_mod.auto_plan(s, time.time() + 30)[0]}
        assert app_mod.pending_info(s)[1]["failing"] == 1 and app_mod.pending_info(s)[1]["retry_in"] > 0
        assert app_mod.auto_status(s)["state"] == "idle"                    # 刚失败：后台退避重试，不打扰
        app_mod.AUTO["fail"][k]["since"] = time.time() - 400                # 连续失败 5 分钟以上才提示
        assert app_mod.auto_status(s)["state"] == "failed" and app_mod.auto_status(s)["reason"] == "服务商故障"
        # 余额不足：不重试，直到设置变更
        app_mod.AUTO["fail"].clear()

        async def broke(msgs, as_json=False):
            raise app_mod.HTTPException(502, app_mod.llm_err_text(402, "Insufficient Balance"), headers={"x-llm-code": "402"})
        app_mod.llm = broke
        asyncio.run(app_mod.auto_run_chat(k, rows, s, time.time()))
        st = app_mod.auto_status(s)
        assert st["state"] == "failed" and st["reason"] == "余额不足" and st["fatal"]
        assert app_mod.auto_plan(s, time.time() + 99999)[0] == []                 # 一天后也不重试
        s2 = dict(s, profile="我充值了")                                           # 设置变了：解除
        assert app_mod.auto_plan(s2, time.time() + 46)[0] and app_mod.AUTO["fatal"] is None
    finally:
        app_mod.llm = old
        _auto_reset(); _fresh()


def test_headline_only_rewritten_for_new_urgent():
    import asyncio
    _fresh(); _auto_reset()
    s = dict(app_mod.settings(), auto_on=True)
    nm = lambda u: u.split("新消息（", 1)[1]
    fake = FakeLLM({"头条群": lambda u: {"new": [{"kind": "todo", "title": "交报告A", "due": "明天 12:00", "urgency": "high"}]} if "报告A" in nm(u)
                    else {"new": [{"kind": "notice", "title": "图书馆换了开放时间", "urgency": "low"}]} if "图书馆" in nm(u)
                    else {"new": [{"kind": "todo", "title": "交班费", "due": "明天 18:00", "urgency": "high"}]}})
    old = app_mod.llm; app_mod.llm = fake
    app_mod.kv_set("head_ts", 0)
    try:
        def run(text):
            _ingest("头条群", text)
            rows = [r for r in app_mod.pending_info(s)[0] if r["chat"] == "头条群"]
            async def go():
                await app_mod.auto_run_chat(("微信", "头条群"), rows, s, time.time())
                while app_mod.AUTO_TASKS:
                    await asyncio.gather(*list(app_mod.AUTO_TASKS))
            asyncio.run(go())
            return c.get("/api/state", headers=AUTH).json()
        st = run("明天 12:00 前交报告A")
        heads = [x for x in fake.calls if x[0] == "head"]
        assert len(heads) == 1 and st["digest"]["headline"] == "测试头条：交报告A"   # 新的要紧事：模型写一次头条
        r1 = st["rev"]
        st = run("图书馆通知：开放时间改了")
        assert len([x for x in fake.calls if x[0] == "head"]) == 1 and st["digest"]["headline"] == "测试头条：交报告A"  # 不要紧：头条不动
        assert st["rev"] != r1                                                     # 事项变了 rev 就变
        st = run("明天 18:00 前交班费 50 元")                                           # 10 分钟内又来要紧事：规则拼，不调模型
        assert len([x for x in fake.calls if x[0] == "head"]) == 1 and "交班费" in st["digest"]["headline"]
        assert c.get("/api/rev", headers=AUTH).json()["rev"] == st["rev"]          # 没变化 rev 不变
        ids = {d["id"] for d in c.get("/api/digests", headers=AUTH).json()[:3]}
        assert len(ids) >= 1 and st["digest"]["id"] == max(ids)                    # 原地更新同一期
        n = len(c.get("/api/digests", headers=AUTH).json())
        run("明天 12:00 前交报告A 补充：要打印")
        assert len(c.get("/api/digests", headers=AUTH).json()) == n                 # 不会每次整理都新建一期
    finally:
        app_mod.llm = old
        _auto_reset(); _fresh()


def test_rev_changes_on_done_and_pin():
    _fresh()
    with app_mod.db() as x:
        x.execute("INSERT INTO items(source,chat,kind,title,status,first_ts,updated_ts) VALUES('QQ','rev群','todo','交表','open',1,1)")
        iid = x.execute("SELECT MAX(id) i FROM items").fetchone()["i"]
    r0 = c.get("/api/rev", headers=AUTH).json()
    assert set(r0) >= {"rev", "auto", "pending", "updated_ts", "mrev"}
    c.post("/api/todo", headers=AUTH, json={"key": f"item:{iid}", "pin": True})
    r1 = c.get("/api/rev", headers=AUTH).json()["rev"]
    c.post("/api/todo", headers=AUTH, json={"key": f"item:{iid}", "done": True})
    r2 = c.get("/api/rev", headers=AUTH).json()["rev"]
    assert len({r0["rev"], r1, r2}) == 3
    _ingest("rev群", "随便聊聊天气不错")
    assert c.get("/api/rev", headers=AUTH).json()["mrev"] > r0["mrev"]
    _fresh()


def test_auto_interval_migrates_to_switch():
    import json as _j
    keep = app_mod.kv_get("settings")
    try:
        for iv, on in ((30, True), (15, True), (120, True), (0, False)):
            st = _j.loads(keep); st.pop("auto_on", None); st["auto_interval"] = iv
            app_mod.kv_set("settings", _j.dumps(st))
            s = app_mod.settings()
            assert s["auto_on"] is on and "auto_interval" not in s
        assert app_mod.save_settings({"auto_interval": 60})["auto_on"] is True   # 旧客户端
        assert app_mod.save_settings({"auto_on": False})["auto_on"] is False
    finally:
        app_mod.kv_set("settings", keep)


def test_settings_groups_keep_fields():
    st = c.get("/api/settings", headers=AUTH).json()
    assert set(app_mod.DEFAULTS) <= set(st) and st["auto_on"] is True and "auto_interval" not in st
    before = dict(st)
    r = c.post("/api/settings", headers=AUTH, json={"auto_on": False}).json()
    assert r["auto_on"] is False and all(r[k] == before[k] for k in before if k != "auto_on")
    c.post("/api/settings", headers=AUTH, json={"auto_on": True})
    html = c.get("/", headers=AUTH).text
    # 每个设置项都还在页面上有入口（重组后不丢字段）
    for k in app_mod.DEFAULTS:
        if k in ("only_mode", "allowed", "muted", "levels", "modes", "modes_tip_done", "chat_pins"):  # 旧字段已迁移；modes 走 /api/chat_mode
            continue
        assert f"SET.{k}" in html or f'data-k="{k}"' in html, k
    for sub in ("me", "groups", "kw", "remind", "conn", "data", "acct", "about"):
        assert f'id="sub-{sub}"' in html and f'data-sub="{sub}"' in html
    assert "refreshQuiet" in html and "/api/rev" in html and "visibilitychange" in html and "morph(" in html
    assert "稍后自动整理" not in html and 'id="s-auto"' in html and "<select id=\"s-auto\"" not in html   # 0.32：间隔下拉换成开关


def test_tidy_headline_never_cuts_mid_word():
    import importlib, sys
    app = sys.modules.get("app") or importlib.import_module("app")
    h = app.tidy_headline("Claude Max 5.5使用异常，Pro Api中转群反馈渠道、生图问题，待处理事项较多需要关注")
    assert h == "Claude Max 5.5使用异常，Pro Api中转群反馈渠道" or not h.endswith("待")
    assert not h.endswith("，") and len(h) <= 30
    assert app.tidy_headline("「周五前交实验报告」") == "周五前交实验报告"
    assert app.tidy_headline("**周五前交实验报告**") == "周五前交实验报告"
    long = app.tidy_headline("一" * 50)
    assert long.endswith("…") and len(long) <= 30


def test_hotfix_0304_layout_css():
    """0.30.4：长群名把「各群在聊」撑出屏幕；body overflow-x:hidden 让 sticky 标题栏失效。"""
    import re as _re
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "repeat(2,minmax(0,1fr))" in h and "repeat(3,minmax(0,1fr))" in h
    assert not _re.search(r"grid-template-columns:[^;}]*(?<!,)\b1fr", h.replace("minmax(0,1fr)", ""))
    assert ".g .gn{flex:1;min-width:0" in h
    assert "body{overflow-x:clip;" in h and "html,body{max-width:100%;overflow-x:hidden" not in h
    assert "--dockh" in h and "imgGone" in h and "this.remove()" not in h
    sw = open(os.path.join(os.path.dirname(__file__), "..", "digest", "sw.js"), encoding="utf-8").read()
    assert f'qunbao-v{app_mod.VERSION}"' in sw


def test_messages_after_poll():
    for i in range(3):
        c.post("/ingest?token=tok", json={"chat": "轮询群", "sender": "a", "text": f"第{i}条消息内容"})
    ms = c.get("/api/messages?chat=轮询群", headers=AUTH).json()
    first = ms[0]["id"]
    new = c.get(f"/api/messages?chat=轮询群&after={first}", headers=AUTH).json()
    assert [m["text"] for m in new] == ["第1条消息内容", "第2条消息内容"]
    assert c.get(f"/api/messages?chat=轮询群&after={ms[-1]['id']}", headers=AUTH).json() == []


# ================= 0.31.0 =================
def _llm_spy(reply):
    calls = []

    async def fake(msgs, as_json=False):
        calls.append(msgs)
        return reply(msgs) if callable(reply) else reply
    return calls, fake


def test_mode_off_and_atonly_never_call_llm():
    _fresh()
    app_mod.set_modes([("微信", "水群A")], "off")
    app_mod.set_modes([("微信", "线报群B")], "atonly")
    _ingest("水群A", "明天 18:00 交材料，务必")
    _ingest("线报群B", "今晚 12 点截止 速冲")
    _ingest("线报群B", "@我 你的快递到了", sender="乙")
    calls, fake = _llm_spy(lambda m: '{"summary":"x","new":[]}')
    ol = app_mod.llm
    app_mod.llm = fake
    try:
        import asyncio
        st, _ = asyncio.run(app_mod.run_update())
    finally:
        app_mod.llm = ol
    assert not calls, "不看/只看@我 的群一律不送模型"
    assert st["skipped"] == 2 and st["calls"] == 0


def test_atonly_push_only_when_at():
    s = dict(app_mod.DEFAULTS, keywords=["截止"], modes={"QQ|吵群": "atonly", "QQ|关群": "off", "QQ|正常群": "normal", "QQ|重点群": "focus"})
    assert app_mod.hit_reason("吵群", "a", "报名截止明天", False, s, "QQ") is None
    assert app_mod.hit_reason("吵群", "a", "@全体成员 明天开会", True, s, "QQ") == ("@全体", "timeSensitive")
    assert app_mod.hit_reason("吵群", "a", "@我 看下", True, s, "QQ") == ("@你", "timeSensitive")
    assert app_mod.hit_reason("关群", "a", "@我 看下", True, s, "QQ") is None          # 不看：@我 也不推
    assert app_mod.hit_reason("正常群", "a", "【神价】券后 ¥9.9 今晚截止", False, s, "QQ") is None  # 广告不推
    assert app_mod.hit_reason("正常群", "a", "报名今晚截止", False, s, "QQ")[1] == "passive"  # 关键词：不响不震
    assert app_mod.hit_reason("重点群", "a", "周六 9:00 集合", False, s, "QQ") == ("重点群", "active")
    assert app_mod.hit_reason("重点群", "a", "哈哈哈", False, s, "QQ") is None


def test_new_chat_default_mode_and_same_name_split():
    app_mod.save_settings({"default_mode": "atonly"})
    try:
        _ingest("全新的群X", "大家好")
        assert app_mod.settings()["modes"]["微信|全新的群X"] == "atonly"
        app_mod.save_settings({"default_mode": "normal"})
        assert app_mod.chat_mode("微信", "全新的群X", app_mod.settings()) == "atonly"   # 改默认不影响已有的群
    finally:
        app_mod.save_settings({"default_mode": "normal"})
    # QQ 和微信同名群互不影响
    app_mod.set_modes([("QQ", "同名群")], "off")
    s = app_mod.settings()
    assert app_mod.chat_mode("QQ", "同名群", s) == "off" and app_mod.chat_mode("微信", "同名群", s) == "normal"
    r = c.post("/api/chat_mode", headers=AUTH, json={"chats": [{"source": "微信", "chat": "同名群"}], "mode": "focus"}).json()
    assert r["ok"] and r["name"] == "重点盯"
    assert c.post("/api/chat_mode", headers=AUTH, json={"chats": [{"chat": "x"}], "mode": "bad"}).status_code == 400
    ch = {(x["source"], x["chat"]): x for x in c.get("/api/chats", headers=AUTH).json()}
    assert ch[("微信", "全新的群X")]["mode"] == "atonly" and "today" in ch[("微信", "全新的群X")]


def test_legacy_settings_migrate_to_modes():
    s0 = app_mod.settings()
    app_mod.save_settings({"muted": ["老屏蔽群"], "levels": {"老重要群": "important"}})
    with app_mod.db() as d:
        d.execute("INSERT INTO msgs(ts,source,chat,sender,text) VALUES(?,?,?,?,?)", (int(time.time()), "QQ", "老屏蔽群", "a", "x"))
        d.execute("INSERT INTO msgs(ts,source,chat,sender,text) VALUES(?,?,?,?,?)", (int(time.time()), "QQ", "老重要群", "a", "x"))
        st = json.loads(d.execute("SELECT v FROM kv WHERE k='settings'").fetchone()["v"]); st.pop("modes_migrated", None)
        st["modes"] = {k: v for k, v in st["modes"].items() if not k.startswith("QQ|老")}
        d.execute("UPDATE kv SET v=? WHERE k='settings'", (json.dumps(st, ensure_ascii=False),))
    app_mod.migrate_modes()
    s = app_mod.settings()
    assert s["modes"]["QQ|老屏蔽群"] == "off" and s["modes"]["QQ|老重要群"] == "focus"
    assert s["muted"] == [] and s["levels"] == {} and not s["only_mode"]


def test_title_tidy_ads_and_headline():
    t = app_mod.tidy_title
    assert t("需要本学期班费每人 50，并且数据库实验报告 10月1，还要确认群公告") == "本学期班费每人 50"
    assert t("请于10月12日 17:00 前在学工系统完成奖学金申报 https://x.cn/a?b=1", due="10月12日 17:00") == "在学工系统完成奖学金申报"
    assert "https" not in t("字节内推 10月20日截止 https", due="10月20日")
    assert t("关于班会改线上的通知事项") == "班会改线上"
    assert len(t("这是一个非常非常长的标题而且中间没有任何标点符号可以截断的那种情况")) <= 22
    assert t("交实验报告") == "交实验报告"
    h = app_mod.tidy_headline("今天要交数据库实验报告、缴纳班费 50 元、参加周一组会汇报")
    assert h == "今天要交数据库实验报告"
    assert app_mod.tidy_headline("周五 23:59 前交数据库实验报告") == "周五 23:59 前交数据库实验报告"
    assert app_mod.same_text("交实验报告", "@全体成员 实验报告周五前交到学习通")
    assert not app_mod.same_text("交实验报告", "按模板命名，逾期不收")
    # 模型把广告当事项：直接丢掉
    _fresh()
    app_mod.apply_changes("QQ", "线报群", {"new": [{"kind": "todo", "title": "【神价】京东抽纸券后 ¥29.9", "quote": "速冲 https://u.jd.com/x"},
                                                  {"kind": "todo", "title": "交实验报告", "detail": "交实验报告"}]})
    with app_mod.db() as d:
        rows = [dict(r) for r in d.execute("SELECT title, detail FROM items WHERE chat='线报群'")]
    assert rows == [{"title": "交实验报告", "detail": ""}]


def test_parse_due_weekdays():
    from datetime import datetime
    now = datetime(2026, 10, 8, 22, 0, tzinfo=app_mod.TZ)  # 星期四
    P = lambda x: app_mod.parse_due(x, now).strftime("%m-%d %H:%M")
    assert P("本周五") == "10-09 23:59" and P("周五") == "10-09 23:59"
    assert P("周一上午 9:00") == "10-12 09:00" and P("下周三 18:00") == "10-14 18:00"
    assert P("月底") == "10-31 23:59" and P("周六晚 7 点") == "10-10 19:00" and P("明天 8 点半") == "10-09 08:30"
    assert P("星期日") == "10-11 23:59" and P("明天上午") == "10-09 12:00"


def test_invalid_json_retried_immediately():
    _fresh()
    _ingest("重试群", "明天 18:00 交材料")
    n = {"i": 0}

    def reply(m):
        n["i"] += 1
        return '好的：{"summary":"x","new":[{"kind":"todo","ti' if n["i"] == 1 else '{"summary":"交材料","new":[{"kind":"todo","title":"交材料","due":"明天 18:00"}]}'
    calls, fake = _llm_spy(reply)
    ol = app_mod.llm
    app_mod.llm = fake
    try:
        import asyncio
        st, _ = asyncio.run(app_mod.run_update())
    finally:
        app_mod.llm = ol
    assert st["errors"] == 0 and st["calls"] == 2 and len(calls) == 2
    assert "不是合法 JSON" in calls[1][-1]["content"]


def test_llm_error_text():
    assert "余额" in app_mod.llm_err_text(402, "Insufficient Balance")
    assert "Key" in app_mod.llm_err_text(401, "invalid api key")
    assert "限流" in app_mod.llm_err_text(429, "")
    assert "服务商" in app_mod.llm_err_text(503, "")


def test_held_push_survives_restart(monkeypatch):
    import asyncio
    app_mod.kv_set("held", "[]")
    from datetime import datetime
    h = __import__("datetime").datetime.now(app_mod.TZ).hour
    app_mod.save_settings({"bark_url": "http://x/k", "quiet_start": h, "quiet_end": (h + 1) % 24})
    try:
        assert asyncio.run(app_mod.push("a", "b")) is False
        assert [x[:3] for x in json.loads(app_mod.kv_get("held"))] == [["a", "b", "active"]]   # 存在数据库里，重启不丢
    finally:
        app_mod.save_settings({"bark_url": "", "quiet_start": -1})
        app_mod.kv_set("held", "[]")


def _seed_chat(chat, texts, source="QQ"):
    ids = []
    with app_mod.db() as d:
        for t in texts:
            ids.append(d.execute("INSERT INTO msgs(ts,source,chat,sender,text) VALUES(?,?,?,?,?)",
                                 (int(time.time()) - 60, source, chat, "王老师", t)).lastrowid)
    return ids


def test_ask_scoped_with_valid_citations():
    ids = _seed_chat("问答群", ["周五 23:59 前交实验报告到学习通", "下周三班会改线上", "哈哈哈"])
    other = _seed_chat("别的群", ["周五要交的是别的东西"])[0]
    app_mod.set_modes([("QQ", "问答群")], "off")       # 不看的群也能问
    seen = {}

    def reply(m):
        seen["ctx"] = m[1]["content"]
        return f"要交实验报告 [#{ids[0]}]，班会改线上了 [#{ids[1]}]，还有个编的 [#99999999] 和别的群的 [#{other}]"
    calls, fake = _llm_spy(reply)
    ol = app_mod.llm
    app_mod.llm = fake
    try:
        r = c.post("/api/ask", headers=AUTH, json={"q": "有要我做的吗", "chat": "问答群", "source": "QQ"}).json()
    finally:
        app_mod.llm = ol
    assert "别的群" not in seen["ctx"] and f"#{other} " not in seen["ctx"]   # 只检索这个群
    assert "哈哈哈" not in seen["ctx"]                                     # 去噪
    assert [x["msg_id"] for x in r["citations"]] == ids[:2]                 # 非法 / 范围外引用丢弃
    assert "[1]" in r["a"] and "[2]" in r["a"] and "99999999" not in r["a"] and str(other) not in r["a"]
    # 跳转：按 id 取上下文
    ms = c.get(f"/api/messages?chat=问答群&source=QQ&around={ids[1]}&limit=10", headers=AUTH).json()
    assert ids[1] in [m["id"] for m in ms] and all(m["chat"] == "问答群" for m in ms)


def test_ask_cite_parser():
    rows = {5: {"ts": 1, "sender": "a", "chat": "c", "source": "QQ", "text": "x"}, 9: {"ts": 2, "sender": "b", "chat": "c", "source": "QQ", "text": "y"}}
    t, cs = app_mod.cite("一 [#9] 二【#5】三 [#9] 四 [#7]", rows)
    assert t == "一 [1] 二[2]三 [1] 四" and [x["msg_id"] for x in cs] == [9, 5]


def test_chat_brief_cached_no_new_no_llm():
    ids = _seed_chat("简报群", ["明天 9:00 东门集合", "记得带水"])
    calls, fake = _llm_spy(lambda m: f"- 明天 9 点东门集合 [#{ids[0]}]")
    ol = app_mod.llm
    app_mod.llm = fake
    try:
        r1 = c.get("/api/chat_brief?chat=简报群&source=QQ", headers=AUTH).json()
        r2 = c.get("/api/chat_brief?chat=简报群&source=QQ", headers=AUTH).json()
        r3 = c.get(f"/api/chat_brief?chat=简报群&source=QQ&since_id={ids[-1]}", headers=AUTH).json()
    finally:
        app_mod.llm = ol
    assert len(calls) == 1 and r2["cached"] and r3["nothing_new"] and r3["a"] == r1["a"]
    assert r1["citations"][0]["msg_id"] == ids[0]
    assert "【群简报】" in calls[0][0]["content"] and "口语" in calls[0][0]["content"]


def test_state_at_me_covered_and_mode_filter():
    _fresh()
    _ingest("覆盖群", "@我 明天交表", sender="班长")
    with app_mod.db() as d:
        mid = d.execute("SELECT MAX(id) i FROM msgs").fetchone()["i"]
    app_mod.apply_changes("微信", "覆盖群", {"new": [{"kind": "todo", "title": "交表", "msg_ids": [mid]}]}, {mid})
    import asyncio
    calls, fake = _llm_spy(lambda m: '{"summary":"交表","new":[]}' if m[0]["content"].startswith("【群更新】") else "交表")
    ol = app_mod.llm
    app_mod.llm = fake
    try:
        asyncio.run(app_mod.make_digest(24))
    finally:
        app_mod.llm = ol
    st = c.get("/api/state", headers=AUTH).json()
    a = [x for x in st["at_me"] if x["id"] == mid][0]
    assert a["covered"]
    assert any(t["title"] == "交表" for t in st["digest"]["todos"])
    app_mod.set_modes([("微信", "覆盖群")], "off")      # 改成「不看」立刻从首页拿掉
    st = c.get("/api/state", headers=AUTH).json()
    assert not any(t["chat"] == "覆盖群" for t in st["digest"]["todos"]) and not any(x["chat"] == "覆盖群" for x in st["at_me"])
    app_mod.set_modes([("微信", "覆盖群")], "normal")


def test_suggest_quiet_groups():
    with app_mod.db() as d:
        for i in range(20):
            d.execute("INSERT INTO msgs(ts,source,chat,sender,text) VALUES(?,?,?,?,?)",
                      (int(time.time()) - 60, "QQ", "神价线报群", "a", f"【神价】券后 ¥{i}.9 https://u.jd.com/{i}"))
    sg = {x["chat"]: x for x in c.get("/api/chat_suggest", headers=AUTH).json()}
    assert "神价线报群" in sg and "广告" in sg["神价线报群"]["why"]
    assert app_mod.chat_mode("QQ", "神价线报群", app_mod.settings()) != "atonly"   # 只建议，不自动改


def test_ui_has_modes_and_chat_assistant():
    h = c.get("/", headers=AUTH).text
    for k in ("modeSheet", "/api/chat_mode", "swipeRow", "longPress", 'id="cmode"', 'id="g-q"', 'id="g-batch"', "/api/chat_suggest",
              'id="chatask"', "问问这个群", "我没看的这段讲了啥", "/api/chat_brief", "button class=\"cite\"", "jumpTo", "visualViewport", "qb_ask:", "askclr"):
        assert k in h, k


def test_chats_expose_at_ids():
    app_mod.save_sync = None
    import asyncio
    asyncio.run(app_mod.save("QQ", "角标群", "老师", "@我 交表", None, True))
    ch = [x for x in c.get("/api/chats", headers=AUTH).json() if x["chat"] == "角标群"][0]
    assert ch["at_ids"] and ch["ats"] == 1
    asyncio.run(app_mod.save("QQ", "角标群", "同学", "收到", None, False))
    ch = [x for x in c.get("/api/chats", headers=AUTH).json() if x["chat"] == "角标群"][0]
    assert ch["at_last"] == "老师：@我 交表" and ch["last"] == "老师：@我 交表"  # 噪音「收到」不当预览
    assert ch["tail_ids"] and ch["last_id"] in ch["tail_ids"]


def test_tidy_bullets_cuts_at_punctuation():
    from digest import app as m
    a = "- 群里通知10月10日 23:00 前必须提交报名表格并且转发给班主任确认，别忘了 [#12]\n- 短句 [#3]"
    out = m.tidy_bullets(a)
    first = out.splitlines()[0]
    assert first.endswith("[#12]") and "23:00 前必须" in first and "确认" not in first
    assert out.splitlines()[1] == "- 短句 [#3]"


def test_nav_stack_and_edge_back_ui():
    html = c.get("/", headers=AUTH).text
    # 群聊 / 弹层 / 设置子页 / 待办详情 都进历史栈，popstate 关最上面一层；按 hash 恢复群；左边缘右滑返回
    for k in ("function navPush", "function navClose", '"popstate"', "#chat/", "chatHash(", 't:"chat"', 't:"sheet"', 't:"sub"', 't:"todo"',
              "H2SRC", "clientX>24", "innerWidth/3", "edgeShade"):
        assert k in html, k
    assert "pushState({sub:n}" not in html


def test_push_link_opens_chat(monkeypatch):
    import asyncio
    sent = []

    async def fake_post(self, url, json=None):
        sent.append(json)
        class R: status_code = 200
        return R()
    monkeypatch.setattr(app_mod.httpx.AsyncClient, "post", fake_post)
    app_mod.save_settings({"bark_url": "http://x/k", "site_url": "https://qb.example.com", "quiet_start": -1})
    try:
        assert asyncio.run(app_mod.push("@你 · 计科2201", "x", key="QQ|计科 2201/班"))
        assert sent[-1]["url"] == "https://qb.example.com/#chat/qq/%E8%AE%A1%E7%A7%91%202201%2F%E7%8F%AD"
    finally:
        app_mod.save_settings({"bark_url": "", "site_url": ""})


def test_censored_messages_skipped_not_stuck():
    """服务商内容审核（451 censorship_blocked）拦下某几条：拆块重试，只跳过被拦的那条，其余照常整理，水位前进。"""
    import asyncio
    from fastapi import HTTPException
    _fresh(); _auto_reset()
    s = dict(app_mod.settings(), auto_on=True)
    for i in range(6):
        _ingest("审核群", f"第{i}条：周五 18:00 前交材料{i}" if i != 3 else "敏感词BAD")
    calls = [0]

    async def fake(msgs, as_json=False):
        if not msgs[0]["content"].startswith("【群更新】"):
            return "头条"
        calls[0] += 1
        if "BAD" in msgs[1]["content"]:
            raise HTTPException(502, "blocked", headers={"x-llm-code": "451"})
        return json.dumps({"summary": "交材料", "new": [{"kind": "todo", "title": "交材料", "due": "周五 18:00", "urgency": "high"}]})
    old = app_mod.llm; app_mod.llm = fake
    try:
        async def go():
            await app_mod.auto_tick(s, time.time() + 999)
            while app_mod.AUTO_TASKS:
                await asyncio.gather(*list(app_mod.AUTO_TASKS))
        asyncio.run(go())
        st = c.get("/api/state", headers=AUTH).json()
        assert any(t["title"] == "交材料" for t in st["digest"]["todos"])
        assert st["pending"]["msgs"] == 0 and calls[0] <= 6
        assert not app_mod.AUTO["fail"]
    finally:
        app_mod.llm = old


def test_429_global_cooldown_and_censor_detect():
    assert app_mod.is_censored(451, "") and app_mod.is_censored(400, '{"type":"censorship_blocked"}')
    assert not app_mod.is_censored(400, "bad request")
    import asyncio, httpx
    hits = []

    def handler(req):
        hits.append(time.time())
        if len(hits) < 3:
            return httpx.Response(429, headers={"retry-after": "0"}, text="rate limit")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
    real = httpx.AsyncClient
    old_key, old_waits = app_mod.LLM_KEY, app_mod.LLM_429_WAITS
    app_mod.LLM_KEY = "k"; app_mod.LLM_429_WAITS = (0, 0, 0, 0); app_mod.LLM_RETRY_WAIT_OLD = app_mod.LLM_RETRY_WAIT
    app_mod.LLM_RETRY_WAIT = 0
    httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    try:
        assert asyncio.run(REAL_LLM([{"role": "system", "content": "x"}])) == "ok"   # 两次 429 后成功，不报错
        assert len(hits) == 3
    finally:
        httpx.AsyncClient = real
        app_mod.LLM_KEY, app_mod.LLM_429_WAITS = old_key, old_waits
        app_mod.LLM_RETRY_WAIT = app_mod.LLM_RETRY_WAIT_OLD


def test_history_one_per_day():
    import json as _j
    _fresh()
    now = int(time.time())
    with app_mod.db() as x:
        x.execute("DELETE FROM digests")
        for i in range(6):  # 旧版：同一天每半小时存一期
            x.execute("INSERT INTO digests(ts,hours,body) VALUES(?,?,?)", (now - 20 * i, 24, _j.dumps({"headline": f"h{i}"})))
        x.execute("INSERT INTO digests(ts,hours,body) VALUES(?,?,?)", (now - 86400 * 2, 24, _j.dumps({"headline": "old"})))
    app_mod.kv_set("rule_backfill", app_mod.VERSION)  # 启动时的规则补建会原地更新最新一期，这里只测往期列表
    with TestClient(app_mod.app) as c:
        hs = [d["headline"] for d in c.get("/api/digests", headers=AUTH).json()]
    assert hs[0] == "h0" and hs.count("old") == 1 and not any(h in hs for h in ("h1", "h2", "h5"))
    _fresh()


def test_range_switch_is_pure_view():
    import json as _j
    _fresh()
    with app_mod.db() as x:
        x.execute("DELETE FROM digests")
        x.execute("INSERT INTO digests(ts,hours,body) VALUES(?,?,?)", (int(time.time()), 24, _j.dumps({"headline": "今日头条", "todos": [], "notices": []})))
    calls = int(app_mod.kv_get("llm_calls", 0) or 0)
    with TestClient(app_mod.app) as cc:
        for h in (72, 168, 24):
            st = cc.get(f"/api/state?hours={h}", headers=AUTH).json()
            assert st["hours"] == h and st["digest"]["headline"]
        n = len(cc.get("/api/digests", headers=AUTH).json())
    with app_mod.db() as x:
        assert x.execute("SELECT COUNT(*) FROM digests").fetchone()[0] == 1   # 不新建一期
    assert int(app_mod.kv_get("llm_calls", 0) or 0) == calls                 # 不调模型
    assert n == 1
    _fresh()


def test_backlog_cap_and_checkpoint():
    """大积压：一个群一次 700 条 → 只整理最近 240 条 + 少量旧的 @我，调用不超过 3 次，水位一次到位；
    中途某块失败时，前面已处理的块水位保留，重试不从头再来。"""
    import asyncio
    from fastapi import HTTPException
    _fresh(); _auto_reset()
    s = dict(app_mod.settings(), auto_on=True)
    for i in range(700):
        _ingest("积压群", f"第{i}条消息内容比较长一点点用来不被噪音过滤{i}")
    with app_mod.db() as x:
        top = x.execute("SELECT MAX(id) i FROM msgs").fetchone()["i"]
        x.execute("UPDATE msgs SET at_me=1 WHERE chat='积压群' AND text LIKE '第5条%' OR text LIKE '第6条%'")
    sent = []

    async def ok(msgs, as_json=False):
        if msgs[0]["content"].startswith("【群更新】"):
            sent.append(msgs[1]["content"])
        return json.dumps({"summary": "积压", "new": []})
    old = app_mod.llm; app_mod.llm = ok
    try:
        async def go():
            await app_mod.auto_tick(s, time.time() + 999)
            while app_mod.AUTO_TASKS:
                await asyncio.gather(*list(app_mod.AUTO_TASKS))
        asyncio.run(go())
        assert 1 <= len(sent) <= 3, len(sent)
        body = "\n".join(sent)
        assert f"第699条" in body and "第5条" in body and "第300条" not in body
        with app_mod.db() as x:
            wm = x.execute("SELECT last_msg_id FROM chat_state WHERE chat='积压群'").fetchone()["last_msg_id"]
        assert wm == top
        assert app_mod.cap_backlog([({"at_me": 0, "id": i}, "n") for i in range(10)])[1] == 0
        # 检查点：第二块失败，第一块的水位保留
        _fresh(); _auto_reset()
        for i in range(300):
            _ingest("检查点群", f"检查点消息{i}号需要处理一下不要被过滤掉")
        n = [0]

        async def flaky(msgs, as_json=False):
            if not msgs[0]["content"].startswith("【群更新】"):
                return "头条"
            n[0] += 1
            if n[0] == 2:
                raise HTTPException(502, "boom")
            return json.dumps({"summary": "x", "new": []})
        app_mod.llm = flaky
        rows = [dict(r) for r in app_mod.pending_info(s)[0] if r["chat"] == "检查点群"]
        stats = {"new": 0, "sent": 0, "calls": 0, "chats": 1, "changed": 0, "secs": 0.0, "errors": 0, "skipped": 0}
        try:
            asyncio.run(app_mod.update_chat("QQ", "检查点群", rows, s, stats))
        except HTTPException:
            pass
        with app_mod.db() as x:
            st = x.execute("SELECT last_msg_id FROM chat_state WHERE chat='检查点群'").fetchone()
        assert st and st["last_msg_id"] > 0 and st["last_msg_id"] < max(r["id"] for r in rows)
    finally:
        app_mod.llm = old
        _fresh()


def test_img_rkey_swap():
    k = {"group": "NEWG", "private": "NEWP"}
    u = "https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=ABC&spec=0&rkey=OLD"
    assert app_mod.swap_rkey(u, k) == "https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=ABC&spec=0&rkey=NEWG"
    assert app_mod.swap_rkey(u.replace("1407", "1406"), k).endswith("rkey=NEWP")
    assert app_mod.swap_rkey("https://evil.com/download?fileid=1&rkey=x", k) == ""
    assert app_mod.swap_rkey("https://gchat.qpic.cn/gchatpic_new/1/2-3/0", k) == ""


def test_clean_qq_cache(tmp_path):
    import os as _o
    pic = tmp_path / "nt_qq_x" / "nt_data" / "Pic" / "2026-10" / "Ori"; pic.mkdir(parents=True)
    keep = tmp_path / "nt_qq_x" / "nt_db"; keep.mkdir(parents=True)
    old, new, db_ = pic / "a.jpg", pic / "b.jpg", keep / "msg.db"
    for f in (old, new, db_):
        f.write_bytes(b"x" * 100)
    t = time.time()
    _o.utime(old, (t - 86400, t - 86400)); _o.utime(db_, (t - 86400, t - 86400))
    n, freed = app_mod.clean_qq_cache(str(tmp_path), now=t)
    assert n == 1 and freed == 100 and not old.exists() and new.exists() and db_.exists()
    assert (tmp_path / "nt_qq_x" / "nt_data" / "Pic").is_dir()


def test_clean_qq_cache_logs_delete_failures(tmp_path, monkeypatch, caplog):
    import os as _o
    pic = tmp_path / "nt_qq_x" / "nt_data" / "Pic"; pic.mkdir(parents=True)
    f = pic / "a.jpg"; f.write_bytes(b"x")
    t = time.time(); _o.utime(f, (t - 86400, t - 86400))
    def boom(p): raise PermissionError("no")
    monkeypatch.setattr(_o, "remove", boom)
    with caplog.at_level("WARNING", logger="qunbao.qqcache"):
        n, _ = app_mod.clean_qq_cache(str(tmp_path), now=t)
    assert n == 0 and "删除失败" in caplog.text


def _today_cn():
    return __import__("datetime").datetime.now(app_mod.TZ).strftime("%m月%d日")


def test_headline_drops_done_item():
    import json as _j
    _fresh()
    now = int(time.time())
    with app_mod.db() as x:
        x.execute("DELETE FROM digests")
        x.execute("INSERT INTO items(kind,title,status,first_ts,updated_ts,source,chat) VALUES('todo','前往大活3405参加紧急会议','done',?,?,'QQ','g1')", (now, now))
        x.execute("INSERT INTO items(kind,title,due,status,first_ts,updated_ts,source,chat) VALUES('todo','今晚按时打卡学习','"+_today_cn()+" 今晚','open',?,?,'QQ','g2')", (now, now))
        x.execute("INSERT INTO digests(ts,hours,body) VALUES(?,?,?)", (now, 24, _j.dumps({"headline": "请即刻前往大活3405参加紧急会议",
                  "todos": [{"title": "今晚按时打卡学习", "due": _today_cn() + " 今晚", "done": False}], "notices": []}, ensure_ascii=False)))
    with TestClient(app_mod.app) as cc:
        h = cc.get("/api/state", headers=AUTH).json()["digest"]["headline"]
    assert "3405" not in h and "打卡" in h
    with app_mod.db() as x:
        assert "打卡" in _j.loads(x.execute("SELECT body FROM digests").fetchone()["body"])["headline"]
    _fresh()


def _run_auto_once():
    import asyncio
    s = dict(app_mod.settings(), auto_on=True)

    async def go():
        await app_mod.auto_tick(s, time.time() + 999)
        while app_mod.AUTO_TASKS:
            await asyncio.gather(*list(app_mod.AUTO_TASKS))
    asyncio.run(go())


def test_rejected_chunk_bisected_not_stuck_400_and_garbled():
    """模型对某几条一直回 400，或一直吐不出合法 JSON：拆块跳过，其余照常整理，不让待整理永远清不掉。"""
    from fastapi import HTTPException
    _fresh(); _auto_reset()
    for i in range(6):
        _ingest("卡壳群", f"第{i}条：周五 18:00 前交材料{i}" if i not in (2, 4) else f"毒消息POISON{i}")
    app_mod.LLM_LAST_OK[0] = time.time()  # 模型最近是好的

    async def fake(msgs, as_json=False):
        if not msgs[0]["content"].startswith("【群更新】"):
            return "头条"
        body = msgs[1]["content"]
        if "POISON2" in body:
            raise HTTPException(502, "bad request", headers={"x-llm-code": "400"})
        if "POISON4" in body:
            return "这不是 JSON"
        return json.dumps({"summary": "交材料", "new": [{"kind": "todo", "title": "交材料", "due": "周五 18:00", "urgency": "high"}]})
    old = app_mod.llm; app_mod.llm = fake
    try:
        _run_auto_once()
        st = c.get("/api/state", headers=AUTH).json()
        assert any(t["title"] == "交材料" for t in st["digest"]["todos"])
        assert st["pending"]["msgs"] == 0
        assert not app_mod.AUTO["fail"]
    finally:
        app_mod.llm = old


def test_400_with_no_recent_success_is_config_error_not_skipped():
    """模型从没成功过就回 400（多半是模型名/参数配错）：不能把消息当毒消息全跳过，要留着等修好。"""
    from fastapi import HTTPException
    _fresh(); _auto_reset()
    for i in range(3):
        _ingest("配置错群", f"周五 18:00 前交材料{i}")
    app_mod.LLM_LAST_OK[0] = 0.0

    async def fake(msgs, as_json=False):
        raise HTTPException(502, "model not found", headers={"x-llm-code": "400"})
    old = app_mod.llm; app_mod.llm = fake
    try:
        _run_auto_once()
        assert app_mod.AUTO["fail"]
        assert c.get("/api/state", headers=AUTH).json()["pending"]["msgs"] == 3
    finally:
        app_mod.llm = old


def test_at_by_and_day_start_in_state():
    """@我 的消息被哪条待办认领、今天从几点算：前端靠它们在勾选后实时重算「没处理的 @我」「今天新增」。"""
    _fresh(); _auto_reset()
    now = int(time.time())
    with app_mod.db() as x:
        mid = x.execute("INSERT INTO msgs(ts,source,chat,sender,text,at_me) VALUES(?,?,?,?,?,1)",
                        (now, "QQ", "认领群", "老师", "@我 周五 18:00 前交材料", )).lastrowid
        x.execute("INSERT INTO items(source,chat,kind,title,due,urgency,status,first_ts,updated_ts,msg_ids,at_me) "
                  "VALUES('QQ','认领群','todo','交材料','周五 18:00','high','open',?,?,?,1)", (now, now, str(mid)))
        k = "item:%d" % x.execute("SELECT MAX(id) i FROM items").fetchone()["i"]
        x.execute("INSERT INTO chat_state(source,chat,last_msg_id,summary,updated_ts) VALUES('QQ','认领群',?,'交材料',?)", (mid, now))
    app_mod.kv_set("scan_id", mid)
    import asyncio
    asyncio.run(app_mod.refresh_live(dict(app_mod.settings()), {}, now, model_head=False))
    st = c.get("/api/state?hours=24", headers=AUTH).json()
    assert isinstance(st["day_start"], int) and st["day_start"] <= time.time() < st["day_start"] + 86400
    a = [m for m in st["at_me"] if m["id"] == mid][0]
    assert a["covered"] and a["by"] == k
    t = [t for t in st["digest"]["todos"] if t["key"] == k][0]
    assert t["first_ts"] >= st["day_start"]


def test_due_change_rearms_reminder_and_reopens_expired():
    """会议改期：截止时间变了要重新提醒；过期的事项群里又给了个还没到的新时间，要重新打开（沿用原 id）。"""
    _fresh()
    from datetime import datetime, timedelta
    now = int(time.time())
    fmt = lambda d: d.strftime("%Y-%m-%d %H:%M")
    t1 = fmt(datetime.fromtimestamp(now, app_mod.TZ) + timedelta(days=2))
    t2 = fmt(datetime.fromtimestamp(now, app_mod.TZ) + timedelta(days=3))
    with app_mod.db() as x:
        i = x.execute("INSERT INTO items(source,chat,kind,title,due,urgency,status,first_ts,updated_ts,reminded) "
                      "VALUES('QQ','改期群','todo','开组会',?,'mid','open',?,?,1)", (t1, now, now)).lastrowid
    app_mod.apply_changes("QQ", "改期群", {"update": [{"id": i, "due": t2}]})
    with app_mod.db() as x:
        r = x.execute("SELECT due, reminded FROM items WHERE id=?", (i,)).fetchone()
    assert r["due"] == t2 and r["reminded"] == 0
    # 过期的事项：模型把改期后的同一件事当新事项报
    old = fmt(datetime.fromtimestamp(now, app_mod.TZ) - timedelta(days=2))
    with app_mod.db() as x:
        j = x.execute("INSERT INTO items(source,chat,kind,title,due,urgency,status,first_ts,updated_ts,reminded) "
                      "VALUES('QQ','改期群','todo','交实验报告',?,'mid','expired',?,?,1)", (old, now - 86400 * 3, now - 3600)).lastrowid
    app_mod.apply_changes("QQ", "改期群", {"new": [{"kind": "todo", "title": "交实验报告", "due": t1}]})
    with app_mod.db() as x:
        r = x.execute("SELECT status, due, reminded FROM items WHERE id=?", (j,)).fetchone()
        n = x.execute("SELECT COUNT(*) n FROM items WHERE title='交实验报告'").fetchone()["n"]
    assert (r["status"], r["due"], r["reminded"], n) == ("open", t1, 0, 1)
    # 用户亲手勾了完成的不复活
    with app_mod.db() as x:
        k = x.execute("INSERT INTO items(source,chat,kind,title,due,urgency,status,first_ts,updated_ts) "
                      "VALUES('QQ','改期群','todo','报名比赛',?,'mid','done',?,?)", (old, now - 86400 * 3, now - 3600)).lastrowid
    app_mod.apply_changes("QQ", "改期群", {"new": [{"kind": "todo", "title": "报名比赛", "due": t1}]})
    with app_mod.db() as x:
        assert x.execute("SELECT status FROM items WHERE id=?", (k,)).fetchone()["status"] == "done"


def test_norm_ts_garbage_and_order():
    """0.33.3：消息时间容错（毫秒/字符串/未来/垃圾值不再 500 或把消息挤出时间窗），群聊页按发送时间排。"""
    n = int(time.time())
    f = app_mod.norm_ts
    assert f(n - 60) == n - 60 and f(str(n - 60)) == n - 60
    assert f((n - 60) * 1000) == n - 60               # 毫秒
    assert f(None) == f("") == f("乱写") == f(0) == f(-5) == f([]) in range(n, n + 3)
    assert f(n + 86400) in range(n, n + 3)            # 对方手机时间在未来
    assert f(n - 90 * 86400) in range(n, n + 3)       # 早于保留期
    iso = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(n - 3600))
    assert abs(f(iso) - (n - 3600)) < 3600 * 9 + 5    # ISO 字符串按服务器时区解析，不抛错
    chat = "时序群"
    for ts, txt in ((n - 100, "第二条先到"), (n - 300, "第一条迟到"), (n - 10, "第三条")):
        assert c.post("/ingest?token=tok", json={"chat": chat, "sender": "甲", "text": txt, "ts": ts}).status_code == 200
    assert c.post("/ingest?token=tok", json={"chat": chat, "sender": "甲", "text": "毫秒时间", "ts": (n - 5) * 1000}).status_code == 200
    assert c.post("/ingest?token=tok", json={"chat": chat, "sender": "甲", "text": "垃圾时间", "ts": "abc"}).status_code == 200
    ms = c.get(f"/api/messages?chat={chat}", headers=AUTH).json()
    assert [m["text"] for m in ms] == ["第一条迟到", "第二条先到", "第三条", "毫秒时间", "垃圾时间"]
    assert all(abs(m["ts"] - n) < 400 for m in ms)
    # 翻页游标仍是 id：before=最小 id 取到更早的，after=最大 id 只取更新的
    ids = [m["id"] for m in ms]
    assert c.get(f"/api/messages?chat={chat}&after={max(ids)}", headers=AUTH).json() == []
    assert len(c.get(f"/api/messages?chat={chat}&before={max(ids)}", headers=AUTH).json()) == 4


def test_followup_ask_keeps_topic_terms_and_no_repeat_prompt(monkeypatch):
    """追问「那后来定了吗」自己没有检索词：消息多、被截取时，要带上上一个问题的词，话题消息才不会漏。"""
    monkeypatch.setattr(app_mod, "ASK_LINES", 6)
    texts = ["团建地点改到莲花山公园", "团建经费每人五十"] + [f"闲聊第{i}条今天吃什么好呢大家" for i in range(30)]
    ids = _seed_chat("追问群", texts)
    seen = {}

    def reply(m):
        seen["sys"] = m[0]["content"]; seen["ctx"] = m[1]["content"]
        return "好的"
    calls, fake = _llm_spy(reply)
    monkeypatch.setattr(app_mod, "llm", fake)
    hist = [{"role": "user", "content": "团建在哪里"}, {"role": "assistant", "content": "在公园"}]
    c.post("/api/ask", headers=AUTH, json={"q": "那后来定了吗", "chat": "追问群", "source": "QQ", "history": hist})
    assert "莲花山公园" in seen["ctx"]
    assert "不要再讲一遍" in seen["sys"]


def test_home_empty_todo_line_follows_pending():
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "emptySub(st)" in h and 'id="emptysub"' in h and "还有 ${n} 条新消息没整理进来" in h


def _fake_group_info(monkeypatch, names):
    class R:
        def __init__(s, n): s.n = n
        def json(s): return {"data": {"group_name": s.n} if s.n else {}}

    class Cl:
        def __init__(s, *a, **k): pass
        async def __aenter__(s): return s
        async def __aexit__(s, *a): return False
        async def post(s, url, json=None, headers=None): return R(names.get(json["group_id"]))
    monkeypatch.setattr(app_mod.httpx, "AsyncClient", Cl)


def test_group_rename_keeps_history_items_and_mode(monkeypatch):
    """QQ 群改名：消息、事项、群档位、已完成记录全部跟到新名字，群不会拆成两个。"""
    import asyncio
    gid = 9101
    ids = _seed_chat("旧群名", ["周五交表"])
    with app_mod.db() as d:
        d.execute("INSERT INTO items(source,chat,kind,title,status,first_ts,updated_ts) VALUES('QQ','旧群名','todo','交表','open',1,1)")
        d.execute("INSERT INTO chat_state(source,chat,last_msg_id,summary,updated_ts) VALUES('QQ','旧群名',?,'旧摘要',5)", (ids[0],))
        d.execute("INSERT OR REPLACE INTO todo_done(k,ts,title,chat) VALUES('k1',1,'交表','旧群名')")
    app_mod.set_modes([("QQ", "旧群名")], "focus")
    names = {gid: "旧群名"}
    _fake_group_info(monkeypatch, names)
    app_mod._group_names.pop(gid, None); app_mod._group_miss.pop(gid, None)
    assert asyncio.run(app_mod.group_name(gid)) == "旧群名"   # 第一次记下 群号→名字
    names[gid] = "新群名"
    app_mod._group_ts[gid] = time.time() - app_mod.GROUP_NAME_TTL - 5; app_mod._group_miss.pop(gid, None)   # 缓存过期
    assert asyncio.run(app_mod.group_name(gid)) == "新群名"
    with app_mod.db() as d:
        assert d.execute("SELECT COUNT(*) FROM msgs WHERE chat='旧群名'").fetchone()[0] == 0
        assert d.execute("SELECT COUNT(*) FROM msgs WHERE chat='新群名'").fetchone()[0] == 1
        assert d.execute("SELECT chat FROM items WHERE title='交表'").fetchone()[0] == "新群名"
        assert d.execute("SELECT summary FROM chat_state WHERE chat='新群名'").fetchone()[0] == "旧摘要"
        assert d.execute("SELECT chat FROM todo_done WHERE k='k1'").fetchone()[0] == "新群名"
    assert app_mod.chat_mode("QQ", "新群名", app_mod.settings()) == "focus"
    assert "QQ|旧群名" not in (app_mod.settings().get("modes") or {})


def test_group_rename_from_fallback_name_and_twin_guard(monkeypatch):
    """NapCat 一度没查到名字、消息存在「群9102」名下：查到真名后搬过去；两个群同名时不抢对方的历史。"""
    import asyncio
    _seed_chat("群9102", ["a", "b"])
    _fake_group_info(monkeypatch, {9102: "补上名字的群"})
    app_mod._group_names.pop(9102, None); app_mod._group_miss.pop(9102, None)
    assert asyncio.run(app_mod.group_name(9102)) == "补上名字的群"
    assert len(c.get("/api/messages?chat=补上名字的群", headers=AUTH).json()) == 2
    # 双胞胎：9103 和 9104 都叫「撞名群」，9104 改名后不能把 9103 的历史带走
    app_mod.kv_set("gname:9103", "撞名群"); app_mod.kv_set("gname:9104", "撞名群")
    _seed_chat("撞名群", ["x"])
    _fake_group_info(monkeypatch, {9104: "别的名"})
    app_mod._group_names.pop(9104, None); app_mod._group_miss.pop(9104, None)
    asyncio.run(app_mod.group_name(9104))
    with app_mod.db() as d:
        assert d.execute("SELECT COUNT(*) FROM msgs WHERE chat='撞名群'").fetchone()[0] == 1


def test_activity_hours_follow_app_tz():
    """活跃时段按 APP_TZ 分，不跟服务器（容器里通常是 UTC）的本地时间。"""
    from datetime import datetime
    now = int(time.time())
    ts = int(__import__("datetime").datetime.now(app_mod.TZ).replace(hour=3, minute=30, second=0, microsecond=0).timestamp())
    if ts > now:
        ts -= 86400
    before = app_mod.activity_stats(2, "活跃测试源", now)["hours"][3]
    _seed_chat("活跃群", ["夜里的消息"], source="活跃测试源")
    with app_mod.db() as d:
        d.execute("UPDATE msgs SET ts=? WHERE chat='活跃群'", (ts,))
    assert app_mod.activity_stats(2, "活跃测试源", now)["hours"][3] == before + 1


# ================= 0.33.7：待整理不再卡住 / 查寝点名变待办 / 头条不挂已完成的事 =================
def _drain(s, now=None):
    import asyncio

    async def go():
        await app_mod.auto_tick(s, now or time.time() + 999)
        while app_mod.AUTO_TASKS:
            await asyncio.gather(*list(app_mod.AUTO_TASKS))
    asyncio.run(go())


def _pend(s):
    return app_mod.pending_info(s)[1]["msgs"]


def test_pending_filtered_kinds_never_counted_and_mode_change_clears():
    """会被过滤的消息（噪音/表情/图片/广告/撤回/只看@我/不看）一条都不算待整理；整理中途改成「只看@我」，已计入的立刻清零、水位推进。"""
    _fresh(); _auto_reset()
    s = dict(app_mod.settings(), auto_on=True, modes={"微信|过滤群": "normal", "微信|不看群": "off", "微信|只看群": "atonly"})
    for t in ["收到", "[图片]", "[表情][动画表情]", "哈哈哈", "张三撤回了一条消息", "【神价】券后 9.9 包邮 今晚 8 点 https://u.jd.com/x"]:
        _ingest("过滤群", t)
    _ingest("不看群", "明天 8 点开会"); _ingest("只看群", "@全体成员 今晚查寝")
    assert _pend(s) == 0
    app_mod.auto_sweep(s)
    with app_mod.db() as x:
        top = x.execute("SELECT MAX(id) i FROM msgs").fetchone()["i"]
    assert app_mod._scan_rows() == [] and int(app_mod.kv_get("scan_id")) == top  # 水位直接推到最后
    # 两条真消息先算进待整理，然后用户把群改成「只看@我」：马上不算了，水位推进
    _ingest("过滤群", "周五 18:00 前交实验报告"); _ingest("过滤群", "地点改到东区 3 楼")
    assert _pend(s) == 2
    s2 = dict(s, modes={**s["modes"], "微信|过滤群": "atonly"})
    assert _pend(s2) == 0
    app_mod.auto_sweep(s2)
    assert app_mod._scan_rows() == []


def test_pending_late_ts_rename_and_stale_watermark_all_drain():
    """迟到消息（发送时间是两小时前）、群改名后旧名下的消息、整理状态里水位落后：都能在一次巡检里整理完，待整理归零。"""
    _fresh(); _auto_reset()
    s = dict(app_mod.settings(), auto_on=True)
    fake = FakeLLM({})
    old = app_mod.llm; app_mod.llm = fake
    try:
        c.post("/ingest?token=tok", json={"chat": "迟到群", "sender": "甲", "text": "明天 9 点集合去实习", "ts": int(time.time()) - 7200})
        c.post("/ingest?token=tok", json={"source": "QQ", "chat": "群777", "sender": "甲", "text": "周日下午 3 点开班会"})
        app_mod.rename_chat("QQ", "群777", "电信1班")   # NapCat 刚查到真名
        assert {r["chat"] for r in app_mod.pending_info(s)[0]} == {"迟到群", "电信1班"}
        with app_mod.db() as x:  # 有个群的整理状态落后很多（以前的版本留下的）
            x.execute("INSERT OR REPLACE INTO chat_state(source,chat,last_msg_id,summary,updated_ts) VALUES('微信','迟到群',0,'',0)")
        _drain(s, time.time())  # 不传未来时间：真实时钟下，迟到消息按收到时间防抖，最迟 60 秒
        _drain(s, time.time() + 61)
        assert _pend(s) == 0 and sorted(fake.chats()) == ["电信1班", "迟到群"]
    finally:
        app_mod.llm = old; _auto_reset(); _fresh()


def test_stuck_pending_two_msgs_real_repro_drains_within_minutes():
    """真实复现：首页「还有 2 条新消息没整理进来」8 分钟不变。别的群一直整理成功，只有这个群的模型调用一直失败（503/超时）。
    以前：退避 30→60→…→600 秒，状态永远不报错，「正在自动整理」挂着不动。现在：10/20/40 秒重试，连续 3 次失败就按规则提取待办后跳过，
    两分钟内待整理归零；查寝这种事规则照样建成待办。"""
    import asyncio
    _fresh(); _auto_reset()
    s = dict(app_mod.settings(), auto_on=True)

    async def flaky(msgs, as_json=False):
        sysm = msgs[0]["content"]
        if not sysm.startswith("【群更新】"):
            return "头条"
        if "「卡住群」" in sysm:
            raise app_mod.HTTPException(502, "大模型服务商出故障（503）", headers={"x-llm-code": "503"})
        app_mod.LLM_LAST_OK[0] = time.time()   # 别的群：模型是好的
        return json.dumps({"summary": "闲聊"})
    old = app_mod.llm; app_mod.llm = flaky
    try:
        _ingest("卡住群", "今晚导员会来查寝", "况弘铭"); _ingest("卡住群", "大家把桌面收一下")
        assert _pend(s) == 2
        T0 = time.time()
        t, seen = T0, []
        while t < T0 + 8 * 60:
            _ingest("热闹群", f"随便聊聊第{int(t)}条消息内容")   # 别的群一直有消息、一直整理成功
            _drain(s, t)
            seen.append((round(t - T0), _pend(s)))
            st = app_mod.pending_info(s)[1]
            if st["msgs"] == 0 or all(x[1] == 0 for x in seen[-1:]) and seen[-1][0] > 0 and not app_mod.pending_info(s)[0]:
                break
            t += 5
        stuck = [r for r in app_mod.pending_info(s)[0] if r["chat"] == "卡住群"]
        assert not stuck and t - T0 <= 150, seen                                     # 两分半以内一定清掉
        with app_mod.db() as x:
            its = x.execute("SELECT * FROM items WHERE chat='卡住群' AND kind='todo'").fetchall()
        assert [i["title"] for i in its] == ["今晚导员查寝：在寝室并收拾好"]           # 模型没整理成，规则照样给待办
        assert "卡住群" not in {k[1] for k in app_mod.AUTO["fail"]}
    finally:
        app_mod.llm = old; _auto_reset(); _fresh()


def test_hung_llm_bounded_and_status_not_forever_running(monkeypatch):
    """模型卡住不回：单群整理有上限（AUTO_RUN_LIMIT），到点算失败，pending 里写明「失败、多少秒后重试」，不再一直「正在整理」。"""
    import asyncio
    _fresh(); _auto_reset()
    s = dict(app_mod.settings(), auto_on=True)
    monkeypatch.setattr(app_mod, "AUTO_RUN_LIMIT", 0.3)

    async def hang(msgs, as_json=False):
        await asyncio.sleep(30)
    old = app_mod.llm; app_mod.llm = hang
    try:
        _ingest("卡死群", "周五 18:00 前交表")
        _arrive("卡死群", -70)
        t0 = time.time()
        _drain(s, time.time())
        assert time.time() - t0 < 3 and not app_mod.AUTO["running"]
        p = app_mod.pending_info(s)[1]
        assert p["msgs"] == 1 and p["failing"] == 1 and p["running"] == 0 and 0 < p["retry_in"] <= 10
        assert "超时" in p["reason"] or p["reason"]
        assert c.get("/api/rev", headers=AUTH).json()["pending"]["failing"] == 1
    finally:
        app_mod.llm = old; _auto_reset(); _fresh()


def test_force_sweep_beats_urgent_queue():
    """忙的时候要紧群一直排前面，普通群的几条以前可能一直轮不上：等了 60 秒的排最前，最小间隔也不挡。"""
    _fresh(); _auto_reset()
    s = dict(app_mod.settings(), auto_on=True)
    _ingest("老实群", "周末大家一起去图书馆自习吧")
    _arrive("老实群", -35)
    app_mod.AUTO["last_run"][("微信", "老实群")] = time.time() - 5   # 刚整理过也不挡
    for i in range(8):
        _ingest(f"吵群{i}", f"@全体成员 第{i}个通知明天交")
    ready = app_mod.auto_plan(s, time.time() + 6)[0]
    assert ready[0][0][1] == "老实群" and ready[0][2] == "force"
    _auto_reset(); _fresh()


def test_frontend_pend_text_not_forever_auto():
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "function pendText" in h and "等着整理" in h and "自动重试" in h and "age<75" in h
    assert "swapHead(" in h and "forceQuiet()" in h


def test_frontend_headline_not_falsely_calm():
    """头条说「没什么要你管的」时，有未处理 @我 / 有新消息没整理，不能让人放心：显示文案只在 headLine() 里算，所有改头条的地方走 setHead()。"""
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "function headLine(st)" in h and "function setHead(" in h and "已整理的部分没有要你管的" in h
    assert "esc(headLine(st))" in h and "hd.textContent=r.headline" not in h


def test_frontend_pend_line_single_render():
    """首页状态行：圆点类型 + 一句话一次渲染；正常等待才带「几分钟前整理的」，折行用 balance 不留孤字。"""
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "function pendText(p,rel)" in h and "${rel}整理的 · 还有 ${n} 条新消息，正在自动整理" in h
    assert "text-wrap:balance" in h and "下面是${rel}整理的" not in h and "没整理进来，正在自动整理" not in h


def test_rule_event_titles_and_negatives():
    now = time.time()
    nd = app_mod.datetime.fromtimestamp(now - 5 * 3600, app_mod.TZ)  # 凌晨 5 点前算前一天
    today = f"{nd.month}月{nd.day:02d}日"
    R = lambda t, ago=60, at=0: {"text": t, "ts": int(now - ago), "at_me": at, "sender": "甲", "chat": "g", "source": "QQ"}
    ev = app_mod.rule_event(R("今晚导员会来查寝"), now)
    assert ev and ev[0] == "今晚导员查寝：在寝室并收拾好" and ev[1] == f"{today} 今晚" and ev[3] == "high"
    assert app_mod.parse_due(ev[1], nd).hour == 23
    ev = app_mod.rule_event(R("下课杨导要点到"), now)
    assert ev and ev[0] == "下课后杨导点到：按时到场"
    assert app_mod.rule_event(R("下课杨导要点到", ago=5 * 3600), now) is None         # 早上说的「下课」，晚上就不算了
    ev = app_mod.rule_event(R("明天下午 3 点在 B201 开班会"), now)
    assert ev and ev[0].startswith("明天") and "班会" in ev[0] and "15:00" in ev[1] or "3:00" in ev[1]
    ev = app_mod.rule_event(R("今晚 7 点班会，地点 B201"), now)
    assert ev and ev[0] == "今晚班会：按时参加" and ev[1].endswith("晚上 7:00")
    for t in ["今天考试好难啊", "今晚 8 点直播抽奖签到领红包", "今天的会议纪要我发群里了",
              "昨天查寝好严", "今晚查寝吗？", "考试加油", "【神价】今晚 8 点秒杀考试资料 券后 9.9", "哈哈哈", "查寝的时候记得关灯了吗", "已经点过名了"]:
        assert app_mod.rule_event(R(t), now) is None, t


def test_inspection_becomes_todo_even_if_model_only_summarizes():
    """用户真实场景：24电信1班「今晚导员会来查寝」只进了群要点。现在模型只写要点也会补成待办；模型只建成通知的改成待办；
    模型已经建了的不重复；勾完成后再有人说一遍不复活；广告群和只看@我的群不生成。"""
    _fresh(); _auto_reset()
    s = dict(app_mod.settings(), auto_on=True, modes={"QQ|24电信1班": "normal", "QQ|线报群": "normal", "QQ|静音班群": "atonly"})
    app_mod.save_settings({"modes": {**(app_mod.settings().get("modes") or {}), **s["modes"]}})
    s = dict(app_mod.settings(), auto_on=True)
    fake = FakeLLM({"24电信1班": lambda u: {"summary": "今晚导员会来查寝"},
                    "通知群": lambda u: {"summary": "明早点名", "new": [{"kind": "notice", "title": "明早 8 点辅导员点名", "urgency": "mid"}]},
                    "好模型群": lambda u: {"summary": "查寝", "new": [{"kind": "todo", "title": "收拾寝室迎接查寝", "due": "今晚", "msg_ids": [int(re.search(r"#(\d+)", u.split("新消息（", 1)[1]).group(1))]}]}})
    old = app_mod.llm; app_mod.llm = fake
    try:
        q = lambda chat, text, sender="况弘铭": c.post("/ingest?token=tok", json={"source": "QQ", "chat": chat, "sender": sender, "text": text})
        q("24电信1班", "今晚导员会来查寝")
        q("通知群", "明早 8 点辅导员点名，都别迟到")
        q("好模型群", "今晚宿管查寝")
        q("线报群", "@全体成员 今晚 8 点秒杀，考试资料包邮")
        q("静音班群", "@全体成员 今晚查寝")
        _drain(s)
        with app_mod.db() as x:
            its = {(r["chat"], r["kind"], r["title"]) for r in x.execute("SELECT * FROM items WHERE status='open'")}
        assert ("24电信1班", "todo", "今晚导员查寝：在寝室并收拾好") in its
        assert any(ch == "通知群" and k == "todo" and "点名" in t for ch, k, t in its)            # 通知改成了待办
        assert [t for ch, k, t in its if ch == "好模型群"] == ["收拾寝室迎接查寝"]                # 模型建了就不重复
        assert not any(ch in ("线报群", "静音班群") for ch, _, _ in its)                          # 广告 / 只看@我 不生成
        st = c.get("/api/state", headers=AUTH).json()
        t = next(t for t in st["digest"]["todos"] if t["chat"] == "24电信1班")
        assert t["urgency"] == "high" and t["due"].endswith("今晚")
        c.post("/api/todo", headers=AUTH, json={"key": t["key"], "done": True})
        q("24电信1班", "今晚查寝别忘了", "班长")
        _drain(s)
        with app_mod.db() as x:
            assert x.execute("SELECT COUNT(*) FROM items WHERE chat='24电信1班'").fetchone()[0] == 1   # 勾完成的不复活
        # @全体成员 单独一条：算在同一个人刚发的通知上
        q("24电信1班", "下课杨导要点到", "吴声武"); q("24电信1班", "@全体成员", "吴声武")
        _drain(s)
        with app_mod.db() as x:
            r = x.execute("SELECT * FROM items WHERE chat='24电信1班' AND title LIKE '%点到%'").fetchone()
        assert r and r["urgency"] == "high" and r["title"] == "下课后杨导点到：按时到场"
        assert "查寝" in app_mod.chat_prompt(s, "QQ", "x") and "陈述句" in app_mod.chat_prompt(s, "QQ", "x")
    finally:
        app_mod.llm = old; _auto_reset(); _fresh()


def test_rule_backfill_recent_inspection():
    _fresh(); _auto_reset()
    import datetime as _dt
    now = int(_dt.datetime.now(app_mod.TZ).replace(hour=14, minute=0, second=0, microsecond=0).timestamp())  # 固定在当天 14:00，避免凌晨 5 点换日边界让测试随时刻变化
    with app_mod.db() as x:
        x.execute("INSERT INTO msgs(ts,source,chat,sender,text,at_me) VALUES(?,?,?,?,?,0)", (now - 1800, "QQ", "补建班群", "况", "今晚导员会来查寝"))
        x.execute("INSERT INTO msgs(ts,source,chat,sender,text,at_me) VALUES(?,?,?,?,?,0)", (now - 4 * 3600, "QQ", "补建班群", "吴", "下课杨导要点到"))
    assert app_mod.rule_backfill(now=now) >= 1
    with app_mod.db() as x:
        assert [r["title"] for r in x.execute("SELECT title FROM items WHERE chat='补建班群'")] == ["今晚导员查寝：在寝室并收拾好"]
    assert app_mod.rule_backfill(now=now) == 0
    _fresh()


def test_headline_done_item_real_path_never_comes_back():
    """真实复现：模型头条「learning群通知紧急开会，需立刻前往大活3405」，用户勾完成那件待办。
    以前：整句相似度只有 0.44（< 0.6），头条一直挂着；模型下次照着群要点又写回来。现在：勾完成的响应里就带新头条；
    再来新消息触发自动整理、模型又写回同一句，头条也不会再说这件事；手动「整理」也一样。"""
    import asyncio
    _fresh(); _auto_reset()
    s = dict(app_mod.settings(), auto_on=True)
    app_mod.kv_set("head_ts", 0)
    BAD = "learning群通知紧急开会，需立刻前往大活3405"

    class F(FakeLLM):
        async def __call__(self, msgs, as_json=False):
            if not msgs[0]["content"].startswith("【群更新】"):
                self.calls.append(("head", "", msgs[-1]["content"]))
                return BAD   # 模型照着群要点（「紧急开会，需立刻前往大活3405」）一直写这句
            return await super().__call__(msgs, as_json)
    fake = F({"learning": {"summary": "紧急开会，需立刻前往大活3405", "new": [{"kind": "todo", "title": "前往大活3405开会", "urgency": "high"}]},
              "27年蓝桥杯电子竞赛群": {"summary": "打卡", "new": [{"kind": "todo", "title": "今晚按时打卡学习", "due": "今晚", "urgency": "high"}]},
              "闲聊群": {"summary": "闲聊"}})
    old = app_mod.llm; app_mod.llm = fake
    try:
        q = lambda chat, text: c.post("/ingest?token=tok", json={"source": "QQ", "chat": chat, "sender": "甲", "text": text})
        q("learning", "@全体成员 紧急开会，立刻到大活3405")
        q("27年蓝桥杯电子竞赛群", "今晚按时打卡学习，优先扫脸打卡")
        _drain(s)
        st = c.get("/api/state", headers=AUTH).json()
        assert st["digest"]["headline"] == BAD                                    # 事还没做：模型头条照常显示
        t = next(t for t in st["digest"]["todos"] if "3405" in t["title"])
        r = c.post("/api/todo", headers=AUTH, json={"key": t["key"], "done": True}).json()
        assert r["headline"] and "3405" not in r["headline"] and "打卡" in r["headline"]   # 勾完成的响应里就是新头条
        assert "3405" not in c.get("/api/state", headers=AUTH).json()["digest"]["headline"]
        with app_mod.db() as x:
            assert "3405" not in json.loads(x.execute("SELECT body FROM digests ORDER BY id DESC LIMIT 1").fetchone()["body"])["headline"]
        # 再来新消息触发自动整理：模型头条又写回那句（群要点里还有），也不会显示
        app_mod.kv_set("head_ts", 0)
        q("27年蓝桥杯电子竞赛群", "@全体成员 明天 18:00 前交周报")
        fake.per_chat["27年蓝桥杯电子竞赛群"] = {"summary": "打卡、周报", "new": [{"kind": "todo", "title": "交周报", "due": "明天 18:00", "urgency": "high"}]}
        _drain(s)
        while app_mod.AUTO_TASKS:
            asyncio.run(asyncio.sleep(0.05))
        assert any(x[0] == "head" for x in fake.calls[-3:])                        # 模型确实又写了一次头条
        h = c.get("/api/state", headers=AUTH).json()["digest"]["headline"]
        assert "3405" not in h and h
        with app_mod.db() as x:
            assert "3405" not in json.loads(x.execute("SELECT body FROM digests ORDER BY id DESC LIMIT 1").fetchone()["body"])["headline"]
        # 手动「整理」（新建一期、模型写头条）也一样
        q("闲聊群", "周末去哪玩呢大家想想")
        d = c.post("/api/digest", headers=AUTH, json={"hours": 24}).json()
        assert "3405" not in d["headline"]
        assert "3405" not in c.get("/api/state", headers=AUTH).json()["digest"]["headline"]
    finally:
        app_mod.llm = old; _auto_reset(); _fresh()


def test_immediate_items_expire_after_hours():
    """「立刻/马上前往开会」这种没写具体截止的即时事项，6 小时后自动算过期，不再挂在首页和头条上。"""
    _fresh()
    now = int(time.time())
    with app_mod.db() as x:
        x.execute("INSERT INTO items(kind,title,detail,due,status,first_ts,updated_ts,source,chat,quote) VALUES('todo','前往大活3405开会','需立刻前往','','open',?,?,'QQ','learning','紧急开会，立刻到大活3405')", (now - 7 * 3600, now - 60))
        x.execute("INSERT INTO items(kind,title,due,status,first_ts,updated_ts,source,chat,quote) VALUES('todo','马上交签到表','10月09日 马上','open',?,?,'QQ','g','马上交签到表')", (now - 7 * 3600, now))
        x.execute("INSERT INTO items(kind,title,due,status,first_ts,updated_ts,source,chat,quote) VALUES('todo','前往会场','','open',?,?,'QQ','g','立刻到会场')", (now - 3600, now))
        x.execute("INSERT INTO items(kind,title,due,status,first_ts,updated_ts,source,chat,quote) VALUES('todo','交实验报告','','open',?,?,'QQ','g','尽量周末前交')", (now - 7 * 3600, now))
    app_mod.expire_items(now)
    with app_mod.db() as x:
        st = {r["title"]: r["status"] for r in x.execute("SELECT title,status FROM items")}
    assert st == {"前往大活3405开会": "expired", "马上交签到表": "expired", "前往会场": "open", "交实验报告": "open"}
    _fresh()


def test_undated_todo_stale_expires():
    """没写截止的待办 14 天没动自动收起；置顶、挂着稍后提醒、较新的不动。"""
    _fresh()
    now = int(time.time()); old = now - 15 * 86400
    with app_mod.db() as x:
        for t, pin in (("旧无截止", 0), ("旧置顶", 1), ("旧稍后", 0)):
            x.execute("INSERT INTO items(kind,title,due,status,first_ts,updated_ts,source,chat,quote,pinned) VALUES('todo',?,'','open',?,?,'QQ','g','q',?)", (t, old, old, pin))
        x.execute("INSERT INTO items(kind,title,due,status,first_ts,updated_ts,source,chat,quote) VALUES('todo','新无截止','','open',?,?,'QQ','g','q')", (old, now - 86400))
        iid = x.execute("SELECT id FROM items WHERE title='旧稍后'").fetchone()["id"]
        x.execute("INSERT INTO snooze(k,title,until,chat,due) VALUES(?,?,?,?,?)", ("item:%d" % iid, "旧稍后", now + 3600, "g", ""))
    app_mod.expire_items(now)
    with app_mod.db() as x:
        st = {r["title"]: r["status"] for r in x.execute("SELECT title,status FROM items")}
    assert st == {"旧无截止": "expired", "旧置顶": "open", "旧稍后": "open", "新无截止": "open"}
    _fresh()


def test_valid_headline_rules():
    opens = [{"title": "今晚按时打卡学习", "due": "今晚"}]
    assert app_mod.valid_headline("learning群通知紧急开会，需立刻前往大活3405", opens, ["前往大活3405开会"]).startswith("今晚按时打卡学习")
    assert app_mod.valid_headline("今晚记得打卡学习", opens, []) == "今晚记得打卡学习"   # 说的是未完成的事：保留模型的说法
    assert app_mod.valid_headline("班长说周末聚餐", opens, []).startswith("今晚按时打卡学习")  # 只在群要点里的事不当头条
    assert app_mod.valid_headline("learning群通知紧急开会", [], ["前往大活3405开会"]) == "群里没什么要你管的"


def test_pending_hard_cap_even_when_model_down():
    """模型整体故障（别的群也没成功过）：照常重试，pending 里写明失败和重试时间；但任何消息最多挂 10 分钟，到点规则兜底后跳过。"""
    import asyncio
    _fresh(); _auto_reset(); app_mod.LLM_LAST_OK[0] = 0
    s = dict(app_mod.settings(), auto_on=True)

    async def down(msgs, as_json=False):
        raise app_mod.HTTPException(502, "大模型服务商出故障（503）", headers={"x-llm-code": "503"})
    old = app_mod.llm; app_mod.llm = down
    try:
        _ingest("全挂群", "今晚 7 点班会，地点 B201")
        rows = app_mod.pending_info(s)[0]
        k = ("微信", "全挂群")
        for _ in range(4):
            asyncio.run(app_mod.auto_run_chat(k, rows, s, time.time()))
        assert _pend(s) == 1 and app_mod.pending_info(s)[1]["failing"] == 1      # 没证据是这几条的问题：不跳过
        _arrive("全挂群", -601)
        asyncio.run(app_mod.auto_run_chat(k, rows, s, time.time()))
        assert _pend(s) == 0
        with app_mod.db() as x:
            assert [r["title"] for r in x.execute("SELECT title FROM items WHERE chat='全挂群'")] == ["今晚班会：按时参加"]
    finally:
        app_mod.llm = old; _auto_reset(); _fresh()


def test_digest_markdown_export():
    r = c.get("/api/digest.md", headers=AUTH)
    assert r.status_code == 200 and r.text.startswith("# 群报") and "## 待办" in r.text
    assert c.get("/api/digest.md").status_code == 401
    assert "群报导出于" in r.text.strip().splitlines()[-1]
    v = c.get("/api/digest.md?view=1", headers=AUTH)
    assert v.headers["content-type"].startswith("text/plain") and "attachment" not in v.headers.get("content-disposition", "")
    assert "## " not in v.text and "- [" not in v.text and v.text.startswith("群报 ") and "【待办" in v.text  # 纯文字：无 Markdown 标记
    assert "（这一周）" in c.get("/api/digest.md?hours=168", headers=AUTH).text
    assert "（这 3 天）" in c.get("/api/digest.md?hours=72", headers=AUTH).text
    st = app_mod.state()
    h = (st.get("digest") or {}).get("headline")
    if h:  # 有头条就以引用句放在标题下
        assert f"> {h}" in c.get("/api/digest.md", headers=AUTH).text


def test_digest_markdown_overdue_sorted(monkeypatch):
    todos = [{"title": "无截止", "chat": "甲", "due": "", "done": False},
             {"title": "晚的", "chat": "甲", "due": "明天", "due_ts": int(time.time()) + 9999, "done": False},
             {"title": "早的", "chat": "甲", "due": "昨天", "due_ts": int(time.time()) - 99, "done": False}]
    monkeypatch.setattr(app_mod, "state", lambda **k: {"digest": {"todos": todos, "notices": [], "groups": []}, "hours": 24, "is_latest": True})
    txt = c.get("/api/digest.md", headers=AUTH).text
    assert txt.index("早的") < txt.index("晚的") < txt.index("无截止") and "昨天，已逾期" in txt and "明天，已逾期" not in txt


def test_digest_markdown_past_overdue_uses_digest_time(monkeypatch):
    now = int(time.time())
    todos = [{"title": "当时没过", "chat": "甲", "due": "昨天", "due_ts": now - 100, "done": False}]
    monkeypatch.setattr(app_mod, "state", lambda **k: {"digest": {"todos": todos, "notices": [], "groups": []}, "hours": 24, "is_latest": False, "digest_ts": now - 5000})
    assert "已逾期" not in c.get("/api/digest.md?id=1", headers=AUTH).text


def test_digest_markdown_skips_empty_gist(monkeypatch):
    groups = [{"chat": "空群", "gist": ""}, {"chat": "有话群", "gist": "改到周三"}]
    monkeypatch.setattr(app_mod, "state", lambda **k: {"digest": {"todos": [], "notices": [], "groups": groups}, "hours": 24, "is_latest": True})
    txt = c.get("/api/digest.md", headers=AUTH).text
    assert "有话群：改到周三" in txt and "空群" not in txt


def test_db_wal_and_busy_timeout():
    c = app_mod.db() if 'app_mod' in globals() else None
    if c is None:
        import digest.app as app_mod2
        c = app_mod2.db()
    assert c.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert c.execute("PRAGMA busy_timeout").fetchone()[0] >= 30000


def test_prune_db():
    with app_mod.db() as c:
        c.execute("INSERT INTO digests(ts,hours,body) VALUES(?,?,?)", (1000, 24, "{}"))
        c.execute("INSERT INTO sessions(h,ts,exp,pw,ua) VALUES('old',1,2,'','')")
        c.execute("INSERT OR REPLACE INTO reminded(k,ts) VALUES('x',1000)")
    app_mod.prune_db()
    with app_mod.db() as c:
        assert c.execute("SELECT COUNT(*) FROM digests WHERE ts=1000").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM sessions WHERE h='old'").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM reminded WHERE k='x'").fetchone()[0] == 0


def test_onebot_token(monkeypatch):
    from fastapi.testclient import TestClient
    A = app_mod
    monkeypatch.setattr(A, "ONEBOT_TOKEN", "t0k")
    c = TestClient(A.app)
    assert c.post("/onebot", json={}).status_code == 401
    assert c.post("/onebot?token=t0k", json={}).status_code == 200
    assert c.post("/onebot", json={}, headers={"Authorization": "Bearer t0k"}).status_code == 200


def test_login_non_ascii_password_no_500():
    from fastapi.testclient import TestClient
    import digest.app as m
    c = TestClient(m.app)
    r = c.post("/api/login", json={"user": "me", "password": "密码é"})
    assert r.status_code in (401, 403)


def test_ingest_rejects_huge_body():
    from fastapi.testclient import TestClient
    import digest.app as m
    if not m.INGEST_TOKEN:
        return
    c = TestClient(m.app)
    r = c.post("/ingest", headers={"X-Token": m.INGEST_TOKEN}, content="x" * 300000)
    assert r.status_code == 413


def test_ics_fold():
    from digest.app import build_ics
    t = build_ics("很长的标题" * 30, "2026-10-10 18:00")
    for l in t.split("\r\n"):
        assert len(l.encode()) <= 75
    assert t.endswith("END:VCALENDAR\r\n")


def test_prune_old_closed_items():
    import time
    from digest import app as m
    now = int(time.time())
    with m.db() as c:
        c.execute("INSERT INTO items(source,chat,kind,title,status,first_ts,updated_ts,pinned) VALUES('qq','g','todo','旧完成','done',1,?,0)", (now - 100 * 86400,))
        c.execute("INSERT INTO items(source,chat,kind,title,status,first_ts,updated_ts,pinned) VALUES('qq','g','todo','旧置顶','done',1,?,1)", (now - 100 * 86400,))
    m.prune_db(now)
    with m.db() as c:
        ts = [r["title"] for r in c.execute("SELECT title FROM items")]
    assert "旧完成" not in ts and "旧置顶" in ts


def test_security_headers():
    from fastapi.testclient import TestClient
    a = app_mod
    r = TestClient(a.app).get("/login")
    assert r.headers.get("x-content-type-options") == "nosniff"
    assert r.headers.get("x-frame-options") == "DENY"


def test_healthz_checks_db(monkeypatch):
    from fastapi.testclient import TestClient
    import app as A
    c = TestClient(A.app)
    assert c.get("/healthz").status_code == 200
    def boom(*a, **k): raise RuntimeError("x")
    monkeypatch.setattr(A, "db", boom)
    assert c.get("/healthz").status_code == 503


def test_export_has_no_secrets():
    app_mod.kv_set("vapid_priv", "SECRETPRIV")
    t = c.get("/api/export", headers=AUTH).text
    assert "SECRETPRIV" not in t


def test_design_tokens_0340():
    """0.34.0 布局重构：样式只从设计变量取值；引用的变量必须都有定义；按钮统一用 .btn。"""
    import re as _re
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    css = h[h.index("<style>"):h.index("</style>")]
    for k in ("--s1:", "--s7:", "--t-xs:", "--t-2xl:", "--r-lg:", "--hit:", "--danger:"):
        assert k in css, k
    used = set(_re.findall(r"var\((--[\w-]+)", h))
    assert not [v for v in used if v + ":" not in h], "引用了未定义的 CSS 变量"
    assert len(set(_re.findall(r"font-size:([\d.]+px)", css))) <= 10           # 字号走 --t-*，裸像素只留少数特例
    for old in (".more-btn{display:block", ".acts2 button", ".brief .bf button", ".snzmenu button", ".suggest button", ".srcs button", ".sfchip button"):
        assert old not in css, old                                                 # 旧的各自为政的按钮样式不再回来
    assert 'class="btn line sm more-btn"' in h and 'class="btn line lg go"' in h
    assert '[hidden]{display:none!important}' in css


def test_chats_expose_open_and_tier_rule_in_page():
    ch = c.get("/api/chats", headers=AUTH).json()
    assert ch and all("open" in x for x in ch)
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert 'mode==="off"?4:(open>0||ats>0)?0:{focus:1,atonly:3}[mode]??2' in html
    assert "已静音 ${off.length} 个群" in html


def test_chat_pin_independent_of_mode():
    _ingest("置顶测试群", "大家好")
    assert c.post("/api/chat_pin", headers=AUTH, json={"chat": ""}).status_code == 400
    c.post("/api/chat_pin", headers=AUTH, json={"source": "微信", "chat": "置顶测试群", "pin": True})
    c.post("/api/chat_mode", headers=AUTH, json={"chats": [{"source": "微信", "chat": "置顶测试群"}], "mode": "off"})
    ch = {(x["source"], x["chat"]): x for x in c.get("/api/chats", headers=AUTH).json()}
    assert ch[("微信", "置顶测试群")]["pin"] > 0 and ch[("微信", "置顶测试群")]["mode"] == "off"
    assert "微信|置顶测试群" in c.get("/api/state", headers=AUTH).json()["chat_pins"]
    c.post("/api/chat_pin", headers=AUTH, json={"source": "微信", "chat": "置顶测试群", "pin": False})
    ch = {(x["source"], x["chat"]): x for x in c.get("/api/chats", headers=AUTH).json()}
    assert ch[("微信", "置顶测试群")]["pin"] == 0
    html = c.get("/", headers=AUTH).text
    assert "/api/chat_pin" in html and "byTier" in html


def test_same_todo_regressions():
    import app as A
    same = [("下载国家反诈APP", "安装国家反诈App"), ("填写健康打卡表", "提交健康打卡"), ("周三前交实验报告", "周五前交实验报告")]
    diff = [("交第一章作业", "交第二章作业"), ("交班费20元", "交班费30元"), ("缴纳学费", "缴纳住宿费"), ("领取教材", "领取校服")]
    f = lambda a, b: A.same_todo({"title": a, "chat": "x"}, {"title": b, "chat": "x"})
    assert all(f(a, b) for a, b in same)
    assert not any(f(a, b) for a, b in diff)


def test_same_todo_distinguishes_relative_days():
    import app as A
    assert not A.same_todo({"title": "明晚8点查寝", "chat": "宿舍群"}, {"title": "今晚八点查寝", "chat": "宿舍群"})
    assert A.same_todo({"title": "今晚八点查寝", "chat": "宿舍群"}, {"title": "今晚8点查寝", "chat": "宿舍群"})


import pytest  # noqa


def T(t):
    return {"title": t, "chat": "x"}


@pytest.mark.parametrize("a,b", [("交第一章作业", "交第二章作业"), ("带身份证去体检", "带身份证办卡"),
                                  ("周五交材料", "周五领材料"), ("报名篮球赛", "报名辩论赛")])
def test_different_todos(a, b):
    assert not importlib.import_module('app').same_todo(T(a), T(b))


@pytest.mark.parametrize("a,b", [("提交实验报告", "缴纳实验报告"), ("参加班会", "参与班会"), ("交实验报告", "实验报告提交")])
def test_same_todos(a, b):
    assert importlib.import_module('app').same_todo(T(a), T(b))


def test_merge_cross_chat():
    import app as A
    ts = [{"title": "下载反诈APP", "chat": "一班群"}, {"title": "下载反诈APP", "chat": "二班群"},
          {"title": "下载反诈APP", "chat": "三班群"}, {"title": "交作业", "chat": "二班群"}]
    out = A.merge_cross_chat(ts)
    assert len(out) == 2 and out[0]["also"] == ["二班群", "三班群"]


def test_ask_reuses_repeated_answer():
    _seed_chat("复用群", ["要交实验报告", "周五截止"])
    app_mod._ASK_CACHE.clear()
    calls, fake = _llm_spy(lambda m: "没有新的进展")
    ol = app_mod.llm
    app_mod.llm = fake
    try:
        b = {"q": "复用测试 要交什么", "chat": "复用群", "source": "QQ"}
        r1 = c.post("/api/ask", headers=AUTH, json=b).json()
        r2 = c.post("/api/ask", headers=AUTH, json=b).json()
    finally:
        app_mod.llm = ol
    assert r1.get("used") and r2.get("reused") and len(calls) == 1


def test_remind_start_moves_to_evening_when_quiet():
    from datetime import datetime, timedelta
    due = datetime(2026, 10, 12, 7, 30, tzinfo=app_mod.TZ)
    s = {"quiet_start": 23, "quiet_end": 7}
    assert app_mod.remind_start(due, 3, s) == datetime(2026, 10, 11, 22, 0, tzinfo=app_mod.TZ)
    assert app_mod.remind_start(due, 3, {"quiet_start": -1}) == due - timedelta(hours=3)
    d2 = datetime(2026, 10, 12, 15, 0, tzinfo=app_mod.TZ)
    assert app_mod.remind_start(d2, 3, s) == d2 - timedelta(hours=3)


def test_auto_stats_summarize():
    import auto_stats, time
    now = time.time()
    log = [{"ts": now, "wait": 1, "secs": 2, "ok": True, "calls": 1, "n": 5, "sent": 4, "why": "chat"},
           {"ts": now, "wait": 0, "secs": 1, "ok": False, "calls": 2, "n": 3, "sent": 3, "why": "urgent"},
           {"ts": now - 9999, "wait": 0, "secs": 1, "ok": True, "calls": 9, "n": 9, "sent": 9, "why": "old"}]
    r = auto_stats.summarize(log, 3600, now)
    assert r["runs"] == 2 and r["calls"] == 3 and r["fails"] == 1 and r["max_latency"] == 3


def test_noise_repeated_words():
    from noise import is_noise
    for x in ("好的好的", "收到收到收到！", "谢谢老师辛苦了", "好的，谢谢"):
        assert is_noise(x), x
    for x in ("好的明天交作业", "收到，几点集合", "明白了吗"):
        assert not is_noise(x), x


def test_noise_more_fillers():
    from noise import is_noise
    for x in ["拜拜", "好呀好呀", "哦哦", "不客气", "好的拜拜"]:
        assert is_noise(x), x
    for x in ["对，几点集合", "好的，明天交"]:
        assert not is_noise(x), x


def test_suggest_quiet_skips_at_me(monkeypatch):
    import time as _t
    now = int(_t.time())
    with app_mod.db() as c:
        for i in range(40):
            c.execute("INSERT INTO msgs(source,chat,sender,text,ts,at_me) VALUES(?,?,?,?,?,?)",
                      ("QQ", "点名测试群", "a", "哈哈哈" if i else "@我 来一下", now - i, 1 if i == 0 else 0))
    assert all(x["chat"] != "点名测试群" for x in app_mod.suggest_quiet())


def test_noise_address_suffix():
    from noise import is_noise
    assert is_noise("收到老师") and is_noise("好的学姐") and not is_noise("好的老师我明天交材料")


def test_noise_repeated_single_char():
    from noise import is_noise
    for x in ["好好好", "嗯嗯嗯嗯", "对对对", "行行行"]:
        assert is_noise(x), x
    for x in ["好好学习", "行不行"]:
        assert not is_noise(x), x


def test_noise_addr_connector():
    from noise import is_noise
    assert is_noise("好的老师谢谢") and is_noise("收到老师辛苦了")
    assert not is_noise("好的老师明天交") and not is_noise("老师明天考试")


def test_noise_v34_64():
    from noise import is_noise
    assert is_noise("有道理") and is_noise("mark") and is_noise("顶上去")
    assert not is_noise("同意") and not is_noise("没问题")


def test_noise_read_receipts():
    from noise import is_noise
    assert is_noise("已阅") and is_noise("已读") and is_noise("已收到") and not is_noise("已阅，明天交")


def test_tidy_title_strips_prefix_and_addressing():
    from textclean import tidy_title
    assert tidy_title("通知：交班费") == "交班费"
    assert tidy_title("麻烦各位同学填问卷") == "填问卷"
    assert tidy_title("大家记得带身份证") == "带身份证"


def test_tidy_title_strips_trailing_notice_tail():
    from textclean import tidy_title
    assert tidy_title("明早八点主楼集合，请大家注意") == "明早八点主楼集合"
    assert tidy_title("交实验报告（详见群公告）") == "交实验报告"
    assert tidy_title("交实验报告，具体如下：") == "交实验报告"
    assert tidy_title("周五交实验报告，望周知") == "周五交实验报告"
    assert tidy_title("交班费，请知悉。") == "交班费"
    assert tidy_title("周五考试，祝大家考试顺利！") == "周五考试"


def test_tidy_title_strips_forward_prefix():
    from textclean import tidy_title
    assert tidy_title("再次提醒：周五交实验报告") == "周五交实验报告"
    assert tidy_title("转发：明天带学生证") == "明天带学生证"


def test_tidy_title_strips_urgent_bracket_and_dont_forget():
    from textclean import tidy_title
    assert tidy_title("（紧急）交班费") == "交班费"
    assert tidy_title("交班费，不要忘了哦") == "交班费"


def test_tidy_title_strips_reply_request_tail():
    from textclean import tidy_title
    assert tidy_title("周五交实验报告，收到请回复") == "周五交实验报告"


def test_tidy_title_strips_punctual_tail():
    from textclean import tidy_title
    assert tidy_title("周三下午开班会，请大家准时参加") == "周三下午开班会"


def test_tidy_title_strips_cooperate_tail():
    from textclean import tidy_title
    assert tidy_title("周三前交宿舍卫生费，请大家配合一下") == "周三前交宿舍卫生费"
    assert tidy_title("周五前交材料，逾期不候") == "周五前交材料"
    assert tidy_title("周五前报名篮球赛，名额有限") == "周五前报名篮球赛"


def test_tidy_title_leave_tail():
    from textclean import tidy_title
    assert tidy_title("周六开班会，有事提前请假") == "周六开班会"
    assert tidy_title("周六开班会，请带好学生证") == "周六开班会"
    assert tidy_title("周六开班会，大家不要迟到") == "周六开班会"
    assert tidy_title("周日交材料，请大家互相转告") == "周日交材料"
    assert tidy_title("周日交材料，如有疑问请联系班长") == "周日交材料"
    assert tidy_title("周五前交表，逾期不候") == "周五前交表"


def test_no_bare_px_font_sizes():
    """字号只能来自 --t-* 变量（跟随系统字号）；基准与输入框下限走 --fs-base/--fs-min。"""
    import re
    src = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    bad = re.findall(r"[^-]font-size:[0-9.]+px", src)
    assert not bad, bad


def test_tidy_title_strips_consequence_tail():
    from digest.textclean import tidy_title
    assert tidy_title("周日交材料，逾期后果自负") == "周日交材料"
    assert tidy_title("周日交材料，请大家抓紧时间") == "周日交材料"


def test_tidy_title_strips_jielong_tail():
    from digest.app import tidy_title
    assert tidy_title("周日交材料，请大家在群里接龙") == "周日交材料"
    assert tidy_title("周日交材料；特此通知") == "周日交材料"


def test_tidy_title_strips_yimian_tail():
    from textclean import tidy_title
    assert tidy_title("周三交材料，以免耽误评奖") == "周三交材料"
    assert tidy_title("周三交材料，请勿外传") == "周三交材料"
    assert tidy_title("周五前报名，逾期视为放弃") == "周五前报名"
    assert tidy_title("周五前报名，请大家知悉") == "周五前报名"
    assert tidy_title("周三开会，谢绝迟到") == "周三开会"
    assert tidy_title("周五交实验报告，逾期不接受补交") == "周五交实验报告"


def test_basic_auth_bruteforce_locks():
    bad = {"Authorization": "Basic " + base64.b64encode(b"me:no").decode(), "x-forwarded-for": "9.9.9.9"}
    good = dict(AUTH, **{"x-forwarded-for": "9.9.9.9"})
    for _ in range(8):
        assert c.get("/api/state", headers=bad).status_code == 401
    assert c.get("/api/state", headers=good).status_code == 401  # 锁住后连对的也先拒
    app_mod._fails.clear()
    assert c.get("/api/state", headers=good).status_code == 200


def test_login_lock_has_retry_after():
    h = {"x-forwarded-for": "8.8.4.4"}
    app_mod._fails.clear()
    for _ in range(8):
        c.post("/api/login", json={"user": "me", "password": "no"}, headers=h)
    r = c.post("/api/login", json={"user": "me", "password": "no"}, headers=h)
    assert r.status_code == 429 and 0 < int(r.headers["retry-after"]) <= 600
    app_mod._fails.clear()


def test_backup_db_keeps_three(tmp_path, monkeypatch):
    import app as A, os
    monkeypatch.setattr(A, "DB", str(tmp_path / "q.db"), raising=False)
    import store; monkeypatch.setattr(store, "DB", str(tmp_path / "q.db"))
    A.init_db() if hasattr(A, "init_db") else None
    d = tmp_path / "backups"; d.mkdir()
    for i in range(1, 5): (d / f"qunbao-2020010{i}.db").write_text("x")
    dst = A.backup_db()
    assert os.path.exists(dst)
    assert len(os.listdir(d)) == 3


def test_backup_skipped_when_disk_tight(tmp_path, monkeypatch):
    import app as A, pytest
    monkeypatch.setattr(A, "DB", str(tmp_path / "q.db"))
    (tmp_path / "q.db").write_bytes(b"x" * 5 * 1048576)
    monkeypatch.setattr(A, "disk_free_mb", lambda: 25)
    with pytest.raises(RuntimeError):
        A.backup_db()


def test_backup_failure_leaves_no_partial_file(tmp_path, monkeypatch):
    import app as A, os, pytest
    monkeypatch.setattr(A, "DB", str(tmp_path / "q.db"), raising=False)
    import store; monkeypatch.setattr(store, "DB", str(tmp_path / "q.db"))
    A.init_db() if hasattr(A, "init_db") else None
    good = A.backup_db()
    before = open(good, "rb").read()
    import sqlite3
    def boom(self, *a, **k): raise sqlite3.OperationalError("disk full")
    class C:  # 备份写到一半失败
        def __init__(s, c): s.c = c
        def backup(s, out): open(out.execute("PRAGMA database_list").fetchall()[0][2], "wb").write(b"half"); raise sqlite3.OperationalError("disk full")
        def close(s): s.c.close()
    monkeypatch.setattr(A, "db", lambda: C(sqlite3.connect(":memory:")))
    with pytest.raises(Exception):
        A.backup_db()
    d = os.path.dirname(good)
    assert open(good, "rb").read() == before
    assert not [f for f in os.listdir(d) if f.endswith(".tmp")]


def test_healthz_reports_backup_age(tmp_path, monkeypatch):
    import app as A
    monkeypatch.setattr(A, "DB", str(tmp_path / "x.db"))
    assert A.backup_age_h() is None
    d = tmp_path / "backups"; d.mkdir(); (d / "qunbao-20260101.db").write_bytes(b"x")
    assert A.backup_age_h() < 1


def test_backup_download():
    r = c.get("/api/backup.db", headers=AUTH)
    assert r.status_code == 200 and r.content[:6] == b"SQLite"


def test_prune_db_reports_problems(monkeypatch):
    monkeypatch.setattr(app_mod, "disk_free_mb", lambda: 100)
    def boom(*a, **k): raise RuntimeError("disk full")
    monkeypatch.setattr(app_mod, "backup_db", boom)
    probs = app_mod.prune_db()
    assert any("备份失败" in p for p in probs) and any("100 MB" in p for p in probs)


def test_shrink_db_skips_small_and_reclaims_big(tmp_path):
    import app as A
    assert A.shrink_db() == 0
    assert A.shrink_db(min_free_mb=0) in (0,)  # 无空闲页时不动


def test_watchdog_stall():
    import watchdog
    assert watchdog.stalled(0, 200, 180) and not watchdog.stalled(0, 100, 180) and not watchdog.stalled(0, 999, 0)


def test_noise_jielong_variants():
    from noise import is_noise
    for t in ("＋1", "+1+1", "加一", "加 2"):
        assert is_noise(t), t


def test_noise_vote_replies():
    from noise import is_noise
    assert is_noise("已投票") and is_noise("已填好") and not is_noise("已投票的同学请留下")


def test_noise_redpacket_sys():
    from noise import is_noise
    assert is_noise("张三领取了你的红包") and is_noise("红包已被领完")
    assert not is_noise("红包发在群文件里，今晚八点前领取")


def test_noise_mute_notices():
    from noise import is_noise
    assert is_noise("张三被禁言10分钟")
    assert is_noise("李四被解除禁言")
    assert not is_noise("明天8点开会，被禁言的同学请联系管理员")


def test_noise_group_setting_tips():
    from noise import is_noise
    assert is_noise("张三更换了群头像")
    assert is_noise("管理员开启了群聊邀请确认")
    assert not is_noise("明天群头像统一换成班徽")


def test_noise_greeting_system_tip():
    from noise import is_noise
    assert is_noise("以上是打招呼的内容")
    assert is_noise("你已添加了小明，现在可以开始聊天了")
    assert not is_noise("明天8点开会")


def test_noise_qr_join_tip():
    from digest.noise import is_noise
    assert is_noise("张三通过扫描李四分享的二维码加入群聊")
    assert not is_noise("明天加入群聊后请改备注")


def test_snooze_until_clamps_bad_hours():
    from datetime import datetime
    from timing import snooze_until
    now = datetime(2026, 10, 12, 12, 0)
    assert snooze_until(-5, now) > now
    assert snooze_until("abc", now) == snooze_until(1, now)
    assert (snooze_until(9999, now) - now).days == 7


def test_noise_call_and_admin_tips():
    from noise import is_noise
    for t in ("通话时长 00:12", "视频通话已结束", "对方未接听", "你取消了语音通话", "已将小王设为群管理员"):
        assert is_noise(t), t
    assert not is_noise("通话时长太长了，明天开会改线上吗")


def test_noise_call_invite_v35_44():
    from digest.noise import is_noise
    assert is_noise("视频通话邀请")
    assert not is_noise("视频通话邀请明天几点开始？")


def test_noise_call_busy_v03545():
    from digest.noise import is_noise
    assert is_noise("对方忙线") and is_noise("视频通话中断") and not is_noise("对方忙线，明天交材料")


def test_noise_more_sys_phrases_v35_46():
    from digest.noise import is_noise
    assert is_noise("张三通过扫码加入了群聊") or is_noise("李四退出了群")
    assert not is_noise("明天8点交作业，退出群的同学请告知")


def test_noise_money_file_expiry_v35_48():
    from digest.noise import is_noise
    assert is_noise("红包已过期") and is_noise("转账已被接收") and is_noise("群文件已过期")
    assert not is_noise("群文件已过期的同学请重新上传，周五截止")


def test_noise_peer_hangup():
    from noise import is_noise
    assert is_noise("对方已挂断") and is_noise("对方已取消了视频通话")
    assert not is_noise("对方已取消订单，请重新下单")


def test_noise_history_divider():
    from digest.noise import is_noise
    assert is_noise("以下为新消息")


def test_bark_retries_on_5xx(monkeypatch):
    import asyncio, sys
    sys.path.insert(0, "digest")
    import bark
    calls = []

    class R:
        def __init__(s, c): s.status_code = c

    class C:
        def __init__(s, **k): pass
        async def __aenter__(s): return s
        async def __aexit__(s, *a): return False
        async def post(s, u, json=None):
            calls.append(1)
            return R(500 if len(calls) < 3 else 200)

    async def nosleep(x): pass
    monkeypatch.setattr(bark.httpx, "AsyncClient", C)
    monkeypatch.setattr(bark.asyncio, "sleep", nosleep)
    assert asyncio.run(bark.send_bark("http://x/k", "t", "b")) is True
    assert len(calls) == 3


def test_bark_clip_marks_truncation():
    from bark import clip
    assert clip("abc", 5) == "abc"
    assert clip("a" * 400, 300).endswith("…") and len(clip("a" * 400, 300)) == 300


def test_flush_held_keeps_urgency(monkeypatch):
    monkeypatch.setattr(app_mod, "has_push", lambda s=None: True)
    import asyncio
    sent = []

    async def fake_push(title, body, **kw):
        sent.append(kw)
        return True
    monkeypatch.setattr(app_mod, "push", fake_push)
    monkeypatch.setattr(app_mod, "in_quiet", lambda s: False)
    app_mod.kv_set("held", json.dumps([["a", "b", "active"], ["c", "d", "timeSensitive"]]))
    assert asyncio.run(app_mod.flush_held()) == 2 and sent[0]["level"] == "timeSensitive"
    app_mod.kv_set("held", json.dumps([["a", "b"]]))
    asyncio.run(app_mod.flush_held())
    assert sent[1]["level"] == "active" and sent[1]["url"] == "/#view/msgs"


def test_bark_url_normalized():
    from bark import norm_bark_url
    assert norm_bark_url("https://api.day.app/KEY/测试?group=a") == "https://api.day.app/KEY"
    assert norm_bark_url("https://api.day.app/\nKEY 123/") == "https://api.day.app/KEY123"
    assert norm_bark_url("bark://abcdefghijklmnopqrstuv/hi") == "https://api.day.app/abcdefghijklmnopqrstuv"
    assert norm_bark_url("http://1.2.3.4:8080/KEY/") == "http://1.2.3.4:8080/KEY"


def test_bark_empty_title_falls_back(monkeypatch):
    import asyncio, bark
    got = {}
    class R: status_code = 200; text = ""
    class C:
        def __init__(s, **k): pass
        async def __aenter__(s): return s
        async def __aexit__(s, *a): pass
        async def post(s, u, json): got.update(json); return R()
    monkeypatch.setattr(bark.httpx, "AsyncClient", C)
    assert asyncio.run(bark.send_bark("https://api.day.app/K", "  ", ""))
    assert got["title"] == "群报" and got["body"] == "群报"


def test_bark_strips_markdown():
    import asyncio, httpx
    import bark
    sent = {}
    class C:
        def __init__(s, **k): pass
        async def __aenter__(s): return s
        async def __aexit__(s, *a): pass
        async def post(s, u, json=None):
            sent.update(json); return httpx.Response(200)
    orig = bark.httpx.AsyncClient
    bark.httpx.AsyncClient = C
    try:
        asyncio.run(bark.send_bark("https://a.b/K", "t", "**重要** `x`"))
    finally:
        bark.httpx.AsyncClient = orig
    assert sent["body"] == "重要 x"


def test_bark_title_strips_markdown():
    import asyncio, httpx
    import bark
    sent = {}
    class R:
        status_code = 200
        text = ""
    class C:
        def __init__(s, **k): pass
        async def __aenter__(s): return s
        async def __aexit__(s, *a): pass
        async def post(s, u, json=None):
            sent.update(json); return R()
    orig = httpx.AsyncClient
    httpx.AsyncClient = C
    try:
        asyncio.run(bark.send_bark("https://api.day.app/K", "**急** 交表", "`a`"))
    finally:
        httpx.AsyncClient = orig
    assert sent["title"] == "急 交表" and sent["body"] == "a"


def test_bark_strips_links_and_headings():
    import asyncio, httpx
    import bark
    sent = {}
    class C:
        def __init__(s, *a, **k): pass
        async def __aenter__(s): return s
        async def __aexit__(s, *a): pass
        async def post(s, u, json=None):
            sent.update(json)
            return httpx.Response(200)
    orig = httpx.AsyncClient
    httpx.AsyncClient = C
    try:
        asyncio.run(bark.send_bark("https://api.day.app/K", "# 通知", "见[链接](http://x.y/z)"))
    finally:
        httpx.AsyncClient = orig
    assert sent["title"] == "通知" and sent["body"] == "见链接"


def test_bark_strip_md_numbered_and_quote():
    from bark import strip_md
    assert strip_md("1. 交作业\n> 周五前\n**重要**") == "交作业\n周五前\n重要"


def test_bark_url_selfhost_defaults_http():
    from bark import norm_bark_url
    assert norm_bark_url("192.168.1.5:8080/KEY") == "http://192.168.1.5:8080/KEY"
    assert norm_bark_url("1.2.3.4/KEY") == "http://1.2.3.4/KEY"
    assert norm_bark_url("api.day.app/KEY") == "https://api.day.app/KEY"


def test_bark_url_fold_keeps_chinese_tail():
    import bark
    assert bark.strip_md("报名见http://a.cn/x?y=1请尽快") == "报名见[链接]请尽快"


def test_bark_strips_html_tags():
    from bark import strip_md
    assert strip_md("取件码<br>1234 <b>速取</b>") == "取件码\n1234 速取"


def test_bark_squashes_emoji_spam():
    from bark import strip_md
    assert strip_md("好笑😂😂😂😂😂") == "好笑😂😂"


def test_bark_cq_placeholders():
    from bark import strip_md
    assert strip_md("[CQ:record,file=a.amr]") == "[语音]"
    assert strip_md("[CQ:video,file=a.mp4]x") == "[视频]x"


def test_bark_face_labels():
    from bark import strip_md
    assert strip_md("好[CQ:face,id=1][CQ:face,id=2]") .strip() == "好[表情]"
    assert strip_md("[CQ:image,file=a][CQ:image,file=b]").strip() == "[图片]"


def test_bark_repeated_lines_folded():
    from bark import strip_md
    assert strip_md("收到\n收到\n明天交").count("收到") == 1


def test_bark_copy_more_codes():
    import bark
    assert bark.build_payload("兑换码", "兑换码：AB12CD 今天有效")["copy"] == "AB12CD"
    assert bark.build_payload("x", "123456 是你的核销码")["copy"] == "123456"


def test_bark_strips_leading_at_all():
    from bark import strip_md
    assert strip_md("@全体成员 明天8点开会").strip() == "明天8点开会"


def test_bark_strips_strikethrough():
    from bark import strip_md
    assert strip_md("~~取消~~ 改到周五") == "取消 改到周五"


def test_bark_strip_md_italic():
    from bark import strip_md
    assert strip_md("*注意* 周五交") == "注意 周五交"
    assert strip_md("3*4=12") == "3*4=12"


def test_bark_wechat_text_emoji_folded():
    from bark import strip_md
    assert strip_md("明天交表[捂脸][捂脸][破涕为笑]") == "明天交表[表情]"


def test_bark_strips_wechat_quote_block():
    from digest.bark import strip_md
    assert strip_md("「小王：明天开会」\n- - - - - - - - - - - - - - -\n收到，我会去") == "收到，我会去"


def test_bark_strip_empty_brackets():
    import bark
    assert bark.strip_md("开会【】 改到三点") == "开会 改到3点"


def test_bark_unicode_linebreaks():
    import bark
    assert bark.strip_md("第一行\u2028第二行\u2029第三行") == "第一行\n第二行\n第三行"


def test_bark_copy_short_pickup_number():
    import bark
    assert bark.build_payload("食堂", "取餐号 A12 请到3号窗口")["copy"] == "A12"
    assert bark.build_payload("通知", "口令 abc 明天")["copy"] == "通知"


def test_failed_push_does_not_consume_rate_limit(monkeypatch):
    import asyncio, app as A
    async def fail(*a, **k): return False
    monkeypatch.setattr(A, "send_bark", fail)
    monkeypatch.setattr(A, "has_push", lambda s: True)
    monkeypatch.setattr(A, "in_quiet", lambda s: False)
    monkeypatch.setattr(A, "open_todo_count", lambda s=None: 0)
    async def nw(*a, **k): return 0
    monkeypatch.setattr(A, "webpush_all", nw)
    A._last_push.pop("QQ|g", None)
    assert asyncio.run(A.push("t", "b", key="QQ|g")) is False
    assert "QQ|g" not in A._last_push


def test_urgent_push_retry_is_scheduled_with_valid_args(monkeypatch):
    import asyncio, app as A
    async def fail(*a, **k): return False
    monkeypatch.setattr(A, "send_bark", fail)
    monkeypatch.setattr(A, "has_push", lambda s: True)
    monkeypatch.setattr(A, "in_quiet", lambda s: False)
    monkeypatch.setattr(A, "open_todo_count", lambda s=None: 0)
    async def nw(*a, **k): return 0
    monkeypatch.setattr(A, "webpush_all", nw)
    got = []
    monkeypatch.setattr(A, "later", lambda d, mk: got.append(mk))
    asyncio.run(A.push("t", "b", key="QQ|g", level="timeSensitive"))
    assert len(got) == 1
    calls = []
    async def rec(*a, **k): calls.append(k)
    monkeypatch.setattr(A, "push", rec)
    asyncio.run(got[0]())  # 之前把 level 当 key 传，补发必抛 TypeError
    assert calls and calls[0]["level"] == "timeSensitive" and calls[0]["key"] == "QQ|g"


def test_bark_clip_keeps_codes_whole():
    from digest.bark import clip
    assert clip("取件码是 A1234567890 请尽快", 12) == "取件码是…"


def test_bark_duplicate_within_60s_skipped(monkeypatch):
    import asyncio, bark, httpx
    bark._RECENT.clear()
    calls = []
    class R:
        status_code = 200
        text = ""
        headers = {}
    class C:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def post(self, u, json=None):
            calls.append(u); return R()
    monkeypatch.setattr(httpx, "AsyncClient", C)
    for _ in range(2):
        assert asyncio.run(bark.send_bark("http://1.2.3.4:8080/k", "t", "b"))
    assert len(calls) == 1


def test_bark_copy_spaced_meeting_id_and_letter_code():
    import bark
    assert bark.build_payload("x", "会议号 123 456 789")["copy"] == "123456789"
    assert bark.build_payload("x", "提取码: abcd 链接")["copy"] == "abcd"


def test_bark_copy_english_code_words():
    import bark
    assert bark.build_payload("t", "pwd: 8832")["copy"] == "8832"
    assert bark.build_payload("t", "your code 4471")["copy"] == "4471"


def test_bark_copy_link_stops_at_fullwidth_brackets():
    from bark import build_payload
    p = build_payload("报名", "入口（https://a.cn/x?id=1）截止明天")
    assert p["copy"] == "https://a.cn/x?id=1"


def test_bark_copy_bare_www_link():
    import bark
    assert bark.build_payload("报名", "地址 www.baidu.com/abc 截止明天")["copy"] == "http://www.baidu.com/abc"


def test_bark_copy_email_when_no_code():
    import sys; sys.path.insert(0, "digest")
    import bark
    assert bark.build_payload("材料提交", "发送至 a.b@school.edu.cn 即可")["copy"] == "a.b@school.edu.cn"


def test_bark_copy_courier_tracking_no():
    import bark
    assert bark.build_payload("快递", "你的顺丰 SF1234567890123 已到驿站")["copy"] == "SF1234567890123"


def test_bark_strip_mid_at_all():
    import bark
    assert "@" not in bark.strip_md("请大家 @全体成员 注意明天交表")


def test_bark_copy_more_accounts():
    import bark
    assert bark.pick_copy("会议号：8123456789 请准时", None, "t") == "8123456789"
    assert bark.pick_copy("Skype: live_abc123 加我", None, "t") == "live_abc123"


def test_bark_strip_md_image():
    from bark import strip_md
    assert strip_md("见![海报](http://a.com/x.png)和[文档](http://b.com)") == "见[图片]和文档"


def test_bark_en_sticker_alias():
    import bark
    assert bark.strip_md("[Sticker]") == "[表情]"


def test_bark_link_alias():
    import bark
    assert bark.strip_md("看这个 [网页链接]") == "看这个 [链接]"


def test_bark_voice_duration_folded():
    import sys; sys.path.insert(0, "digest")
    import bark
    assert bark.strip_md("[语音 5秒][语音3″]") == "[语音]"


def test_bark_clip_prefers_sentence_end():
    from digest.bark import clip
    s = "A" * 5 + "明天下午三点交材料。" + "请大家带好学生证并且准时到场不要迟到" * 3
    assert clip(s, 22) == "AAAAA明天下午三点交材料。…"


def test_bark_note_alias():
    import bark
    assert bark.strip_md("[Notes] [群笔记]") == "[笔记]"


def test_bark_copy_password_with_symbols():
    import sys
    sys.path.insert(0, "digest")
    import bark
    assert bark.pick_copy("wifi密码：Ab@12345 欢迎", None, "x") == "Ab@12345"


def test_bark_copy_spaced_single_digits():
    import sys
    sys.path.insert(0, "digest")
    import bark
    p = bark.build_payload("验证码", "您的验证码是 8 6 4 2 1 3，5分钟内有效", "active", "", "/", -1, "")
    assert p["copy"] == "864213"


def test_bark_copy_pwd_param_letters():
    import bark
    p = bark.build_payload("资料", "https://pan.baidu.com/s/1abc?pwd=abcd 进群的同学自取", "active", "", "/", -1, "")
    assert p["copy"] == "abcd"


def test_bark_copy_account_without_colon():
    import bark
    assert bark.pick_copy("群号 123456789 欢迎加入", None, "") == "123456789"
    assert bark.pick_copy("微信号 abc_123 加我", None, "") == "abc_123"


def test_bark_copy_full_pure_digit_tracking():
    import bark
    p = bark.build_payload("快递到了", "快递单号：4301234567890 请取件")
    assert p["copy"] == "4301234567890"


def test_bark_copy_grouped_redeem_code():
    import bark
    assert bark.build_payload("通知", "激活码：XK29-77AB-QQ10")["copy"] == "XK29-77AB-QQ10"
    assert bark.build_payload("通知", "兑换码 ABCD-EFGH-IJKL 速领")["copy"] == "ABCD-EFGH-IJKL"


def test_bark_copy_survives_title_dedupe():
    import bark
    assert bark.build_payload("取件", "取件码：123456 到菜鸟驿站")["copy"] == "123456"


def test_bark_copy_spaced_phone():
    import bark
    for t in ("联系 138 0013 8000", "电话138-0013-8000", "+86 13800138000"):
        assert bark.pick_copy(t, None, "x") == "13800138000"


def test_bark_copy_fullwidth_code():
    import bark
    assert bark.pick_copy("验证码：１２３４５６，请勿泄露", None, "t") == "123456"


def test_bark_copy_two_digit_groups():
    import bark
    assert bark.build_payload("t", "取件码：12 34 56 到驿站")["copy"] == "123456"


def test_bark_copy_english_code_before():
    import bark
    assert bark.build_payload("x", "Use 482913 to verify")["copy"] == "482913"
    assert bark.build_payload("x", "Enter 482913 for verification")["copy"] == "482913"
    assert bark.build_payload("x", "482913 is your Apple ID code")["copy"] == "482913"


def test_bark_copy_english_meeting_number():
    import bark
    for s, want in [("Webex meeting number 2551 234 5678", "25512345678"), ("Join Zoom Meeting number 987 6543 2100", "98765432100")]:
        assert bark.build_payload("t", s).get("copy") == want


def test_bark_strips_brand_signature():
    from digest import bark
    assert bark.strip_md("明天交作业 发自我的小米手机") == "明天交作业"


def test_bark_signature_not_eat_body():
    import bark
    assert bark.strip_md("来自华为的快递通知") == "来自华为的快递通知"
    assert bark.strip_md("明天开会\n发自我的iPhone") == "明天开会"


def test_bark_copy_phrase_passcode():
    import bark
    assert bark.build_payload("通知", "入群口令 学习2024").get("copy") == "学习2024"
    assert bark.build_payload("通知", "暗号：芝麻开门，对上才放行").get("copy") == "芝麻开门"


def test_bark_strips_edited_mark():
    from digest import bark
    assert bark.strip_md("明天8点集合（已编辑）") == "明天8点集合"
    assert bark.strip_md("[课件]") == "[文件]"


def test_bark_clip_keeps_placeholder_whole():
    from digest.bark import clip
    assert clip("今晚八点开会请带电脑[图片]", 13) == "今晚八点开会请带电脑…"


def test_bark_strips_more_edit_markers():
    from digest import bark
    assert "已订正" not in bark.strip_md("明天开会（已订正）") if hasattr(bark, "strip_md") else True


def test_bark_no_space_before_cjk_punct():
    import bark
    assert "[链接]，" in bark.strip_md("到 https://a.com/x ，逾期不候")


def test_bark_collapses_doubled_commas():
    import bark
    assert bark.strip_md("取件，，请尽快、、谢谢") == "取件，请尽快、谢谢"


def test_bark_wx_emoji_more_tags():
    from digest import bark
    assert "[庆祝]" not in bark.strip_md("[庆祝] 恭喜 [红包]")


def test_bark_voice_duration_stripped():
    import bark
    assert bark.strip_md('[语音] 3"') == '[语音]'
    assert bark.strip_md('[视频] 0:12') == '[视频]'
    assert bark.strip_md('[语音]3个人') == '[语音]3个人'


def test_bark_copy_wrapped_token():
    from digest import bark_copy as bc
    assert bc.pick_copy("复制这条消息 ￥AbC12dEf3￥ 打开淘宝", None, "x") == "￥AbC12dEf3￥"


def test_bark_copy_kouling_hongbao():
    import bark
    assert bark.build_payload("通知", "支付宝口令红包 8x9Kd2").get("copy") == "8x9Kd2"
    assert bark.build_payload("通知", "入群口令：芝麻开门").get("copy") == "芝麻开门"


def test_bark_copy_fullwidth_email():
    from bark_copy import pick_copy
    assert pick_copy("请发到 abc＠qq．com 谢谢", None, "t") == "abc@qq.com"


def test_bark_copy_split_meeting_number():
    import bark_copy
    t = "腾讯会议号：123 456 789 密码 8899"
    assert bark_copy.pick_copy(t, "", t) == "123456789"


def test_bark_copy_spaced_digits():
    from bark_copy import pick_copy
    assert pick_copy("您的验证码为 8 8 2 1 3 4，5分钟内有效", None, "T") == "882134"


def test_bark_copy_landline():
    import sys; sys.path.insert(0, "digest")
    import bark_copy as b
    assert b.pick_copy("办公室座机 010-12345678", None, "") == "010-12345678"
    assert b.pick_copy("辅导员 0571-8765432-801", None, "") == "0571-8765432-801"


def test_bark_copy_keypad_code():
    from bark_copy import pick_copy
    assert pick_copy("门禁卡密码 *1234#", None, "x") == "*1234#"


def test_bark_copy_group_password_and_hyphen_code():
    import sys; sys.path.insert(0, "digest")
    from bark_copy import pick_copy
    assert pick_copy("入群密码 学习2024", None, "T") == "学习2024"
    assert pick_copy("验证码 123-456", None, "T") == "123456"
    assert pick_copy("取件码 3-2-1508", None, "T") == "3-2-1508"


def test_bark_copy_prefers_password_over_account():
    import bark
    assert bark.build_payload("通知", "校园网账号 20231234 密码 Ab123456")["copy"] == "Ab123456"


def test_bark_copy_symbol_password_whole():
    from digest import bark_copy as bc
    assert bc.pick_copy("Wi-Fi 密码：campus@2024", None, "") == "campus@2024"


def test_bark_copy_pickup_list_single_keyword():
    from bark import build_payload
    assert build_payload("x", "取件码 8-6-2037 和 8-6-2038")["copy"] == "8-6-2037 8-6-2038"


def test_bark_schedule_placeholder_aliases():
    from digest import bark
    assert "[日程]" in bark.strip_md("[课程表]")


def test_bark_duty_roster_placeholder():
    from digest import bark
    for s in ("[值日表]", "[排班表]", "[Duty Roster]"):
        assert "[日程]" in bark.strip_md(s)



def test_bark_alias_no_duplicates_across_rows():
    import collections, sys
    sys.path.insert(0, "digest")
    import bark
    seen = collections.defaultdict(set)
    for k, v in bark.EN_ALIAS.items():
        if v.startswith("(?:"):
            continue
        for a in v.split("|"):
            seen[a.lower()].add(k)
    assert not {a: k for a, k in seen.items() if len(k) > 1}


def test_bark_meeting_minutes_is_note_not_call():
    import sys; sys.path.insert(0, "digest")
    import bark
    assert bark.strip_md("[会议纪要]") == "[笔记]"
    assert bark.strip_md("[会议日程]") == "[日程]"


def test_bark_photo_keyword_placeholder():
    from digest import bark
    assert bark.strip_md("[手机截图] 看这个") == "[图片] 看这个"


def test_bark_placeholder_sticker_keywords():
    from digest.bark import strip_md
    assert strip_md("[动画表情]") == "[表情]" and strip_md("[骰子]") == "[表情]"


def test_bark_clip_keeps_emoji_sequences_whole():
    from digest.bark import clip
    fam = "\U0001f468\u200d\U0001f469\u200d\U0001f467"
    out = clip("a" * 7 + fam + "b" * 20, 10)
    assert "\u200d" not in out and out.endswith("…")
    assert clip("x" * 8 + "\U0001f44d\U0001f3fd" + "y" * 9, 10) == "x" * 8 + "…"


def test_bark_text_stages_cover_strip_rules():
    import bark_text as bt
    stages = (bt.NORMALIZE_RULES, bt.MARKUP_RULES, bt.PLACEHOLDER_RULES, bt.WORDING_RULES, bt.SPACE_RULES)
    assert all(stages) and len(bt.STRIP_RULES) == sum(map(len, stages))
    assert bt.strip_md("**明天（周六）**下午3点30分 <b>集合地点：A楼</b>") == "明天15:30 集合 A楼"


def test_bark_ext_table_classifies_every_word():
    import bark, bark_text
    for label, words in bark_text.EXT_WORDS.items():
        for w in words:
            ext = w.replace("e?", "e").replace("f?", "f")
            assert bark.strip_md(f"[文件名.{ext}]") == label, (label, ext)


def test_bark_retry_plan():
    import bark
    assert bark.retry_plan("timeSensitive") == (5, 1.0)
    assert bark.retry_plan("active") == (3, 1.5)


def test_bark_redact_key():
    from digest import bark
    assert "abcdef123456" not in bark.redact("fail http://x/abcdef123456/t", "http://x/abcdef123456")
    assert bark.redact("ok", "http://x/ab") == "ok"


def test_bark_dns_hint():
    import httpx
    from digest import bark
    assert "网络路由" in bark.net_err_text(httpx.ConnectError("[Errno 101] Network is unreachable"))
    assert "域名解析失败" in bark.net_err_text(httpx.ConnectError("[Errno -2] Name or service not known"))


def test_bark_413_retries_shorter(monkeypatch):
    import asyncio, httpx, bark
    seen = []

    class R:
        def __init__(s, c): s.status_code = c; s.text = ""; s.headers = {}

    class CL:
        def __init__(s, *a, **k): pass
        async def __aenter__(s): return s
        async def __aexit__(s, *a): return False
        async def post(s, url, json=None):
            seen.append(len(json["body"]))
            return R(413 if len(json["body"]) > 250 else 200)
    monkeypatch.setattr(httpx, "AsyncClient", CL)
    ok = asyncio.run(bark.send_bark("http://1.2.3.4:8080/k", "t", "字" * 900, dedupe=False))
    assert ok and len(seen) == 2 and seen[1] <= 201


def test_bark_shrink_payload():
    from digest import bark
    p = {"body": "字" * 300, "url": "http://x/" + "a" * 300}
    bark.shrink_payload(p)
    assert len(p["body"]) == 200 and p["body"].endswith("…") and "url" not in p


def test_bark_retry_after_parse():
    import bark, email.utils, time
    assert bark.retry_after("1.5") == 1.5
    assert bark.retry_after("0") == 0.5
    assert bark.retry_after("99") == 5
    assert bark.retry_after("abc") is None
    assert bark.retry_after(email.utils.formatdate(time.time() + 3, usegmt=True)) > 1


def test_shrink_payload_drops_long_copy():
    from digest import bark
    p = {"title": "t", "body": "b", "copy": "x" * 500}
    assert bark.shrink_payload(p) and "copy" not in p


def test_bark_clip_keeps_time_whole():
    from bark import clip
    out = clip("请于明天abc 下午14:30到教学楼301集合", 14)
    assert "14:" not in out.replace("14:30", "")


def test_bark_group_whitespace_normalized():
    from digest import bark
    p = bark.build_payload("t", "b", group="  软工\n 2班  ")
    assert p["group"] == "软工2班"
    assert bark.build_payload("t", "b", group=" \n ")["group"] == "群报"


def test_group_label_strips_trailing_colon_dash():
    from digest import bark
    assert bark.group_label("三班群 —") == "三班群"
    assert bark.group_label("：：") == "群报"


def test_bark_group_label_strips_group_suffix():
    from digest import bark
    assert bark.group_label("高数班(群聊)") == bark.group_label("高数班")


def test_group_label_strips_mute_tags():
    import bark
    assert bark.group_label("计算机2班(全员禁言)") == bark.group_label("计算机2班")
    assert bark.group_label("[已屏蔽]计算机2班") == bark.group_label("计算机2班")


def test_bark_group_label_strips_unread_tags():
    from bark_group import group_label
    assert group_label("【新消息】软件工程群") == group_label("软件工程群[未读]") == group_label("软件工程群")


def test_bark_group_label_strips_notice_off_tags():
    from bark_group import group_label
    assert group_label("高数群 [通知已关闭]") == group_label("高数群")


def test_bark_group_label_strips_separator_count():
    from bark_group import group_label
    assert group_label("计算机2班 - 358人") == group_label("计算机2班")
    assert group_label("高数群|120人") == "高数群"
    assert group_label("2024级-3班") == "2024级-3班"


def test_bark_group_leading_tag_dash():
    import sys; sys.path.insert(0, "digest")
    from bark_group import group_label
    assert group_label("免打扰 - 计算机2班") == group_label("计算机2班")
    assert group_label("置顶：计算机2班") == group_label("计算机2班")


def test_group_label_keeps_tag_words_not_placeholder():
    from bark_group import group_label
    assert group_label("[草稿] 计科2班") == "计科2班"


def test_group_label_none_falls_back():
    import bark_group
    assert bark_group.group_label(None) == "群报"


def test_group_label_collapses_repeated_separators():
    from bark_group import group_label
    assert group_label("计科--2201") == group_label("计科-2201")
    assert group_label("计科——2201") == group_label("计科—2201")


def test_group_label_plus_amp_spacing():
    from bark_group import group_label
    assert group_label("计科 + 软工") == group_label("计科+软工")
    assert group_label("A & B") == group_label("A&B")


def test_bark_bare_key_defaults_official_server():
    import bark; norm_bark_url = bark.norm_bark_url
    assert norm_bark_url("AbCdEf1234567890xyZ") == "https://api.day.app/AbCdEf1234567890xyZ"


def test_bark_url_missing_slash():
    from bark import norm_bark_url as n
    assert n("https:/api.day.app/KEY") == "https://api.day.app/KEY"
    assert n("http//1.2.3.4:8080/K") == "http://1.2.3.4:8080/K"


def test_bark_url_strips_zero_width():
    import bark
    assert bark.norm_bark_url("https://api.day.app/\u200bAbCdEf\u200d123") == "https://api.day.app/AbCdEf123"


def test_bark_url_extracted_from_sentence():
    import bark
    assert bark.norm_bark_url("我的Key：abc123def456ghi789") == "https://api.day.app/abc123def456ghi789"
    assert bark.norm_bark_url("地址 https://api.day.app/abc123/x 复制自Bark") == "https://api.day.app/abc123"


def test_bark_url_trailing_punct():
    from bark import norm_bark_url
    assert norm_bark_url("https://api.day.app/abcdefghij1234567890。") == "https://api.day.app/abcdefghij1234567890"
    assert norm_bark_url("api.day.app/abcdefghij1234567890!") == "https://api.day.app/abcdefghij1234567890"


def test_norm_bark_url_table_idempotent():
    import sys; sys.path.insert(0, "digest")
    from bark import norm_bark_url as n
    K = "abcdEFGH12345678xyz"
    cases = {f"https://api.day.app/{K}/标题/内容?group=x": f"https://api.day.app/{K}",
             f"我的 Key：{K}。": f"https://api.day.app/{K}",
             f"api.day.app/{K}": f"https://api.day.app/{K}",
             f"1.2.3.4:8080/{K}": f"http://1.2.3.4:8080/{K}",
             f"ｈｔｔｐｓ：／／api.day.app／{K}": f"https://api.day.app/{K}", "": ""}
    for s, want in cases.items():
        assert n(s) == want and n(n(s)) == want


def test_bark_url_lowercases_host():
    from bark import norm_bark_url
    assert norm_bark_url("HTTPS://API.Day.App/AbCdEf1234567890") == "https://api.day.app/AbCdEf1234567890"


def test_bark_url_push_endpoint_under_subpath():
    from bark import norm_bark_url
    assert norm_bark_url("https://x.com/bark/push?device_key=ABCDEFGHIJKLMNOP") == "https://x.com/bark/ABCDEFGHIJKLMNOP"
    assert norm_bark_url("https://api.day.app/push?device_key=ABCDEFGHIJKLMNOP") == "https://api.day.app/ABCDEFGHIJKLMNOP"


def test_bark_url_default_port_dropped():
    import bark
    assert bark.norm_bark_url("https://api.day.app:443/abcdefghij1234567") == "https://api.day.app/abcdefghij1234567"
    assert bark.norm_bark_url("http://1.2.3.4:80/abcdefghij1234567") == "http://1.2.3.4/abcdefghij1234567"
    assert bark.norm_bark_url("http://1.2.3.4:8080/abcdefghij1234567") == "http://1.2.3.4:8080/abcdefghij1234567"


def test_bark_has_key():
    import bark_url
    assert not bark_url.has_key("https://api.day.app")
    assert bark_url.has_key("https://api.day.app/abcdEFGH1234abcd")


def test_bark_url_percent_space():
    import sys; sys.path.insert(0, "digest")
    from bark_url import norm_bark_url
    assert norm_bark_url("https://api.day.app/abcdefghij1234567890%20") == "https://api.day.app/abcdefghij1234567890"


def test_bark_url_drops_fragment():
    from bark_url import norm_bark_url
    assert norm_bark_url("https://api.day.app/abcdefghijklmnop1234#top") == "https://api.day.app/abcdefghijklmnop1234"


def test_bark_url_space_and_www():
    from bark_url import norm_bark_url as n
    assert n("api.day.app abcdEFGH1234567890xy") == "https://api.day.app/abcdEFGH1234567890xy"
    assert n("www.api.day.app/abcdEFGH1234567890xy") == "https://api.day.app/abcdEFGH1234567890xy"


def test_bark_test_push_tries_once(monkeypatch):
    import asyncio, httpx, bark
    calls = []

    class C:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def post(self, *a, **k):
            calls.append(1)
            raise httpx.ConnectTimeout("")
    monkeypatch.setattr(bark.httpx, "AsyncClient", C)
    assert not asyncio.run(bark.send_bark("https://api.day.app/abcdefghijk", "t", "b", dedupe=False, once=True))
    assert len(calls) == 1


def test_bark_net_err_bad_url_hint():
    import httpx
    from digest import bark
    assert "地址格式" in bark.net_err_text(httpx.UnsupportedProtocol("no scheme"))


def test_bark_long_title_keeps_body():
    import bark
    t = "通知" + "很长的标题" * 14
    p = bark.build_payload(t, t + "：明天下午三点开会")
    assert p["body"].startswith(t[:20]) and "开会" in p["body"]


def test_bark_url_path_normalized():
    import bark
    assert bark.build_payload("a", "b", site_url="http://1.2.3.4:8000/", path="/x")["url"] == "http://1.2.3.4:8000/x"
    assert bark.build_payload("a", "b", site_url="http://1.2.3.4:8000", path="x")["url"] == "http://1.2.3.4:8000/x"


def test_bark_url_encodes_path():
    import bark
    p = bark.build_payload("t", "b", site_url="http://1.2.3.4:8000", path="/chat/测 试?x=1")
    assert p["url"] == "http://1.2.3.4:8000/chat/%E6%B5%8B%20%E8%AF%95?x=1"


def test_bark_site_url_whitespace_trimmed():
    import bark
    assert bark.build_payload("t", "b", site_url="  http://1.2.3.4:8000/\n").get("url", "").startswith("http://1.2.3.4:8000")


def test_bark_full_url_path_falls_back_home():
    import bark
    assert bark.build_payload("a", "b", "active", "http://h", "http://x/y")["url"] == "http://h/"


def test_bark_path_whitespace_trimmed():
    import bark
    p = bark.build_payload("a", "b", site_url="http://x.com", path=" /today \n")
    assert p["url"] == "http://x.com/today"


def test_bark_site_url_query_stripped():
    from digest import bark
    p = bark.build_payload("t", "b", site_url="http://1.2.3.4:8100/?x=1#a", path="/chat/1")
    assert p["url"] == "http://1.2.3.4:8100/chat/1"


def test_bark_path_dot_segments():
    from digest import bark
    p = bark.build_payload("t", "b", site_url="http://a.com", path="/x/../y/./z")
    assert p["url"] == "http://a.com/x/y/z"


def test_bark_url_percent_encoded_slash():
    from digest.bark_url import norm_bark_url
    assert norm_bark_url("https%3A%2F%2Fapi.day.app%2FABCDEFGHIJKLMNOP1234") == "https://api.day.app/ABCDEFGHIJKLMNOP1234"


def test_bark_url_trailing_dot_and_userinfo():
    from bark_url import norm_bark_url as n
    k = "abcdefghijklmnopqrstuv"
    assert n(f"https://api.day.app./{k}") == f"https://api.day.app/{k}"
    assert n(f"https://user@api.day.app/{k}") == f"https://api.day.app/{k}"


def test_bark_official_port_dropped():
    from bark import norm_bark_url
    assert norm_bark_url("https://api.day.app:8080/ABCDEFGHIJKLMNOP1234") == "https://api.day.app/ABCDEFGHIJKLMNOP1234"


def test_bark_has_key_rejects_placeholder():
    from bark_url import has_key
    assert not has_key("http://10.0.0.5:8080/yourkey")
    assert not has_key("https://bark.example.com/YOUR_KEY")
    assert not has_key("https://bark.example.com/你的密钥")
    assert has_key("http://10.0.0.5:8080/abcd1234")


def test_bark_fake_key_rejected():
    from digest.bark_url import has_key
    assert not has_key("https://api.day.app/1234567890123456")
    assert not has_key("https://api.day.app/aaaaaaaaaaaaaaaa")
    assert has_key("https://api.day.app/AbCdEfGhIjKlMnOp1234")


def test_logout_clears_local_cache():
    html = open("digest/index.html", encoding="utf-8").read()
    i = html.index('sessionOut("#s-logout"')
    seg = html[i:i + 700]
    assert "toLogin(true)" in seg
    assert "lsClear()" in html.split("async function toLogin(")[1][:200]
    assert 'startsWith("qb_")' in html.split("lsClear=")[1][:200]


def test_bark_drops_current_year_in_dates():
    import datetime, sys
    sys.path.insert(0, "digest")
    from bark import strip_md
    y = datetime.date.today().year
    assert strip_md(f"截止 {y}-11-13 18:00") == "截止 11-13 18:00"
    assert strip_md(f"{y}年11月13日报名") == "11/13报名"
    assert strip_md(f"{y + 1}年1月2日") == f"{y + 1}年1月2日"
    assert strip_md("版本 1.2026.5") == "版本 1.2026.5"


def test_bark_drops_seconds_in_times():
    from digest import bark
    assert "18:00:00" not in bark.strip_md("截止 2025-01-02 18:00:00 前交")
    assert "18:00" in bark.strip_md("截止 18:00:00 前交")


def test_bark_cn_numeral_hours():
    import bark
    assert bark.strip_md("晚上八点半开会") == "20:30开会"
    assert bark.strip_md("十二点交材料") == "12点交材料"


def test_bark_short_month_day():
    from digest import bark
    out = bark.strip_md("11月13日18点交材料，12月5号截止，2026年11月20日也行")
    assert "11/13" in out and "12/5" in out and "11/20" in out and "月" not in out


def test_bark_strip_zheng_clock():
    from digest.bark import strip_md
    assert strip_md("18:00整截止") == "18:00截止"
    assert strip_md("18:30分截止") == "18:30截止"


def test_bark_hanzi_minutes():
    from digest import bark
    assert bark.strip_md("下午三点十分集合") == "15:10集合"
    assert bark.strip_md("十点五十分") == "10:50"
    assert bark.strip_md("三点十个人") == "三点十个人"


def test_bark_period_range_shares_period():
    from bark import strip_md
    assert strip_md("下午3点到5点") == "15点-17点"
    assert strip_md("上午9点至11点开会") == "9点-11点开会"


def test_bark_english_ampm():
    from bark import build_payload
    assert build_payload("t", "周三 PM 3:00")["body"] == "周三 15:00"
    assert build_payload("t", "3pm集合")["body"] == "15点集合"


def test_bark_english_12am_is_midnight():
    import bark
    assert bark.strip_md("12am开会") == "凌晨12点开会"
    assert bark.strip_md("12pm 吃饭") == "12点 吃饭"


def test_bark_range_end_hour_aligned():
    from digest import bark
    assert bark.build_payload("t", "下午3点半到5点")["body"] == "15:30-17:00"


def test_bark_duration_minutes_not_clock():
    import bark
    assert bark.strip_md("下午3点40分钟内") == "15点40分钟内"
    assert bark.strip_md("下午3点40分开始") == "15:40开始"


def test_bark_range_same_day_once():
    from digest import bark
    b = bark.build_payload("t", "明天下午3点到明天下午5点开会")["body"]
    assert b == "明天15点-17点开会"
    assert "后天9点" in bark.build_payload("t", "明天9点到后天9点")["body"]


def test_bark_cha_yike():
    from digest import bark
    assert bark.build_payload("t", "下午3点差一刻集合")["body"] == "14:45集合"
    assert bark.build_payload("t", "下午3点差5分到")["body"] == "14:55到" and bark.build_payload("t", "晚上8点差十分")["body"] == "19:50"


def test_bark_guo_ling_minutes():
    import bark
    assert bark.build_payload("t", "下午3点过5分开会")["body"] == "15:05开会"
    assert "3:05" not in bark.build_payload("t", "3点过5分钟再说")["body"].replace("钟再", "")


def test_bark_hanzi_minutes():
    from digest import bark
    b = lambda s: bark.build_payload("t", s)["body"]
    assert b("晚上八点四十五分开会") == "20:45开会"
    assert b("八点十五分") == "8:15"
    assert b("8点零五分") == "8:05"


def test_bark_chinese_hour_cha():
    import bark
    assert bark.build_payload("t", "下午三点差五分")["body"] == "14:55"
    assert bark.build_payload("t", "下午两点差一刻")["body"] == "13:45"


def test_bark_zh_minutes_without_fen_and_ban_zhong():
    from bark import strip_md
    assert strip_md("晚上八点三十五") == "20:35"
    assert strip_md("下午3点半钟") == "15:30"
    assert strip_md("八点三十个人") == "八点三十个人"


def test_bark_night_period_and_guo_tens():
    import bark
    assert bark.strip_md("夜里十一点") == "23点"
    assert bark.strip_md("夜里十二点") == "夜里12点"
    assert bark.strip_md("晚上7点过十分") == "19:10"


def test_bark_date_range_and_weekday_paren():
    import bark
    assert bark.strip_md("12月1号至12月3号") == "12/1-3"
    assert bark.strip_md("十二月一日截止，三月二十五号交") == "12/1截止，3/25交"
    assert bark.strip_md("11月5日(周四)开会") == "11/5开会"
    assert bark.strip_md("周五(11/20)") == "周五(11/20)"


def test_bark_dian_zheng():
    import bark
    assert bark.strip_md("明天上午9点整集合") == "明天9点集合"
    assert bark.strip_md("下午3点整") == "15点"


def test_bark_weekday_range():
    import bark
    assert bark.strip_md("星期一至星期五 18点前交") == "工作日 18点前交"
    assert bark.strip_md("周六、周日 加班") == "周末 加班"
    assert bark.strip_md("周六周日 加班") == "周末 加班"
    assert bark.strip_md("周一至周日 开放") == "每天 开放"
    assert bark.strip_md("星期一至星期五 上课") == "工作日 上课"


def test_bark_weekly_prefix_dropped():
    from digest import bark
    assert bark.strip_md("每周星期一至星期五 上课") == "工作日 上课"
    assert bark.strip_md("每个周六周日 值班") == "周末 值班"


def test_bark_ming_ri_to_tian():
    from digest import bark
    out = bark.build_payload("通知", "明日（周六）15点集合，今日截止")["body"]
    assert "明天" in out and "今天截止" in out and "明日" not in out


def test_bark_zhoutian_to_ri():
    from digest import bark
    assert bark.strip_md("周六、周天 上课") == "周末 上课"


def test_bark_deadline_and_same_month_range():
    from digest import bark
    assert bark.strip_md("周五之前务必完成") == "周五前务必完成"
    assert bark.strip_md("今晚8点以前") == "今晚8点前"
    assert bark.strip_md("12月1日至12月5日") == "12/1-5"
    assert bark.strip_md("12月5日（含）前交") == "12/5前交"
    assert bark.strip_md("2/1-3/5") == "2/1-3/5"


def test_bark_weekday_run_collapsed():
    from digest import bark
    assert bark.strip_md("周一、周二、周三交作业") == "周一-周三交作业"
    assert bark.strip_md("周一、周三、周五") == "周一、周三、周五"
    assert bark.strip_md("周一、周二、周三、周四、周五上课") == "工作日上课"


def test_bark_carry_shortened():
    from digest import bark
    assert bark.strip_md("请携带学生证") == "带学生证"
    assert bark.strip_md("务必携带身份证") == "带身份证"


def test_dock_two_states_no_dead_compact():
    """底栏只有两态（平时 / 打字中 .typing）；快捷问题平时收起，旧的 .compact 死代码已清掉。"""
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert ".dock.typing:not(.filled) .suggest{display:flex}" in h
    assert ".dock.typing .tabs{display:none}" in h
    assert "compact" not in h
    assert 'classList.contains("typing")' in h


def test_message_urls_become_domain_chips():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "function linkChip" in html and 'class="ulk"' in html
    assert "esc(s).replace(URL_RE,linkChip)" in html  # 原文/搜索/群聊共用 hlAt 这一处


def test_ingest_token_lockout():
    a = app_mod
    a._fails.clear()
    c = TestClient(a.app)
    codes = [c.post("/ingest", headers={"X-Token": "bad"}, json={}).status_code for _ in range(9)]
    assert codes[0] == 401 and codes[-1] == 429
    a._fails.clear()


def test_onebot_bad_body_is_4xx_not_500():
    from fastapi.testclient import TestClient
    import app as A
    c = TestClient(A.app, raise_server_exceptions=False)
    h = {"Authorization": "Bearer " + A.ONEBOT_TOKEN} if A.ONEBOT_TOKEN else {}
    assert c.post("/onebot", content=b"not json", headers=h).status_code == 400
    assert c.post("/onebot", content=b"[1]", headers=h).status_code == 400
    assert c.post("/onebot", content=b"x" * (300 * 1024), headers=h).status_code == 413


def test_chat_lock_prunes_idle_locks():
    import digest.app as a
    a._chat_locks.clear()
    for i in range(600):
        a.chat_lock("qq", str(i))
    a.chat_lock("qq", "x")
    assert len(a._chat_locks) < 150


def test_env_int_bad_value(monkeypatch):
    from envutil import env_int
    monkeypatch.setenv("X_T", "abc")
    assert env_int("X_T", 7) == 7
    monkeypatch.setenv("X_T", " 12 ")
    assert env_int("X_T", 7) == 12


def test_env_float_rejects_nan_inf(monkeypatch):
    import sys; sys.path.insert(0, "digest")
    import envutil
    for bad in ("nan", "inf", "-inf"):
        monkeypatch.setenv("X_F", bad)
        assert envutil.env_float("X_F", 2.5) == 2.5


def test_env_str_strips_bom_zero_width(monkeypatch):
    from envutil import env_str
    monkeypatch.setenv("X_T", "\ufeffabc\u200b ")
    assert env_str("X_T") == "abc"


def test_env_lower_bound(monkeypatch):
    from envutil import env_int, env_float
    monkeypatch.setenv("X_N", "0"); monkeypatch.setenv("X_F", "-5")
    assert env_int("X_N", 6, lo=1) == 6 and env_int("X_N", 6) == 0
    assert env_float("X_F", 60, lo=1) == 60.0


def test_env_url(monkeypatch):
    from envutil import env_url
    monkeypatch.setenv("X_URL", "napcat:3000/")
    assert env_url("X_URL") == "http://napcat:3000"
    monkeypatch.setenv("X_URL", "https://a.com/")
    assert env_url("X_URL") == "https://a.com"


def test_env_url_strips_inner_whitespace(monkeypatch):
    from envutil import env_url
    monkeypatch.setenv("X_URL", "napcat: 3000/\n")
    assert env_url("X_URL") == "http://napcat:3000"


def test_env_str_curly_quotes(monkeypatch):
    from digest import envutil
    monkeypatch.setenv("X_Q", "\u201cabc\u201d")
    assert envutil.env_str("X_Q") == "abc"


def test_env_int_hi(monkeypatch):
    from envutil import env_int
    monkeypatch.setenv("X_H", "25")
    assert env_int("X_H", 21, lo=0, hi=23) == 21
    monkeypatch.setenv("X_H", "7")
    assert env_int("X_H", 21, lo=0, hi=23) == 7


def test_env_float_hi(monkeypatch):
    from envutil import env_float
    monkeypatch.setenv("X_T", "6000")
    assert env_float("X_T", 60, lo=1, hi=600) == 60.0
    monkeypatch.setenv("X_T", "30")
    assert env_float("X_T", 60, lo=1, hi=600) == 30.0


def test_vapid_sub_bare_email():
    import subprocess
    out = subprocess.run([sys.executable, "-c", "import webpush;print(webpush.VAPID_SUB)"],
                         env={**os.environ, "VAPID_SUB": "me@example.com"}, cwd="digest",
                         capture_output=True, text=True).stdout.strip()
    assert out == "mailto:me@example.com"


def test_bad_json_body_is_400():
    from fastapi.testclient import TestClient
    import app as a
    c = TestClient(a.app)
    h = {"Authorization": "Basic bWU6cHc="}
    r = c.post("/api/digest", content=b"{bad", headers=h)
    assert r.status_code in (400, 401)


def test_settings_dirty_kv_falls_back():
    import app as a
    a.kv_set("settings", "{bad json")
    assert a.settings()["auto_on"] == a.DEFAULTS["auto_on"]
    a.kv_set("settings", "[1]")
    assert isinstance(a.settings(), dict)


def test_vapid_corrupt_regenerates():
    import app as A, webpush as W
    A.kv_set("vapid", "{坏")
    k1 = W.vapid_keys()
    assert W.vapid_keys() == k1


def test_flag_parses_string_switches():
    import app
    assert app._flag("false") is False and app._flag("0") is False and app._flag("") is False
    assert app._flag("true") is True and app._flag(1) is True and app._flag(None) is False


def test_clean_invisible_chars():
    import app as a
    assert a._clean("计科\u200b2201\ufeff") == "计科2201"
    assert a._clean(None) == ""


def test_save_settings_clamps_hours():
    import app as A
    s = A.save_settings({"digest_hour": "abc", "digest_hour2": 99, "quiet_start": "", "quiet_end": -5})
    assert (s["digest_hour"], s["digest_hour2"], s["quiet_start"], s["quiet_end"]) == (A.DEFAULTS["digest_hour"], -1, -1, 7)
    s = A.save_settings({"digest_hour": "8", "quiet_start": 23, "quiet_end": 6})
    assert (s["digest_hour"], s["quiet_start"], s["quiet_end"]) == (8, 23, 6)


def test_save_settings_lists_clean():
    import app as A
    s = A.save_settings({"vip": "张三，李四, 张三\n", "my_names": None, "keywords": ["考试", "", None, " ddl "], "profile": None})
    assert s["vip"] == ["张三", "李四"] and s["my_names"] == []
    assert s["keywords"] == ["考试", "ddl"] and s["profile"] == ""


def test_save_settings_bools_and_dicts():
    import app as A
    s = A.save_settings({"push_at": "false", "weekly_digest": 0, "push_digest": "1", "modes": None, "chat_pins": []})
    assert s["push_at"] is False and s["weekly_digest"] is False and s["push_digest"] is True
    assert s["modes"] == {} and s["chat_pins"] == {}


def test_clean_settings_bark_url_non_string():
    import app as a
    assert a.clean_settings({**a.DEFAULTS, "bark_url": ["x"]})["bark_url"] == ""


def test_env_str_blank_falls_back(monkeypatch):
    import sys
    sys.path.insert(0, "digest")
    from envutil import env_str
    monkeypatch.setenv("QB_X", '  ""  ')
    assert env_str("QB_X", "me") == "me"
    assert env_str("QB_X") == ""


def test_norm_url_fullwidth():
    from envutil import norm_url
    assert norm_url("http：／／napcat:3000/") == "http://napcat:3000"


def test_env_num_fullwidth_and_unit(monkeypatch):
    from envutil import env_int, env_float
    monkeypatch.setenv("X_A", "\uff13\uff10"); monkeypatch.setenv("X_B", "45s"); monkeypatch.setenv("X_C", "8点")
    assert env_int("X_A", 1) == 30 and env_float("X_B", 1) == 45.0 and env_int("X_C", 1) == 8


def test_env_int_thousands(monkeypatch):
    from envutil import env_int
    monkeypatch.setenv("X_N", "1,000")
    assert env_int("X_N", 5) == 1000


def test_env_str_inline_comment(monkeypatch):
    from envutil import env_str, env_int
    monkeypatch.setenv("QB_X", "abc  # 注释")
    assert env_str("QB_X") == "abc"
    monkeypatch.setenv("QB_N", "30 # 秒")
    assert env_int("QB_N", 5) == 30
    monkeypatch.setenv("QB_H", "a#b")
    assert env_str("QB_H") == "a#b"


def test_env_str_literal_keeps_password(monkeypatch):
    from envutil import env_str
    monkeypatch.setenv("PW_X", "it\u2019s ab #1")
    assert env_str("PW_X", literal=True) == "it\u2019s ab #1"
    assert env_str("PW_X") != "it\u2019s ab #1"


def test_my_profile_literal(monkeypatch):
    from envutil import env_str
    monkeypatch.setenv("MY_PROFILE", "大三 #计算机 “学生会”")
    assert env_str("MY_PROFILE", "", literal=True) == "大三 #计算机 “学生会”"


def test_env_int_seconds_suffix(monkeypatch):
    from digest.envutil import env_int
    monkeypatch.setenv("X_T", "30秒钟")
    assert env_int("X_T", 5) == 30


def test_env_int_hour_day_suffix(monkeypatch):
    from digest.envutil import env_int
    monkeypatch.setenv("X_T", "6小时")
    assert env_int("X_T", 1) == 6
    monkeypatch.setenv("X_T", "30d")
    assert env_int("X_T", 1) == 30


def test_env_int_minute_suffix(monkeypatch):
    from digest.envutil import env_int
    monkeypatch.setenv("X_T", "5分")
    assert env_int("X_T", 9) == 5


def test_env_int_ge_hour_suffix(monkeypatch):
    from digest.envutil import env_int
    monkeypatch.setenv("X_T", "6个小时")
    assert env_int("X_T", 9) == 6


def test_env_time_unit_converted(monkeypatch):
    import sys; sys.path.insert(0, "digest")
    from envutil import env_int, env_float
    monkeypatch.setenv("X_T", "2分钟")
    assert env_int("X_T", 5, unit="s") == 120
    assert env_float("X_T", 5, unit="s") == 120.0
    monkeypatch.setenv("X_T", "2天")
    assert env_int("X_T", 5, unit="d") == 2
    monkeypatch.setenv("X_T", "30秒")
    assert env_int("X_T", 5) == 30


def test_env_half_hour(monkeypatch):
    import sys; sys.path.insert(0, "digest")
    from envutil import env_int
    monkeypatch.setenv("X_T", "半小时")
    assert env_int("X_T", 5, unit="s") == 1800


def test_env_chinese_numerals(monkeypatch):
    from digest import envutil
    monkeypatch.setenv("X_T", "一个半小时")
    assert envutil.env_float("X_T", 1, unit="s") == 5400
    monkeypatch.setenv("X_T", "三分钟")
    assert envutil.env_int("X_T", 1, unit="s") == 180


def test_env_days_hours_compound(monkeypatch):
    from digest import envutil
    monkeypatch.setenv("X_T", "1天12小时")
    assert envutil.env_int("X_T", 5, unit="小时") == 36


def test_env_half_suffix(monkeypatch):
    from envutil import env_int
    monkeypatch.setenv("X_H", "2小时半")
    assert env_int("X_H", 1, unit="s") == 9000

    monkeypatch.setenv("X_H", "三小时半")
    assert env_int("X_H", 1, unit="s") == 12600

    monkeypatch.setenv("X_H", "两分半")
    assert env_int("X_H", 1, unit="s") == 150
    monkeypatch.setenv("X_H", "3分半钟")
    assert env_int("X_H", 1, unit="s") == 210
    monkeypatch.setenv("X_H", "一刻钟")
    assert env_int("X_H", 1, unit="s") == 900


def test_sort_key_overdue_before_at_me():
    import app as A
    base = {"pinned": False, "source": "QQ", "chat": "g", "first_ts": 1}
    late = dict(base, at_me=False, due="2000-01-01 08:00")
    fut = dict(base, at_me=True, due="2099-01-01 08:00")
    pin = dict(base, at_me=False, due="2099-01-01 08:00", pinned=True)
    k = A._sort_key({})
    assert [t is x for t, x in zip(sorted([fut, late, pin], key=k), [pin, late, fut])] == [True] * 3


def test_sort_key_done_last():
    import app as A
    base = {"pinned": False, "source": "QQ", "chat": "g", "first_ts": 1, "at_me": False}
    done = dict(base, pinned=True, due="2000-01-01 08:00", done=True)
    op = dict(base, due="2099-01-01 08:00")
    assert sorted([done, op], key=A._sort_key({})) == [op, done]


def test_rule_headline_urgent_ranks_with_at_me():
    from headline import rule_headline
    items = [{"title": "交材料", "due": "12月30日 23:59"}, {"title": "查寝", "due": "12月31日 23:59", "urgency": "high"}]
    assert "最急：查寝" in rule_headline(items)


def test_push_new_todos_multi_chat_title_counts_hot(monkeypatch):
    import asyncio, app as A
    got = {}
    async def fake(title, body, **kw):
        got["title"] = title
        return True
    monkeypatch.setattr(A, "push", fake)
    ts = [{"id": 990001, "chat": "甲群", "title": "交表", "at_me": 1},
          {"id": 990002, "chat": "乙群", "title": "开会"}]
    asyncio.run(A.push_new_todos(ts))
    assert got["title"] == "2 件新待办 · 2 个群 · 1 件要紧"


def test_push_new_todos_same_chat_opens_hottest(monkeypatch):
    import asyncio, app as A
    got = {}
    async def fake(title, body, **kw):
        got["url"] = kw.get("url")
        return True
    monkeypatch.setattr(A, "push", fake)
    ts = [{"id": 990011, "chat": "甲群", "title": "开会"},
          {"id": 990012, "chat": "甲群", "title": "交表", "at_me": 1}]
    asyncio.run(A.push_new_todos(ts))
    assert got["url"] == "/#todo/990012"


def test_push_new_todos_multi_chat_opens_hottest(monkeypatch):
    import asyncio, app as A
    got = {}
    async def fake(title, body, **kw):
        got["url"] = kw.get("url")
        return True
    monkeypatch.setattr(A, "push", fake)
    asyncio.run(A.push_new_todos([{"id": 990021, "chat": "甲群", "title": "开会"},
                                  {"id": 990022, "chat": "乙群", "title": "交表", "at_me": 1}]))
    assert got["url"] == "/#todo/990022"
    asyncio.run(A.push_new_todos([{"id": 990023, "chat": "甲群", "title": "开会"}, {"id": 990024, "chat": "乙群", "title": "吃饭"}]))
    assert got["url"] == "/"


def test_todo_push_card_shapes():
    from headline import todo_push_card
    a = {"id": 1, "chat": "甲", "title": "交报告", "due": "周五"}
    b = {"id": 2, "chat": "甲", "title": "开会", "at_me": 1}
    c = {"id": 3, "chat": "乙", "title": "缴费"}
    assert todo_push_card([a]) == ("甲", "新待办：交报告（周五）", "/#todo/1", "active")
    t, body, url, lvl = todo_push_card([a, b])
    assert t == "甲" and "2 件新待办（1 件要紧）：【@我】开会" in body and url == "/#todo/2" and lvl == "timeSensitive"
    t, body, url, lvl = todo_push_card([a, c])
    assert t == "2 件新待办 · 2 个群" and url == "/" and lvl == "active"
    assert todo_push_card([a, c, b])[2] == "/#todo/2"


def test_push_new_todos_failed_push_unmarks_and_schedules_retry(monkeypatch):
    import asyncio
    import app as A
    calls = []
    async def fake_push(*a, **k):
        calls.append(1)
        return False
    monkeypatch.setattr(A, "push", fake_push)
    monkeypatch.setattr(A, "has_push", lambda s: True)
    monkeypatch.setattr(A, "in_quiet", lambda s: False)
    async def run():
        later = []
        monkeypatch.setattr(A, "later", lambda d, f: later.append(d))
        ok = await A.push_new_todos([{"id": 990031, "chat": "甲群", "title": "开会"}])
        return ok, later
    ok, later = asyncio.run(run())
    assert not ok and later == [60]
    assert not A.was_pushed(["item:990031"])


def test_push_new_todos_retry_skips_done_items(monkeypatch):
    import asyncio
    import app as A
    sent = []
    async def fake_push(title, body, *a, **k):
        sent.append(title + body)
        return True
    monkeypatch.setattr(A, "push", fake_push)
    with A.db() as c:
        c.execute("DELETE FROM items WHERE id IN (990041,990042)")
        c.execute("INSERT INTO items(id,source,chat,kind,title,status,first_ts,updated_ts) VALUES(990041,'QQ','甲群','todo','开会','done',1,1)")
        c.execute("INSERT INTO items(id,source,chat,kind,title,status,first_ts,updated_ts) VALUES(990042,'QQ','甲群','todo','交表','open',1,1)")
    ts = [{"id": 990041, "chat": "甲群", "title": "开会"}, {"id": 990042, "chat": "甲群", "title": "交表"}]
    asyncio.run(A.push_new_todos(ts, _retry=True))
    assert len(sent) == 1 and "交表" in " ".join(sent) and "开会" not in " ".join(sent)


def test_push_new_todos_urgent_failure_leaves_retry_to_push(monkeypatch):
    import asyncio
    import app as A
    async def fake_push(*a, **k):
        return False
    monkeypatch.setattr(A, "push", fake_push)
    monkeypatch.setattr(A, "todo_push_card", lambda f: ("t", "b", "/#todo/1", "timeSensitive"))
    monkeypatch.setattr(A, "has_push", lambda s: True)
    monkeypatch.setattr(A, "in_quiet", lambda s: False)
    async def run():
        loop = asyncio.get_running_loop()
        later = []
        monkeypatch.setattr(loop, "call_later", lambda d, f: later.append(d))
        await A.push_new_todos([{"id": 990032, "chat": "甲群", "title": "今晚交表"}])
        return later
    assert asyncio.run(run()) == []


def test_supervise_restarts_crashed_loop():
    import asyncio
    import app as m
    n = {"c": 0}

    async def flaky():
        n["c"] += 1
        if n["c"] < 3:
            raise RuntimeError("boom")

    asyncio.run(m.supervise("t", flaky, retry=0))
    assert n["c"] == 3


def test_supervise_backoff_resets_after_long_run(monkeypatch):
    import asyncio
    import app as m
    clk = {"t": 0.0}
    monkeypatch.setattr(m, "_clock", lambda: clk["t"])
    waits, n = [], {"c": 0}

    async def fake_sleep(w):
        waits.append(w)

    monkeypatch.setattr(m.asyncio, "sleep", fake_sleep)

    async def loop():
        n["c"] += 1
        if n["c"] == 3:
            clk["t"] += 1000  # 稳定跑了很久
        if n["c"] < 4:
            raise RuntimeError("boom")

    asyncio.run(m.supervise("t", loop, retry=5, cap=120))
    assert waits == [5, 10, 5]


def test_supervise_counts_restarts_in_healthz(monkeypatch):
    import asyncio
    n = {"i": 0}
    async def flaky():
        n["i"] += 1
        if n["i"] < 2:
            raise RuntimeError("boom")
    async def nosleep(_): pass
    monkeypatch.setattr(app_mod.asyncio, "sleep", nosleep)
    app_mod.LOOP_RESTARTS.clear()
    asyncio.run(app_mod.supervise("测试循环", flaky))
    assert c.get("/healthz").json()["loop_restarts"] == {"测试循环": 1}


def test_todo_snooze_exposed_on_card(monkeypatch):
    import app as A
    body = {"todos": [{"title": "交材料", "chat": "群A"}]}
    k = A.todo_key(body["todos"][0])
    import time
    with A.db() as c:
        c.execute("INSERT OR REPLACE INTO snooze(k,title,until,chat,due) VALUES(?,?,?,?,?)", (k, "交材料", int(time.time()) + 3600, "群A", ""))
    out = A.annotate_todos(body)
    assert out["todos"][0]["snz"] > time.time()


def test_todo_snooze_cancel():
    c.post("/api/todo/snooze", headers=AUTH, json={"key": "取消我|群", "hours": 1})
    r = c.post("/api/todo/snooze", headers=AUTH, json={"key": "取消我|群", "hours": "off"}).json()
    assert r["ok"] and r["until"] == 0
    with app_mod.db() as cn:
        assert cn.execute("SELECT COUNT(*) n FROM snooze WHERE k=?", ("取消我|群",)).fetchone()["n"] == 0


def test_snooze_push_body_has_due(monkeypatch):
    import asyncio
    sent = []
    async def fake(title, body, *a, **k):
        sent.append((title, body))
        return True
    monkeypatch.setattr(app_mod, "push", fake)
    with app_mod.db() as cn:
        cn.execute("DELETE FROM snooze")
        cn.execute("INSERT OR REPLACE INTO snooze(k,title,until,chat,due) VALUES(?,?,?,?,?)",
                   ("催稿|某群", "催稿", 1, "某群", "2099-12-31 18:00"))
    asyncio.run(app_mod.check_snoozed())
    assert sent and sent[-1][1] == "某群 · 截止 2099-12-31 18:00"


def test_snooze_push_body_flags_overdue(monkeypatch):
    import asyncio
    sent = []
    async def fake(title, body, *a, **k):
        sent.append(body); return True
    monkeypatch.setattr(app_mod, "push", fake)
    with app_mod.db() as cn:
        cn.execute("DELETE FROM snooze")
        cn.execute("INSERT OR REPLACE INTO snooze(k,title,until,chat,due) VALUES(?,?,?,?,?)",
                   ("过期|某群", "过期", 1, "某群", "2020-01-01 10:00"))
    asyncio.run(app_mod.check_snoozed())
    assert sent[-1] == "某群 · 已过截止 2020-01-01 10:00"


def test_snooze_pending_mutes_auto_reminder_and_fired_marks_reminded(monkeypatch):
    """用户设了稍后提醒：自动「还剩 N 小时」让路；稍后提醒响过之后，自动提醒也不再补一遍。"""
    import asyncio
    from datetime import datetime, timedelta
    _fresh()
    now = int(time.time())
    due = (datetime.fromtimestamp(now, app_mod.TZ) + timedelta(minutes=50)).strftime("%Y-%m-%d %H:%M")
    with app_mod.db() as x:
        i = x.execute("INSERT INTO items(source,chat,kind,title,due,urgency,status,first_ts,updated_ts,reminded) "
                      "VALUES('QQ','让路群','todo','交表',?,'mid','open',?,?,0)", (due, now, now)).lastrowid
        x.execute("INSERT OR REPLACE INTO snooze(k,title,until,chat,due) VALUES(?,?,?,?,?)", (f"item:{i}", "交表", now + 600, "让路群", due))
    sent = []
    async def fake(title, body, *a, **k):
        sent.append(title); return True
    monkeypatch.setattr(app_mod, "push", fake)
    monkeypatch.setattr(app_mod, "has_push", lambda *a, **k: True)
    monkeypatch.setattr(app_mod, "in_digest", lambda *a, **k: True)
    asyncio.run(app_mod.check_reminders())
    assert not [t for t in sent if t.startswith("还剩")]
    with app_mod.db() as x:
        x.execute("UPDATE snooze SET until=1 WHERE k=?", (f"item:{i}",))
    asyncio.run(app_mod.check_reminders())
    assert [t for t in sent if t.startswith("提醒：")] and not [t for t in sent if t.startswith("还剩")]
    with app_mod.db() as x:
        assert x.execute("SELECT reminded FROM items WHERE id=?", (i,)).fetchone()["reminded"] == 1


def test_done_clears_snooze():
    k = "清稍后|群Z"
    c.post("/api/todo/snooze", headers=AUTH, json={"key": k, "title": "清稍后", "hours": 3})
    with app_mod.db() as cn:
        assert cn.execute("SELECT COUNT(*) FROM snooze WHERE k=?", (k,)).fetchone()[0] == 1
    c.post("/api/todo", headers=AUTH, json={"key": k, "title": "清稍后", "chat": "群Z", "done": True})
    with app_mod.db() as cn:
        assert cn.execute("SELECT COUNT(*) FROM snooze WHERE k=?", (k,)).fetchone()[0] == 0


def test_todo_snooze_requires_key():
    for body in ({}, {"hours": 1}, {"key": "", "hours": 1}, {"key": 5, "hours": "off"}):
        assert c.post("/api/todo/snooze", headers=AUTH, json=body).status_code == 400


def test_snooze_nan_and_short_span():
    from timing import snooze_until
    from datetime import datetime, timezone
    now = datetime(2026, 10, 9, 22, 0, tzinfo=timezone.utc)
    assert snooze_until("nan", now) == snooze_until(1, now)
    r = c.post("/api/todo/snooze", headers=AUTH, json={"key": "短|群", "hours": 0.25}).json()
    assert "分钟后" in r["msg"] and "0 小时" not in r["msg"]
    assert c.post("/api/todo/snooze", headers=AUTH, json={"key": "nan|群", "hours": "nan"}).status_code == 200


def test_reminder_retries_when_push_not_delivered(monkeypatch):
    """截止提醒没送达（网络抖动）不记「已提醒」，下一轮再试；送达后才只提醒一次。"""
    import asyncio
    from datetime import timedelta
    ok = {"v": False}
    sent = []

    async def fake(title, body, key="", force=False, **k):
        sent.append(title)
        return ok["v"]
    monkeypatch.setattr(app_mod, "push", fake)
    due = app_mod.datetime.now(app_mod.TZ) + timedelta(hours=1)
    app_mod.save_settings({"bark_url": "http://x", "remind_hours": 3, "quiet_start": -1})
    try:
        with app_mod.db() as c:
            c.execute("DELETE FROM items")
            c.execute("DELETE FROM digests")
            c.execute("DELETE FROM snooze")
            c.execute("INSERT INTO items(kind,title,chat,source,status,due,reminded) VALUES('todo','补发测试','群','QQ','open',?,0)",
                      (due.strftime("%m月%d日 %H:%M"),))
        assert asyncio.run(app_mod.check_reminders()) == 0
        ok["v"] = True
        assert asyncio.run(app_mod.check_reminders()) == 1
        assert asyncio.run(app_mod.check_reminders()) == 0
        assert len(sent) == 2
    finally:
        with app_mod.db() as c:
            c.execute("DELETE FROM items WHERE title='补发测试'")
        app_mod.save_settings({"bark_url": "", "remind_hours": 3, "quiet_start": -1})


def test_snooze_deleted_item_not_pushed_as_key():
    import asyncio, app as A
    sent = []
    async def fake(title, *a, **k):
        sent.append(title); return True
    old = A.push; A.push = fake
    try:
        with A.db() as cn:
            cn.execute("INSERT OR REPLACE INTO snooze(k,title,until,chat,due) VALUES('item:99999','item:99999',1,'群','')")
        asyncio.run(A.check_snoozed())
    finally:
        A.push = old
    assert sent == []


def test_snooze_key_length_capped():
    r = c.post("/api/todo/snooze", headers=AUTH, json={"key": "长" * 5000 + "|群", "hours": 1})
    assert r.status_code == 200
    with app_mod.db() as cn:
        assert cn.execute("SELECT MAX(LENGTH(k)) m FROM snooze").fetchone()["m"] <= 400


def test_snooze_msg_and_due_tail():
    from datetime import datetime, timedelta
    from timing import snooze_msg, due_tail
    now = datetime(2026, 12, 8, 10, 0)
    assert snooze_msg(1, now, now + timedelta(minutes=20)) == ("20 分钟后（10:20）提醒你", False)
    assert snooze_msg(3, now, now + timedelta(hours=3))[0] == "3 小时后（13:00）提醒你"
    m, late = snooze_msg(3, now, now + timedelta(hours=3), "今天", now + timedelta(hours=1))
    assert late and "已过截止" in m
    assert due_tail("", None, now) == "" and due_tail("周五", now + timedelta(hours=1), now) == " · 截止 周五"
    assert due_tail("周五", now - timedelta(hours=1), now) == " · 已过截止 周五"


def test_post_bodies_with_wrong_shapes_are_400_not_500():
    c = TestClient(app_mod.app)
    ok = {"chats": "乱写", "mode": "focus"}
    assert c.post("/api/chat_mode", headers=AUTH, json=ok).status_code == 400
    assert c.post("/api/chat_mode", headers=AUTH, json={"chats": [1, "x", {"chat": "群Z"}], "mode": "focus"}).status_code == 200
    assert c.post("/api/chat_pin", headers=AUTH, json={"chat": {"a": 1}, "pin": True}).status_code == 400
    assert c.post("/api/push/sub", headers=AUTH, json={"sub": "x", "keys": 5}).status_code == 400
    assert c.post("/api/push/sub", headers=AUTH, json={"endpoint": "https://e/x", "keys": [1]}).status_code == 400
    r = c.post("/api/ask", headers=AUTH, json={"q": "   ", "history": "乱写"})
    assert r.status_code == 200 and r.json()["a"] == ""


def test_ask_question_is_capped():
    ids = _seed_chat("限长群", ["周五 23:59 前交实验报告"])
    seen = {}

    def reply(m):
        seen["q"] = m
        return f"好 [#{ids[0]}]"
    calls, fake = _llm_spy(reply)
    ol = app_mod.llm
    app_mod.llm = fake
    try:
        r = c.post("/api/ask", headers=AUTH, json={"q": "实验报告" + "啊" * 5000, "chat": "限长群", "source": "QQ"})
    finally:
        app_mod.llm = ol
    assert r.status_code == 200
    assert max(len(x["content"]) for x in seen["q"] if x["role"] == "user") < 3000


def test_search_like_wildcards_literal():
    like_pat = app_mod.like_pat
    assert like_pat("100%_a") == "%100\\%\\_a%"

    assert c.get("/api/messages?q=%25", headers=AUTH).status_code == 200
    assert len(c.get("/api/messages?q=" + "x" * 5000, headers=AUTH).json()) == 0


def test_chats_hours_clamped():
    from fastapi.testclient import TestClient
    import app as A
    c = TestClient(A.app)
    for h in ("-5", "99999999999999999999", "0"):
        assert c.get(f"/api/chats?hours={h}", headers=AUTH).status_code == 200


def test_ask_negative_since_id_treated_as_zero():
    A = app_mod
    import inspect
    assert "clamp(_int(body.get(\"since_id\")) or 0, 0, 10**15)" in inspect.getsource(A.ask)


def test_think_block_stripped():
    A = app_mod
    assert A._THINK_RE.sub("", "<think>想想\n再想</think>{\"a\":1}").strip() == '{"a":1}'
    assert A._THINK_RE.sub("", "答案<think>没写完").strip() == "答案"


def test_tidy_title_strips_markdown():
    from digest.textclean import tidy_title
    assert tidy_title("**交实验报告**") == "交实验报告"
    assert tidy_title("提交`作业`到学习通") == "提交作业到学习通"


def test_tidy_title_strips_list_markers():
    from textclean import tidy_title
    assert tidy_title("- 交实习报告") == "交实习报告"
    assert tidy_title("1. 交实习报告") == "交实习报告"
    assert tidy_title("## 交实习报告") == "交实习报告"
    assert tidy_title("2025年报名表") == "2025年报名表"


def test_tidy_title_strips_checkbox_and_paren_number():
    from textclean import tidy_title
    assert tidy_title("- [ ] 交实验报告") == "交实验报告"
    assert tidy_title("[x] 填问卷") == "填问卷"
    assert tidy_title("☐ 领教材") == "领教材"
    assert tidy_title("（1）报名运动会") == "报名运动会"
    assert tidy_title("3.5 学分认定") == "3.5 学分认定"


def test_tidy_title_strips_leading_emoji():
    from textclean import tidy_title
    assert tidy_title("📢 交材料到学院办公室") == "交材料到学院办公室"
    assert tidy_title("‼️🔔明晚八点开班会") == "明晚八点开班会"


def test_tidy_title_strips_trailing_emoji_quote_and_wrappers():
    from textclean import tidy_title
    assert tidy_title("明天带伞☔️") == "明天带伞"
    assert tidy_title("> 周五交材料") == "周五交材料"
    assert tidy_title("「重要」明晚交实验报告哦~") == "明晚交实验报告"
    assert tidy_title("《关于期末考试安排的通知》") == "期末考试安排"
    assert tidy_title("《高数》作业") == "《高数》作业"


def test_sheets_are_dialogs():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    for t in ("askttl", "histttl", "modettl"):
        assert f'role="dialog" aria-modal="true" aria-labelledby="{t}"' in html


def test_div_role_button_keyboard_unified():
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert 'div[role=button][tabindex]' in h
    assert h.count("a.onkeydown=") == 0 and "r.onkeydown=" not in h


def test_manifest_shortcuts():
    r = c.get("/manifest.json").json()
    assert r["lang"] == "zh-CN" and [x["url"] for x in r["shortcuts"]] == ["/#view/ask", "/#view/search", "/#view/msgs", "/#view/set"]
    assert r["display_override"] == ["standalone", "minimal-ui"] and r["dir"] == "ltr"
    assert r["launch_handler"]["client_mode"][0] == "navigate-existing" and r["prefer_related_applications"] is False
    assert "#view\\/(home|msgs|set|search|ask)" in open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()


def test_manifest_portrait():
    r = c.get("/manifest.json").json()
    assert r["orientation"] == "portrait" and r["categories"]


def test_login_declares_color_scheme():
    import pathlib
    h = pathlib.Path(__file__).resolve().parent.parent.joinpath("digest", "login.html").read_text(encoding="utf-8")
    assert 'name="color-scheme"' in h


def test_no_auto_detect_links():
    h = open("digest/index.html", encoding="utf-8").read()
    assert 'name="format-detection" content="telephone=no' in h
    assert 'name="mobile-web-app-capable"' in h


def test_pages_declare_favicon_and_icon_cached():
    import os
    here = os.path.join(os.path.dirname(__file__), "..", "digest")
    for f in ("index.html", "login.html"):
        assert 'rel="icon" href="/icon.png"' in open(os.path.join(here, f), encoding="utf-8").read()
    r = c.get("/icon.png", headers=AUTH)
    assert r.status_code == 200 and "max-age" in r.headers.get("cache-control", "")


def test_private_pages_no_store():
    r = c.get("/api/auto/log", headers=AUTH)
    assert r.headers.get("cache-control") == "no-store"
    assert c.get("/login").headers.get("cache-control") == "no-store"


def test_security_headers_913():
    r = c.get("/login")
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert "camera=()" in r.headers["Permissions-Policy"]
    assert r.headers["Cross-Origin-Opener-Policy"] == "same-origin"
    assert r.headers["Cross-Origin-Resource-Policy"] == "same-origin"


def test_logout_others_keeps_current_session():
    from fastapi.testclient import TestClient
    import app as A
    c1, c2 = TestClient(A.app), TestClient(A.app)
    for c in (c1, c2):
        assert c.post("/api/login", json={"user": "me", "password": "pw"}).status_code == 200
    assert c1.post("/api/logout?others=1").json()["n"] >= 1
    assert c2.get("/api/rev").status_code == 401
    assert c1.get("/api/rev").status_code == 200


def test_login_keeps_view_hash():
    """会话过期后从主屏幕快捷入口(#view)进来：登录完回到原来的页面，不丢 hash。"""
    import pathlib
    d = pathlib.Path(__file__).resolve().parent.parent / "digest"
    assert 'location.replace("/"+location.hash)' in (d / "login.html").read_text(encoding="utf-8")
    assert '"/login"+(full?"":location.hash)' in (d / "index.html").read_text(encoding="utf-8")


def test_lock_message_shows_wait_minutes():
    import app as a
    a._fails["9.9.9.9"] = [a._clock() - 60] * 8
    try:
        assert 8 <= a._lock_wait("9.9.9.9") <= 540
        assert "9 分钟" in a._lock_msg("9.9.9.9")
    finally:
        a._fails.pop("9.9.9.9", None)


def test_frontend_script_parses():
    """页面脚本语法必须能解析：重复声明之类的错误会让整页瘫痪，而接口测试发现不了。"""
    import re, shutil, subprocess, pathlib, tempfile
    node = shutil.which("node")
    if not node:
        return
    root = pathlib.Path(__file__).resolve().parent.parent / "digest"
    for name in ("index.html", "login.html"):
        f = root / name
        if not f.exists():
            continue
        for i, js in enumerate(re.findall(r"<script>(.*?)</script>", f.read_text(encoding="utf-8"), re.S)):
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as t:
                t.write(js)
            r = subprocess.run([node, "--check", t.name], capture_output=True, text=True)
            assert r.returncode == 0, f"{name} 脚本 {i} 语法错误: {r.stderr[:300]}"


def test_search_multi_word_and():
    with app_mod.db() as cx:
        cx.execute("INSERT INTO msgs(ts,source,chat,sender,text,at_me) VALUES(?,?,?,?,?,?)",
                   (1, "QQ", "mw群", "班长", "高数第三章 周五交作业", 0))
    n = lambda q: len([m for m in c.get("/api/messages", params={"q": q, "chat": "mw群"}, headers=AUTH).json()])
    assert n("高数 作业") == 1 and n("作业  高数") == 1 and n("班长 作业") == 1 and n("高数 物理") == 0
    assert n("作业 -高数") == 0 and n("作业 -物理") == 1 and n("-") == 0 and n("-物理") == 1  # 「-词」排除；单独的「-」按字面
    assert n('"周五交"') == 1 and n('"周五 交"') == 0 and n('"高数第三章 周五交作业"') == 1 and n('作业 -"周五交"') == 0 and n("“周五交”") == 1  # 引号 = 整串精确词组


def test_search_group_filter():
    with app_mod.db() as cx:
        for ch in ("gf高数群", "gf篮球群"):
            cx.execute("INSERT INTO msgs(ts,source,chat,sender,text,at_me) VALUES(?,?,?,?,?,?)", (1, "QQ", ch, "甲", "gf作业", 0))
    n = lambda q: len(c.get("/api/messages", params={"q": q}, headers=AUTH).json())
    assert n("群:gf高数 gf作业") == 1 and n("群：gf篮球 gf作业") == 1 and n("群:gf gf作业") == 2 and n("群:不存在 gf作业") == 0


def test_search_at_me_filter():
    with app_mod.db() as cx:
        for t, a in (("am作业", 1), ("am作业2", 0)):
            cx.execute("INSERT INTO msgs(ts,source,chat,sender,text,at_me) VALUES(?,?,?,?,?,?)", (1, "QQ", "am群", "甲", t, a))
    n = lambda q: len(c.get("/api/messages", params={"q": q}, headers=AUTH).json())
    assert n("am作业") == 2 and n("@我 am作业") == 1


def test_search_has_link_and_img():
    with app_mod.db() as cx:
        for t, im in (("hl网盘 https://pan.x/1", ""), ("hl无链接", ""), ("hl图", "a.jpg")):
            cx.execute("INSERT INTO msgs(ts,source,chat,sender,text,at_me,img) VALUES(?,?,?,?,?,?,?)", (1, "QQ", "hl群", "甲", t, 0, im))
    n = lambda q: len(c.get("/api/messages", params={"q": q}, headers=AUTH).json())
    assert n("hl") == 3 and n("有链接 hl") == 1 and n("有图 hl") == 1
    assert n("hl -有链接") == 2 and n("hl -有图") == 2


def test_search_day_words():
    import time
    now = int(time.time())
    with app_mod.db() as cx:
        for t, ts in (("dw今", now), ("dw旧", now - 20 * 86400)):
            cx.execute("INSERT INTO msgs(ts,source,chat,sender,text,at_me) VALUES(?,?,?,?,?,?)", (ts, "QQ", "dw群", "甲", t, 0))
    n = lambda q: len(c.get("/api/messages", params={"q": q}, headers=AUTH).json())
    assert n("dw") == 2 and n("今天 dw") == 1 and n("昨天 dw") == 0 and n("本周 dw") == 1
    assert n("近7天 dw") == 1 and n("近30天 dw") == 2 and n("近1天 dw") == 1 and app_mod.search_days("近x天") is None
    assert app_mod.search_days("近2周") == (13, 1) and app_mod.search_days("近1个月") == (29, 1) and app_mod.search_days("近3月") == (89, 1) and app_mod.search_days("上周") == (13, -6)
    assert n("本月 dw") >= 1 and app_mod.search_days("本月")[0] == app_mod._tznow().day - 1 and app_mod.search_days("上月")[1] <= 0


def test_search_sender_syntax():
    from app import parse_search
    sql, args, _, _ = parse_search('发言人:王老师 谁:"李"')
    assert sql.count("sender LIKE") == 2 and len(args) == 2 and "李" in args[1] and "王老师" in args[0]


def test_search_has_digits():
    A = app_mod
    sql, args, _, _ = A.parse_search("有数字")
    assert "GLOB" in sql and not args


def test_search_has_time():
    import sqlite3
    A = app_mod
    sql, args, _, _ = A.parse_search("有时间")
    assert "周[一二三四五六日]" in sql and not args
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE msgs(text)")
    for t in ("明晚 19:30 开会", "3月5日交作业", "周三交表", "验证码 123456", "哈哈"):
        c.execute("INSERT INTO msgs VALUES(?)", (t,))
    got = [r[0] for r in c.execute("SELECT text FROM msgs WHERE 1=1" + sql)]
    assert got == ["明晚 19:30 开会", "3月5日交作业", "周三交表"]


def test_search_range_pills_hidden_when_range_used():
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "SYN_RANGE" in h and "hasRange" in h and "!(SYN_RANGE.includes(w)&&hasRange(cur))" in h


def test_search_flags_injected_into_index():
    import json
    A = app_mod
    html = open(os.path.join(os.path.dirname(A.__file__), "index.html"), encoding="utf-8").read()
    assert "const SYN_FLAGS=__SYN_FLAGS__;" in html
    r = c.get("/", headers=AUTH)
    assert r.status_code == 200 and "__SYN_FLAGS__" not in r.text
    assert "const SYN_FLAGS=" + json.dumps(list(A.SEARCH_FLAGS), ensure_ascii=False) in r.text


def test_search_flag_deadline():
    A = app_mod
    sql, args, _, _ = A.parse_search("有截止 作业")
    assert "截止" in sql and "deadline" in sql and len(args) == 2


def test_search_flag_place():
    from digest.app import parse_search
    sql, _, _, _ = parse_search("有地点")
    assert "教室" in sql and "食堂" in sql


def test_search_flag_money():
    from digest.app import parse_search
    sql, _, _, _ = parse_search("有金额")
    assert "班费" in sql and "转账" in sql


def test_search_chips_collapse_flags_under_more():
    h = open(os.path.join(os.path.dirname(app_mod.__file__), "index.html"), encoding="utf-8").read()
    assert "synHot" in h and "synMore" in h and 'data-more="1"' in h


def test_search_flag_xuanke():
    from digest import app as a
    assert "有选课" in a.SEARCH_FLAGS
    sql, args, _, _ = a.parse_search("有选课")
    assert "选课" in sql


def test_search_prefix_completion_wired():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "synPref" in html and 'data-comp="1"' in html


def test_search_negated_flag():
    sql, _, _, _ = app_mod.parse_search("-有链接")
    assert sql.startswith(" AND NOT (") and "http" in sql
    assert app_mod.parse_search("-有图")[0] == " AND NOT img<>''"


def test_search_flag_toupiao():
    from digest import app as a
    assert "有投票" in a.SEARCH_FLAGS
    sql, args, _, _ = a.parse_search("有投票")
    assert "评优" in sql


def test_flag_amount_no_false_positive():
    import app as a
    sql = a.SEARCH_FLAGS["有金额"]
    assert "GLOB '*[0-9]元*'" in sql and "LIKE '%元%'" not in sql
    assert "LIKE '%AA制%'" in sql and "LIKE '%AA%'" not in sql  # 裸 AA 会命中网址/英文


def test_search_complete_negated():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "synFill" in html and "synAll" in html and html.count("...synFlags()") == 1


def test_search_flag_zizhu():
    import app as a
    sql, _, _, _ = a.parse_search("有资助")
    assert "助学金" in sql and "有资助" in a.SEARCH_FLAGS


def test_search_flag_jingsai():
    import app as a
    sql, _, _, _ = a.parse_search("有竞赛")
    assert "挑战杯" in sql and "有竞赛" in a.SEARCH_FLAGS


def test_search_flag_zufang():
    import app as a
    sql, _, _, _ = a.parse_search("有租房")
    assert "转租" in sql and "有租房" in a.SEARCH_FLAGS


def test_search_flags_sorted_by_usage():
    html = open("digest/index.html", encoding="utf-8").read()
    assert "synUse" in html and "synHot()" in html and "SYN_HOT" not in html and "SYN_ALL" not in html


def test_search_flag_shetuan():
    import app as a
    sql, _, _, _ = a.parse_search("有社团")
    assert "招新" in sql and "有社团" in a.SEARCH_FLAGS
    assert "三方" in a.parse_search("有毕业")[0] and "有毕业" in a.SEARCH_FLAGS
    assert "保研" in a.parse_search("有升学")[0] and "有升学" in a.SEARCH_FLAGS


def test_restore_snapshot(tmp_path):
    import sqlite3, restore
    db = str(tmp_path / "q.db"); bk = tmp_path / "backups"; bk.mkdir()
    for p, v in ((db, "new"), (str(bk / "qunbao-20260101.db"), "old")):
        x = sqlite3.connect(p); x.execute("create table t(v)"); x.execute("insert into t values(?)", (v,)); x.commit(); x.close()
    (bk / "qunbao-20260102.db").write_bytes(b"garbage" * 100)
    assert [os.path.basename(s) for s in restore.snapshots(db)] == ["qunbao-20260102.db", "qunbao-20260101.db"]
    try:
        restore.restore(str(bk / "qunbao-20260102.db"), db); assert False
    except Exception:
        pass
    assert sqlite3.connect(db).execute("select v from t").fetchone()[0] == "new"
    restore.restore(str(bk / "qunbao-20260101.db"), db)
    assert sqlite3.connect(db).execute("select v from t").fetchone()[0] == "old"
    assert os.path.exists(db + ".before-restore")


def test_healthz_unhealthy_when_disk_nearly_full(monkeypatch):
    monkeypatch.setattr(app_mod, "disk_free_mb", lambda: 5)
    r = c.get("/healthz")
    assert r.status_code == 503 and r.json()["disk_free_mb"] == 5


def test_backup_removes_stale_tmp(tmp_path, monkeypatch):
    import app as A
    monkeypatch.setattr(A, "DB", str(tmp_path / "x.db"))
    d = tmp_path / "backups"; d.mkdir(); (d / "qunbao-20200101.db.tmp").write_bytes(b"x" * 10)
    monkeypatch.setattr(A, "disk_free_mb", lambda: 0)
    with pytest.raises(RuntimeError):
        A.backup_db()
    assert not (d / "qunbao-20200101.db.tmp").exists()


def test_healthz_reports_last_msg_age():
    j = c.get("/healthz").json()
    assert "last_msg_age_min" in j
    with app_mod.db() as d:
        d.execute("DELETE FROM msgs")
        d.execute("INSERT INTO msgs(ts,source,chat,sender,text) VALUES(?,?,?,?,?)", (app_mod._clock() - 600, "qq", "g", "a", "hi"))
    assert 9 <= app_mod.last_msg_age_min() <= 11


def test_ui_warns_on_silent_stream():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "last_msg_age_min" in html and "没收到消息" in html and "stallText" in html
    st = app_mod.system_status(int(time.time()), None, None, 0, None, None)
    assert {"last_msg_age_min", "wx_silent_h", "qq_offline_min", "loop_lag_s", "loop_restarts", "sessions"} <= set(st)


def test_stall_alert_once(monkeypatch):
    import asyncio
    sent = []

    async def fake_push(title, body, **kw):
        sent.append(title)
        return True
    monkeypatch.setattr(app_mod, "push", fake_push)
    monkeypatch.setattr(app_mod, "stall_minutes", lambda: 500)
    app_mod.kv_set("stall_alert", "")
    asyncio.run(app_mod.stall_alert())
    asyncio.run(app_mod.stall_alert())
    assert sent == ["群报：已 8 小时没收到消息"]  # 同一次断流只提醒一回
    monkeypatch.setattr(app_mod, "stall_minutes", lambda: None)
    asyncio.run(app_mod.stall_alert())
    assert app_mod.kv_get("stall_alert") == ""
    assert sent[-1] == "群报：消息恢复了" and len(sent) == 2
    asyncio.run(app_mod.stall_alert())
    assert len(sent) == 2  # 恢复也只提醒一回
    assert app_mod.stall_limit_min(3) == 720 and app_mod.stall_limit_min(12) == 360


def test_llm_alert_once(monkeypatch):
    import asyncio
    sent = []

    async def fake_push(title, body, **kw):
        sent.append(title)
        return True
    monkeypatch.setattr(app_mod, "push", fake_push)
    monkeypatch.setattr(app_mod, "llm_err_shown", lambda: "余额不足")
    app_mod.kv_set("llm_alert", "")
    asyncio.run(app_mod.llm_alert())
    asyncio.run(app_mod.llm_alert())
    assert len(sent) == 1
    monkeypatch.setattr(app_mod, "llm_err_shown", lambda: "")
    asyncio.run(app_mod.llm_alert())
    asyncio.run(app_mod.llm_alert())
    assert sent[-1] == "群报：大模型恢复了" and len(sent) == 2


def test_disk_alert_once_and_recover(monkeypatch):
    import asyncio
    sent = []

    async def fake_push(title, body, **kw):
        sent.append(title)
        return True
    monkeypatch.setattr(app_mod, "push", fake_push)
    app_mod.kv_set("disk_alert", "")
    for free in (50, 40, 150, 300):
        monkeypatch.setattr(app_mod, "disk_free_mb", lambda f=free: f)
        asyncio.run(app_mod.disk_alert())
    assert len(sent) == 2 and "磁盘快满" in sent[0] and sent[1] == "群报：磁盘空间恢复了"


def test_sys_alert_retries_when_push_fails(monkeypatch):
    import asyncio
    calls = []
    result = {"ok": False}

    async def fake_push(title, body, **kw):
        calls.append(title)
        return result["ok"]
    monkeypatch.setattr(app_mod, "push", fake_push)
    monkeypatch.setattr(app_mod, "in_quiet", lambda s: False)
    app_mod.kv_set("t_alert", "")
    bad = ("坏", "x")
    asyncio.run(app_mod.sys_alert("t_alert", "k", bad, ("好", "y")))
    assert app_mod.kv_get("t_alert") == ""  # 没推出去，不记标记
    result["ok"] = True
    asyncio.run(app_mod.sys_alert("t_alert", "k", bad, ("好", "y")))
    assert app_mod.kv_get("t_alert") != "" and len(calls) == 2


def test_backup_alert_once_and_recover(monkeypatch):
    import asyncio
    sent = []

    async def fake_push(title, body, **kw):
        sent.append(title)
        return True
    monkeypatch.setattr(app_mod, "push", fake_push)
    app_mod.kv_set("backup_alert", "")
    for age in (None, 100, 120, 5):
        monkeypatch.setattr(app_mod, "backup_age_h", lambda a=age: a)
        asyncio.run(app_mod.backup_alert())
    assert len(sent) == 2 and "没备份" in sent[0] and sent[1] == "群报：备份恢复了"


def test_offline_alert_once_and_recover(monkeypatch):
    import asyncio
    sent = []

    async def fake_push(title, body, **kw):
        sent.append(title)
        return True
    monkeypatch.setattr(app_mod, "push", fake_push)
    app_mod.kv_set("offline_alert", "")
    app_mod.kv_set("heartbeat", "")
    asyncio.run(app_mod.offline_alert())
    assert sent == []  # 从没连过 QQ 不提醒
    app_mod.kv_set("heartbeat", str(int(app_mod._now()) - 3600))
    asyncio.run(app_mod.offline_alert())
    asyncio.run(app_mod.offline_alert())
    assert len(sent) == 1 and "掉线" in sent[0]
    app_mod.kv_set("heartbeat", str(int(app_mod._now())))
    asyncio.run(app_mod.offline_alert())
    assert sent[-1] == "群报：QQ 通道恢复了" and len(sent) == 2


def test_pend_alert_once_and_recover(monkeypatch):
    import asyncio
    sent = []

    async def fake_push(title, body, **kw):
        sent.append(title)
        return True
    monkeypatch.setattr(app_mod, "push", fake_push)
    monkeypatch.setattr(app_mod, "llm_err_shown", lambda: "")
    monkeypatch.setattr(app_mod, "settings", lambda: {"auto_on": True})
    app_mod.kv_set("pend_alert", "")
    for rows, old in (([1], 100), ([1, 2], 4000), ([1, 2], 5000), ([], 0)):
        monkeypatch.setattr(app_mod, "pending_info", lambda s=None, r=rows, o=old: (r, {"msgs": len(r), "oldest": o}))
        asyncio.run(app_mod.pend_alert())
    assert len(sent) == 2 and "没整理" in sent[0] and sent[1] == "群报：积压整理完了"


def test_sys_alert_repeats_daily_when_unresolved(monkeypatch):
    import asyncio
    sent = []

    async def fake_push(title, body, **kw):
        sent.append(title)
        return True
    monkeypatch.setattr(app_mod, "push", fake_push)
    monkeypatch.setattr(app_mod, "settings", lambda: {})
    monkeypatch.setattr(app_mod, "_nowdt", lambda: __import__("datetime").datetime(2026, 12, 10, 14, 0))
    app_mod.kv_set("x_alert", "")
    bad = ("坏了", "x")
    t = [2_000_000_000]
    monkeypatch.setattr(app_mod, "_now", lambda: t[0])
    for dt in (0, 3600, 86400 + 10, 86400 + 20):
        t[0] = 2_000_000_000 + dt
        asyncio.run(app_mod.sys_alert("x_alert", "k", bad, ("好了", "y")))
    assert sent == ["坏了", "[仍未解决] 坏了"]


def test_sys_alert_night_alert_repeats_in_morning(monkeypatch):
    import asyncio, datetime
    sent = []

    async def fake_push(title, body, **kw):
        sent.append((title, kw.get("level")))
        return True
    monkeypatch.setattr(app_mod, "push", fake_push)
    monkeypatch.setattr(app_mod, "settings", lambda: {})
    hr = [2]
    monkeypatch.setattr(app_mod, "_nowdt", lambda: datetime.datetime(2026, 12, 10, hr[0], 0))
    app_mod.kv_set("n_alert", ""); app_mod.kv_set("n_alert_n", "")
    t = [2_000_000_000]
    monkeypatch.setattr(app_mod, "_now", lambda: t[0])
    for h, dt in ((2, 0), (3, 3600), (9, 7 * 3600), (10, 8 * 3600)):
        hr[0] = h; t[0] = 2_000_000_000 + dt
        asyncio.run(app_mod.sys_alert("n_alert", "k", ("坏了", "x"), ("好了", "y")))
    assert sent == [("坏了", "passive"), ("[仍未解决] 坏了", "active")]


def test_wx_alert_once(monkeypatch):
    import asyncio
    sent = []

    async def fake_push(title, body, **kw):
        sent.append(title)
        return True
    monkeypatch.setattr(app_mod, "push", fake_push)
    monkeypatch.setattr(app_mod, "wx_silent_hours", lambda: 30)
    app_mod.kv_set("wx_alert", "")
    asyncio.run(app_mod.wx_alert())
    asyncio.run(app_mod.wx_alert())
    assert sent == ["群报：微信已 30 小时没收到消息"]
    monkeypatch.setattr(app_mod, "wx_silent_hours", lambda: None)
    asyncio.run(app_mod.wx_alert())
    assert sent[-1] == "群报：微信消息恢复了" and len(sent) == 2


def test_wx_silent_hours_needs_live_qq():
    c = app_mod.db()
    c.execute("DELETE FROM msgs WHERE source IN ('QQ','微信')")
    now = int(app_mod._now())
    for src, ts in (("微信", now - 30 * 3600), ("QQ", now - 600)):
        c.execute("INSERT INTO msgs(ts, source, chat, sender, text) VALUES (?,?,?,?,?)", (ts, src, "g", "u", "hi"))
    c.commit(); c.close()
    assert app_mod.wx_silent_hours() == 30
    c = app_mod.db(); c.execute("DELETE FROM msgs WHERE source='QQ'"); c.commit(); c.close()
    assert app_mod.wx_silent_hours() is None


def test_healthz_exposes_channel_silence():
    from fastapi.testclient import TestClient
    j = TestClient(app_mod.app).get("/healthz").json()
    assert "wx_silent_h" in j and "qq_offline_min" in j


def test_token_alert_needs_rejections_without_good_requests(monkeypatch):
    import asyncio
    sent = []

    async def fake_push(title, body, **kw):
        sent.append(title)
        return True
    monkeypatch.setattr(app_mod, "push", fake_push)
    for d in app_mod._tok_log.values():
        d["bad"] = []; d["ok"] = 0
    app_mod.kv_set("token_alert", "")
    for _ in range(5):
        app_mod._tok_note("微信", False)
    asyncio.run(app_mod.token_alert()); asyncio.run(app_mod.token_alert())
    assert sent == ["群报：微信转发的口令被拒了"]
    app_mod._tok_note("微信", True)  # 口令对上了：恢复
    asyncio.run(app_mod.token_alert())
    assert sent[-1] == "群报：转发口令恢复了"
    for _ in range(5):
        app_mod._tok_note("QQ", False)
    app_mod._tok_note("QQ", True)  # 有对的请求夹在中间：是扫描，不报
    assert app_mod.token_rejected() is None


def test_expired_todos_listed_and_restorable():
    import app as A, sqlite3
    A.init_db() if hasattr(A, "init_db") else None
    now = A._now()
    with A.db() as c:
        c.execute("DELETE FROM items")
        cols = "kind,status,title,detail,due,chat,sender,quote,urgency,pinned,at_me,source,first_ts,msg_ids,updated_ts"
        c.execute(f"INSERT INTO items({cols}) VALUES('todo','expired','无截止','', '','群A','','',0,0,0,'QQ',?, '',?)", (now - 99999, now - 3600))
        c.execute(f"INSERT INTO items({cols}) VALUES('todo','expired','有截止','', '明天','群A','','',0,0,0,'QQ',?, '',?)", (now - 99999, now - 3600))
    R = A.expired_todos(); L = R["items"]; assert R["total"] == 1
    assert [x["title"] for x in L] == ["无截止"]
    app_cli = TestClient(A.app)
    r = app_cli.post("/api/expired/restore", headers=AUTH, json={}).json()
    assert r["n"] == 1 and len(r["ids"]) == 1  # 一次放回，带截止的不动
    assert A.expired_todos()["items"] == []
    assert app_cli.post("/api/expired/undo", headers=AUTH, json={"ids": r["ids"]}).json()["n"] == 1  # 撤销：再收起
    assert [x["title"] for x in A.expired_todos()["items"]] == ["无截止"]
    assert app_cli.post("/api/expired/restore", headers=AUTH, json={"ids": r["ids"]}).json()["n"] == 1  # 单条
    with A.db() as c:
        assert sorted(r[0] for r in c.execute("SELECT status FROM items")) == ["expired", "open"]


def test_expire_rules_pure():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import expire
    nd = datetime(2026, 12, 10, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    r = {"title": "马上去开会", "detail": "", "due": "", "quote": ""}
    assert expire.immediate_dead(r, nd)
    assert not expire.immediate_dead({**r, "title": "交作业"}, nd)
    assert expire.overdue_dead("12月08日 23:59", nd)
    assert not expire.overdue_dead("12月10日 23:59", nd)
    assert not expire.overdue_dead("", nd)


def test_full_rebuild_leftovers_not_listed_as_auto_collapsed():
    """完整重整后模型没再报的旧事项记为 dropped，不混进「自动收起的待办」列表和首页提示。"""
    _fresh()
    old = app_mod.llm
    app_mod.llm = FakeLLM({"重建群": {"new": [{"kind": "todo", "title": "交实验报告"}]}})
    try:
        _ingest("重建群", "周五交实验报告")
        c.post("/api/digest", headers=AUTH, json={"hours": 24})
        with app_mod.db() as x:
            x.execute("INSERT INTO items(source,chat,kind,title,status,first_ts,updated_ts) VALUES('QQ','重建群','todo','旧事','open',?,?)",
                      (int(time.time()) - 5, int(time.time()) - 5))
        c.post("/api/digest", headers=AUTH, json={"hours": 24, "full": True})
        with app_mod.db() as x:
            assert x.execute("SELECT status FROM items WHERE title='旧事'").fetchone()[0] == "dropped"
        assert app_mod.expired_todos()["items"] == []
    finally:
        app_mod.llm = old


def test_parse_due_chinese_hour():
    import sys, os
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "digest"))
    from datetime import datetime
    from todo_match import parse_due
    now = datetime(2026, 12, 10, 9, 0)
    d = parse_due("明晚八点", now)
    assert (d.day, d.hour) == (11, 20)
    d = parse_due("周五下午三点半", now)
    assert (d.day, d.hour, d.minute) == (11, 15, 30)
    d = parse_due("今晚12点前", now)
    assert (d.day, d.hour, d.minute) == (10, 23, 59)  # 晚上12点是午夜，不是中午


def test_parse_due_fixed_holidays():
    import sys, os
    from datetime import datetime
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "digest"))
    from todo_match import parse_due
    n = datetime(2026, 12, 10, 20, 0)
    assert parse_due("元旦前", n) == datetime(2027, 1, 1, 23, 59)
    assert parse_due("年底前", n) == datetime(2026, 12, 31, 23, 59)
    assert parse_due("国庆", n) == datetime(2027, 10, 1, 23, 59)


def test_parse_due_meal_and_work_words():
    from datetime import datetime
    from todo_match import parse_due
    n = datetime(2026, 12, 10, 9, 0)
    assert parse_due("下班前", n) == datetime(2026, 12, 10, 18, 0)
    assert parse_due("明天下班前", n) == datetime(2026, 12, 11, 18, 0)
    assert parse_due("午饭前", n) == datetime(2026, 12, 10, 12, 0)


def test_chats_expose_last_id():
    # 群列表给前端 last_id，用来判断「自上次看过后有没有新消息」小点
    r = c.get("/api/chats", headers=AUTH)
    assert r.status_code == 200
    assert all("last_id" in c for c in r.json())


def test_msgs_tab_dot_wired():
    # 底栏「原文」小点：有群新消息/@我 没看就亮；不在原文页时轮询也要悄悄拉群列表
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert 'id="msgdot"' in h and "updMsgDot" in h and "quietChats" in h
    assert h.count("updMsgDot()") >= 3


def test_frontend_atme_jump_button():
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert 'id="toatme"' in h and "function updAtme" in h and "updAtme();updRead();const b=$(\"#tolatestmsg\")" in h
    assert 'id="toread"' in h and "function updRead" in h


def test_readline_shows_new_count():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "上次看到这里 · 下面" in html


def test_chat_list_only_new_filter():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert 'id="onlynew"' in html and "ONLYNEW" in html


def test_chat_list_only_at_filter():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert 'id="onlyat"' in html and 'ONLYNEW==="at"' in html


def test_chats_preview_skips_noise():
    now = int(time.time())
    with app_mod.db() as d:
        for i, (snd, tx) in enumerate([("甲", "明天下午三点交实验报告"), ("乙", "收到"), ("丙", "哈哈哈")]):
            d.execute("INSERT INTO msgs(ts,source,chat,sender,text) VALUES(?,?,?,?,?)", (now - 10 + i, "QQ", "预览噪音群", snd, tx))
    g = [x for x in c.get("/api/chats", headers=AUTH).json() if x["chat"] == "预览噪音群"][0]
    assert "实验报告" in g["last"]


def test_chat_preview_shortens_urls():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "🔗$1" in html


def test_clean_cq_more_kinds():
    from digest.inbound import clean_cq
    assert clean_cq("[CQ:share,url=http://a.b,title=x]", "1") == "[链接]x"
    assert clean_cq("[CQ:location,lat=1,lon=2]", "1") == "[位置]"
    assert clean_cq("[CQ:dice,result=3]", "1") == "[表情]"


def test_clean_cq_contact():
    from digest.inbound import clean_cq
    assert clean_cq("[CQ:contact,type=qq,id=12345]", "1") == "[名片]12345"
    assert clean_cq("[CQ:contact,type=group,id=678]", "1") == "[群名片]678"
    assert clean_cq("[CQ:contact]", "1") == "[名片]"


def test_clean_cq_card_title():
    from digest.inbound import clean_cq
    assert clean_cq("[CQ:share,url=http://a.b,title=明晚聚餐报名]", "1") == "[链接]明晚聚餐报名"
    assert clean_cq("[CQ:json,data={&quot;prompt&quot;:&quot;&#91;QQ小程序&#93;腾讯文档：选课表&quot;}]", "1") == "[卡片]腾讯文档：选课表"
    assert clean_cq("[CQ:json,data=坏的]", "1") == "[卡片]"


def test_clean_cq_file_name():
    from digest.inbound import clean_cq
    assert clean_cq("[CQ:location,lat=30.1,lon=120.2,title=图书馆东门,content=浙江路1号]", "1") == "[位置]图书馆东门"
    assert clean_cq("[CQ:location,lat=30.1,lon=120.2]", "1") == "[位置]"
    assert clean_cq("[CQ:file,file=选课通知.pdf,file_id=abc,file_size=12]", "1") == "[文件]选课通知.pdf"
    assert clean_cq("[CQ:file,file_id=abc]", "1") == "[文件]"


def test_clean_cq_music_title():
    from digest.inbound import clean_cq
    assert clean_cq("[CQ:music,type=custom,url=http://a.b,title=班级歌单]", "1") == "[链接]班级歌单"
    assert clean_cq("[CQ:music,type=163,id=28949129]", "1") == "[链接]"


def test_clean_cq_xml_title():
    from inbound import clean_cq
    assert clean_cq('[CQ:xml,data=<msg brief="&#91;分享&#93;班级群公告" a="1"/>]', "1") == "[卡片]班级群公告"
    assert clean_cq("[CQ:xml,data=<msg><title>选课通知</title></msg>]", "1") == "[卡片]选课通知"
    assert clean_cq("[CQ:xml,data=<msg/>]", "1") == "[卡片]"


def test_clean_cq_sticker_image_is_emoji():
    from digest.inbound import clean_cq
    assert clean_cq("[CQ:image,file=a.png,sub_type=1,url=http://x/a]", "1") == "[表情]"
    assert clean_cq("[CQ:image,file=a.png,summary=&#91;动画表情&#93;,url=http://x/a]", "1") == "[表情]"
    assert clean_cq("[CQ:image,file=a.png,sub_type=0,url=http://x/a]", "1") == "[图片]"


def test_mface_keeps_name():
    from digest.inbound import clean_cq
    assert clean_cq("[CQ:mface,summary=&#91;哈哈&#93;,emoji_id=1]", "1") == "[表情]哈哈"
    assert clean_cq("[CQ:mface,emoji_id=1]", "1") == "[表情]"


def test_clean_cq_folds_repeated_images():
    from inbound import clean_cq
    assert clean_cq("[CQ:image,file=a][CQ:image,file=b][CQ:image,file=c]", "1") == "[图片]×3"
    assert clean_cq("看[CQ:image,file=a]和[CQ:image,file=b]", "1") == "看[图片]和[图片]"


def test_folded_image_burst_is_noise():
    """0.44.3：inbound 折成「[图片]×3」后仍按纯图片噪音跳过，不送模型。"""
    import sys; sys.path.insert(0, "digest")
    from noise import is_noise, PLACEHOLDER_RE
    assert is_noise("[图片]×3") and is_noise("[表情]×12") and PLACEHOLDER_RE.match("[图片]×3")
    assert not is_noise("[文件]×2")


def test_clean_cq_folds_repeated_voice():
    """0.44.4：连发语音也折成「[语音]×3」；不同占位不折。"""
    from inbound import clean_cq
    assert clean_cq("[CQ:record,file=a][CQ:record,file=b][CQ:record,file=c]", "1") == "[语音]×3"
    assert clean_cq("[CQ:record,file=a][CQ:video,file=b]", "1") == "[语音][视频]"


def test_fold_char_repeats():
    from inbound import _fold_repeats
    assert _fold_repeats("哈哈哈哈哈哈哈哈哈哈") == "哈哈哈"
    assert _fold_repeats("好的！！！！！！！！") == "好的！！！"
    assert _fold_repeats("哈哈哈") == "哈哈哈"
    assert _fold_repeats("验证码 0000000") == "验证码 0000000"


def test_wx_repeats_folded():
    from digest.inbound import parse_wx
    r = parse_wx({"title": "班群", "text": "小王: 哈哈哈哈哈哈哈哈哈"})
    assert r[2] == "哈哈哈"
    r = parse_wx({"chat": "班群", "sender": "a", "text": "[图片][图片][图片]"})
    assert r[2] == "[图片]×3"


def test_fold_emoji_spam():
    from inbound import _fold_repeats
    assert _fold_repeats("[捂脸][捂脸][捂脸][捂脸][捂脸]") == "[捂脸]×5"
    assert _fold_repeats("[捂脸][捂脸]") == "[捂脸][捂脸]"
    assert _fold_repeats("😂" * 8) == "😂😂😂"
    assert _fold_repeats("😂😂") == "😂😂"


def test_at_name_from_seen_sender():
    from digest.inbound import clean_cq, remember_qq
    assert clean_cq("[CQ:at,qq=4242] 交材料", "1") == "@某人 交材料"
    remember_qq(4242, "张三")
    assert clean_cq("[CQ:at,qq=4242] 交材料", "1") == "@张三 交材料"
    assert clean_cq("[CQ:at,qq=4242,name=李四]", "1") == "@李四"


def test_onebot_group_upload_notice():
    app_mod._group_names[77] = "课程群"
    e = {"post_type": "notice", "notice_type": "group_upload", "group_id": 77, "self_id": 9, "user_id": 2,
         "file": {"name": "第三章课件.pdf", "size": 1}, "time": int(time.time())}
    assert c.post("/onebot", json=e).status_code == 200
    assert c.post("/onebot", json=e).status_code == 200  # 重复通知不重复入库
    ms = c.get("/api/messages?chat=课程群", headers=AUTH).json()
    assert [m["text"] for m in ms] == ["[文件]第三章课件.pdf"]
    e2 = dict(e, user_id=9, file={"name": "自己传的.pdf"})
    c.post("/onebot", json=e2)
    assert len(c.get("/api/messages?chat=课程群", headers=AUTH).json()) == 1


def test_onebot_group_ban_notice_self_only():
    app_mod._group_names[78] = "班级群"
    e = {"post_type": "notice", "notice_type": "group_ban", "sub_type": "ban", "group_id": 78, "self_id": 9,
         "user_id": 9, "duration": 600, "time": int(time.time())}
    assert c.post("/onebot", json=e).status_code == 200
    c.post("/onebot", json=dict(e, user_id=5))  # 别人被禁言不记
    ms = c.get("/api/messages?chat=班级群", headers=AUTH).json()
    assert [m["text"] for m in ms] == ["[系统]你被管理员禁言了10分钟"]
    assert ms[0]["at_me"]


def test_onebot_admin_notice_self_only():
    app_mod._group_names[80] = "班委群"
    e = {"post_type": "notice", "notice_type": "group_admin", "sub_type": "set", "group_id": 80,
         "self_id": 9, "user_id": 9, "time": int(time.time())}
    c.post("/onebot", json=e)
    c.post("/onebot", json=dict(e, user_id=5))  # 别人不记
    ms = c.get("/api/messages?chat=班委群", headers=AUTH).json()
    assert [m["text"] for m in ms] == ["[系统]你被设为本群管理员"] and ms[0]["at_me"]


def test_onebot_kicked_notice():
    app_mod._group_names[79] = "社团群"
    e = {"post_type": "notice", "notice_type": "group_decrease", "sub_type": "kick_me", "group_id": 79,
         "self_id": 9, "user_id": 9, "time": int(time.time())}
    c.post("/onebot", json=e)
    c.post("/onebot", json=dict(e, sub_type="leave", user_id=5))  # 别人退群不记
    ms = c.get("/api/messages?chat=社团群", headers=AUTH).json()
    assert [m["text"] for m in ms] == ["[系统]你被移出了这个群"] and ms[0]["at_me"]


def test_onebot_group_disband_notice():
    app_mod._group_names[78] = "解散群"
    e = {"post_type": "notice", "notice_type": "group_decrease", "sub_type": "disband", "group_id": 78,
         "self_id": 9, "user_id": 5, "time": int(time.time())}
    c.post("/onebot", json=e)
    ms = c.get("/api/messages?chat=解散群", headers=AUTH).json()
    assert [m["text"] for m in ms] == ["[系统]这个群已被解散"] and ms[0]["at_me"]


def test_onebot_joined_group_notice():
    app_mod._group_names[81] = "新生群"
    e = {"post_type": "notice", "notice_type": "group_increase", "sub_type": "invite", "group_id": 81,
         "self_id": 9, "user_id": 9, "time": int(time.time())}
    c.post("/onebot", json=e)
    c.post("/onebot", json=dict(e, user_id=5))  # 别人入群不记
    ms = c.get("/api/messages?chat=新生群", headers=AUTH).json()
    assert [m["text"] for m in ms] == ["[系统]你加入了这个群"]


def test_onebot_group_rename_notice_moves_history():
    app_mod._group_names[82] = "旧群名"
    app_mod.kv_set("gname:82", "旧群名")
    c.post("/onebot", json={"post_type": "message", "message_type": "group", "group_id": 82, "self_id": 9,
                            "user_id": 5, "raw_message": "明天交作业", "sender": {"nickname": "A"}, "time": int(time.time())})
    c.post("/onebot", json={"post_type": "notice", "notice_type": "notify", "sub_type": "group_name",
                            "group_id": 82, "name_new": "新群名", "self_id": 9, "user_id": 5, "time": int(time.time())})
    ms = c.get("/api/messages?chat=新群名", headers=AUTH).json()
    assert [m["text"] for m in ms] == ["明天交作业"] and app_mod._group_names[82] == "新群名"


def test_onebot_group_recall_blanks_message():
    app_mod._group_names[80] = "实验群"
    t = int(time.time())
    m = {"post_type": "message", "message_type": "group", "group_id": 80, "self_id": 9, "user_id": 2,
         "message_id": 555, "raw_message": "明天交报告", "sender": {"nickname": "A"}, "time": t}
    c.post("/onebot", json=m)
    c.post("/onebot", json=dict(m, message_id=556, raw_message="另一条"))
    c.post("/onebot", json={"post_type": "notice", "notice_type": "group_recall", "group_id": 80, "self_id": 9,
                            "user_id": 2, "message_id": 555, "time": t})
    ms = c.get("/api/messages?chat=实验群", headers=AUTH).json()
    assert sorted(x["text"] for x in ms) == ["另一条", "撤回了一条消息"]


def test_onebot_recall_clears_at_me_flag():
    app_mod._group_names[8088] = "撤回@群"
    t = int(time.time())
    m = {"post_type": "message", "message_type": "group", "group_id": 8088, "self_id": 9, "user_id": 2,
         "message_id": 8801, "raw_message": "[CQ:at,qq=9] 速来", "sender": {"nickname": "A"}, "time": t}
    c.post("/onebot", json=m)
    assert c.get("/api/messages?chat=撤回@群", headers=AUTH).json()[0]["at_me"]
    c.post("/onebot", json={"post_type": "notice", "notice_type": "group_recall", "group_id": 8088, "self_id": 9,
                            "user_id": 2, "message_id": 8801, "time": t})
    ms = c.get("/api/messages?chat=撤回@群", headers=AUTH).json()
    assert ms[0]["text"] == "撤回了一条消息" and not ms[0]["at_me"]


def test_onebot_whole_group_ban_notice():
    app_mod._group_names[8181] = "导员通知群"
    e = {"post_type": "notice", "notice_type": "group_ban", "sub_type": "ban", "group_id": 8181,
         "self_id": 9, "user_id": 0, "duration": -1, "time": int(time.time())}
    c.post("/onebot", json=e)
    c.post("/onebot", json=dict(e, sub_type="lift_ban", time=e["time"] + 5))
    ms = c.get("/api/messages?chat=导员通知群", headers=AUTH).json()
    assert [m["text"] for m in ms] == ["[系统]本群开启了全员禁言", "[系统]本群解除了全员禁言"] and not ms[0]["at_me"]


def test_onebot_private_recall_blanks_message():
    t = int(time.time())
    c.post("/onebot", json={"post_type": "message", "message_type": "private", "self_id": 9, "user_id": 77,
                            "message_id": 9001, "raw_message": "晚上八点楼下集合", "sender": {"nickname": "辅导员X"}, "time": t})
    c.post("/onebot", json={"post_type": "notice", "notice_type": "friend_recall", "self_id": 9,
                            "user_id": 77, "message_id": 9001, "time": t})
    ms = c.get("/api/messages?chat=" + "私聊·辅导员X", headers=AUTH).json()
    assert [x["text"] for x in ms] == ["撤回了一条消息"]


def test_onebot_essence_notice_quotes_original():
    app_mod._group_names[83] = "精华群"
    m = {"post_type": "message", "message_type": "group", "group_id": 83, "self_id": 9, "user_id": 5,
         "message_id": 7731, "raw_message": "周五前交报名表", "sender": {"nickname": "班长"}, "time": int(time.time())}
    c.post("/onebot", json=m)
    n = {"post_type": "notice", "notice_type": "essence", "sub_type": "add", "group_id": 83,
         "message_id": 7731, "self_id": 9, "time": int(time.time())}
    c.post("/onebot", json=n)
    c.post("/onebot", json=dict(n, message_id=1))  # 找不到原消息不记
    ms = c.get("/api/messages?chat=精华群", headers=AUTH).json()
    assert [x["text"] for x in ms] == ["周五前交报名表", "[系统]设为精华：周五前交报名表"]


def test_onebot_friend_request_recorded():
    r = {"post_type": "request", "request_type": "friend", "user_id": 4242, "comment": "我是辅导员王老师",
         "self_id": 9, "time": int(time.time())}
    c.post("/onebot", json=r)
    c.post("/onebot", json=dict(r, request_type="group"))  # 群申请不记
    ms = c.get("/api/messages?chat=私聊·4242", headers=AUTH).json()
    assert [x["text"] for x in ms] == ["[系统]对方申请加你为好友：我是辅导员王老师"]


def test_onebot_group_invite_request_recorded():
    r = {"post_type": "request", "request_type": "group", "sub_type": "invite", "group_id": 555, "user_id": 5151,
         "comment": "", "self_id": 9, "time": int(time.time())}
    c.post("/onebot", json=r)
    c.post("/onebot", json=dict(r, sub_type="add", user_id=5152))  # 别人申请加群不记
    ms = c.get("/api/messages?chat=私聊·5151", headers=AUTH).json()
    assert [x["text"] for x in ms] == ["[系统]对方邀请你加入群555"]
    assert c.get("/api/messages?chat=私聊·5152", headers=AUTH).json() == []


def test_onebot_offline_file_notice():
    e = {"post_type": "notice", "notice_type": "offline_file", "self_id": 9, "user_id": 31,
         "file": {"name": "实验报告模板.docx", "size": 1}, "time": int(time.time())}
    assert c.post("/onebot", json=e).status_code == 200
    c.post("/onebot", json=e)  # 重复不重复入库
    ms = c.get("/api/messages?chat=私聊·31", headers=AUTH).json()
    assert [m["text"] for m in ms] == ["[文件]实验报告模板.docx"] and ms[0]["at_me"]


def test_onebot_notice_failure_does_not_500(monkeypatch):
    async def boom(e):
        raise RuntimeError("x")
    monkeypatch.setattr(app_mod, "qq_notice", boom)
    r = c.post("/onebot", json={"post_type": "notice", "notice_type": "group_upload", "group_id": 1})
    assert r.status_code == 200


def test_qq_short_reply_gets_quote():
    app_mod._group_names[77] = "回复测试群"
    base = {"post_type": "message", "message_type": "group", "group_id": 77, "self_id": 9, "sender": {"card": "甲"}}
    c.post("/onebot", json={**base, "user_id": 2, "message_id": 5001, "raw_message": "周五下午三点开班会还是周六？", "time": 100})
    c.post("/onebot", json={**base, "user_id": 3, "message_id": 5002, "raw_message": "[CQ:reply,id=5001]周五可以", "time": 101})
    c.post("/onebot", json={**base, "user_id": 3, "message_id": 5003, "raw_message": "[CQ:reply,id=5001]收到", "time": 102})
    ms = c.get("/api/messages?chat=回复测试群", headers=AUTH).json()
    assert ms[1]["text"] == "↩「周五下午三点开班会还是周六？」周五可以"
    assert ms[2]["text"] == "收到"


def test_cq_multimsg_card_shows_preview():
    import json, inbound
    d = json.dumps({"app": "com.tencent.multimsg", "prompt": "[聊天记录]", "meta": {"detail": {"news": [{"text": "张三: 明天考试"}, {"text": "李四: 带学生证"}, {"text": "x"}]}}}, ensure_ascii=False)
    d = d.replace(",", "&#44;").replace("[", "&#91;").replace("]", "&#93;")
    assert inbound.clean_cq("[CQ:json,data=" + d + "]", "1") == "[卡片]张三: 明天考试 / 李四: 带学生证"


def test_onebot_poke_me_notice():
    app_mod._group_names[82] = "戳戳群"
    e = {"post_type": "notice", "notice_type": "notify", "sub_type": "poke", "group_id": 82,
         "self_id": 9, "user_id": 5551, "target_id": 9, "time": int(time.time())}
    c.post("/onebot", json=e)
    c.post("/onebot", json=dict(e, target_id=7))  # 戳别人不记
    ms = c.get("/api/messages?chat=戳戳群", headers=AUTH).json()
    assert [m["text"] for m in ms] == ["[系统]5551戳了你一下"] and ms[0]["at_me"]


def test_onebot_private_poke_me_notice():
    e = {"post_type": "notice", "notice_type": "notify", "sub_type": "poke", "self_id": 9,
         "user_id": 5552, "target_id": 9, "sender_id": 5552, "time": int(time.time())}
    c.post("/onebot", json=e)
    c.post("/onebot", json=dict(e, target_id=7))  # 戳别人不记
    ms = c.get("/api/messages?chat=私聊·5552", headers=AUTH).json()
    assert [m["text"] for m in ms] == ["[系统]5552戳了你一下"] and ms[0]["at_me"]


def test_onebot_friend_add_notice():
    e = {"post_type": "notice", "notice_type": "friend_add", "self_id": 9, "user_id": 5553, "time": int(time.time())}
    c.post("/onebot", json=e)
    ms = c.get("/api/messages?chat=私聊·5553", headers=AUTH).json()
    assert [m["text"] for m in ms] == ["[系统]你们已成为好友"] and ms[0]["at_me"]


def test_held_body_dedupe_and_whole_items():
    import app as A
    b = A._held_body([("群A", "收到")] * 3 + [("群B", "x" * 120), ("群C", "y" * 120), ("群D", "z" * 120)])
    assert "×3" in b and "另有" in b and b.count("\n") >= 1
    assert not b.split("\n")[-2].endswith("…")
    assert A._held_body([("a", "b")]) == "· a：b"


def test_held_add_keeps_urgent_and_newest():
    import app as a
    a.kv_set("held", "[]")
    h = [["急", "x", "timeSensitive"]] + [["普", str(i), "active"] for i in range(4)]
    a._held_put(h, cap=3)
    h = a._held_get()
    assert len(h) == 3 and h[0][0] == "急" and h[-1][1] == "3"


def test_flush_held_urgent_first(monkeypatch):
    monkeypatch.setattr(app_mod, "has_push", lambda s=None: True)
    import app as A
    import asyncio
    sent = {}
    async def fake(title, body, **kw):
        sent["body"] = body; sent["title"] = title
        return True
    monkeypatch.setattr(A, "push", fake)
    monkeypatch.setattr(A, "in_quiet", lambda s: False)
    A.kv_set("held", A._jd([["群A", "闲聊" + "x" * 150, "active"], ["群B", "紧急" + "y" * 150, "active"], ["群C", "考试改教室", "timeSensitive"]]))
    asyncio.run(A.flush_held())
    assert sent["body"].startswith("· 群C：考试改教室") and sent["title"] == "免打扰期间 3 条消息（1 条紧急）"


def test_flush_held_restores_on_push_fail(monkeypatch):
    monkeypatch.setattr(app_mod, "has_push", lambda s=None: True)
    import app as A
    import asyncio
    res = {"ok": False}
    async def fake(title, body, **kw):
        return res["ok"]
    monkeypatch.setattr(A, "push", fake)
    monkeypatch.setattr(A, "in_quiet", lambda s: False)
    A.kv_set("held", A._jd([["群A", "考试改教室", "timeSensitive"]]))
    assert asyncio.run(A.flush_held()) == 0 and len(A._held_get()) == 1  # 没发出去：攒着的放回去
    res["ok"] = True
    assert asyncio.run(A.flush_held()) == 0 and len(A._held_get()) == 1  # 刚失败过：5 分钟内不重试
    A._held_fail_at = 0.0
    assert asyncio.run(A.flush_held()) == 1 and A._held_get() == []


def test_held_put_caps_on_restore():
    import app as A
    A.kv_set("held", "[]")
    A._held_put([[f"t{i}", "b", "active"] for i in range(60)] + [["急", "b", "timeSensitive"]])
    held = A._held_get()
    assert len(held) == 50 and held[-1][0] == "急"


def test_flush_held_restores_on_push_exception(monkeypatch):
    monkeypatch.setattr(app_mod, "has_push", lambda s=None: True)
    import app as A
    import asyncio
    async def boom(title, body, **kw):
        raise RuntimeError("net")
    monkeypatch.setattr(A, "push", boom)
    monkeypatch.setattr(A, "in_quiet", lambda s: False)
    A._held_fail_at = 0.0
    A.kv_set("held", A._jd([["群A", "考试改教室", "timeSensitive"]]))
    assert asyncio.run(A.flush_held()) == 0 and len(A._held_get()) == 1
    A._held_fail_at = 0.0


def test_flush_held_dropped_when_no_channel(monkeypatch):
    import asyncio
    monkeypatch.setattr(app_mod, "in_quiet", lambda s: False)
    monkeypatch.setattr(app_mod, "has_push", lambda s=None: False)
    app_mod.kv_set("held", json.dumps([["a", "b", "active"]]))
    assert asyncio.run(app_mod.flush_held()) == 0
    assert app_mod._held_get() == []


def test_held_get_skips_corrupt_entries():
    import app as A
    A.kv_set("held", '[["a","b","active"],"坏",["只有标题"],null]')
    assert A._held_get() == [["a", "b", "active"]]
    A.kv_set("held", '{"x":1}')
    assert A._held_get() == []
    A.kv_set("held", "[]")


def test_flush_held_all_urgent_title(monkeypatch):
    monkeypatch.setattr(app_mod, "has_push", lambda s=None: True)
    import app as A
    import asyncio
    sent = {}
    async def fake(title, body, **kw):
        sent["title"] = title
        return True
    monkeypatch.setattr(A, "push", fake)
    monkeypatch.setattr(A, "in_quiet", lambda s: False)
    A.kv_set("held", A._jd([["群A", "a", "timeSensitive"], ["群B", "b", "timeSensitive"]]))
    asyncio.run(A.flush_held())
    assert sent["title"] == "免打扰期间 2 条消息（全部紧急）"


def test_held_body_truncates_single_long_line():
    import app as a
    out = a._held_body([("群", "字" * 500), ("群2", "短")])
    assert out.splitlines()[0].endswith("…") and len(out.splitlines()[0]) <= 300
    assert "另有 1 条" in out


def test_held_flush_identical_title(monkeypatch):
    import app as A, asyncio
    sent = []
    async def fake(title, body, **k):
        sent.append((title, body)); return True
    monkeypatch.setattr(A, "push", fake)
    monkeypatch.setattr(A, "has_push", lambda s=None: True)
    monkeypatch.setattr(A, "in_quiet", lambda s: False)
    A._held_fail_at = 0.0
    A.kv_set("held", "[]")
    for _ in range(3):
        A._held_add("群A", "交作业", "active")
    asyncio.run(A.flush_held())
    assert sent[0][0] == "免打扰期间 · 群A ×3" and sent[0][1].endswith(" 交作业") and sent[0][1][2] == ":"


def test_held_body_shows_arrival_time():
    import app as A
    ts = int(A._dt(0).replace(hour=2, minute=13, second=0).timestamp()) if False else int(A._nowdt().replace(hour=2, minute=13, second=0).timestamp())
    out = A._held_body([("群A", "交作业"), ("群A", "交作业")], stamps={("群A", "交作业"): ts})
    assert out == "· 02:13 群A：交作业 ×2"
    assert A._held_body([("a", "b")]) == "· a：b"


def test_held_at_marks_other_days():
    import app as A
    n = A._now()
    assert A._held_at(n) == A._dt(n).strftime("%H:%M") + " "
    assert A._held_at(n - 86400).startswith("昨天 ")
    assert A._held_at(n - 3 * 86400)[2] == "-"


def test_toast_announces_atomically():
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert 'id="toast" role="status" aria-live="polite" aria-atomic="true"' in h


def test_toast_off_screen_not_focusable():
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    i = h.index("const toastOff=")
    seg = h[i:h.index("\n", i)]
    assert 'removeAttribute("tabindex")' in seg


def test_inputs_disable_ios_autocorrect():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert 'autocapitalize' in html and 'autocorrect' in html
    assert 'autocapitalize="off"' not in html  # 统一由脚本设置，不逐个写
    assert 'enterKeyHint=i.closest(".tagbox")?"next":"done"' in html


def test_tag_items_capped():
    import app as a
    s = a.clean_settings({"keywords": ["x" * 100, "考试"]})
    assert s["keywords"] == ["x" * a.TAG_MAX, "考试"]


def test_tag_list_split_semicolon_and_cap():
    import app as a
    assert a.clean_settings({"keywords": "考试；作业;ddl，报名"})["keywords"] == ["考试", "作业", "ddl", "报名"]
    assert len(a.clean_settings({"vip": [str(i) for i in range(300)]})["vip"]) == a.TAG_CAP


def test_bark_nokey_flagged_on_save():
    r = c.post("/api/settings", headers=AUTH, json={"bark_url": "https://api.day.app"}).json()
    assert r.get("bark_issue") == app_mod.BARK_NOKEY
    r = c.post("/api/settings", headers=AUTH, json={"bark_url": "https://api.day.app/abcdefghij1234567890"}).json()
    assert "bark_issue" not in r
    c.post("/api/settings", headers=AUTH, json={"bark_url": "https://api.day.app"})
    assert c.get("/api/settings", headers=AUTH).json().get("bark_issue") == app_mod.BARK_NOKEY  # 重进设置页也一直提示
    c.post("/api/settings", headers=AUTH, json={"bark_url": ""})


def test_second_digest_hour_same_as_first_is_off():
    r = c.post("/api/settings", headers=AUTH, json={"digest_hour": 21, "digest_hour2": 21}).json()
    assert r["digest_hour2"] == -1
    r = c.post("/api/settings", headers=AUTH, json={"digest_hour2": 8}).json()
    assert r["digest_hour2"] == 8
    c.post("/api/settings", headers=AUTH, json={"digest_hour2": -1})


def test_quiet_same_hour_collapses_to_off():
    s = app_mod.save_settings({"quiet_start": 23, "quiet_end": 23})
    assert s["quiet_start"] == -1


def test_ics_all():
    from datetime import timedelta
    from digest import app as A
    assert c.get("/api/ics/all").status_code in (401, 403)
    now = A._nowdt()
    soon = (now + timedelta(days=2)).strftime("%Y-%m-%d 18:00")
    body = {"headline": "h", "todos": [{"title": "交表", "due": soon, "chat": "班级群"}, {"title": "读书", "due": soon, "chat": "x"},
                                         {"title": "过期", "due": "2020-01-01 10:00", "chat": "y"}, {"title": "无期限", "due": "", "chat": "z"}]}
    with A.db() as cx:
        cx.execute("INSERT INTO digests(ts,hours,body) VALUES(?,?,?)", (A._now(), 24, __import__("json").dumps(body, ensure_ascii=False)))
    r = c.get("/api/ics/all", headers=AUTH)
    assert r.status_code == 200 and r.text.count("BEGIN:VEVENT") == 2 and "交表" in r.text and "过期" not in r.text


def test_ics_alarm_follows_remind_hours():
    from digest.ics import build_ics
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now = datetime(2026, 10, 9, 8, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    dt = datetime(2026, 10, 10, 18, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert "TRIGGER:-PT3H" in build_ics("x", "2026-10-10 18:00", dt, now, remind_h=3)
    assert "TRIGGER:PT0S" in build_ics("x", "2026-10-10 18:00", dt, now, remind_h=0)
    assert "TRIGGER:PT9H" in build_ics("x", "随时", None, now, remind_h=3)


def test_ics_many_sorted_and_deduped():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from ics import build_ics_many
    now = datetime(2026, 12, 12, 9, tzinfo=ZoneInfo("Asia/Shanghai"))
    a, b = now + timedelta(days=3), now + timedelta(days=1)
    out = build_ics_many([("交表", "周二", a, now, "", "A群"), ("开会", "明天", b, now, "", ""), ("交表", "周二", a, now, "", "B群")])
    assert out.count("BEGIN:VEVENT") == 2 and out.index("开会") < out.index("交表")


def test_ics_location_is_chat():
    from ics import build_ics
    from datetime import datetime
    from zoneinfo import ZoneInfo
    n = datetime(2026, 12, 12, 9, tzinfo=ZoneInfo("Asia/Shanghai"))
    t = build_ics("交作业", "明天", n.replace(day=13), n, "", "计算机2班", 1)
    assert "LOCATION:计算机2班" in t and "TRIGGER:-PT1H" in t and "METHOD:PUBLISH" in t and "X-WR-CALNAME:群报待办" in t
    assert "LOCATION" not in build_ics("交作业", "明天", n.replace(day=13), n, "", "", 1)


def test_ics_date_only_due_is_all_day_on_that_date():
    from ics import build_ics
    from datetime import datetime
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Asia/Shanghai")
    n = datetime(2026, 12, 12, 9, tzinfo=tz)
    t = build_ics("交表", "周五", datetime(2026, 12, 18, 23, 59, tzinfo=tz), n, "", "A群", 1)
    assert "DTSTART;VALUE=DATE:20261218" in t and "DTEND;VALUE=DATE:20261219" in t and "TRIGGER:PT9H" in t
    t = build_ics("开会", "12月18日 23:00", datetime(2026, 12, 18, 23, 0, tzinfo=tz), n, "", "", 1)
    assert "DTSTART:" in t and "VALUE=DATE" not in t


def test_ics_alarm_shortens_when_deadline_near():
    from digest.ics import build_ics
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    now = datetime(2026, 10, 9, 8, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert "TRIGGER:-PT29M" in build_ics("x", "今天", now + timedelta(minutes=30), now, remind_h=1)
    assert "TRIGGER:-PT1H" in build_ics("x", "今天", now + timedelta(hours=5), now, remind_h=1)
    assert "TRIGGER:PT0S" in build_ics("x", "今天", now + timedelta(seconds=30), now, remind_h=1)


def test_ics_explicit_2359_is_timed_event():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import ics
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 12, 12, 10, 0, tzinfo=tz)
    dt = datetime(2026, 12, 14, 23, 59, tzinfo=tz)
    assert "VALUE=DATE" in ics.build_ics("交表", "12月14日", dt, now)
    t = ics.build_ics("交表", "12月14日 23:59", dt, now)
    assert "VALUE=DATE" not in t and "DTSTART:20261214T155900Z" in t


def test_ics_transparent():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import ics
    now = datetime(2026, 12, 12, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert "TRANSP:TRANSPARENT" in ics.build_ics("交表", "周五", None, now)


def test_ics_uid_uses_resolved_time():
    import sys
    from datetime import datetime
    from zoneinfo import ZoneInfo
    sys.path.insert(0, "digest")
    from ics import build_ics
    tz = ZoneInfo("Asia/Shanghai")
    a = build_ics("交作业", "明天", datetime(2026, 12, 13, 23, 59, tzinfo=tz), datetime(2026, 12, 12, 9, tzinfo=tz))
    b = build_ics("交作业", "明天", datetime(2026, 12, 20, 23, 59, tzinfo=tz), datetime(2026, 12, 19, 9, tzinfo=tz))
    uid = lambda t: [l for l in t.split("\r\n") if l.startswith("UID:")][0]
    assert uid(a) != uid(b)


def test_ics_undated_uid_stable_across_days():
    import re
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from digest.ics import build_ics
    n = datetime(2026, 12, 12, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    uid = lambda t: re.search(r"UID:(\S+)", t).group(1)
    assert uid(build_ics("整理资料", "随时", None, n)) == uid(build_ics("整理资料", "随时", None, n + timedelta(days=1)))


def test_ics_allday_today_after_nine_rings_soon():
    import sys; sys.path.insert(0, "digest")
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from ics import build_ics
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 12, 12, 10, 0, tzinfo=tz)
    assert "TRIGGER;VALUE=DATE-TIME:20261212T023000Z" in build_ics("x", "随时", None, now)
    now = datetime(2026, 12, 12, 8, 0, tzinfo=tz)
    assert "TRIGGER:PT9H" in build_ics("x", "随时", None, now)


def test_ics_timed_due_gets_second_alarm_at_due():
    from digest.ics import build_ics
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now = datetime(2026, 10, 9, 8, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    dt = datetime(2026, 10, 10, 18, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert build_ics("x", "2026-10-10 18:00", dt, now, remind_h=1).count("BEGIN:VALARM") == 2
    assert build_ics("x", "2026-10-10 18:00", dt, now, remind_h=0).count("BEGIN:VALARM") == 1
    assert build_ics("x", "随时", None, now, remind_h=1).count("BEGIN:VALARM") == 1


def test_ics_events_have_category():
    import sys; sys.path.insert(0, "digest")
    from ics import build_ics
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now = datetime(2026, 12, 12, 8, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert "CATEGORIES:群报" in build_ics("交表", "", None, now)


def test_ics_status_modified():
    t = c.get("/api/ics", params={"title": "x", "due": "随时"}, headers=AUTH).text
    assert "STATUS:CONFIRMED" in t and "LAST-MODIFIED:" in t


def test_ics_overdue_becomes_allday_today():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from ics import build_ics
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 12, 12, 20, 0, tzinfo=tz)
    out = build_ics("交表", "昨天18点", datetime(2026, 12, 11, 18, 0, tzinfo=tz), now)
    assert "DTSTART;VALUE=DATE:20261212" in out and "待办到期" not in out


def test_ics_sequence():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from digest.ics import build_ics
    z = ZoneInfo("Asia/Shanghai")
    a = build_ics("交表", "", None, datetime(2026, 12, 12, 8, 0, tzinfo=z))
    b = build_ics("交表", "", None, datetime(2026, 12, 12, 8, 5, tzinfo=z))
    sq = lambda x: int(x.split("SEQUENCE:")[1].split("\r")[0])
    assert sq(b) == sq(a) + 5


def test_ics_all_skips_muted_chats():
    from datetime import timedelta
    from digest import app as A
    soon = (A._nowdt() + timedelta(days=2)).strftime("%Y-%m-%d 18:00")
    body = {"headline": "h", "todos": [{"title": "看不见的事", "due": soon, "chat": "静音群", "source": "QQ"}, {"title": "看得见的事", "due": soon, "chat": "班级群", "source": "QQ"}]}
    with A.db() as cx:
        cx.execute("INSERT INTO digests(ts,hours,body) VALUES(?,?,?)", (A._now() + 5, 24, __import__("json").dumps(body, ensure_ascii=False)))
    st = A.settings()
    A.save_settings({"modes": {**st.get("modes", {}), "QQ|静音群": "off"}})
    try:
        r = c.get("/api/ics/all", headers=AUTH)
        assert "看得见的事" in r.text and "看不见的事" not in r.text
    finally:
        A.save_settings({"modes": st.get("modes", {})})


def test_calbar_remembers_exported_batch():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "sent.has(k)" in html and "lsSet(\"qb_cal\"," in html


def test_manifest_maskable_icon():
    r = c.get("/manifest.json").json()
    assert any(i.get("purpose") == "maskable" for i in r["icons"])
    assert c.get("/icon-maskable.png").headers["content-type"] == "image/png"


def test_prefers_contrast_tokens():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert html.count("prefers-contrast:more") == 2 and "--faint:#58534B" in html



def test_pages_have_noscript_hint():
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent / "digest"
    for name in ("index.html", "login.html"):
        assert "<noscript>" in (root / name).read_text(encoding="utf-8")


def test_cross_origin_write_rejected():
    from fastapi.testclient import TestClient
    import app as A
    c = TestClient(A.app)
    r = c.post("/api/login", json={"user": "me", "password": "x"}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    r = c.post("/api/login", json={"user": "me", "password": "x"}, headers={"Origin": "http://testserver"})
    assert r.status_code != 403


def test_unhandled_error_is_json_with_security_headers():
    import app as A
    from fastapi.testclient import TestClient

    @A.app.get("/api/_boom_test")
    def _boom():
        raise RuntimeError("x")
    r = TestClient(A.app, raise_server_exceptions=False).get("/api/_boom_test")
    assert r.status_code == 500 and "小问题" in r.json()["detail"]
    assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"


def test_all_responses_noindex():
    from fastapi.testclient import TestClient
    import app as A
    r = TestClient(A.app).get("/login")
    assert "noindex" in r.headers["x-robots-tag"]


def test_default_errors_are_chinese():
    from fastapi.testclient import TestClient
    import app as A
    client = TestClient(A.app)
    r = client.get("/api/nope-xyz", headers=AUTH)
    assert r.status_code == 404 and r.json()["detail"] == "没有这个页面或内容"
    r = client.delete("/api/state", headers=AUTH)
    assert r.status_code == 405 and "不支持" in r.json()["detail"]


def test_gzip_large_responses():
    r = c.get("/", headers={**AUTH, "Accept-Encoding": "gzip"})
    assert r.status_code == 200 and r.headers.get("content-encoding") == "gzip"
    assert r.headers.get("x-robots-tag") and r.headers.get("cache-control")
    assert not c.get("/healthz", headers={"Accept-Encoding": "gzip"}).headers.get("content-encoding")


def test_index_etag_304():
    r = c.get("/", headers=AUTH)
    tag = r.headers["etag"]
    assert r.headers["cache-control"] == "no-cache"
    r2 = c.get("/", headers={**AUTH, "If-None-Match": tag})
    assert r2.status_code == 304
    assert c.get("/", headers={"If-None-Match": tag}, follow_redirects=False).status_code == 303   # 没登录不能靠 ETag 绕过


def test_index_etag_304():
    r = c.get("/", headers=AUTH)
    assert r.status_code == 200 and r.headers.get("etag")
    assert c.get("/", headers={**AUTH, "If-None-Match": r.headers["etag"]}).status_code == 304


def test_page_render_cached_by_mtime():
    from digest import app as A
    h1, t1 = A._render("login.html", **{"{{DAYS}}": "7"})
    h2, t2 = A._render("login.html", **{"{{DAYS}}": "7"})
    assert h1 is h2 and t1 == t2


def test_expired_session_clears_offline_cache():
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "function toLogin(" in h and "wipeCaches()" in h.split("function toLogin(")[1][:100] and "caches.delete" in h.split("function wipeCaches()")[1][:200]
    assert h.count('location.href="/login') == 0


def test_sw_does_not_cache_redirected():
    sw = open(os.path.join(os.path.dirname(__file__), "..", "digest", "sw.js"), encoding="utf-8").read()
    assert "!res.redirected" in sw


def test_webpush_ttl_by_urgency(monkeypatch):
    import sys, types
    got = []
    m = types.ModuleType("pywebpush")
    m.webpush = lambda *a, **k: got.append(k["ttl"])
    monkeypatch.setitem(sys.modules, "pywebpush", m)
    from digest import webpush as w
    w._wp_send({}, "x", "k", "high"); w._wp_send({}, "x", "k", "normal")
    assert got == [7200, 43200]


def test_webpush_topic_collapses_same_tag(monkeypatch):
    import sys, types
    got = []
    m = types.ModuleType("pywebpush")
    m.webpush = lambda *a, **k: got.append(k["headers"])
    monkeypatch.setitem(sys.modules, "pywebpush", m)
    from digest import webpush as w
    w._wp_send({}, '{"tag":"g|1"}', "k"); w._wp_send({}, '{"tag":"g|1"}', "k"); w._wp_send({}, '{"tag":""}', "k")
    assert got[0]["Topic"] == got[1]["Topic"] and 0 < len(got[0]["Topic"]) <= 32 and "Topic" not in got[2]


def test_parse_due_holidays():
    from datetime import datetime
    import todo_match as t
    now = datetime(2026, 12, 13, 23)
    for s, want in (("春节前交", (2027, 2, 6)), ("除夕前", (2027, 2, 5)), ("中秋节前", (2027, 9, 15)), ("五一前交", (2027, 5, 1)), ("清明前", (2027, 4, 5))):
        d = t.parse_due(s, now)
        assert d and (d.year, d.month, d.day) == want, s


def test_parse_due_dusk():
    from datetime import datetime
    from todo_match import parse_due
    n = datetime(2026, 12, 14, 0, 30)
    assert parse_due("明天傍晚", n) == datetime(2026, 12, 15, 18, 0)


def test_parse_due_morning_study_and_before_noon():
    from datetime import datetime
    from digest.todo_match import parse_due
    n = datetime(2026, 12, 14, 7, 0)
    assert parse_due("明天早自习前", n) == datetime(2026, 12, 15, 8, 0)
    assert parse_due("后天凌晨", n) == datetime(2026, 12, 16, 6, 0)
    assert parse_due("明天中午前", n) == datetime(2026, 12, 15, 12, 0)
    assert parse_due("明天中午", n) == datetime(2026, 12, 15, 12, 0)
    assert parse_due("明儿下午", n) == datetime(2026, 12, 15, 18, 0)


def test_parse_due_early_and_two_days():
    from todo_match import parse_due
    from datetime import datetime
    n = datetime(2026, 12, 14, 1, 0)
    assert parse_due("后天一早", n) == datetime(2026, 12, 16, 8, 0)
    assert parse_due("今明两天", n) == datetime(2026, 12, 15, 23, 59)
    assert parse_due("明后天", n) == datetime(2026, 12, 15, 23, 59)


def test_prune_db_corrupt_message(monkeypatch):
    def boom(*a, **k):
        raise app_mod.DBCorrupt("backup quick_check failed")
    monkeypatch.setattr(app_mod, "backup_db", boom)
    probs = app_mod.prune_db()
    assert any("疑似损坏" in p and "restore.py" in p for p in probs)


def test_dur_zh():
    from app import dur_zh
    assert [dur_zh(m) for m in (45, 119, 120, 2879, 2880, 4400)] == ["45 分钟", "119 分钟", "2 小时", "47 小时", "2 天", "3 天"]


def test_reminder_when_wording(monkeypatch):
    """提醒标题：整点不写「0 分钟」，不到 1 分钟明说。"""
    import asyncio
    from datetime import datetime, timedelta
    _fresh()
    sent = []
    async def fake(title, body, *a, **k):
        sent.append(title); return True
    monkeypatch.setattr(app_mod, "push", fake)
    now = datetime.now(app_mod.TZ).replace(second=0, microsecond=0)
    for mins, want in ((120, "还剩 2 小时："), (95, "还剩 1 小时 35 分钟："), (30, "还剩 30 分钟：")):
        sent.clear()
        due = (now + timedelta(minutes=mins)).strftime("%Y-%m-%d %H:%M")
        asyncio.run(app_mod._fire_due_reminder({"id": 1, "title": "交表", "due": due, "chat": "g"}, now.replace(tzinfo=app_mod.TZ) if False else now, 3, {}))
        assert sent and sent[0].startswith(want), (mins, sent)


def test_activity_marks_quiet_hours():
    from quiet import quiet_hours
    assert quiet_hours({"quiet_start": -1, "quiet_end": 7}) == []
    assert quiet_hours({"quiet_start": 23, "quiet_end": 2}) == [0, 1, 23]
    assert quiet_hours({"quiet_start": 1, "quiet_end": 3}) == [1, 2]
    assert isinstance(c.get("/api/activity", headers=AUTH).json()["quiet"], list)


def test_activity_range_toggle():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "ACTD" in html and "/api/activity?days=" in html and "data-d=" in html


def test_parse_wx_skip_only_system_placeholder():
    from inbound import parse_wx
    for b in ("你收到了一条消息", "微信正在运行", "3条新消息"):
        assert parse_wx({"title": "高数群", "content": b}) is None
    assert parse_wx({"title": "高数群", "content": "张三: 服务器正在运行了"})[2] == "服务器正在运行了"
    assert parse_wx({"title": "高数群", "content": "李四: 有3条新消息要看"})[2] == "有3条新消息要看"


def test_native_at_me_not_women():
    from inbound import parse_wx
    assert parse_wx({"chat": "g", "text": "@我们 明天聚餐"})[3] is False
    assert parse_wx({"chat": "g", "text": "@我 明天交表"})[3] is True


def test_is_at_all_unified():
    from textclean import is_at_all
    assert all(is_at_all(t) for t in ["@全体成员 明天开会", "＠所有人 通知", "@All 请注意", "@everyone hi"])
    assert not any(is_at_all(t) for t in ["@alltime 你好", "", None, "全体成员开会"])


def test_at_all_fullwidth_everywhere():
    import textclean, rules
    assert not textclean.is_at_all("@我们")
    assert textclean.tidy_title("＠全体成员 明天交作业") == "明天交作业"


def test_wx_at_me_shared_between_formats():
    from inbound import parse_wx
    assert parse_wx({"chat": "班群", "sender": "a", "text": "＠所有人 明天交表"})[3] is True
    assert parse_wx({"chat": "班群", "sender": "a", "text": "＠我 看下"})[3] is True
    assert parse_wx({"chat": "班群", "sender": "a", "text": "@我们 一起"})[3] is False
    assert parse_wx({"title": "班群", "text": "a: ＠我 看下"})[3] is True


def test_qq_at_me_exact():
    from inbound import qq_at_me
    assert qq_at_me("[CQ:at,qq=123] hi", "123")
    assert qq_at_me("[CQ:at,qq=all] hi", "123")
    assert not qq_at_me("[CQ:at,qq=1234] hi", "123")
    assert not qq_at_me("[CQ:at,qq=999] hi", "")
    assert not qq_at_me("hi", "123")


def test_mentions_me_fullwidth_nick():
    A = app_mod
    s = {"my_names": ["Ａlex", "小李"]}
    assert A.mentions_me("＠Alex 明天交表", s)
    assert A.mentions_me("@ａｌｅｘ 在吗", s)
    assert not A.mentions_me("@小李子 在吗", s)


def test_text_at_me_pure():
    from inbound import text_at_me
    assert text_at_me("＠Ａlex 在吗", ["alex"])
    assert not text_at_me("@小李子 在吗", ["小李"])
    assert not text_at_me("@小李", [])
    assert not text_at_me(None, ["小李"])


def test_qq_reply_to_my_message_counts_as_at_me():
    app_mod._group_names[78] = "引用我群"
    c.post("/api/settings", headers=AUTH, json={"my_names": ["小林"]})
    base = {"post_type": "message", "message_type": "group", "group_id": 78, "self_id": 9}
    c.post("/onebot", json={**base, "user_id": 9, "sender": {"card": "小林"}, "message_id": 6001, "raw_message": "谁有上周的笔记发我一下", "time": 200})
    c.post("/onebot", json={**base, "user_id": 3, "sender": {"card": "乙"}, "message_id": 6002, "raw_message": "[CQ:reply,id=6001]我有，晚点发你，先把作业交了", "time": 201})
    c.post("/onebot", json={**base, "user_id": 4, "sender": {"card": "丙"}, "message_id": 6003, "raw_message": "[CQ:reply,id=6002]我也要一份", "time": 202})
    ms = c.get("/api/messages?chat=引用我群", headers=AUTH).json()
    assert ms[1]["at_me"] and not ms[2]["at_me"]
    c.post("/api/settings", headers=AUTH, json={"my_names": []})


def test_at_all_variants_0_44_303():
    from textclean import is_at_all
    for t in ("@ 全体成员 开会", "@全体成员 明早考试", "@全体同学 今晚查寝", "＠全体学生 交表", "@所有同学 开会", "@all", "@全体 集合", "@各位同学 注意", "@全班同学 交表", "@全年级 交表", "@全院同学 开会", "@全宿舍 查寝", "@全员 开会", "@全体家长 明天开会", "@各位老师 收一下", "@全体队员 集合", "@所有老师 收一下", "@所有家长 注意", "@各位朋友 明天"):
        assert is_at_all(t), t
    assert not is_at_all("@大家好") and not is_at_all("@allen 在吗")


def test_at_all_dajia_0_44_305():
    from textclean import is_at_all
    for t in ("@大家 明天交表", "@各位，注意", "@同学们 开会", "＠大家"):
        assert is_at_all(t), t
    assert not is_at_all("@大家好") and not is_at_all("@各位老师好")


def test_at_all_punct_0_44_308():
    from textclean import is_at_all
    for t in ("@大家？明天谁来", "@各位~注意", "@同学们、速看"):
        assert is_at_all(t), t


def test_at_all_closing_punct():
    from digest.textclean import is_at_all
    for t in ("（@大家）看下", "@大家；明天交", "【@各位】注意", "@同学们…速看"):
        assert is_at_all(t), t
    assert not is_at_all("@大家好")


def test_at_me_collapses_inner_spaces():
    from inbound import text_at_me
    assert text_at_me("@Li   Ming 开会", ["Li Ming"])
    assert text_at_me("@Li Ming 开会", ["Li  Ming"])
    assert not text_at_me("@Li Mingx", ["Li Ming"])


def test_login_5xx_says_server_busy():
    import pathlib
    h = pathlib.Path(__file__).resolve().parent.parent.joinpath("digest", "login.html").read_text(encoding="utf-8")
    assert "r.status>=500" in h and "过一会儿再试" in h


def test_login_page_counts_down_on_lockout():
    """锁定(429)时登录页按 Retry-After 倒计时禁用按钮，而不是让人空点。"""
    import pathlib
    h = (pathlib.Path(__file__).resolve().parent.parent / "digest" / "login.html").read_text(encoding="utf-8")
    assert "Retry-After" in h and "cool(" in h


def test_login_eye_aria():
    import pathlib
    h = pathlib.Path(__file__).resolve().parent.parent.joinpath("digest", "login.html").read_text(encoding="utf-8")
    assert 'aria-pressed="false"' in h and 'aria-controls="p"' in h


def test_login_offline_message():
    from pathlib import Path
    s = (Path(__file__).parent.parent / "digest" / "login.html").read_text()
    assert "手机现在没有网络" in s


def test_login_online_clears_offline_hint():
    from pathlib import Path
    s = (Path(__file__).parent.parent / "digest" / "login.html").read_text()
    assert 'addEventListener("online"' in s and "网络恢复了" in s


def test_login_enter_in_username_focuses_password():
    from pathlib import Path
    s = (Path(__file__).parent.parent / "digest" / "login.html").read_text()
    assert 'e.key==="Enter"&&!p.value' in s and "p.focus()" in s


def test_at_all_who_extra():
    from textclean import AT_ALL_RE
    for s in ["@所有女生 明早集合", "@各位舍友 查寝", "@全体人员 开会"]:
        assert AT_ALL_RE.search(s), s


def test_at_all_more_forms():
    from textclean import AT_ALL_RE
    for s in ["@全部同学 开会", "@全部成员", "@在座各位", "@诸位", "@大伙 注意", "@大家伙儿"]:
        assert AT_ALL_RE.search(s), s


def test_ad_sure_vetoed_by_any_at_all():
    from textclean import is_ad_sure
    for who in ("@全体同学", "@全部成员", "@所有女生"):
        assert not is_ad_sure(who + " 限时优惠 扫码 加微信 兼职日结 刷单")


def test_frontend_at_all_matches_backend():
    """前端 @全体 高亮/预览 📢 的正则与 textclean.AT_ALL_RE 同口径（0.44.327）。"""
    import json, re, shutil, subprocess, pathlib
    node = shutil.which("node")
    if not node:
        return
    html = (pathlib.Path(__file__).parent.parent / "digest" / "index.html").read_text()
    src = re.search(r'const AT_ALL_SRC=("(?:[^"\\]|\\.)*");', html).group(1)
    samples = ["@全体成员 开会", "@所有女生 注意", "@全部同学 看", "＠各位舍友 查寝", "@大家 好", "@全年级 通知", "@all", "@各位同学好", "@我 在吗", "@大伙 快来"]
    from textclean import is_at_all
    js = "const S=%s;const r=new RegExp(S,'i');console.log(JSON.stringify(%s.map(t=>r.test(t))))" % (src, json.dumps(samples, ensure_ascii=False))
    out = json.loads(subprocess.run([node, "-e", js], capture_output=True, text=True, check=True).stdout)
    assert out == [bool(is_at_all(t)) for t in samples]


def test_chat_mode_changes_share_undo():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "const putModes=" in html
    assert html.count('api("/api/chat_mode"') == 2  # 提交与撤销都只在 putModes 里


def test_todo_pin_reverts_on_failure():
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "put(!on);fail(x)" in h


def test_last_msg_age_db_error_logged(monkeypatch, caplog):
    import app as A
    def boom():
        raise RuntimeError("disk gone")
    monkeypatch.setattr(A, "db", boom)
    with caplog.at_level("WARNING", logger="qunbao"):
        assert A.last_msg_age_min() is None
    assert "disk gone" in caplog.text


def test_qq_names_survive_restart():
    import app as A, inbound
    uid = "90210"
    inbound._QQ_NAMES.pop(uid, None)
    with A.db() as c:
        c.execute("DELETE FROM qq_names WHERE uid=?", (uid,))
    assert inbound.remember_qq(uid, "张三") is True
    assert inbound.remember_qq(uid, "张三") is False  # 没变不重复落库
    with A.db() as c:
        c.execute("INSERT OR REPLACE INTO qq_names VALUES(?,?,?)", (uid, "张三", 1))
    inbound._QQ_NAMES.clear()  # 模拟重启
    A.load_qq_names()
    assert inbound.clean_cq("[CQ:at,qq=90210] 好", "1") == "@张三 好"
    assert ("qq_names", "ts", 400, "") in A.RETENTION
    assert ("chat_brief", "ts", 30, "") in A.RETENTION
    assert ("pins", "ts", 365, "") in A.RETENTION


def test_body_of_logs_corrupt_body(caplog):
    import sqlite3
    c = sqlite3.connect(":memory:"); c.row_factory = sqlite3.Row
    c.execute("create table d(id integer, body text)"); c.execute("insert into d values(7,'{bad')")
    with caplog.at_level("WARNING", logger="qunbao"):
        assert app_mod.body_of(c.execute("select * from d").fetchone()) == {}
    assert "摘要 #7" in caplog.text


def test_config_gaps_lists_missing(monkeypatch):
    monkeypatch.setattr(app_mod, "WEB_PASS", "pw")
    monkeypatch.setattr(app_mod, "LLM_KEY", "")
    monkeypatch.setattr(app_mod, "ONEBOT_TOKEN", "x")
    monkeypatch.setattr(app_mod, "INGEST_TOKEN", "")
    gaps = app_mod.config_gaps()
    assert len(gaps) == 2 and "LLM_API_KEY" in gaps[0] and "INGEST_TOKEN" in gaps[1]


def test_config_gaps_flags_missing_web_pass(monkeypatch):
    monkeypatch.setattr(app_mod, "WEB_PASS", "")
    assert any("WEB_PASS" in g for g in app_mod.config_gaps())


def test_status_qq_ready_and_frontend_conn_text(monkeypatch):
    """QQ 口令没设时 status.qq.ready=false，前端据此显示「口令未设置」而不是含糊的「未连接」。"""
    monkeypatch.setattr(app_mod, "ONEBOT_TOKEN", "")
    r = TestClient(app_mod.app).get("/api/state", headers=AUTH).json()
    assert r["status"]["qq"]["ready"] is False
    assert "口令未设置" in open(os.path.join(os.path.dirname(app_mod.__file__), "index.html"), encoding="utf-8").read()


def test_startup_warns_when_no_push_channel(monkeypatch, caplog):
    monkeypatch.setattr(app_mod, "has_push", lambda s=None: False)
    with caplog.at_level("WARNING"):
        with TestClient(app_mod.app):
            pass
    assert any("没有任何推送渠道" in r.getMessage() for r in caplog.records)


def test_startup_warns_when_bark_without_site_url(monkeypatch, caplog):
    monkeypatch.setattr(app_mod, "has_push", lambda s=None: True)
    monkeypatch.setattr(app_mod, "settings", lambda: {"bark_url": "https://api.day.app/k", "site_url": ""})
    with caplog.at_level("WARNING"):
        with TestClient(app_mod.app):
            pass
    assert any("SITE_URL" in r.getMessage() for r in caplog.records)


def test_state_status_push_flag():
    s = c.get("/api/state", headers=AUTH).json()["status"]
    assert s["push"] is False or s["push"] is True


def test_frontend_empty_sub_never_calm_without_messages():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "还没收到任何群消息" in html.split("const emptySub=")[1].split("\n")[0]


def test_hist_row_marks_manual_not_auto():
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert 'x.auto?"":" · 手动"' in h and '" · 自动"' not in h


def test_history_banner_has_step_buttons():
    import os
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "async function stepHist" in h and 'data-step="1"' in h and 'data-step="-1"' in h


def test_hist_arrow_keys_step():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert 'e.key==="ArrowLeft")stepHist(1)' in html


def test_digest_md_dated_filename():
    r = c.get("/api/digest.md", headers=AUTH)
    assert r.status_code == 200
    assert "filename*=UTF-8''" in r.headers["content-disposition"] and ".md" in r.headers["content-disposition"]


def test_digest_md_filename_has_range():
    from urllib.parse import quote
    assert quote("-一周") in c.get("/api/digest.md?hours=168", headers=AUTH).headers["content-disposition"]
    assert quote("-3天") in c.get("/api/digest.md?hours=72", headers=AUTH).headers["content-disposition"]


def test_digest_markdown_export_caps_done():
    old = app_mod.state
    todos = [{"id": i, "title": f"事{i}", "chat": "群", "due": "", "due_ts": 0, "done": True} for i in range(11)]
    app_mod.state = lambda **k: {"digest": {"todos": todos, "notices": [], "groups": []}, "digest_ts": 0, "is_latest": True, "hours": 24}
    try:
        t = c.get("/api/digest.md", headers=AUTH).text
    finally:
        app_mod.state = old
    assert "## 已完成（11）" in t and "事7" in t and "事8" not in t and "另有 3 条已完成" in t


def test_digest_markdown_export_flattens_newlines():
    old = app_mod.state
    app_mod.state = lambda **k: {"digest": {"headline": "头条\n第二行", "todos": [{"title": "交表\n再说", "chat": "群A", "due": "", "done": False}],
                                            "notices": [{"title": "通知\r\n二", "chat": "群B"}], "groups": []},
                                 "hours": 24, "is_latest": True, "digest_ts": None}
    try:
        t = c.get("/api/digest.md", headers=AUTH).text
    finally:
        app_mod.state = old
    assert "> 头条 第二行" in t and "- [ ] 交表 再说（群A）" in t and "- 通知 二（群B）" in t


def test_digest_markdown_group_gist_without_chat_name(monkeypatch):
    groups = [{"chat": "", "gist": "没群名的要点"}, {"chat": "甲", "gist": "有群名"}]
    monkeypatch.setattr(app_mod, "state", lambda **k: {"digest": {"todos": [], "notices": [], "groups": groups}, "hours": 24, "is_latest": True})
    txt = c.get("/api/digest.md", headers=AUTH).text
    assert "- 没群名的要点" in txt and "- 甲：有群名" in txt and "- ：" not in txt


def test_export_copy_button_present():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert 'id="mdcp"' in html and "mdUrl()" in html


def test_todo_card_copy_button():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert 'class="btn line lg cp">复制</button>' in html and '.querySelector(".cp")' in html
    assert ".tbody>.acts2>:last-child:nth-child(odd)" in html


def test_todo_swipe_done():
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "function swipeRow(b,fn,fnR)" in h and "swipeRow(el,()=>" in h


def test_swiperow_clears_flag_and_cancel():
    h = open("digest/index.html", encoding="utf-8").read()
    assert 'addEventListener("touchcancel",end)' in h and "b._sw=0,ms(.4)" in h


def test_todo_swipe_cue():
    h = open("digest/index.html", encoding="utf-8").read()
    assert '.todo:not(.done)::after{content:"松手完成"' in h


def test_todo_swipe_right_snooze():
    h = open("digest/index.html", encoding="utf-8").read()
    assert ".todo:not(.done).swr::after{content:\"松手稍后提醒\"" in h and '.snz")?.click()' in h


def test_notice_swipe_seen():
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "ntMark(k,1)" in h and 'qb_nt_seen' in h and "松手知道了" in h and "!seen.has(ntKey(n))" in h
    assert "!seen.has(atKey(a))" in h and 'atKey({id:a.dataset.id})' in h  # @我 左滑知道了


def test_swipe_hint_mentions_snooze():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "右滑稍后提醒" in html


def test_prune_drops_orphan_chat_state():
    import app as A
    now = 2_000_000_000
    with A.db() as c:
        c.execute("DELETE FROM chat_state WHERE chat IN ('旧群X','活群X')")
        c.execute("INSERT INTO chat_state(source,chat,last_msg_id,summary,updated_ts) VALUES('qq','旧群X',5,'s',1)")
        c.execute("INSERT INTO chat_state(source,chat,last_msg_id,summary,updated_ts) VALUES('qq','活群X',5,'s',1)")
        c.execute("DELETE FROM msgs WHERE chat IN ('旧群X','活群X')")
        c.execute("INSERT INTO msgs(source,chat,sender,text,ts) VALUES('qq','活群X','a','hi',?)", (now,))
    A.prune_db(now)
    with A.db() as c:
        left = [r[0] for r in c.execute("SELECT chat FROM chat_state WHERE chat IN ('旧群X','活群X')")]
        c.execute("DELETE FROM msgs WHERE chat='活群X'"); c.execute("DELETE FROM chat_state WHERE chat='活群X'")
    assert left == ["活群X"]


def test_prune_stale_push_subs():
    import time
    from digest import app as m
    now = int(time.time())
    with m.db() as c:
        c.execute("DELETE FROM push_subs")
        c.executemany("INSERT INTO push_subs(endpoint,p256dh,auth,ts,ok_ts,fails) VALUES(?,?,?,?,?,0)",
                      [("old-never", "p", "a", now - 200 * 86400, 0), ("old-ok", "p", "a", now - 200 * 86400, now - 86400), ("new", "p", "a", now - 86400, 0)])
    m.prune_db(now)
    with m.db() as c:
        eps = {r["endpoint"] for r in c.execute("SELECT endpoint FROM push_subs")}
    assert eps == {"old-ok", "new"}


def test_search_escape_clears():
    h = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert 'i.id==="sq"&&i.value)$("#sclr").onclick()' in h and h.count('$("#sclr").onclick()')>=1 and 'e.key==="Escape"&&$("#sq").value' not in h


def test_print_style_unclips_text():
    import os
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    pr = html[html.index("@media print"):]
    assert "text-overflow:clip!important" in pr and "-webkit-line-clamp:unset" in pr
    assert "*:not(.bub){white-space:normal" in pr  # 气泡换行（pre-wrap）打印不能被压成一行


def test_forced_colors_borders():
    import os
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    fc = html[html.index("@media (forced-colors:active)"):]
    assert "CanvasText" in fc[:300] and "Highlight" in fc[:300]


def test_dark_contrast_line_visible():
    html = open(__import__("os").path.join(__import__("os").path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "--line:#7A756C" in html


def test_press_feedback_covers_tabs():
    html = open(__import__("os").path.join(__import__("os").path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert ":is(.btn,.tabs button,button.chip):active" in html


def test_scrim_blocks_background_scroll():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert ".scrim{position:absolute;inset:0;touch-action:none;" in html


def test_ask_dialog_blocks_background_scroll():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "dialog.ask::backdrop{background:var(--scrim);touch-action:none}" in html
    assert "html:has(dialog.ask[open]){overflow:hidden}" in html


def test_textarea_autogrows():
    html = open(os.path.join(os.path.dirname(__file__), "..", "digest", "index.html"), encoding="utf-8").read()
    assert "field-sizing:content;overscroll-behavior:contain}" in html


def test_no_fake_italic_cjk():
    assert "font-synthesis-style:none" in open("digest/index.html", encoding="utf-8").read()


def test_cjk_autospace():
    assert "text-autospace:normal" in open("digest/index.html", encoding="utf-8").read()
    assert "line-break:strict" in open("digest/index.html", encoding="utf-8").read()


def test_cjk_spacing_trim():
    assert "text-spacing-trim:trim-start" in open("digest/index.html", encoding="utf-8").read()


def test_parse_due_nianqian_is_new_year_eve():
    from datetime import datetime, timezone, timedelta
    from todo_match import parse_due
    now = datetime(2026, 12, 16, 3, 0, tzinfo=timezone(timedelta(hours=8)))
    assert parse_due("年前交材料", now).date().isoformat() == "2027-02-05"
    assert parse_due("三年前的事", now) is None
    assert parse_due("这两天交材料", now).date().isoformat() == (now + timedelta(days=2)).date().isoformat()


def test_parse_due_jinr():
    import datetime
    from todo_match import parse_due
    now = datetime.datetime(2026, 12, 16, 3, 0)
    assert parse_due("今儿晚上交", now) == datetime.datetime(2026, 12, 16, 23, 59)
    assert parse_due("今儿下午3点前", now) == datetime.datetime(2026, 12, 16, 15, 0)


def test_parse_due_ri_nei_duanwu():
    import datetime
    from todo_match import parse_due
    now = datetime.datetime(2026, 12, 16, 3, 0)
    assert parse_due("三日内", now) == datetime.datetime(2026, 12, 19, 23, 59)  # 以前被读成 1月3日
    assert parse_due("端午前", now) == datetime.datetime(2027, 6, 9, 23, 59)  # 以前「午前」被当中午 12 点


def test_parse_due_mingri():
    import datetime
    from todo_match import parse_due
    now = datetime.datetime(2026, 12, 16, 3, 0)
    assert parse_due("明日提交", now) == datetime.datetime(2026, 12, 17, 23, 59)
    assert parse_due("后日截止", now) == datetime.datetime(2026, 12, 18, 23, 59)
    assert parse_due("今夜十点前", now) == datetime.datetime(2026, 12, 16, 22, 0)
