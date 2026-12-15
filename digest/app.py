"""群报：收集 QQ（NapCat / OneBot 11）和微信（通知转发）群消息，用大模型挑出重要的事和待办。"""
from http import HTTPStatus
from starlette.exceptions import HTTPException as StarletteHTTPException
import asyncio, logging, collections, contextlib, hashlib, json, math, os, re, secrets, shutil, unicodedata
from datetime import datetime, timedelta
from urllib.parse import parse_qs, quote, urlsplit
from inbound import norm_ts, cq_images, clean_cq, parse_wx, qq_at_me, text_at_me, remember_qq, replies_to_me, _QQ_NAMES  # noqa: F401 (0.34.37 拆出)

import httpx
import watchdog as _watchdog
from envutil import env_name, env_int, env_float, env_str, env_path, env_url, env_token, norm_url
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import PlainTextResponse, FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

HERE = os.path.dirname(__file__)
VERSION = "0.44.420"




def _secs(t0):
    """自某时刻起经过的秒数（两位小数），整理统计共用。"""
    return round(_clock() - t0, 2)


def _within(ts, secs):
    """距 ts 不足 secs 秒（ts 为 0/None 视为很久以前）。限频、缓存有效期共用。"""
    return _clock() - (ts or 0) < secs

def _jd(x, **kw):
    """落库/导出统一的 JSON 序列化（中文不转义）。"""
    return json.dumps(x, ensure_ascii=False, **kw)


def _s(d, k):
    """取字典字段并规整成字符串（缺失/None 记为空串），入库与解析共用。"""
    return str(d.get(k) or "")


def _now():
    """当前整数秒时间戳，入库/统计共用。"""
    return int(_clock())


def _nowdt():
    """当前本地时区 datetime，统一入口。"""
    return _tznow()


def _dt(ts):
    """时间戳 → 本地时区 datetime，统一入口。"""
    return _tzdt(ts)


def _day0():
    """今天 0 点（本地时区）的整数时间戳。"""
    return int(_nowdt().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def _ymd(ts):
    """时间戳 → 本地时区日期字符串 YYYY-MM-DD。"""
    return _dt(ts).strftime("%Y-%m-%d")


def _today():
    """今天的日期字符串 YYYY-MM-DD（本地时区）。"""
    return _ymd(_clock())


def _age(ts):
    """距 ts 已过去的秒数。"""
    return _clock() - ts
from authutil import ceq as _ceq, tok_hash as _h, basic_creds, client_ip as _client_ip, COOKIE, set_session_cookie  # 0.34.51 拆出


logging.basicConfig(level=logging.INFO, format='%(message)s')  # 0.39.634 日志统一走 logging，docker logs 仍可见
_log = logging.getLogger('qunbao')
from tz import TZ, dt as _tzdt, now as _tznow, clock as _tzclock  # 0.39.627 收敛
_clock = _tzclock
LLM_BASE = env_url("LLM_BASE_URL", "https://api.deepseek.com")
LLM_KEY = env_token("LLM_API_KEY", "")   # 去 Bearer 前缀，否则拼两次会 401
LLM_MODEL = env_name("LLM_MODEL", "deepseek-chat")
NAPCAT_HTTP = env_url("NAPCAT_HTTP", "http://napcat:3000")
NAPCAT_TOKEN = env_token("NAPCAT_TOKEN", "")
WEB_USER = env_str("WEB_USER", "me")
WEB_PASS = env_str("WEB_PASS", "", literal=True)
INGEST_TOKEN = env_token("INGEST_TOKEN", "")
ONEBOT_TOKEN = env_token("ONEBOT_TOKEN", "")
KEEP_DAYS = env_int("KEEP_DAYS", 30, lo=1, unit="d")   # 0 或负数会让清理删光消息
BACKUP_KEEP = env_int("BACKUP_KEEP", 3, lo=1)  # 数据库快照保留份数
NAPCAT_DATA = env_path("NAPCAT_DATA", "/napcat_qq")   # NapCat 的 QQ 数据目录（docker-compose 挂进来），用来清图片缓存
SESSION_DAYS = env_int("SESSION_DAYS", 30, lo=1, unit="d")  # 网页登录保持天数
SESSION_MAX = 20  # 同时保持登录的会话上限；超出的最旧会话被挤下线，被脚本反复登录也不让表无限增长

# 网页「设置」里可以改的项；.env 里的值只作为第一次启动时的默认值
DEFAULTS = {
    "weekly_digest": True,
    "keep_days": KEEP_DAYS,    # 消息保留天数
    "profile": env_str("MY_PROFILE", "", literal=True),
    "my_names": [],            # 我的昵称/群名片：文本里出现 @昵称 就算 @我（微信通知常识别不出）
    "vip": [],                 # 重要的人（昵称/群名片），他们说话一律值得看
    "keywords": ["截止", "ddl", "提交", "开会", "考试", "缴费", "通知", "报名", "@全体成员"],
    "modes": {},               # 每个群怎么盯，键 "来源|群名"：focus 重点盯 / normal 正常 / atonly 只看@我 / off 不看
    "default_mode": "normal",  # 新出现的群默认档位
    "chat_pins": {},           # 手动置顶的群，键 "来源|群名" → 置顶时间；只管列表位置，和档位互相独立
    "modes_tip_done": False,   # 首页「给群分档」引导已处理
    # 以下为 0.30 及以前的旧字段，启动时迁移进 modes 后清空
    "only_mode": False, "allowed": [], "muted": [], "levels": {},
    "digest_hour": env_int("DIGEST_HOUR", 21, lo=0, hi=23),
    "digest_hour2": -1,        # 第二次整理时间（早报+晚报）；-1 = 关闭
    "bark_url": env_url("BARK_URL", ""),   # 例：https://api.day.app/你的key
    "site_url": env_url("SITE_URL", ""),   # 推送点开后跳转的群报地址
    "push_at": True,           # @我 / 重要的人 / 关键词 实时推送
    "push_digest": True,       # 每日总结推送
    "remind_hours": 3,         # 待办截止前几小时推送提醒；0 = 关闭
    "quiet_start": -1,         # 免打扰开始（小时 0-23）；-1 = 关闭
    "quiet_end": 7,            # 免打扰结束（小时）
    "auto_on": True,           # 有新消息自动整理（0.32 起按群近实时触发；旧的 auto_interval>0 迁移为开，0 为关）
}
TAG_SPLIT = r"[,，、;；\n]+"  # 名单拆词分隔符（设置页输入框同值）：粘贴「考试；作业」服务端也拆成两个词，不再留成一个匹配不上的长词
TAG_CAP = 200  # 每个名单最多词数（设置页同值）
TAG_MAX = 40  # 昵称/重要的人/关键词单项限长（设置页输入框同值）：整段粘贴的长文本不会变成一个永远匹配不上、还撑大提示词的「关键词」

MODES = ("focus", "normal", "atonly", "off")
MODE_NAME = {"focus": "重点盯", "normal": "正常", "atonly": "只看@我", "off": "不看"}

def config_gaps() -> list:
    """启动时一眼看出 .env 漏配了什么：没有大模型 key 整理不了，没有口令则 QQ/微信收不进来。"""
    return [n for n, v in (("WEB_PASS（网页登录密码，没设则网页整个打不开）", WEB_PASS), ("LLM_API_KEY（大模型）", LLM_KEY), ("ONEBOT_TOKEN（QQ 接入）", ONEBOT_TOKEN),
                           ("INGEST_TOKEN（微信转发）", INGEST_TOKEN)) if not v]


@contextlib.asynccontextmanager
async def lifespan(_app):
    miss = config_gaps()
    if miss:
        _log.warning("启动自检：%s 没配置（见 .env.example），对应功能暂不可用", "、".join(miss))
    if not has_push():
        _log.warning("启动自检：没有任何推送渠道（Bark 地址没填、也没有设备开网页通知），@我/待办提醒不会推到手机；在设置里填 Bark 地址")
    elif settings().get("bark_url") and not settings().get("site_url"):
        _log.warning("启动自检：Bark 已填但没填群报地址（SITE_URL），点开推送不会跳回群报；在设置里填上服务器地址")
    task = await scheduler()
    hb = _watchdog.start()
    try:
        yield
    finally:
        task.cancel()
        if hb:
            hb.cancel()


app = FastAPI(docs_url=None, redoc_url=None, lifespan=lifespan)
# 首页 200KB+、消息列表也大：大陆服务器无 HTTPS/CDN，压缩后首屏流量降到约 1/4；最后加入 = 最外层，安全头中间件照常生效
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.middleware("http")
async def _sec_headers(request, call_next):
    org = request.headers.get("origin")
    if (request.method in ("POST", "PUT", "PATCH", "DELETE") and org and org != "null"
            and urlsplit(org).netloc != request.headers.get("host", "")
            and not request.url.path.startswith(("/onebot", "/ingest"))):
        return JSONResponse({"detail": "跨站请求已拒绝"}, status_code=403)   # 浏览器从别的网站发来的改动请求（CSRF 纵深防御，同源 Origin 才放行）
    try:
        r = await call_next(request)
    except Exception:  # 未预料的错：记一行带路径的日志，回中文 JSON，并照样带上安全头/不缓存（框架默认的 500 是纯文本且绕过这些头）
        _log.exception("未处理的错误 %s %s", request.method, request.url.path)
        r = JSONResponse({"detail": "服务器出了点小问题，稍后再试"}, status_code=500)
    r.headers.setdefault("X-Content-Type-Options", "nosniff")
    r.headers.setdefault("Referrer-Policy", "no-referrer")
    r.headers.setdefault("X-Frame-Options", "DENY")
    r.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'")  # 不依赖内联脚本规则，只堵嵌套/改 base/外发表单
    r.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()")  # 群报用不到的设备权限一律关
    r.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")    # 别的站点用 window.open 打开群报后拿不到它的窗口引用
    r.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")  # 群消息/接口不许被别的站点页面直接嵌入读取
    r.headers.setdefault("X-Robots-Tag", "noindex, nofollow")   # 所有响应（含接口/图标/manifest）都不让搜索引擎收录；页面里的 meta 只管 HTML
    if request.url.path.startswith("/api/") or request.url.path in ("/", "/login"):
        r.headers.setdefault("Cache-Control", "no-store")   # 群消息是私人数据：不留在浏览器/代理缓存里
    return r
_HTTP_ZH = {404: "没有这个页面或内容", 405: "这个地址不支持该操作", 422: "提交的内容格式不对", 429: "操作太频繁，稍后再试"}


@app.exception_handler(StarletteHTTPException)
async def _http_err(request, exc):   # 框架自带的英文默认（Not Found / Method Not Allowed）换成中文；业务里自己写的中文 detail 原样保留
    d = exc.detail
    if not isinstance(d, str) or d == HTTPStatus(exc.status_code).phrase:
        d = _HTTP_ZH.get(exc.status_code, d)
    return JSONResponse({"detail": d}, status_code=exc.status_code, headers=getattr(exc, "headers", None))


ARRIVE: dict[int, float] = {}   # 消息 id → 收到的时间（自动整理防抖用；重启后丢失则退回消息 ts）
_WAKE: list = []                # 调度器的 asyncio.Event（收到消息 / 改设置时唤醒）


def wake_auto():
    for ev in _WAKE:
        ev.set()
_group_names: dict[int, str] = {}
_group_miss: dict[int, float] = {}
_group_ts: dict[int, float] = {}
_last_push: dict[str, float] = {}


# ---------------- 存储 ----------------
from store import DB, db  # noqa: F401  存储层见 store.py（建表在 import 时执行）


def settings() -> dict:
    s = dict(DEFAULTS)
    old = kv_json("settings", {})
    if old:
        if "auto_interval" in old and "auto_on" not in old:  # 0.31 及以前：自动整理间隔 → 开关
            old["auto_on"] = _int(old.get("auto_interval")) != 0
        old.pop("auto_interval", None)
        s.update(old)
    return s


def clean_settings(s: dict) -> dict:
    """设置落库前的统一收敛：开关/数字/小时/地址/名单/档位字典，脏值一律回到合法范围（save_settings 只管合并与落库）。"""
    for k in ("auto_on", "weekly_digest", "push_at", "push_digest", "modes_tip_done", "only_mode"):  # 开关类统一成真布尔（客户端传 "false"/0 也不会被当成开）
        v = s.get(k)
        s[k] = (v.strip().lower() not in ("", "0", "false", "no", "off", "null")) if isinstance(v, str) else bool(v)
    s["remind_hours"] = clamp(_int(s.get("remind_hours")) or 0, 0, 168)  # 脏值（空串/文字/过大）不进库，提醒循环才不会被拖崩
    s["keep_days"] = clamp(_int(s.get("keep_days")) or KEEP_DAYS, 1, 3650)  # 保留天数同口径：至少 1 天、至多 10 年
    for k, lo, dflt in (("digest_hour", 0, DEFAULTS["digest_hour"]), ("digest_hour2", -1, -1),
                        ("quiet_start", -1, -1), ("quiet_end", 0, 7)):  # 小时类脏值（空串/越界）收敛到合法范围，调度和免打扰才不会算错
        v = _int(s.get(k))
        s[k] = v if v is not None and lo <= v <= 23 else dflt
    if s["quiet_start"] == s["quiet_end"]:  # 免打扰起止同一刻是零时长，等于没设：收成「关闭」，设置页下拉和摘要都不再显示「免打扰 23–23」
        s["quiet_start"] = -1
    if s["digest_hour2"] == s["digest_hour"]:  # 第二次整理和第一次同一时刻等于没设：收成「关闭」，设置页摘要不再显示「21:00 · 21:00」
        s["digest_hour2"] = -1
    if "bark_url" in s:  # 存的就是清洗后的地址：设置页回显干净，发送时不必再猜；非字符串（列表/数字）不再被 str() 成乱码地址
        s["bark_url"] = bark_mod.norm_bark_url(s["bark_url"]) if isinstance(s["bark_url"], str) and s["bark_url"] else ""
    if "site_url" in s:  # 同 env_url 口径：设置页里漏写 http:// 的跳转地址补全，推送点开才不会失效
        s["site_url"] = norm_url(s.get("site_url"))
    for k in ("my_names", "vip", "keywords"):  # 名单类：脏值（字符串/null/空项/重复）收敛成干净的字符串列表，匹配逻辑才不会对着非列表迭代出错
        raw = s.get(k)
        raw = re.split(TAG_SPLIT, raw) if isinstance(raw, str) else (raw if isinstance(raw, list) else [])
        items = (str(i).strip() for i in raw if i is not None)
        if k == "my_names":  # 昵称里顺手带的 @/＠ 前缀去掉：填「@小李」否则匹配成「@@小李」，永远认不出@我
            items = (i.lstrip("@＠").strip() for i in items)
        s[k] = list(dict.fromkeys(x for x in (i[:TAG_MAX] for i in items) if x))[:TAG_CAP]
    for k in ("allowed", "muted"):  # 旧字段：非列表（脏值）收敛为空，迁移代码迭代时才不会炸
        if not isinstance(s.get(k), list):
            s[k] = []
    s["levels"] = {k: v for k, v in (s["levels"] if isinstance(s.get("levels"), dict) else {}).items() if v in ("important", "atonly")}  # 旧档位字典：只留迁移能认的取值
    s["profile"] = (s["profile"].strip() if isinstance(s.get("profile"), str) else "")[:2000]  # 非字符串（列表/字典/数字）不再被 str() 成乱码塞进提示词
    if s.get("default_mode") not in MODES:
        s["default_mode"] = "normal"
    for k in ("modes", "chat_pins"):  # 字典类：非字典（null/列表）收敛为空，下面 .items() 才不会炸
        if not isinstance(s.get(k), dict):
            s[k] = {}
    s["modes"] = {k: v for k, v in (s.get("modes") or {}).items() if v in MODES and "|" in k}
    s["chat_pins"] = {k: v for k, v in (s.get("chat_pins") or {}).items() if "|" in k and isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)}  # 置顶时间必须是有限数字（True/nan/inf 不算）
    return {k: s[k] for k in DEFAULTS if k in s}  # 库里的未知旧字段不再一路带着走


def store_settings(s: dict):  # 设置落库唯一入口
    kv_set("settings", _jd(s))


def save_settings(new: dict):
    s = settings()
    new = dict(new)
    if "auto_interval" in new and "auto_on" not in new:  # 旧客户端
        new["auto_on"] = _int(new.pop("auto_interval")) != 0
    for k, v in new.items():
        if k in DEFAULTS:
            s[k] = v
    s = clean_settings(s)
    store_settings(s)
    wake_auto()  # 设置变了：解除「余额不足 / 密钥错误」的暂停，马上看一眼
    return s


# ---------------- 登录（网页登录页 + Cookie 会话；也兼容 Basic Auth 给脚本用）----------------
_fails: dict[str, list] = {}


def _pw_tag() -> str:  # 改了 WEB_PASS 之后，旧会话全部失效
    return _h("pw:" + WEB_USER + ":" + WEB_PASS)[:16]


def _lock_wait(ip: str) -> int:
    """10 分钟内密码错 8 次就先锁住（登录页和 Basic 共用一本账，防脚本暴力猜）；返回还要等的秒数，没锁返回 0。"""
    now = _clock()
    if len(_fails) > 1000:  # 被扫时 IP 很多：整本清掉过期记录
        for k in [k for k, v in _fails.items() if not v or now - v[-1] >= 600]:
            _fails.pop(k, None)
        trim_oldest(_fails, {k: v[-1] for k, v in _fails.items()}, cap=1000)  # 全是新错也封顶
    fails = [t for t in _fails.get(ip, []) if now - t < 600]
    if fails:
        _fails[ip] = fails
    else:
        _fails.pop(ip, None)  # 过期的记录顺手清掉，不让字典越长越大
    if len(fails) < 8:
        return 0
    return max(1, int(600 - (now - fails[0])))  # 8 条里最早的一条滑出 10 分钟窗口就解锁


def _locked(ip: str) -> bool:
    return _lock_wait(ip) > 0


def _locked_exc(ip: str) -> HTTPException:
    """锁定时统一回 429：中文提示 + 标准 Retry-After 秒数（脚本/反代据此退避，不再空撞）。"""
    return HTTPException(429, _lock_msg(ip), headers={"Retry-After": str(_lock_wait(ip))})


def _lock_msg(ip: str) -> str:
    """锁定提示带上还要等几分钟，不让人对着“10 分钟”干猜。"""
    return f"错太多次了，约 {-(-_lock_wait(ip) // 60)} 分钟后再试"


_bg: set = set()  # 补发任务的强引用：事件循环只弱引用 task，不留着可能被回收而没跑完


def hold(coro, pool: set) -> None:
    """后台任务统一入口：放进 pool 留强引用（事件循环只弱引用，会被回收），结束自动移除。"""
    t = asyncio.get_running_loop().create_task(coro)
    pool.add(t)
    t.add_done_callback(pool.discard)


def later(delay: float, make) -> None:
    """delay 秒后跑 make() 返回的协程（推送补发）；失败只记日志，不让异常变成无人认领的 task 报错。"""
    async def run():
        await asyncio.sleep(delay)
        try:
            await make()
        except Exception:
            _log.exception("延迟任务失败")
    hold(run(), _bg)


def _fail(ip: str) -> None:  # 记一次口令错；只留最近 8 条（够判锁定），长时间被扫也不涨内存
    _fails[ip] = (_fails.get(ip, []) + [_clock()])[-8:]


_tok_log: dict[str, dict] = {"QQ": {"bad": [], "ok": 0}, "微信": {"bad": [], "ok": 0}}
TOK_BAD_N = 5


def _tok_note(ch: str, ok: bool) -> None:
    """记转发口令校验结果（只在内存里，每路最多留 TOK_BAD_N 条错误时间）。"""
    d = _tok_log[ch]
    if ok:
        d["ok"] = _clock()
    else:
        d["bad"] = (d["bad"] + [_clock()])[-TOK_BAD_N:]


def token_rejected():
    """某一路转发连续被口令拒绝：30 分钟内错 5 次以上、且这 30 分钟里没有一次口令对的请求，返回通道名，否则 None。
    有对的请求夹在中间说明只是外面有人在扫，不算转发配置错了。"""
    now = _clock()
    for ch, d in _tok_log.items():
        bad = [t for t in d["bad"] if now - t < 1800]
        if len(bad) >= TOK_BAD_N and now - d["ok"] >= 1800:
            return ch
    return None


def _token_gate(req: Request, tok: str, want: str, ch: str) -> None:
    """/onebot 与 /ingest 共用的口令校验：和登录同一本错误账，8 次错就锁 10 分钟（公网 IP 无 HTTPS 时防扫口令）。"""
    ip = _client_ip(req)
    if _locked(ip):
        _tok_note(ch, False)
        raise _locked_exc(ip)
    if not want or not _ceq(tok, want):
        _fail(ip)
        _tok_note(ch, False)
        raise HTTPException(401, "口令不对")
    _tok_note(ch, True)


def _basic_ok(req: Request) -> bool:
    cr = basic_creds(req.headers.get("authorization", ""))
    if not cr:
        return False
    ip = _client_ip(req)
    if _locked(ip):
        return False
    if _ceq(cr[0], WEB_USER) and _ceq(cr[1], WEB_PASS):
        return True
    _fail(ip)
    return False


def session_count() -> int:
    """当前仍有效的网页登录数（设置页「账号」摘要用）。"""
    with db() as c:
        return c.execute("SELECT COUNT(*) FROM sessions WHERE exp>?", (_now(),)).fetchone()[0]


def _session_ok(req: Request, resp: Response | None = None) -> bool:
    tok = req.cookies.get(COOKIE, "")
    if not tok:
        return False
    now = _now()
    with db() as c:
        r = c.execute("SELECT exp, pw FROM sessions WHERE h=?", (_h(tok),)).fetchone()
        if not r or r["exp"] < now or r["pw"] != _pw_tag():
            return False
        # 滑动续期：一直在用就一直保持登录，超过一天没续才写一次库
        if r["exp"] - now < SESSION_DAYS * 86400 - 86400 and resp is not None:
            c.execute("UPDATE sessions SET exp=? WHERE h=?", (now + SESSION_DAYS * 86400, _h(tok)))
            _set_cookie(resp, tok, req)
    return True


def _set_cookie(resp: Response, tok: str, req: Request):
    set_session_cookie(resp, tok, req, SESSION_DAYS)


def auth(req: Request, resp: Response):
    if not WEB_PASS:
        raise HTTPException(500, "请先在 .env 里设置 WEB_PASS")
    if _session_ok(req, resp) or _basic_ok(req):
        return
    raise HTTPException(401, "未登录")


# ---------------- 推送（Bark，iPhone 上收通知）----------------
def ckey(source, chat) -> str:
    return f"{source or 'QQ'}|{chat}"


def _legacy_mode(chat, s):
    if s.get("only_mode"):
        if chat not in (s.get("allowed") or []):
            return "off"
    elif chat in (s.get("muted") or []):
        return "off"
    return {"important": "focus", "atonly": "atonly"}.get((s.get("levels") or {}).get(chat), None)


def chat_mode(source, chat, s) -> str:
    """这个群怎么盯。按 (来源, 群名) 区分：QQ 和微信的同名群互不影响。"""
    m = (s.get("modes") or {}).get(ckey(source, chat))
    if m in MODES:
        return m
    return _legacy_mode(chat, s) or s.get("default_mode") or "normal"


def in_digest(source, chat, s) -> bool:
    """进不进整理（送不送模型）：只看@我 和 不看 都不进。"""
    return chat_mode(source, chat, s) in ("focus", "normal")


def migrate_modes():
    """0.30 → 0.31：旧的屏蔽/白名单/级别（按群名）迁移成每个 (来源, 群) 一档；已有的群全部写明档位，
    之后「新群默认档位」只影响真正新出现的群。"""
    s = settings()
    if s.get("modes_migrated"):
        return 0
    with db() as c:
        pairs = c.execute("SELECT DISTINCT source, chat FROM msgs").fetchall()
    modes = dict(s.get("modes") or {})
    for r in pairs:
        k = ckey(r["source"], r["chat"])
        if k not in modes:
            modes[k] = _legacy_mode(r["chat"], s) or "normal"
    s.update(modes=modes, only_mode=False, allowed=[], muted=[], levels={}, modes_migrated=True)
    store_settings(s)
    return len(pairs)


def set_modes(pairs, mode):
    s = settings()
    modes = dict(s.get("modes") or {})
    for src, chat in pairs:
        modes[ckey(src, chat)] = mode
    s["modes"] = modes
    store_settings(s)
    return s


def _held_get() -> list:
    """读攒着的推送；库里数据损坏（不是列表、条目缺标题正文）时只丢坏的，不让起床合并推送整个崩掉。"""
    h = kv_json("held", [])
    return [x for x in h if isinstance(x, (list, tuple)) and len(x) >= 2] if isinstance(h, list) else []


from quiet import in_quiet, quiet_hours, remind_start  # noqa: E402 (0.34.53 拆出)


def _held_put(held: list, cap: int = 50):
    """攒着的推送落库：满了就挤掉最旧的普通消息（没有普通的才挤最旧的），紧急和最新的不丢——起床后最该看到的是它们。新增和发送失败放回共用这一处。"""
    held = list(held)
    while len(held) > cap:
        i = next((k for k, x in enumerate(held[:-1]) if not (len(x) > 2 and x[2] == "timeSensitive")), 0)
        held.pop(i)
    kv_set("held", _jd(held))


def _held_add(title: str, body: str, level: str):
    _held_put(_held_get() + [[title, body, level, _now()]])  # 第 4 项是攒下的时刻，起床后合并推送里每条带「几点来的」


def _held_at(ts: float) -> str:
    """攒下时刻的写法：今天的只写「02:13 」，不是今天的（免打扰跨天，如周末整天）写「昨天 23:50 」/「12-10 08:00 」，别让隔天的消息看着像刚来的。"""
    d, n = _dt(ts), _dt(_now())
    days = (n.date() - d.date()).days
    return ("" if days <= 0 else "昨天 " if days == 1 else d.strftime("%m-%d ")) + d.strftime("%H:%M") + " "


def _held_body(items: list, limit: int = 300, stamps: dict | None = None) -> str:
    """免打扰攒下的推送合成一条正文：相同的只留一条并标 ×N，超长按整条截断并写明还有几条，不在句子中间切断。"""
    cnt: dict = {}
    for it in items:
        cnt[it] = cnt.get(it, 0) + 1
    stamps = stamps or {}
    lines = [f"· {_held_at(stamps[(t, b)]) if stamps.get((t, b)) else ''}{t}：{b}" + (f" ×{cnt[(t, b)]}" if cnt[(t, b)] > 1 else "") for t, b in cnt]
    out = []
    for i, ln in enumerate(lines):
        ln = ln if len(ln) <= limit else ln[:limit - 1] + "…"  # 单条自己就超长（第一条不受下面的整条截断约束）也要截，别让一条长消息撑满整条推送
        tail = f"\n…另有 {len(lines) - i} 条，点开看" if i < len(lines) else ""
        if sum(len(x) + 1 for x in out) + len(ln) > limit and out:
            return "\n".join(out) + tail
        out.append(ln)
    return "\n".join(out)[:limit + 40]


_held_fail_at = 0.0
HELD_RETRY_SECS = 300


async def flush_held():
    """免打扰结束后，把攒着的推送合并成一条发出。没发出去会隔 5 分钟再试，Bark 不通时不每分钟敲一次。"""
    global _held_fail_at
    items = _held_get()
    if not items:
        return 0
    if not has_push():  # 推送渠道全被关掉了：攒着的是旧消息，别留到以后重新配置时突然冒出一条过期的合并推送
        kv_set("held", "[]")
        return 0
    if in_quiet(settings()) or _within(_held_fail_at, HELD_RETRY_SECS):
        return 0
    kv_set("held", "[]")
    raw = items
    n_urgent = sum(len(x) > 2 and x[2] == "timeSensitive" for x in items)
    urgent = n_urgent > 0  # 免打扰期间有紧急的，合并后仍按紧急推（旧数据无此字段按普通）
    items = [tuple(x[:2]) for x in sorted(items, key=lambda x: not (len(x) > 2 and x[2] == "timeSensitive"))]  # 紧急的排前面，正文被截断时最该看的不会被挤到「另有 N 条」里（sorted 稳定，同级保持时间序）
    stamps: dict = {}
    for x in raw:  # 同一条重复多次只标第一次来的时刻
        if len(x) > 3 and isinstance(x[3], (int, float)):
            stamps.setdefault(tuple(x[:2]), x[3])
    body = _held_body(items, stamps=stamps)
    try:
        title = f"免打扰期间 {len(items)} 条消息" + ("（全部紧急）" if n_urgent == len(items) > 1 else f"（{n_urgent} 条紧急）" if n_urgent else "")
        if len(set(items)) == 1:  # 只攒了一条（或几条完全相同）：标题直接用它自己（带「免打扰期间」前缀），别写成看不出内容的「1 条消息」
            title, body = f"免打扰期间 · {items[0][0]}" + (f" ×{len(items)}" if len(items) > 1 else ""), (_held_at(stamps[items[0]]) if stamps.get(items[0]) else "") + items[0][1]  # 正文开头带到达时刻，和多条合并时一致
        ok = await push(title, body, force=True, test=True,
                        level="timeSensitive" if urgent else "active", url="/#view/msgs")  # 点开直接进原文看漏了什么，不停在首页
    except Exception:  # 发送途中抛异常也按没发出去处理，攒着的消息不能因此丢
        _log.exception("免打扰攒的消息合并推送抛异常，放回下一轮再发")  # 留日志：否则起床后没收到汇总也查不出原因
        ok = False
    if not ok:  # 没发出去（Bark 暂时不通）：放回去下一轮再发，别让起床后最该看的合并推送悄悄丢了
        _held_put(raw + _held_get())  # 放回也守 50 条上限，Bark 长时间不通时不会越攒越多
        _held_fail_at = _clock()
        return 0
    _held_fail_at = 0.0
    return len(items)


def has_push(s=None) -> bool:
    """有没有任何推送渠道：Bark 地址，或至少一台设备开了网页通知（Web Push）。"""
    s = s or settings()
    return bool(s.get("bark_url")) or push_sub_count() > 0


def chat_path(key: str) -> str:
    """某个群的推送点开后进这个群：/#chat/来源/群名"""
    if "|" not in (key or ""):
        return "/"
    src, ch = key.split("|", 1)
    return "/#chat/" + {"QQ": "qq", "微信": "wx"}.get(src, quote(src, safe="")) + "/" + quote(ch, safe="")


PUSH_FAIL_SHOW = 3


def push_track(ok):
    """记连续推送失败次数（真发送才算；免打扰攒着不算）：Bark 地址失效/服务不通时手机一直收不到提醒，用户却毫无察觉。"""
    if ok:
        if kv_get("push_fail"):
            kv_set("push_fail", "")
    else:
        kv_set("push_fail", str(kv_int("push_fail") + 1))


def push_fail_count():
    """连续失败达到 3 次才算「推送不通」，偶发抖动不吓人；成功一次清零。"""
    n = kv_int("push_fail")
    return n if n >= PUSH_FAIL_SHOW else 0


async def push(title: str, body: str, key: str = "", force=False, test=False, level: str = "active", gap: int = 60,
               url: str = "", tag: str = "", web: bool = True, bark: bool = True, _retrying: bool = False):
    """同时发 Bark 和 Web Push（主屏幕网页 App 的原生通知），哪个配了发哪个。
    level：timeSensitive（@我、快截止，专注模式也能响）/ active / passive（只进通知中心，不响不震；Web Push 不发）。
    url：点开后打开的群报内地址（/#todo/12、/#chat/qq/群名）；不给就按 key 跳到群。
    免打扰期间攒进数据库（重启不丢），到点合并成一条。"""
    s = settings()
    if not has_push(s):
        return False
    if not test and in_quiet(s):
        _held_add(title, body, level)
        return False
    if key and not force and _within(_last_push.get(key), gap):  # 同一个群限频
        return False
    trim_oldest(_last_push, _last_push)  # 限频表只需记最近的
    _last_push[key] = _clock()
    path = url or chat_path(key)
    ok_b = ok_w = False
    if bark:
        ok_b = await send_bark(s.get("bark_url"), title, body, level, s.get("site_url") or "", path, open_todo_count(s),
                                 key.split("|", 1)[1] if "|" in key else "", dedupe=not test, once=test)  # 按群分组，iOS 通知中心里同群叠在一起
    if web and level != "passive":
        ok_w = await webpush_all({"title": title[:60], "body": body[:300], "url": path, "tag": tag or key or "",
                                  "badge": open_todo_count(s)}, urgent=level not in ("active", "passive")) > 0
    if not test:
        push_track(ok_b or ok_w)
    if not (ok_b or ok_w):
        if key:
            _last_push.pop(key, None)  # 没送达就不占限频名额，下一条同群消息可以马上再试
        if level == "timeSensitive" and not test and not _retrying:  # 紧急的 30 秒后再补发一次
            later(30, lambda: push(title, body, key=key, level=level, force=True, url=url, tag=tag, web=web, bark=bark, _retrying=True))
    return ok_b or ok_w


# 传输层见 webpush.py / bark.py
from bark import send_bark
import bark as bark_mod
import webpush as _wp
_wp.bind(lambda: db(), lambda k: kv_get(k))
from webpush import vapid_keys, webpush_all, VAPID_SUB  # noqa: F401


def push_sub_count() -> int:
    with db() as c:
        return c.execute("SELECT COUNT(*) FROM push_subs").fetchone()[0]


def open_todo_count(s=None) -> int:
    """主屏幕图标角标：还没完成的待办数（不看 / 只看@我 的群不算）。"""
    s = s or settings()
    with db() as c:
        rows = c.execute("SELECT source, chat, COUNT(*) n FROM items WHERE kind='todo' AND status='open' "
                         "GROUP BY source, chat").fetchall()
    return sum(r["n"] for r in rows if in_digest(r["source"], r["chat"], s))


def was_pushed(keys) -> bool:
    keys = [k for k in keys if k]
    if not keys:
        return False
    with db() as c:
        return c.execute(f"SELECT 1 FROM pushed WHERE k IN ({','.join('?' * len(keys))}) LIMIT 1", keys).fetchone() is not None


def mark_pushed(keys):
    now = _now()
    with db() as c:
        c.executemany("INSERT OR REPLACE INTO pushed(k,ts) VALUES(?,?)", [(k, now) for k in keys if k])


async def push_msg(mid: int, *a, **k):
    """即时推送一条消息（@我 / 重点群…）。推了（或免打扰攒着了）就记下消息 id，之后整理成待办时不再推第二遍。"""
    ok = await push(*a, **k)
    if ok or in_quiet(settings()):
        mark_pushed([f"msg:{mid}"])
    return ok


async def push_new_todos(todos, s=None, _retry: bool = False) -> bool:
    """自动整理出新待办：每件事只推一次；它来自的那条消息已经即时推过（@我）就不再推。
    一件：标题 = 群名，正文 = 事项一句话，点开定位到这件待办；多件合并成一条。"""
    s = s or settings()
    if _retry and todos:  # 补发时这些事可能已被勾掉/删了，别再打扰
        with db() as c:
            alive = {r[0] for r in c.execute(
                f"SELECT id FROM items WHERE status='open' AND id IN ({','.join('?' * len(todos))})", [t.get("id") for t in todos])}
        todos = [t for t in todos if t.get("id") in alive]
    fresh = []
    for t in todos:
        if not t.get("id") or was_pushed([f"item:{t['id']}"]):
            continue
        mids = [f"msg:{m}" for m in _s(t, "msg_ids").split() if m.isdigit()]
        mark_pushed([f"item:{t['id']}"])
        if mids and was_pushed(mids):
            continue
        fresh.append(t)
    if not fresh:
        return False
    title, body, url, lvl = todo_push_card(fresh)
    ok = await push(title, body, force=True, level=lvl, url=url, tag=f"todo-{fresh[0]['id']}")
    if not ok and _retry:
        _log.warning("新待办推送补发仍失败，放弃（%d 件）：%s", len(fresh), title)
    if not ok and not _retry and lvl != "timeSensitive" and has_push(s) and not in_quiet(s):  # 没送达（网络抖动）：撤销已推标记，60 秒后补一次，别让新待办悄悄丢掉（紧急的 push() 自己 30 秒后补，这里不再叠一次免得重复推）
        with db() as c:
            c.executemany("DELETE FROM pushed WHERE k=?", [(f"item:{t['id']}",) for t in fresh])
        later(60, lambda: push_new_todos(fresh, s, _retry=True))
    return ok


def hit_reason(chat, sender, text, at_me, s, source="QQ"):
    """要不要即时推送，返回 (原因, Bark 级别) 或 None。不看的群一律不推；只看@我 只推 @我/@全体；广告不推。"""
    mode = chat_mode(source, chat, s)
    if mode == "off":
        return None
    if at_me:
        return ("@全体" if is_at_all(text) else "@你"), "timeSensitive"
    if mode == "atonly" or AD_RE.search(text):
        return None
    if sender and any(v and v in sender for v in s["vip"]):
        return "重要的人", "active"
    hits = [k for k in s["keywords"] if k and k.lower() in text.lower()]
    if hits:
        return "关键词「" + "、".join(hits[:2]) + "」", "passive"  # 关键词命中只进通知中心，不响不震
    if mode == "focus" and KEY_RE.search(text) and not PLACEHOLDER_RE.match(text):
        return "重点群", "active"
    return None


def mentions_me(text, s) -> bool:  # 判定逻辑在 inbound.text_at_me（@我族一处）；这里只取设置里的昵称
    return text_at_me(text, s.get("my_names"))


_INVIS = re.compile("[\u200b-\u200f\u2028\u2029\u202a-\u202e\u2060\ufeff\x00-\x08\x0b\x0c\x0e-\x1f]")


def _clean(v) -> str:  # 入库口统一去零不可见/控制字符：同名群不再因隐形字符被拆开，标题不再带乱码方块
    return _INVIS.sub("", str(v or ""))


def _name(v, n):
    return " ".join(str(v or "").split())[:n]


async def save(source, chat, sender, text, ts=None, at_me=False, imgs="", dedup=False, mid=""):
    source, chat, sender = _clean(source), _clean(chat), _clean(sender)
    text = _clean(text).strip()  # 非字符串正文（数字/列表）也不抛错
    if not text:
        return
    chat = _name(chat, 60) or "未知群"  # 群名/发送人/来源是各入口共用的入库口：折空白、限长、空群名不写成空串
    sender = _name(sender, 60)
    source = _name(str(source or "").replace("|", " "), 20) or "未知来源"  # 「|」是 来源|群名 键的分隔符
    imgs = _clean(imgs)  # 图片字段同走入库口清洗，脏值不进库
    if dedup:  # 通知转发常会重复推同一条：2 分钟内同内容去重；用清洗后的值比，才和库里存的口径一致
        with db() as c:
            if c.execute("SELECT 1 FROM msgs WHERE source=? AND chat=? AND sender=? AND text=? AND ts>=?",
                         (source, chat, sender, text[:4000], _now() - 120)).fetchone():
                return False
    s = settings()
    at_me = bool(at_me) or mentions_me(text, s)
    if ckey(source, chat) not in (s.get("modes") or {}):  # 新出现的群：记下默认档位
        s = set_modes([(source, chat)], chat_mode(source, chat, s))
    with db() as c:
        cur = c.execute("INSERT INTO msgs(ts,source,chat,sender,text,at_me,img,mid) VALUES(?,?,?,?,?,?,?,?)",
                        (norm_ts(ts), source, chat, sender, text[:4000], int(at_me), imgs[:2000], _clean(mid)[:40]))
    ARRIVE[cur.lastrowid] = _clock()  # 防抖按「收到的时间」算（消息自带的 ts 可能是对方手机时间）
    wake_auto()
    hit = hit_reason(chat, sender, text, at_me, s, source)
    if hit and s.get("push_at"):
        why, level = hit
        # 标题直接说是什么事：「@你 · 计科2201」+ 原话；非 @我 的每群 10 分钟最多一条
        brief = re.sub(r"\s+", " ", text)[:120]
        later(0, lambda: push_msg(cur.lastrowid, f"{why} · {chat}", f"{sender}：{brief}", key=ckey(source, chat),
                                  level=level, gap=60 if level == "timeSensitive" else 600))
    return True


# ---------------- 收消息 ----------------
GROUP_NAME_TTL = 3600  # 群名缓存 1 小时：群主改了名，最迟一小时后跟上


def rename_chat(source: str, old: str, new: str) -> int:
    """群改名：把旧名下的消息、整理状态、事项、完成/置顶/稍后记录和群档位都改到新名下，
    不然改名后群会拆成两个（旧的一半历史 + 新的一半），待办和档位也对不上。"""
    if not old or not new or old == new:
        return 0
    with db() as c:
        n = c.execute("UPDATE msgs SET chat=? WHERE source=? AND chat=?", (new, source, old)).rowcount
        c.execute("UPDATE items SET chat=? WHERE source=? AND chat=?", (new, source, old))
        for tb in ("todo_done", "pins", "reminded", "snooze"):
            c.execute(f"UPDATE {tb} SET chat=? WHERE chat=?", (new, old))
        cols = "last_msg_id, summary, updated_ts"
        o = c.execute(f"SELECT {cols} FROM chat_state WHERE source=? AND chat=?", (source, old)).fetchone()
        if o:
            t = c.execute(f"SELECT {cols} FROM chat_state WHERE source=? AND chat=?", (source, new)).fetchone()
            if not t:
                c.execute("UPDATE chat_state SET chat=? WHERE source=? AND chat=?", (new, source, old))
            else:  # 新名下已经有状态（改名前后消息交错到过）：水位取小的，宁可多看一遍也不漏
                keep = o if o["updated_ts"] > t["updated_ts"] else t
                c.execute("UPDATE chat_state SET last_msg_id=?, summary=?, updated_ts=? WHERE source=? AND chat=?",
                          (min(o["last_msg_id"], t["last_msg_id"]), keep["summary"], keep["updated_ts"], source, new))
                c.execute("DELETE FROM chat_state WHERE source=? AND chat=?", (source, old))
        c.execute("DELETE FROM chat_brief WHERE source=? AND chat=?", (source, old))  # 速览缓存，重算即可
    s = settings()
    modes = dict(s.get("modes") or {})
    if ckey(source, old) in modes:
        m = modes.pop(ckey(source, old))
        modes.setdefault(ckey(source, new), m)
        s["modes"] = modes
    pins = dict(s.get("chat_pins") or {})
    if ckey(source, old) in pins:
        pins.setdefault(ckey(source, new), pins.pop(ckey(source, old)))
        s["chat_pins"] = pins
    store_settings(s)
    return n


def note_group_name(gid: int, got: str):
    """记下 群号→群名；和上次记的不一样就是改名了，历史跟着搬过去。"""
    k = f"gname:{gid}"
    old = kv_get(k) or f"群{gid}"  # 没记过：可能是以前 NapCat 没查到、消息存在「群123」名下
    if old != got:
        with db() as c:  # 别的群号现在还叫旧名（两个群同名）：不搬，免得把人家的历史抢走
            twin = c.execute("SELECT 1 FROM kv WHERE k LIKE 'gname:%' AND k!=? AND v=?", (k, old)).fetchone()
        if not twin:
            rename_chat("QQ", old, got)
    kv_set(k, got)


def trim_oldest(ref: dict, ts: dict, *also: dict, cap: int = 2000) -> None:
    """外部输入驱动的表统一限长：超过 cap 条时按时间戳丢掉最旧的一半（同步清 also 里的同名键）。"""
    if len(ref) <= cap:
        return
    for k in sorted(ref, key=ts.get)[:len(ref) // 2]:
        for d in (ref, *also):
            d.pop(k, None)


async def group_name(gid: int) -> str:
    fresh = _age(_group_ts.get(gid, _clock())) < GROUP_NAME_TTL
    if gid in _group_names and fresh:
        return _group_names[gid]
    name = _group_names.get(gid) or f"群{gid}"
    if _within(_group_miss.get(gid), 600):  # 查不到的 10 分钟后再试
        return name
    trim_oldest(_group_miss, _group_miss)  # 群号来自外部消息，查询记录表限长
    _group_miss[gid] = _clock()
    try:
        h = {"Authorization": f"Bearer {NAPCAT_TOKEN}"} if NAPCAT_TOKEN else {}
        async with httpx.AsyncClient(timeout=5) as cl:
            r = await cl.post(f"{NAPCAT_HTTP}/get_group_info", json={"group_id": gid}, headers=h)
            got = (r.json().get("data") or {}).get("group_name")
        if got:  # 只缓存查到的真名；查不到时下次再查，不要永远显示成「群123」
            got = str(got).strip() or got
            note_group_name(gid, got)
            trim_oldest(_group_ts, _group_ts, _group_names)  # 群名缓存同样限长
            _group_names[gid] = name = got
            _group_ts[gid] = _clock()
    except Exception as e:  # 查群名失败不影响主流程，但留一行日志便于排查 NapCat 连通性
        _log.warning('group_name(%s) 查询失败: %s', gid, e)
    return name


# ---------------- 旧图片换新链接（不存图） ----------------
# QQ 新版图片链接 multimedia.nt.qq.com.cn/download?appid=..&fileid=..&rkey=.. 里的 rkey 几小时就过期，
# 图片本身还在 QQ 服务器上。向 NapCat 要一个当前有效的 rkey 换进去就能再看，服务器一张图都不用存。
_RKEY = {"ts": 0.0, "group": "", "private": ""}


async def fresh_rkeys(force=False):
    if not force and _within(_RKEY["ts"], 1800) and (_RKEY["group"] or _RKEY["private"]):
        return _RKEY
    h = {"Authorization": f"Bearer {NAPCAT_TOKEN}"} if NAPCAT_TOKEN else {}
    async with httpx.AsyncClient(timeout=6) as cl:
        for api in ("nc_get_rkey", "get_rkey"):
            try:
                r = await cl.post(f"{NAPCAT_HTTP}/{api}", json={}, headers=h)
                data = r.json().get("data") or []
            except Exception as e:
                _log.warning("NapCat %s 请求失败: %s", api, e)
                continue
            got = {}
            for x in data if isinstance(data, list) else []:
                k = _s(x, "rkey").replace("&rkey=", "").lstrip("&")
                if k and x.get("type") in ("group", "private"):
                    got[x["type"]] = k
            if got:
                _RKEY.update(ts=_clock(), **got)
                return _RKEY
    return _RKEY


def swap_rkey(url: str, keys: dict) -> str:
    m = re.match(r"^https://multimedia\.nt\.qq\.com\.cn/download\?([^#\s]+)$", url or "")
    if not m:
        return ""
    q = parse_qs(m.group(1))
    key = keys.get("private" if (q.get("appid") or [""])[0] == "1406" else "group") or keys.get("group") or keys.get("private")
    if not key or not q.get("fileid"):
        return ""
    return re.sub(r"([?&])rkey=[^&]*", lambda mm: mm.group(1) + "rkey=" + key, url) if "rkey=" in url else url + "&rkey=" + key


@app.get("/api/img_fresh", dependencies=[Depends(auth)])
async def img_fresh(u: str, retry: int = 0):
    """图片链接过期时前端来要新链接；只换 QQ 官方图片域名的 rkey，换不了返回空（前端显示「图片已失效」）。"""
    keys = await fresh_rkeys(force=bool(retry))
    return {"url": swap_rkey(u, keys)}


async def read_body(req: Request, limit: int = 256 * 1024) -> bytes:
    """入口统一读请求体：先看声明长度再读，超限 413（/onebot 与 /ingest 共用）。"""
    try:
        if (_int(req.headers.get("content-length")) or 0) > limit:
            raise HTTPException(413, "内容太大")
    except ValueError:
        raise HTTPException(400, "长度无效")
    body = await req.body()
    if len(body) > limit:
        raise HTTPException(413, "内容太大")
    return body


async def json_obj(req: Request) -> dict:
    """登录后 POST 接口统一取 JSON 对象：坏 JSON / 非对象 一律 400，不再 500。"""
    try:
        d = json.loads(await read_body(req))
    except ValueError:
        raise HTTPException(400, "请求不是有效 JSON")
    if not isinstance(d, dict):
        raise HTTPException(400, "请求应为 JSON 对象")
    return d


def dicts(v) -> list:
    """请求里本该是「对象数组」的字段：不是数组就当空，数组里混进的非对象丢掉。"""
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


from qq_notice import describe as describe_notice  # noqa: E402


async def qq_private_notice(e: dict, kind: str, uid: str, me: str):
    """NapCat 的私聊通知（没有 group_id）：老师/辅导员发文件、戳你、成为好友、私聊撤回；一律记成私聊里@我的系统提示。"""
    other = uid not in ("0", "None", "", me)
    who = _QQ_NAMES.get(uid) or uid
    chat = f"私聊·{who}"
    if kind == "friend_recall" and e.get("message_id"):
        await qq_recall(e)
    elif kind == "offline_file" and isinstance(e.get("file"), dict) and other:
        # NapCat 只发 notice 不发消息：记成「[文件]文件名」
        name = _s(e["file"], "name").strip()
        if name:
            await save("QQ", chat, who, f"[文件]{name[:60]}", e.get("time"), True, dedup=True)
    elif kind == "notify" and e.get("sub_type") == "poke" and str(e.get("target_id")) == me and other:
        # 辅导员/同学戳一下多半在催你，与群里被戳同样记成@我的系统提示
        await save("QQ", chat, "系统", f"[系统]{who}戳了你一下", e.get("time"), True, dedup=True)
    elif kind == "friend_add" and other:
        # 你同意了好友申请：此后私聊才会有消息，先记一条接上申请那条
        await save("QQ", chat, "系统", "[系统]你们已成为好友", e.get("time"), True, dedup=True)


async def qq_recall(e: dict):
    """有人撤回：发错的截止时间/群号别留在原文里；已入库的这条改成「撤回了一条消息」并清掉@我标记（否则原文/群列表留着空的红点；按噪音处理，已生成的待办不动）。"""
    with db() as c:
        c.execute("UPDATE msgs SET text='撤回了一条消息', img='', at_me=0 WHERE source='QQ' AND mid=?", (str(e["message_id"]),))


async def qq_notice(e: dict):
    """NapCat 的群通知：只挑对用户有用的补进原文（群文件上传、自己被禁言/解禁/被踢出群/管理员变动、全员禁言），其余忽略；私聊通知见 qq_private_notice。"""
    gid = int_or(e.get("group_id"))
    kind, uid, me = e.get("notice_type"), str(e.get("user_id")), str(e.get("self_id"))
    if not gid:
        await qq_private_notice(e, kind, uid, me)
        return
    hit = describe_notice(e, me, _QQ_NAMES.get(uid) or uid)
    if hit:
        sender, txt, at = hit
        await save("QQ", await group_name(gid), sender, txt, e.get("time"), at, dedup=True)
    elif kind == "notify" and e.get("sub_type") == "group_name" and _s(e, "name_new").strip():
        # 群改名：立刻换名并把历史搬到新名下，不等群名缓存过期（期间新消息会散落成两个群）
        new = str(e["name_new"]).strip()
        note_group_name(gid, new)
        _group_names[gid], _group_ts[gid] = new, _clock()
    elif kind == "essence" and e.get("sub_type") == "add" and e.get("message_id"):
        # 群里把某条消息设为精华：多半是管理员标出的重要通知，把原话摘进原文（找不到原消息就不记）
        with db() as c:
            r = c.execute("SELECT text FROM msgs WHERE source='QQ' AND mid=?", (str(e["message_id"]),)).fetchone()
        t = (r[0] if r else "").strip()
        if t and t != "撤回了一条消息":
            await save("QQ", await group_name(gid), "系统", f"[系统]设为精华：{t[:80]}", e.get("time"), dedup=True)
    elif kind == "group_recall" and e.get("message_id"):
        await qq_recall(e)


async def qq_request(e: dict):
    """NapCat 的加好友申请：辅导员/班委/同学加你时附言常带身份，记进私聊原文并@我（邀请你入群也记，别人的加群申请不记）。"""
    kind = e.get("request_type")
    invite = kind == "group" and e.get("sub_type") == "invite" and int_or(e.get("group_id"))
    if not (kind == "friend" or invite) or not e.get("user_id"):
        return
    uid = str(e["user_id"])
    who = _QQ_NAMES.get(uid) or uid
    note = _s(e, "comment").strip()[:60]
    what = f"邀请你加入群{int_or(e.get('group_id'))}" if invite else "申请加你为好友"
    await save("QQ", f"私聊·{who}", "系统", f"[系统]对方{what}" + (f"：{note}" if note else ""),
               e.get("time"), True, dedup=True)


@app.post("/onebot")
async def onebot(req: Request):
    if ONEBOT_TOKEN:
        auth = req.headers.get("Authorization", "")
        tok = auth[7:] if auth.lower().startswith("bearer ") else (req.query_params.get("token") or "")
        _token_gate(req, tok, ONEBOT_TOKEN, "QQ")
    e = await json_obj(req)
    if e.get("post_type") == "meta_event":
        kv_set("heartbeat", _now())
        return {}
    handler = {"notice": qq_notice, "request": qq_request}.get(e.get("post_type"))
    if handler:
        try:
            await handler(e)
        except Exception:  # 通知/申请只是补充信息：出错记日志即可，别 500 让 NapCat 反复重投
            _log.exception("QQ %s 事件处理失败", e.get("post_type"))
        return {}
    if e.get("post_type") != "message":
        return {}
    raw = e.get("raw_message", "") or ""
    self_id = str(e.get("self_id", ""))
    at_me = qq_at_me(raw, self_id)
    s = e.get("sender", {}) or {}
    sender = s.get("card") or s.get("nickname") or str(e.get("user_id"))
    nm = s.get("card") or s.get("nickname")
    if remember_qq(e.get("user_id"), nm):
        with db() as c:
            c.execute("INSERT OR REPLACE INTO qq_names VALUES(?,?,?)", (str(e.get("user_id")), str(nm).strip()[:20], int(_now())))
    if e.get("message_type") == "group":
        gid = int_or(e.get("group_id"))
        chat = await group_name(gid) if gid else "QQ群"  # group_id 缺失/脏值：归到「QQ群」，别让 /onebot 500 导致 NapCat 反复重投
    else:
        chat, at_me = f"私聊·{sender}", True
    text = clean_cq(raw, self_id)
    q = re.search(r"\[CQ:reply,[^\]]*?id=(-?\d+)", raw)
    if q and text and not is_noise(text):
        with db() as c:
            r = c.execute("SELECT sender, text FROM msgs WHERE source='QQ' AND mid=?", (q.group(1),)).fetchone()
        quoted = re.sub(r"\s+", " ", (r[1] if r else "") or "").strip()
        if r and replies_to_me(r[0], settings().get("my_names")) and quoted != "撤回了一条消息":
            at_me = True  # 有人引用回复我发的话：QQ 关了自动@时也算@我
        if quoted and quoted != "撤回了一条消息" and len(text) <= 20:
            # 一句很短的回复（「周五可以」「第二个」）单看没头没尾：把被回复那条的开头附在前面，整理和原文才读得懂
            text = f"↩「{quoted[:24]}」{text}"
    await save("QQ", chat, sender, text, e.get("time"), at_me, cq_images(raw), mid=e.get("message_id"))
    return {}


def mark_seen(key):
    kv_set(key, _now())


@app.post("/ingest")
async def ingest(req: Request):
    """通用入口：微信通知转发等。口令放 Header X-Token，或网址 ?token=。JSON 或表单都行。"""
    tok = req.headers.get("X-Token") or req.query_params.get("token") or ""
    _token_gate(req, tok, INGEST_TOKEN, "微信")
    ct = req.headers.get("content-type", "")
    body = await read_body(req)
    raw = body.decode("utf-8", "ignore")
    if "urlencoded" in ct:
        d = {k: v[0] for k, v in parse_qs(raw).items()}
    else:
        try:
            d = json.loads(raw)
        except json.JSONDecodeError:
            d = None
        if not isinstance(d, dict):  # 纯文本（含「123」「true」这类恰好是合法 JSON 的）一律当正文，不拒收
            d = {"content": raw}
    source = str(d.get("source") or "微信").strip()[:20] or "微信"  # 限长：来源名会进状态表和消息库
    if source == "微信":  # 状态页只读 seen_wx；其他来源名不再各写一个永远没人读的 kv 键
        mark_seen("seen_wx")
    p = parse_wx(d)
    if not p:
        return {"ok": True, "skipped": True}
    chat, sender, text, at_me = p
    if await save(source, chat, sender, text, d.get("ts"), at_me, dedup=True) is False:
        return {"ok": True, "dup": True}
    return {"ok": True, "chat": chat, "sender": sender}


@app.get("/api/ingest", dependencies=[Depends(auth)])
def ingest_info():
    return {"token": INGEST_TOKEN, "ready": bool(INGEST_TOKEN)}


# ---------------- 大模型 ----------------
LLM_STATE = {"ok": True, "err": "", "ts": 0, "code": 0}


def kv_get(k, default=None, c=None):
    """kv 读取唯一入口；已持有连接（同一事务/同一快照）时传 c。"""
    if c is None:
        with db() as c:
            return kv_get(k, default, c)
    r = c.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return r["v"] if r else default


def kv_int(k, default=0, c=None):
    """整数型 kv：缺失或被写脏时回 default，不让统计/水位读取抛 500。"""
    return int_or(kv_get(k, default, c), default)


def kv_json(k, default):
    """JSON 型 kv：缺失/脏值/类型不符一律回 default（调用方拿到的永远是同类型）。"""
    try:
        v = json.loads(kv_get(k, "") or "")
    except ValueError:
        return default
    return v if isinstance(v, type(default)) else default


def kv_set(k, v, c=None):
    """kv 写入唯一入口；已持有连接（同一事务）时传 c。"""
    if c is None:
        with db() as c:
            return kv_set(k, v, c)
    c.execute("INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)", (k, str(v)))


def kv_add(k, n=1):
    with db() as c:
        kv_set(k, kv_int(k, 0, c) + n, c)  # 计数器被写脏了：从 0 重新数，别让收消息的路径 500
LLM_RETRY_WAIT = 2
from ics import build_ics as ics_build, build_ics_many  # noqa: E402
from llm_errors import is_censored, llm_short, REJECT_CODES, LLM_FATAL_CODES  # noqa: E402
from llm_errors import llm_err_text as _llm_err_text  # noqa: E402


def llm_err_text(code: int, text: str) -> str:
    return _llm_err_text(code, text, LLM_MODEL)




LLM_TIMEOUT = env_float("LLM_TIMEOUT", 60, lo=1, hi=600, unit="s")  # 单次调用最多等这么久（以前 180 秒，超时再重试一次，一个群能「正在整理」6 分钟）
LLM_TRIES = 5                 # 429 最多等 4 轮（3/8/20/45 秒，或按服务商的 Retry-After）
LLM_429_WAITS = (3, 8, 20, 45)
LLM_LAST_OK = [0.0]            # 最近一次调用成功的时间：判断「模型是好的，只是拒收这一块」还是「配置错了」
_CALL_TS: collections.deque = collections.deque(maxlen=2000)   # 最近的模型请求时间
LLM_COOL = [0.0]              # 全局冷却到这个时间点：被限流时所有调用一起等，而不是各自继续撞


def llm_err_shown() -> str:
    """首页黄条：要用户动手的错误（余额/密钥/地址）立刻显示；限流、超时这类偶发错误后台自己重试，连续 5 分钟都失败才显示。"""
    if LLM_STATE.get("ok", True) or not LLM_STATE.get("err"):
        return ""
    if LLM_STATE.get("code") in LLM_FATAL_CODES or _age(LLM_STATE.get("fail_since") or _clock()) >= 300:
        return LLM_STATE["err"]
    return ""


def llm_log(kind: str):
    now = _now()
    with db() as c:
        c.execute("INSERT INTO llm_log(ts,kind) VALUES(?,?)", (now, kind))


def llm_calls_since(sec: int = 3600) -> dict:
    with db() as c:
        rows = c.execute("SELECT kind, COUNT(*) n FROM llm_log WHERE ts>=? GROUP BY kind", (_now() - sec,)).fetchall()
    d = {r["kind"]: r["n"] for r in rows}
    return {"total": sum(d.values()), **d}


_THINK_RE = re.compile(r"<think>.*?(?:</think>|\Z)", re.S | re.I)


_LLM_KINDS = (("【群更新】", "chat"), ("【头条】", "head"), ("【问答】", "ask"), ("【群简报】", "brief"))


def _llm_kind(sysm):
    """按系统提示开头判断这次调用属于哪类（统计用）。"""
    return next((v for k, v in _LLM_KINDS if sysm.startswith(k)), "other")


def _llm_success(out_j, kind):
    """一次调用成功后的全部记账：状态恢复、最近成功时间、调用/token 计数、分类日志。"""
    LLM_STATE.update(ok=True, err="", ts=_now(), code=0, fail_since=0)
    LLM_LAST_OK[0] = _clock()
    kv_add("llm_calls", 1)
    kv_add("llm_tokens", _int((out_j.get("usage") or {}).get("total_tokens")) or 0)
    llm_log(kind)


async def _llm_post(body):
    """发一次大模型请求：返回 (去掉思考块的正文, 原始 JSON)；HTTP/格式错误原样抛给 llm() 分类处理。"""
    async with httpx.AsyncClient(timeout=LLM_TIMEOUT) as cl:
        r = await cl.post(f"{LLM_BASE}/chat/completions", json=body,
                          headers={"Authorization": f"Bearer {LLM_KEY}"})
        r.raise_for_status()
        out_j = r.json()
        out = out_j["choices"][0]["message"]["content"]
        if not isinstance(out, str):
            raise ValueError("empty content")
        return _THINK_RE.sub("", out).strip(), out_j  # 推理型模型（R1/Qwen3 等）会把思考过程放进正文，不能当答案或 JSON


async def llm(messages, as_json=False):
    if not LLM_KEY:
        LLM_STATE.update(ok=False, err="还没配置大模型：在 .env 里设置 LLM_API_KEY", ts=_now(), code=-1)
        raise HTTPException(500, "请先在 .env 里设置 LLM_API_KEY", headers={"x-llm-code": "-1"})
    sysm = str((messages or [{}])[0].get("content") or "")
    kind = _llm_kind(sysm)
    code = 0
    body = {"model": LLM_MODEL, "messages": messages, "temperature": 0.2}
    if as_json:
        body["response_format"] = {"type": "json_object"}
    err = None
    for attempt in range(LLM_TRIES):  # 429/5xx/超时 自动重试；429 时全局冷却，所有请求一起排队等，不再一窝蜂撞限流
        wait = LLM_COOL[0] - _clock()
        if wait > 0:
            await asyncio.sleep(clamp(wait, 0, 120))
        _CALL_TS.append(_clock())  # 自动整理的全局限速看这个（含失败重试的请求）
        try:
            out, out_j = await _llm_post(body)
            _llm_success(out_j, kind)
            return out
        except httpx.HTTPStatusError as ex:
            code = ex.response.status_code
            if is_censored(code, ex.response.text):
                code = 451  # 内容审核拦截：重试同样内容没用，交给调用方拆小块/跳过
                err = "大模型的内容审核拦下了部分消息：已自动跳过这几条，其余照常整理"
                break
            err = llm_err_text(code, ex.response.text)
            if code == 429:
                ra = _int(ex.response.headers.get("retry-after")) or LLM_429_WAITS[clamp(attempt, 0, len(LLM_429_WAITS) - 1)]
                LLM_COOL[0] = max(LLM_COOL[0], _clock() + clamp(ra, 0, 120))
                continue
            if code < 500:
                break
        except httpx.TimeoutException:
            code = 0
            err = "大模型接口超时：服务商可能拥堵，稍后会自动重试"
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            code = 0
            err = "大模型返回了无法识别的内容（可能是网关错误页）：稍后会自动重试，持续出现请检查 LLM_BASE_URL"
        except httpx.HTTPError as ex:
            err = f"连不上大模型接口（{LLM_BASE}）：检查服务器网络或 LLM_BASE_URL。{str(ex)[:80]}"
        if attempt < 1:
            await asyncio.sleep(LLM_RETRY_WAIT)
        elif code != 429:
            break
    if code != 451:  # 审核拦截由调用方拆块跳过，不算「大模型坏了」，不挂红色报错
        LLM_STATE.update(ok=False, err=err, ts=_now(), code=code, fail_since=LLM_STATE.get("fail_since") or _clock())
    raise HTTPException(502, err, headers={"x-llm-code": str(code)})


def about_me(s):
    parts = [f"关于用户：{s['profile'] or '（未提供）'}"]
    if s.get("my_names"):
        parts.append("用户在群里的昵称：" + "、".join(s["my_names"]))
    if s["vip"]:
        parts.append("对用户重要的人：" + "、".join(s["vip"]))
    imp = [k.split("|", 1)[1] for k, v in (s.get("modes") or {}).items() if v == "focus"]
    if imp:
        parts.append("重要的群（这些群里的事权重更高）：" + "、".join(imp))
    if s["keywords"]:
        parts.append("用户关心的关键词：" + "、".join(s["keywords"]))
    return "\n".join(parts)


from todo_match import (find_match, merge_cross_chat, parse_due, todo_key, split_key, same_todo, _norm_due, _day_tokens, _cn_hour, _grams)  # noqa: F401


def drop_snooze(c, k):
    """撤掉某个 key 上挂着的稍后提醒（取消/勾掉/到点触发共用）。"""
    c.execute("DELETE FROM snooze WHERE k=?", (k,))


def _records(c, table: str, since: int = 0) -> list:
    out = []
    for r in c.execute(f"SELECT k, title, chat, due, ts FROM {table}" + (" WHERE ts>=?" if since else ""), (since,) if since else ()):
        t0, ch0 = split_key(r["k"])
        out.append({"k": r["k"], "title": r["title"] or t0, "chat": r["chat"] or ch0, "due": r["due"] or "",
                    "ts": r["ts"] or 0})
    return out


def done_records(since: int = 0) -> list:
    with db() as c:
        return _records(c, "todo_done", since)


def annotate_todos(body: dict) -> dict:
    """给每条待办打上 key / done / pinned（模糊匹配已完成和置顶）。"""
    with db() as c:
        done, pins = _records(c, "todo_done"), _records(c, "pins")
        ids = [t["id"] for t in (body.get("todos", []) or []) if isinstance(t, dict) and t.get("id")]
        live = {r["id"]: r for r in c.execute(f"SELECT id,status,pinned FROM items WHERE id IN ({','.join('?' * len(ids))})", ids)} if ids else {}
        snz = {r["k"]: r["until"] for r in c.execute("SELECT k,until FROM snooze WHERE until>?", (_clock(),))}
    for t in body.get("todos", []) or []:
        if t.get("id"):  # 新版：以 items 表为准（用户勾完成后立刻生效，任何整理都不会复活）
            r = live.get(t["id"])
            t["key"] = f"item:{t['id']}"
            t["done"] = bool(r and r["status"] == "done")
            t["pinned"] = bool(r and r["pinned"])
            t["snz"] = snz.get(t["key"], 0)
            continue
        t["key"] = todo_key(t)
        t["snz"] = snz.get(t["key"], 0)
        t["done"] = bool(find_match(t, done))
        t["pinned"] = bool(find_match(t, pins))
    if isinstance(body.get("todos"), list):
        body["todos"] = merge_cross_chat(body["todos"])
    return body


@app.post("/api/todo/snooze", dependencies=[Depends(auth)])
async def todo_snooze(req: Request):
    d = await json_obj(req)
    key = d.get("key")
    if not isinstance(key, str) or not key.strip():
        raise HTTPException(400, "缺少待办标识")
    key = key.strip()[:400]  # 标识由「标题|群」拼成，正常不过百字；限长免得乱传的超长串塞进库
    h = d.get("hours")
    now = _nowdt()
    if h == "off":  # 取消已设的提醒
        with db() as c:
            drop_snooze(c, key)
        return {"ok": True, "until": 0, "warn": "", "msg": "已取消提醒", "late": False}
    at = snooze_until(h, now)
    until = int(at.timestamp())
    t0, ch0 = split_key(key)
    it = _item_from_key(key)
    def _clip(v):  # 客户端传来的文字字段：非字符串（数字/对象）一律当空，免得写库 500
        return v.strip()[:200] if isinstance(v, str) else ""
    due_txt = (it["due"] if it is not None else _clip(d.get("due"))) or ""
    with db() as c:
        c.execute("INSERT OR REPLACE INTO snooze(k,title,until,chat,due) VALUES(?,?,?,?,?)",
                  (key, _clip(d.get("title")) or t0, until, _clip(d.get("chat")) or ch0, due_txt))
    due = parse_due(due_txt, now) if due_txt else None
    msg, late = snooze_msg(h, now, at, due_txt, due)
    warn = "" if has_push() else "还没开启通知（设置 → 通知），到点发不出提醒"
    return {"ok": True, "until": until, "warn": warn, "msg": msg, "late": late}


# ================= 整理引擎（0.30.0）：按群增量 + 事项稳定 ID + 噪音预过滤 =================
# 每个群一份状态（chat_state），每件事一条记录（items）。整理时只处理有新消息的群，
# 只把「该群旧要点 + 未完成事项（带 id）+ 新消息」交给模型，模型用 update/new/close 回答。
# 用户勾完成 = items.status='done'，任何重新整理都不会复活。
CHUNK_MSGS = env_int("CHUNK_MSGS", 120, lo=1)       # 单群新消息太多时，每块最多这么多条
CHUNK_CHARS = env_int("CHUNK_CHARS", 6000, lo=1)   # 每块最多这么多字（约 token 上限的保守估计）
LLM_PARALLEL = 4             # 手动/定时整理时同时整理的群数
from auto_stats import summarize  # noqa: E402
from auto_due import plan_chats  # noqa: E402
from headline import is_hot, hot_tag, todo_push_card, check_headline, live_head_plan, tidy_headline, rule_headline, QUIET_HEADS, _head_score, HEAD_MATCH  # noqa: E402,F401 (0.34.31 拆出)
from auto_due import chat_due, fail_record, should_give_up  # noqa: E402 (0.34.29 拆出)
from noise import is_noise, NOISE_WORDS, NOISE_PH, PLACEHOLDER_RE, RECALL_RE, SYS_RE  # noqa: E402 (0.34.28 拆出)


KEY_RE = re.compile(r"\d{1,2}[:：点时]\d{0,2}|\d{1,2}月\d{1,2}|\d{1,2}[/-]\d{1,2}|周[一二三四五六日天]|星期|今天|明天|后天|今晚|明早|下周|"
                    r"[¥￥]\s?\d|\d+(\.\d+)?\s?(元|块)|https?://|通知|截止|ddl|务必|提交|上交|缴费|交费|报名|考试|开会|会议|签到|作业|报告|"
                    r"取消|改到|推迟|提前|地点|集合", re.I)
ITEM_FIELDS = ("detail", "due", "urgency", "quote")
# 线报/返利/砍一刀/代取：不送模型、不推送、不进链接（@我 的除外）
# 0.34：只有「高置信度广告」才不送模型：至少两类强特征同时命中（其中一类是促销/拼团/代取兼职），且不带任何通知类字眼。
# 拿不准一律送模型（例：「缴费链接今晚截止 https://… ¥50」只命中 链接+金额，照样送）
from timing import snooze_until, snooze_msg, due_tail, digest_hours, weekly_title  # noqa: E402,F401 (0.34.35 拆出)
from atme import at_me_view  # noqa: E402 (0.34.50 拆出)
from textclean import is_at_all, _jparse, _int, int_or, clamp, AD_CATS, AD_VETO, DATE_IN_TITLE, URL_ONLY_RE, is_ad_sure, tidy_title, same_text  # noqa: E402,F401 (0.34.35 拆出)


def classify(r, s) -> str:
    """噪音预过滤：drop 不送模型（原文页照常显示）；key 重点（@我/重要群/时间金额链接/关键词/重要的人）；keep 普通。"""
    text = (r["text"] or "").strip()
    mode = chat_mode(r["source"] if "source" in r.keys() else "QQ", r["chat"], s)
    if mode in ("off", "atonly"):  # 不看 / 只看@我：都不送模型（@我 的消息在首页「@我」里直接看）
        return "drop"
    if r["at_me"]:
        return "key"
    vip = bool(r["sender"] and any(v and v in r["sender"] for v in s.get("vip") or []))
    if is_noise(text) or (not vip and is_ad_sure(text)):  # 0.34：噪音极保守，广告只跳高置信度的；其余一律送模型，由模型判断
        return "drop"
    if KEY_RE.search(text) or any(k and k.lower() in text.lower() for k in s.get("keywords") or []) or vip:
        return "key"
    return "key" if mode == "focus" else "keep"


def _scan_rows(full=False):
    """自上次整理以来的新消息（按全局水位 + 每群 last_msg_id）。没有水位时只看最近 24 小时。"""
    wm = None if full else kv_get("scan_id")
    cond, args = ("m.ts>=?", [_now() - 86400]) if wm is None else ("m.id>?", [int(wm)])
    join = "" if full else ("LEFT JOIN chat_state cs ON cs.source=m.source AND cs.chat=m.chat "
                            "AND m.id<=COALESCE(cs.last_msg_id,0) ")
    where = cond if full else cond + " AND cs.chat IS NULL"
    with db() as c:  # 已整理过的消息在库里就排除，不把它们读进内存
        return c.execute(f"SELECT m.* FROM msgs m {join}WHERE {where} ORDER BY m.id", args).fetchall()


_pend_cache = {"key": None, "cls": {}}


def pending_info(s=None):
    """待整理的新消息：已排除不进整理的群和噪音。首页每分钟轮询一次，分类结果按消息 id 缓存（设置变了才重算）。"""
    s = s or settings()
    key = hashlib.md5(_jd(s, sort_keys=True).encode()).hexdigest()
    if _pend_cache["key"] != key or len(_pend_cache["cls"]) > 200000:
        _pend_cache.update(key=key, cls={})
    cc = _pend_cache["cls"]
    rows = []
    for r in _scan_rows():
        ck = (r["id"], r["source"], r["chat"])  # 带上群名：群改名后同一条消息按新群的档位重新分类
        k = cc.get(ck)
        if k is None:
            k = cc[ck] = classify(r, s)
        if k != "drop":
            rows.append(r)
    return rows, pend_detail(rows)


def pend_detail(rows, now=None) -> dict:
    """待整理消息的状态，给首页那一行用：等了多久、是在整理还是失败等重试，不再永远写「正在自动整理」。"""
    now = now or _clock()
    keys = {(r["source"], r["chat"]) for r in rows}
    out = {"msgs": len(rows), "chats": len(keys)}
    if not rows:
        return out
    oldest = _oldest(rows, now)
    run = [now - AUTO["running"][k] for k in keys if k in AUTO["running"]]
    fails = [AUTO["fail"][k] for k in keys if k in AUTO["fail"] and k not in AUTO["running"]]
    out.update(oldest=int(now - oldest), running=len(run), run_secs=int(max(run)) if run else 0, failing=len(fails))
    if fails:
        f = max(fails, key=lambda v: v["ts"])
        out.update(retry_in=_retry_in(fails, now), reason=llm_short(f.get("code", 0), f.get("err", "")))
    return out


from backlog import BACKLOG_KEEP, BACKLOG_OLD_KEEP, _line, cap_backlog, chunked as _chunked  # noqa: F401 (0.34.44 拆出)


def chunked(pairs):
    return _chunked(pairs, CHUNK_MSGS, CHUNK_CHARS)


def chat_prompt(s, source, chat):
    now = _nowdt()
    imp = "，用户标为【重点盯】" if chat_mode(source, chat, s) == "focus" else ""
    return f"""【群更新】你是用户的群消息秘书，只负责维护「{chat}」（{source}{imp}）这一个群的状态。现在是 {_nowline(now)}。
{about_me(s)}
输入：这个群的旧要点 summary、仍未完成的事项 open_items（每项有固定 id）、用户最近已完成的事 done_recent，以及之后的新消息（#数字 是消息编号，★ 是重点消息，(@我) 是 @用户的）。
只输出 JSON：
{{"summary":"这个群现在的要点，40字内（没变化就原样沿用）",
"update":[{{"id":已有事项的id,"detail":"40字内","due":"截止时间","urgency":"high|mid|low","quote":"原话50字内"}}],
"new":[{{"kind":"todo|notice","title":"动词开头，15字内，只写一件事，不写日期和链接（日期放 due）","detail":"40字内","due":"尽量写成具体日期时间，如 10月10日 23:59；没有就空","sender":"谁说的","quote":"原话摘录，50字内","urgency":"high|mid|low","msg_ids":[相关消息编号]}}],
"close":[{{"id":已有事项的id,"why":"过期|取消|已解决"}}]}}
规则：
- 已有事项只能通过 id 更新（只写变化的字段）或关闭；不要把已有事项换个说法再放进 new，不要改它的标题。
- done_recent 里是用户已经完成的事，不要再新建；只有群里提出了明确不同的新要求才 new，并在 title 里写清区别。
- todo 是用户要动手做的事；notice 是值得知道的通知或变化。闲聊、广告/线报/优惠券、和用户无关的讨论一律忽略，宁缺毋滥。
- 凡是会影响用户、需要用户到场 / 配合 / 准备的安排（查寝、查卫生、点名、点到、查课、检查、考试、开会、班会、集合、签到、上交、缴费等），哪怕只是陈述句（如「今晚导员会来查寝」「下课杨导要点到」），也要建成 todo，不要只写进 summary；
  title 写成用户要做的动作，可以带上什么时候（如「今晚导员查寝：在寝室并收拾好」「下课点到：按时到场」），due 写上时间（今晚就写今天的日期 + 今晚）；@全体成员 的通知 urgency=high。
  已经过去的、已取消的、纯闲聊（「昨天查寝好严」）不要建。
- 一件事一条，不要把几件事拼进一个标题；detail 写标题没说的补充（地点、要求、金额），不要重复标题。
- urgency=high 只给 48 小时内截止或老师/领导点名要求的事。没有变化就输出空数组。"""


def item_dict(r) -> dict:
    d = dict(r)
    d["key"] = f"item:{d['id']}"
    d["done"] = d["status"] == "done"
    d["pinned"] = bool(d["pinned"])
    return d


def _expire_items(c, ids, now):
    """把事项标为 expired（收起、可在设置恢复）的唯一入口：模型 close 与自动收起共用。"""
    c.executemany("UPDATE items SET status='expired', updated_ts=? WHERE id=?", [(int(now), i) for i in ids])


def _patch_item(c, it: dict, new: dict, now: int) -> bool:
    """把模型给的新字段写进已有事项（只写有值且变了的；urgency 非法丢弃；截止时间变了重新提醒一次）。"""
    f = {k: str(new[k])[:200] for k in ITEM_FIELDS if new.get(k) not in (None, "") and str(new[k]) != str(it[k])}
    if f.get("urgency") not in (None, "high", "mid", "low"):
        f.pop("urgency", None)
    if not f:
        return False
    if "due" in f:
        f["reminded"] = 0
    c.execute(f"UPDATE items SET {', '.join(k + '=?' for k in f)}, updated_ts=? WHERE id=?", (*f.values(), now, it["id"]))
    it.update(f)
    return True


def _add_item(c, source, chat, n, at_ids, now, recent) -> bool:
    """模型报的一条 new：过滤广告→去重（复活/改期/顺手更新）→否则插入。recent 会追加新行供同批去重。"""
    if not isinstance(n, dict):
        return False
    raw_title = _s(n, "title").strip()
    if AD_RE.search(raw_title + " " + _s(n, "quote")) and not (set(_int(m) for m in (n.get("msg_ids") or [])) & set(at_ids)):
        return False  # 模型把线报/广告当成事了
    title = tidy_title(raw_title, due=_s(n, "due"))[:60]
    if not title:
        return False
    if same_text(title, _s(n, "detail")):
        n = {**n, "detail": ""}
    kind = "notice" if n.get("kind") == "notice" else "todo"
    cand = {"title": title, "chat": chat, "due": _s(n, "due")}
    dup = next((it for it in recent if it["kind"] == kind and same_todo(cand, it)), None)
    if dup:  # 模型把已有事项又当新的报了：已完成/已关闭的不复活，未完成的顺手更新
        changed = False
        if dup["status"] == "rebuild":  # 完整重新整理：同一件事沿用原 id
            c.execute("UPDATE items SET status='open' WHERE id=?", (dup["id"],))
            dup["status"] = "open"; changed = True
        nd = parse_due(cand["due"], _dt(now)) if cand["due"] else None
        if (dup["status"] in ("expired", "dropped") and nd and nd > _dt(now)
                and _norm_due(cand["due"]) != _norm_due(dup["due"])):
            # 过期/被关闭的事项，群里又给了一个还没到的新时间（改期）：重新打开，沿用原 id，并重新提醒
            c.execute("UPDATE items SET status='open', due=?, reminded=0, updated_ts=? WHERE id=?", (cand["due"][:60], now, dup["id"]))
            dup.update(status="open", due=cand["due"][:60], reminded=0)
            return True
        if dup["status"] == "open":
            changed |= _patch_item(c, dup, n, now)
        return changed
    mids = [i for i in (_int(m) for m in (n.get("msg_ids") or [])) if i][:20]
    urg = n.get("urgency") if n.get("urgency") in ("high", "mid", "low") else "mid"
    vals = dict(source=source, chat=chat, kind=kind, title=title, detail=_s(n, "detail")[:200],
                due=cand["due"][:60], sender=_s(n, "sender")[:40], quote=_s(n, "quote")[:200],
                urgency=urg, status="open", first_ts=now, updated_ts=now, msg_ids=" ".join(map(str, mids)),
                at_me=int(bool(set(mids) & set(at_ids))), pinned=0, reminded=0)
    cr = c.execute(f"INSERT INTO items({','.join(vals)}) VALUES({','.join('?' * len(vals))})", tuple(vals.values()))
    recent.append({**vals, "id": cr.lastrowid})
    return True


def apply_changes(source, chat, d: dict, at_ids=frozenset(), now=None) -> bool:
    """把模型的 update/new/close 落到 items 表。身份只认 id；模型漏传 id 时用标题模糊匹配兜底去重。"""
    now = int(now or _clock())
    changed = False
    with db() as c:
        cur = {r["id"]: dict(r) for r in c.execute("SELECT id,kind,title,chat,detail,due,urgency,quote,status,pinned,updated_ts,reminded FROM items WHERE source=? AND chat=?", (source, chat))}
        for u in d.get("update") or []:
            it = cur.get(_int(u.get("id"))) if isinstance(u, dict) else None
            if not it or it["status"] != "open":
                continue
            changed |= _patch_item(c, it, u, now)
        for x in d.get("close") or []:
            it = cur.get(_int(x.get("id") if isinstance(x, dict) else x))
            if it and it["status"] == "open" and not it["pinned"]:
                _expire_items(c, [it["id"]], now)
                it["status"] = "expired"; changed = True
        recent = [it for it in cur.values() if it["status"] in ("open", "rebuild") or (it["updated_ts"] or 0) >= now - 7 * 86400]
        for n in d.get("new") or []:
            changed |= _add_item(c, source, chat, n, at_ids, now, recent)
    return changed


from rules import AD_RE, EVENT_RE, WHEN_RE, CLOCK_RE, SOON_WORDS, PAST_RE, WHO_RE, EVENT_ACT, EVENT_NAME, rule_event  # noqa: E402,F401 (0.34.41 拆出)


def _rule_apply(c, its, source, chat, r, ev, rows, now) -> bool:
    """规则命中一条消息：已有待办就不动；模型只建成通知的改成待办；都没有就新建。返回是否改了库。"""
    title, due, name, urg = ev
    # 同一个发送人前后 2 分钟里单独发了一条 @全体成员：算这条通知是 @全体 的
    allm = any(x["sender"] == r["sender"] and abs(x["ts"] - r["ts"]) <= 120 and is_at_all(x["text"])
               for x in rows)
    urg = "high" if allm else urg
    mine = [it for it in its if str(r["id"]) in _s(it, "msg_ids").split()]
    same = [it for it in its if name in (it["title"] or "") + (it.get("detail") or "")
            and abs((it["first_ts"] or 0) - r["ts"]) <= 18 * 3600]
    if any(it["kind"] == "todo" for it in mine + same):
        return False
    note = next((it for it in mine + same if it["kind"] == "notice" and it["status"] == "open"), None)
    if note:  # 模型只当成「通知」：改成待办，标题写成要做的动作
        c.execute("UPDATE items SET kind='todo', title=?, due=CASE WHEN due='' THEN ? ELSE due END, urgency=?, updated_ts=? WHERE id=?",
                  (title, due, urg, now, note["id"]))
        note.update(kind="todo")
        return True
    vals = dict(source=source, chat=chat, kind="todo", title=title, detail="", due=due, sender=str(r["sender"] or "")[:40],
                quote=(r["text"] or "")[:200], urgency=urg, status="open", first_ts=now, updated_ts=now, msg_ids=str(r["id"]),
                at_me=int(bool(r["at_me"])), pinned=0, reminded=0)
    cr = c.execute(f"INSERT INTO items({','.join(vals)}) VALUES({','.join('?' * len(vals))})", tuple(vals.values()))
    its.append({**vals, "id": cr.lastrowid, "first_ts": r["ts"]})
    return True


def rule_todos(source, chat, rows, s, now=None) -> bool:
    """规则兜底：模型整理完（或整理失败）后再扫一遍这批消息，查寝/点名/开会这类事没有对应待办就补一条。
    已有待办引用了这条消息、同群近期已有同类待办（包括你勾完成的）就不重复；模型只建成通知的改成待办。
    不看 / 只看@我 的群、广告、噪音不处理。"""
    now = int(now or _clock())
    hits = []
    for r in sorted(rows, key=lambda r: r["id"]):
        if classify(r, s) == "drop":
            continue
        ev = rule_event(r, now)
        if ev:
            hits.append((r, ev))
    if not hits:
        return False
    changed = False
    with db() as c:
        its = [dict(x) for x in c.execute("SELECT id, kind, title, detail, status, msg_ids, first_ts FROM items WHERE source=? AND chat=? AND (status='open' OR updated_ts>=?)",
                                          (source, chat, now - 2 * 86400))]
        for r, ev in hits:
            changed |= _rule_apply(c, its, source, chat, r, ev, rows, now)
    return changed


def rule_backfill(hours: int = 6, now=None) -> int:
    """升级后补一遍：最近几小时里已经整理过、但当时没变成待办的查寝/点名/开会（每个版本只跑一次）。"""
    now = int(now or _clock())
    s = settings()
    by = {}
    with db() as c:  # 逐行扫描、只留命中的，不把时间窗内所有消息一次读进内存
        for r in c.execute("SELECT id, ts, source, chat, sender, text, at_me FROM msgs WHERE ts>=? ORDER BY id", (now - hours * 3600,)):
            if EVENT_RE.search(r["text"] or "") or is_at_all(r["text"]):
                by.setdefault((r["source"], r["chat"]), []).append(r)
    n = 0
    for (src, chat), rs in by.items():
        if in_digest(src, chat, s):
            n += int(rule_todos(src, chat, rs, s, now))
    return n


_chat_locks: dict = {}


def chat_lock(source, chat) -> asyncio.Lock:
    """每个群一把锁；群很多时把没人持有的锁清掉，字典不无限增长。"""
    if len(_chat_locks) > 500:
        for k in [k for k, v in _chat_locks.items() if not v.locked()]:
            _chat_locks.pop(k, None)
    return _chat_locks.setdefault((source, chat), asyncio.Lock())


async def update_chat(source, chat, rows, s, stats) -> bool:
    """同一个群同一时间只整理一次（自动整理和手动「整理」可能撞上）：拿到锁后再按水位去掉已处理的消息。"""
    async with chat_lock(source, chat):
        with db() as c:
            st = c.execute("SELECT last_msg_id FROM chat_state WHERE source=? AND chat=?", (source, chat)).fetchone()
        done_id = (st["last_msg_id"] or 0) if st else 0
        rows = [r for r in rows if r["id"] > done_id]
        if not rows:
            return False
        return await _update_chat(source, chat, rows, s, stats)


def _chat_context(source, chat):
    """给模型看的这个群现状：未完成事项 + 最近 7 天已完成的标题（避免重复新建）。"""
    with db() as c:
        opens = [dict(r) for r in c.execute("SELECT id,kind,title,detail,due,urgency FROM items WHERE source=? AND chat=? AND status='open' ORDER BY id", (source, chat))]
        done = [r["title"] for r in c.execute("SELECT title FROM items WHERE source=? AND chat=? AND status='done' AND updated_ts>=? ORDER BY updated_ts DESC LIMIT 15",
                                              (source, chat, _now() - 7 * 86400))]
    return opens, done


def _save_state(source, chat, last_id, summary, ts=None):
    """推进这个群的整理水位（只增不减）并存要点；检查点和收尾共用。"""
    with db() as c:
        c.execute("INSERT INTO chat_state(source,chat,last_msg_id,summary,updated_ts) VALUES(?,?,?,?,?) "
                  "ON CONFLICT(source,chat) DO UPDATE SET last_msg_id=MAX(last_msg_id, excluded.last_msg_id), summary=excluded.summary, updated_ts=excluded.updated_ts",
                  (source, chat, last_id, summary, ts or _now()))


def _advance_marks(marks):
    """只推进整理水位（只增不减）：marks 是 {(来源,群): 最大消息id}。不看/全噪音/放弃整理的群共用。"""
    with db() as c:
        c.executemany("INSERT INTO chat_state(source,chat,last_msg_id,updated_ts) VALUES(?,?,?,?) "
                      "ON CONFLICT(source,chat) DO UPDATE SET last_msg_id=MAX(last_msg_id, excluded.last_msg_id)",
                      [(k[0], k[1], i, _now()) for k, i in marks.items()])


async def _ask_part(msgs, stats):
    """问模型一块消息，返回 (解析好的 JSON, None)；被拒收或反复吐坏 JSON 返回 (None, "blocked"/"garbled")。"""
    try:
        out = await llm(msgs, as_json=True)
    except HTTPException as ex:
        code = _llm_code(ex)
        # 451 审核拦截一定是内容问题；400/413/422 也可能是模型名/参数配错了：只有最近 30 分钟模型成功响应过，才认定是这块内容的问题
        if code not in REJECT_CODES or (code != 451 and not _within(LLM_LAST_OK[0], 1800)):
            raise
        stats["calls"] += 1
        return None, "blocked"
    stats["calls"] += 1
    try:
        return _jparse(out), None
    except HTTPException:  # 模型偶尔吐出半截/带说明文字的 JSON：马上重问一次，不让这个群拖到下一轮
        out = await llm(msgs + [{"role": "assistant", "content": (out or "")[:500]},
                                {"role": "user", "content": "上面不是合法 JSON。只输出一个完整的 JSON 对象，不要任何解释。"}], as_json=True)
        stats["calls"] += 1
        try:
            return _jparse(out), None
        except HTTPException:  # 连问两次都不行：多半是这几条内容让模型犯迷糊，拆小再试
            return None, "garbled"


async def _update_chat(source, chat, rows, s, stats) -> bool:
    """处理一个群的新消息：噪音不送模型；分块逐块更新。返回这个群的事项或要点有没有变化。"""
    with db() as c:
        st = c.execute("SELECT last_msg_id, summary, updated_ts FROM chat_state WHERE source=? AND chat=?", (source, chat)).fetchone()
    old_summary = summary = st["summary"] if st else ""
    rows = sorted(rows, key=lambda r: r["id"])
    pairs = [(r, cls) for r in rows if (cls := classify(r, s)) != "drop"]
    pairs, cut = cap_backlog(pairs)
    stats["backlog_skipped"] = stats.get("backlog_skipped", 0) + cut
    stats["skipped"] += cut
    changed = False
    queue = chunked(pairs)
    while queue:
        part = queue.pop(0)
        opens, done = _chat_context(source, chat)
        state = _jd({"summary": summary, "open_items": opens, "done_recent": done})
        msgs = [{"role": "system", "content": chat_prompt(s, source, chat)},
                {"role": "user", "content": f"旧状态：{state}\n新消息（{len(part)} 条）：\n" + "\n".join(x[2] for x in part)}]
        d, why = await _ask_part(msgs, stats)
        if d is None:
            # 这一块被模型「拒收」（内容审核 / 请求本身有问题 / 反复吐不出合法 JSON）：重试同样内容没用。
            # 拆成两半各自重来；拆到 2 条以内还不行就跳过这几条，水位照常前进，整个群不再卡死、待整理不再永远清不掉
            if len(part) > 2:
                h = len(part) // 2
                queue[:0] = [part[:h], part[h:]]
            else:
                stats["skipped"] += len(part)
                stats[why] = stats.get(why, 0) + len(part)
                changed |= rule_todos(source, chat, [x[0] for x in part], s)  # 跳过的几条里有查寝/点名，规则照样建待办
            continue
        stats["sent"] += len(part)
        if isinstance(d.get("summary"), str) and d["summary"].strip():
            summary = d["summary"].strip()[:80]
        changed |= apply_changes(source, chat, d, {x[0]["id"] for x in part if x[0]["at_me"]})
        changed |= rule_todos(source, chat, [x[0] for x in part], s)  # 模型漏建的查寝/点名/开会，规则补上
        if queue:  # 检查点：每块处理完就推进水位，后面的块失败（限流/超时）也不用从头重来
            _save_state(source, chat, max(x[0]["id"] for x in part), summary)
    _save_state(source, chat, max(r["id"] for r in rows), summary,
                _now() if (changed or summary != old_summary) else (st["updated_ts"] if st else _now()))
    return changed or summary != old_summary


from expire import immediate_dead, overdue_dead, IMMEDIATE_HOURS, STALE_TODO_DAYS, EXPIRED_VIEW_DAYS, EXPIRED_HINT_DAYS, NOTICE_DAYS, EXPIRED_TODO_WHERE  # noqa: E402,F401 (0.43.31 拆出)


def expire_items(now=None):
    """代码规则：截止已过 1 天的待办、NOTICE_DAYS 天没更新的通知、IMMEDIATE_HOURS 小时前的「立刻/马上」类即时事项自动关闭（不花模型调用）。"""
    now = now or _clock()
    nd = _dt(now)
    dead = set()  # 先收集再一次 executemany 过期；同一条被两条规则命中只算一次
    with db() as c:
        for r in c.execute("SELECT id, title, detail, due, quote, first_ts FROM items WHERE status='open' AND pinned=0 AND first_ts<?",
                           (int(now) - IMMEDIATE_HOURS * 3600,)).fetchall():
            if immediate_dead(r, nd):
                dead.add(r["id"])
        for r in c.execute("SELECT id, due FROM items WHERE status='open' AND kind='todo' AND due!='' AND pinned=0").fetchall():
            if overdue_dead(r["due"], nd):
                dead.add(r["id"])
        for r in c.execute("SELECT id FROM items WHERE status='open' AND kind='todo' AND due='' AND pinned=0 AND updated_ts<? "
                           "AND 'item:'||id NOT IN (SELECT k FROM snooze WHERE until>?)",
                           (int(now) - STALE_TODO_DAYS * 86400, int(now))).fetchall():
            dead.add(r["id"])  # 没截止的待办没有「过期」可言，不收的话会在首页越堆越多
        _expire_items(c, dead, now)
        n = len(dead)
        notice = {r["id"] for r in c.execute(
            "SELECT id FROM items WHERE status='open' AND kind='notice' AND pinned=0 AND updated_ts<? "
            "AND 'item:'||id NOT IN (SELECT k FROM snooze WHERE until>?)",  # 挂着稍后提醒的通知同待办一样不收
            (int(now) - NOTICE_DAYS * 86400, int(now))).fetchall()}
        _expire_items(c, notice, now)
        n_notice = len(notice)
        n += n_notice
    if n:
        _log.info("自动收起 %s 条（待办/即时事项 %s，通知 %s）", n, len(dead), n_notice)  # 排查「待办怎么少了」时有迹可循
    return n


def _triage(rows, s, stats):
    """把新消息按群分开：要整理的返回 {(来源,群): 消息}；不看/只看@我/全是噪音的零调用，只推进水位。"""
    by = {}
    for r in rows:
        by.setdefault((r["source"], r["chat"]), []).append(r)
    todo = {}
    for k, rs in by.items():
        skip = not in_digest(k[0], k[1], s)
        if skip or all(classify(r, s) == "drop" for r in rs):
            _advance_marks({k: max(r["id"] for r in rs)})
            if skip:
                stats["skipped"] += 1
            else:
                stats["new"] += len(rs)
            continue
        stats["new"] += len(rs)
        todo[k] = rs
    return todo


async def run_update(full=False):
    """增量整理：只处理有新消息的群。返回 (stats, changed)。"""
    s = settings()
    t0 = _clock()
    stats = {"new": 0, "sent": 0, "calls": 0, "chats": 0, "changed": 0, "secs": 0.0, "errors": 0, "skipped": 0}
    kv_set("checked_ts", int(t0))
    if full:
        with db() as c:  # 完整重建：保留已完成 / 置顶，其余从最近 24 小时的消息重新来
            c.execute("UPDATE items SET status='rebuild' WHERE status='open' AND pinned=0")  # 重读后再报出来的沿用原 id
            c.execute("DELETE FROM chat_state")
    rows = _scan_rows(full)
    changed = bool(expire_items()) or full
    if not rows:
        stats["secs"] = _secs(t0)
        return stats, changed
    todo = _triage(rows, s, stats)
    stats["chats"] = len(todo)
    sem = asyncio.Semaphore(LLM_PARALLEL)
    failed, err = [], None

    async def one(k, rs):
        nonlocal err
        async with sem:
            try:
                if await update_chat(k[0], k[1], rs, s, stats):
                    stats["changed"] += 1
            except Exception as ex:
                failed.append(min(r["id"] for r in rs)); err = ex
                _log.warning("自动整理失败 群 %s/%s（%d 条）: %s", k[0], k[1], len(rs), ex)
    await asyncio.gather(*(one(k, rs) for k, rs in todo.items()))
    if full:
        with db() as c:
            c.execute("UPDATE items SET status='dropped', updated_ts=? WHERE status='rebuild'", (_now(),))
    # 全局水位：有群失败就停在它前面，下次重试（成功的群靠各自 last_msg_id 跳过已处理的消息）
    kv_set("scan_id", (min(failed) - 1) if failed else max(r["id"] for r in rows))
    stats["errors"] = len(failed)
    stats["secs"] = _secs(t0)
    if failed and not stats["changed"] and len(failed) == len(todo):
        raise err if isinstance(err, HTTPException) else HTTPException(502, str(err))
    return stats, changed or stats["changed"] > 0


def _sort_key(s):
    """已完成垫底（与首页列表一致）> 置顶 > 已逾期（红标的先处理，不被后面的 @我 压下去）> @我/AI 标紧急 > 重点群 > 截止早的"""
    far = datetime(2100, 1, 1, tzinfo=TZ)
    now = _nowdt()

    def k(t):
        d = parse_due(t.get("due", ""), now) or far
        return (bool(t.get("done")), not t["pinned"], not (d < now), not is_hot(t), chat_mode(t["source"], t["chat"], s) != "focus", d, -(t["first_ts"] or 0))
    return k


def build_body(hours, s) -> dict:
    """首页群报 = 各群状态 + 未完成事项（+ 这段时间里完成的，折叠显示）。不读原始消息内容。"""
    now = _now()
    since = now - hours * 3600
    with db() as c:
        its = [item_dict(r) for r in c.execute(
            "SELECT id, kind, status, title, detail, due, chat, sender, quote, urgency, pinned, at_me, source, first_ts, msg_ids, updated_ts"
            " FROM items WHERE status='open' OR (status='done' AND updated_ts>=?) ORDER BY id", (since,))]
        states = c.execute("SELECT source, chat, summary FROM chat_state WHERE updated_ts>=? AND summary!='' ORDER BY updated_ts DESC", (since,)).fetchall()
        cnt = c.execute("SELECT source, chat, COUNT(*) n FROM msgs WHERE ts>=? GROUP BY source, chat", (since,)).fetchall()
    its = [t for t in its if in_digest(t["source"], t["chat"], s)]
    key = _sort_key(s)
    pub = lambda t: {k: t[k] for k in ("id", "key", "title", "detail", "due", "chat", "sender", "quote", "urgency",
                                       "done", "pinned", "at_me", "source", "first_ts", "msg_ids")}
    todos = [pub(t) for t in sorted((t for t in its if t["kind"] == "todo"), key=key)]
    notices = [pub(t) for t in sorted((t for t in its if t["kind"] == "notice" and t["status"] == "open"
                                       and (t["updated_ts"] or 0) >= since), key=key)][:12]
    cnt = [r for r in cnt if chat_mode(r["source"], r["chat"], s) != "off"]
    nopen = {}
    for t in its:
        if t["status"] == "open":
            nopen[(t["source"], t["chat"])] = nopen.get((t["source"], t["chat"]), 0) + 1
    return {"todos": todos, "notices": notices,
            "groups": [{"chat": r["chat"], "source": r["source"], "gist": r["summary"], "open": nopen.get((r["source"], r["chat"]), 0),
                        "focus": chat_mode(r["source"], r["chat"], s) == "focus"}
                       for r in states if in_digest(r["source"], r["chat"], s)][:40],
            "count": sum(r["n"] for r in cnt), "chats": len(cnt)}


async def make_headline(body, s, weekly=False, stats=None) -> str:
    """一句话头条：输入是各群要点和事项标题（不是原始消息），一次很短的调用。"""
    opens = [t for t in body["todos"] if not t["done"]]
    if not weekly and not opens and not body["notices"] and not body["groups"]:
        return "这段时间群里很安静" if not body["count"] else "群里没什么要你管的"
    lines = [f"- 待办：{t['title']}（{t['chat']}{'，' + t['due'] if t['due'] else ''}）" for t in opens[:12]]
    lines += [f"- 通知：{n['title']}（{n['chat']}）" for n in body["notices"][:6]]
    lines += [f"- 群「{g['chat']}」：{g['gist']}" for g in body["groups"][:10]]
    if weekly:
        done = [t["title"] for t in body["todos"] if t["done"]]
        lines.append(f"- 本周已完成 {len(done)} 件：" + "、".join(done[:8]))
    out = await llm([{"role": "system", "content": f"【头条】你是用户的群消息秘书，现在是 {_nowline(_nowdt())}。根据下面的要点写一句话头条：只能说「待办」或「通知」里最要紧的一件事（群要点只作参考，不要拿群要点里的事当头条）（有截止就带上时间），20 字左右、不超过 28 字，必须是完整的一句话，不要罗列多件事。"
                                                   "只输出这句话，不要引号。没有要紧事就写：群里没什么要你管的"},
                     {"role": "user", "content": ("这是一周汇总，" if weekly else "") + "要点：\n" + ("\n".join(lines) or "（没有）")}])
    if stats is not None:
        stats["calls"] += 1
    out = re.sub(r"^```\w*\s*|\s*```$", "", (out or "").strip()).strip()  # 模型爱把答案包进代码块
    if out.startswith("{"):
        try:
            out = str(json.loads(out).get("headline") or "")
        except (json.JSONDecodeError, AttributeError):
            m = re.search(r'"headline"\s*:\s*"((?:[^"\\]|\\.)+)', out)  # 被截断的 JSON 也能捞出标题，不把花括号当头条
            out = m.group(1).replace('\\"', '"').replace("\\n", " ") if m else ""
    return tidy_headline((out.splitlines() or [""])[0]) or "群里没什么要你管的"


_digest_lock = asyncio.Lock()


async def make_digest(hours=24, auto=False, full=False):
    async with _digest_lock:
        return await _make_digest(hours, auto, full)


async def _digest_headline(body, s, latest, changed, weekly, stats) -> str:
    """这一期的头条：有新内容/周报/首期才问模型；只是换时间范围沿用上一期；日报再剔掉已完成的事。"""
    if changed or weekly or not latest:
        head = await make_headline(body, s, weekly, stats)
    else:
        head = body_of(latest).get("headline", "")
    if not weekly:  # 模型可能照着群要点又写回已完成的事：头条只能说未完成事项里的一件
        body["headline"] = head
        head = fresh_headline(body)
    return head


async def _make_digest(hours=24, auto=False, full=False):
    s = settings()
    t0 = _clock()
    stats, changed = await run_update(full)
    with db() as c:
        latest = latest_digest(c)
    weekly = hours >= 168
    if latest and not changed and not weekly and latest["hours"] == hours:
        b = digest_row(latest)  # 没有新东西：直接返回上一期，不调模型、不新建一期
        b.update(unchanged=True, stats=stats)
        return b
    body = build_body(hours, s)
    body["headline"] = await _digest_headline(body, s, latest, changed, weekly, stats)
    stats["secs"] = _secs(t0)
    body.update(stats=stats, mode="full" if full else ("weekly" if weekly else "inc"), upto_id=kv_int("scan_id"))
    if auto:
        body["auto"] = True
    with db() as c:
        cur = c.execute("INSERT INTO digests(ts,hours,body) VALUES(?,?,?)", (_now(), hours, _jd(body)))
        body["id"] = cur.lastrowid
    return body


# ================= 近实时自动整理（0.32 → 0.34 智能触发）：按群触发，整理完局部更新首页 =================
# 收到消息立刻唤醒调度器，做一次便宜的判断（不调模型）：
#   要紧消息（@我/@全体、重点群、规则认得的查寝/点名/考试/开会/交作业/缴费+时间、立刻/马上/紧急、重要的人、订阅关键词）
#     → 安静 1 秒或最多 2 秒就单独整理这个群，不受同群最小间隔限制；
#   普通消息 → 安静 5 秒 / 攒满 20 条 / 最多等 15 秒；同一个群两次「普通」整理至少隔 15 秒（从上次开始算）；
#   噪音（纯图片表情贴纸、撤回、系统提示、附和客套、高置信度广告、不看 / 只看@我 的群）→ 不调模型，水位直接前进；
#   正在整理时又来了新消息 → 这次一结束就接着整理（普通消息仍受 15 秒间隔）；
#   兜底：任何一条非噪音消息等了 30 秒，不管间隔、不管排队，排最前面整理（「要紧 / 普通」只决定快慢，绝不决定送不送模型）。
# 成本保护：每次只送这个群上次以来的增量；全局 1 分钟内模型调用达到 AUTO_RPM 次时，普通消息暂缓（要紧 / 30 秒兜底照常）；
# 被 429 限流时全局冷却期间不启动新的整理；每次整理的条数 / 调用次数 / 耗时 / 等待时间记在日志（/api/auto/log）。
AUTO_TICK = 5                 # 后台检查周期（秒）；收到消息时立刻唤醒，不等这 5 秒
AUTO_QUIET = 5                # 普通消息：群里安静 5 秒就整理（一段对话说完再整理，避免一句一调）
AUTO_BURST = 20               # 或攒满 20 条
AUTO_MAX_WAIT = 15            # 持续刷屏也最多等 15 秒
AUTO_FORCE = 30               # 兜底：任何一条非噪音消息等了 30 秒，不管最小间隔，立刻排上（排在最前）
AUTO_RUN_LIMIT = env_int("AUTO_RUN_LIMIT", 100, lo=1, unit="s")  # 单个群一次自动整理最多跑这么久，超时算失败，不让「正在整理」挂着不动
AUTO_GIVEUP_N = 3             # 同一个群连续失败 3 次、而别的群期间整理成功过（模型是好的，是这几条有问题）：
AUTO_GIVEUP_SECS = 180        # 或待整理消息已等 3 分钟且失败过 2 次：按规则兜底提取待办后跳过，水位前进，待整理清零
AUTO_GIVEUP_HARD = 600        # 硬上限：任何待整理消息最多挂 10 分钟（模型整体故障也一样；余额不足/密钥错这类要你处理的除外）
AUTO_URGENT_QUIET = 1         # 要紧消息：安静 1 秒（同一个人连发的两三句凑一批）
AUTO_URGENT_WAIT = 2          # 最多等 2 秒；加上唤醒延迟约 2–3 秒开始整理
AUTO_MIN_GAP = 15             # 同一个群两次「普通」整理至少隔 15 秒（只管闲聊；要紧消息和 30 秒兜底不受限）
AUTO_PARALLEL = env_int("AUTO_PARALLEL", 6, lo=1)   # 全局最多同时整理 6 个群
AUTO_RPM = env_int("AUTO_RPM", 30, lo=1)            # 全局 1 分钟内模型调用到这个数，普通消息暂缓（防限流）；要紧和兜底不受限
AUTO_BACKOFF0, AUTO_BACKOFF_MAX = 10, 60    # 失败退避 10s → 20s → 40s → 最多 60 秒
AUTO_FAIL_SHOW = 300          # 连续失败 5 分钟才在页面提示
HEAD_GAP = 600                # 头条最多 10 分钟用模型重写一次；其间出现新的要紧事项用规则拼
AUTO = {"running": {}, "last_run": {}, "last_end": {}, "fail": {}, "fatal": None, "ok_ts": 0.0, "done_ts": 0}
AUTO_TASKS: set = set()


def _nowline(now) -> str:
    """提示词里的「现在」：日期时间带星期，模型才能把群里的「周五」「明天」换算对（整理/问答/简报共用）。"""
    return f"{now:%Y-%m-%d %H:%M} 星期{'一二三四五六日'[now.weekday()]}"


def _oldest(rows, now):
    """这批消息里最早到达的时间（到达记录优先，不晚于 now；空批返回 now）。"""
    return min((min(ARRIVE.get(r["id"], r["ts"]), now) for r in rows), default=now)


def _retry_in(fails, now=None):
    """失败记录里最早的重试时刻距现在还有几秒。"""
    return clamp(min(v["until"] for v in fails) - (_clock() if now is None else now), 0, 10**9)


def spawn(coro) -> None:
    """起一个自动整理后台任务：留强引用（事件循环只弱引用，会被回收），结束自动移除。"""
    hold(coro, AUTO_TASKS)
AUTO_LOG: collections.deque = collections.deque(maxlen=500)   # 每次自动整理：群、原因、条数、送模型条数、调用次数、耗时、最久等待
_BUMP = [0]


def bump():
    _BUMP[0] += 1


def _rpm_now(now: float) -> int:
    while _CALL_TS and _CALL_TS[0] < now - 60:
        _CALL_TS.popleft()
    return sum(1 for x in _CALL_TS if x <= now)


def auto_blocked(s: dict):
    """余额不足 / 密钥错误这类错误：不重试，直到设置变更（或手动整理成功）。返回挡着的错误或 None。"""
    f = AUTO["fatal"]
    if not f:
        return None
    if f["hash"] != _shash(s) or (LLM_STATE["ok"] and LLM_STATE["ts"] > f["ts"]):
        AUTO["fatal"] = None
        AUTO["fail"].clear()
        return None
    return f


def auto_plan(s: dict, now: float | None = None):
    """返回 (ready, next_due)。ready = [(群, 待整理消息, 原因)]，等太久的排最前；next_due = 最近一个还没到点的群的到期时间。"""
    now = now or _clock()
    if not s.get("auto_on") or auto_blocked(s):
        return [], None
    if LLM_COOL[0] > now:  # 被限流：冷却期间不启动新整理（启动了也只是在 llm() 里干等，白占单次 100 秒上限）
        return [], LLM_COOL[0]
    rows, _ = pending_info(s)
    by = {}
    for r in rows:
        by.setdefault((r["source"], r["chat"]), []).append(r)
    return plan_chats(by, now, AUTO, ARRIVE, lambda r: is_urgent(r, s), _rpm_now(now) >= AUTO_RPM,
                      quiet=AUTO_QUIET, max_wait=AUTO_MAX_WAIT, burst=AUTO_BURST, urgent_quiet=AUTO_URGENT_QUIET,
                      urgent_wait=AUTO_URGENT_WAIT, min_gap=AUTO_MIN_GAP, force_after=AUTO_FORCE)


def auto_sweep(s: dict):
    """便宜的收尾：只有噪音/不看/只看@我 消息的群直接推进水位（零调用）；全局水位停在最早一条待整理消息前。"""
    with db() as c:
        top = c.execute("SELECT MAX(id) i FROM msgs").fetchone()["i"] or 0
    allrows = [r for r in _scan_rows() if r["id"] <= top]
    pend, _ = pending_info(s)
    pkeys = {(r["source"], r["chat"]) for r in pend} | set(AUTO["running"])
    adv = {}
    for r in allrows:
        k = (r["source"], r["chat"])
        if k not in pkeys:
            adv[k] = max(adv.get(k, 0), r["id"])
    if adv:
        _advance_marks(adv)
        for r in allrows:
            if (r["source"], r["chat"]) in adv:
                ARRIVE.pop(r["id"], None)
    pids = [r["id"] for r in pend if r["id"] <= top]
    kv_set("scan_id", (min(pids) - 1) if pids else max(top, kv_int("scan_id")))
    trim_oldest(ARRIVE, ARRIVE, cap=20000)  # 兜底：别无限长


def _llm_code(ex) -> int:
    h = getattr(ex, "headers", None) or {}
    return _int(h.get("x-llm-code")) or 0


async def _auto_failed(k, rows, s, stats, now, ex):
    """单群整理失败：记失败/致命、规则兜底待办、必要时放弃这几条。"""
    code = _llm_code(ex)
    err = str(getattr(ex, "detail", "") or ex)[:300]
    AUTO["fail"][k] = fail_record(AUTO["fail"].get(k, {}), now, code, err, backoff0=AUTO_BACKOFF0, backoff_max=AUTO_BACKOFF_MAX, wall=_clock())
    n = AUTO["fail"][k]["n"]
    if code in LLM_FATAL_CODES or code == -1:
        AUTO["fatal"] = {"err": err, "short": llm_short(code, err), "hash": _shash(s), "ts": _clock()}
    _log.warning("自动整理失败 %s（第 %s 次）: %s", k[1], n, err)
    # 模型整理不了的时候，查寝/点名/开会这类「要你到场」的事先按规则变成待办，不等模型
    with contextlib.suppress(Exception):
        if rule_todos(k[0], k[1], rows, s):
            await refresh_live(s, stats, now, model_head=False)
    # 模型是好的（别的群在这个群失败以后成功过），就是这个群这几条一直不行：跳过，水位前进，待整理不再挂着
    oldest = _oldest(rows, now)
    model_ok = LLM_LAST_OK[0] > AUTO["fail"][k]["since"] and code not in LLM_FATAL_CODES and code != -1
    fatal = code in LLM_FATAL_CODES or code == -1
    age = _age(oldest)
    if should_give_up(n, age, model_ok, fatal, giveup_n=AUTO_GIVEUP_N, giveup_secs=AUTO_GIVEUP_SECS, giveup_hard=AUTO_GIVEUP_HARD):
        give_up_chat(k, rows, err)


async def auto_run_chat(k, rows, s, now: float | None = None, why: str = ""):
    """只整理一个群；成功后局部刷新首页那一期（不整篇重写）。"""
    now = now or _clock()
    AUTO["running"][k] = now
    AUTO["last_run"][k] = now
    bump()
    stats = {"new": len(rows), "sent": 0, "calls": 0, "chats": 1, "changed": 0, "secs": 0.0, "errors": 0, "skipped": 0}
    t0 = _clock()
    waited = clamp(now - _oldest(rows, now), 0.0)
    ok = False
    try:
        try:
            changed = await asyncio.wait_for(update_chat(k[0], k[1], rows, s, stats), AUTO_RUN_LIMIT)
        except asyncio.TimeoutError:
            raise HTTPException(502, f"大模型 {AUTO_RUN_LIMIT} 秒还没整理完这个群：稍后自动重试", headers={"x-llm-code": "0"})
        AUTO["fail"].pop(k, None)
        AUTO["ok_ts"] = _clock()
        for r in rows:
            ARRIVE.pop(r["id"], None)
        stats["changed"] = int(bool(changed))
        stats["secs"] = _secs(t0)
        if changed:
            await refresh_live(s, stats, now, bg_head=True)
        AUTO["done_ts"] = _now()
        kv_set("checked_ts", AUTO["done_ts"])
        ok = True
        return changed
    except Exception as ex:
        await _auto_failed(k, rows, s, stats, now, ex)
        return None
    finally:
        if AUTO["running"].get(k) == now:  # 占位已被超时释放并被新一轮接手时，别把别人的占位清掉
            AUTO["running"].pop(k, None)
        AUTO["last_end"][k] = _clock()
        secs = _secs(t0)
        AUTO_LOG.append({"ts": int(now), "chat": k[1], "source": k[0], "why": why, "n": len(rows), "sent": stats["sent"],
                         "calls": stats["calls"], "secs": secs, "wait": round(waited, 1), "ok": ok})
        _log.info(f"自动整理 {k[1]}（{why or '-'}）：{len(rows)} 条，送模型 {stats['sent']} 条，调用 {stats['calls']} 次，"
              f"用时 {secs} 秒，最早一条等了 {waited:.1f} 秒{'' if ok else '，失败'}")
        bump()
        wake_auto()  # 整理期间又来的消息：马上排下一轮


def auto_log_summary(sec: int = 3600) -> dict:
    return summarize(AUTO_LOG, sec)


def give_up_chat(k, rows, why=""):
    """这个群的这几条消息模型反复整理不了：推进水位（规则兜底已经提取过待办），清掉失败记录，不再算进待整理。"""
    if not rows:
        return
    top = max(r["id"] for r in rows)
    _advance_marks({k: top})
    for r in rows:
        ARRIVE.pop(r["id"], None)
    AUTO["fail"].pop(k, None)
    kv_add("skipped_msgs", len(rows))
    _log.warning(f"自动整理跳过 {k[1]} 的 {len(rows)} 条（反复失败：{why[:80]}）")


_live_lock = asyncio.Lock()
async def refresh_live(s: dict | None = None, stats: dict | None = None, now: float | None = None, model_head: bool = True,
                       bg_head: bool = False):
    """某个群整理完：把首页那一期按事项表重新拼一遍（不调模型），原地更新；
    只有出现新的要紧事项（48 小时内截止 / @我）时才重写头条：先用规则拼一句马上写进去（不让头条拖慢事项上首页），
    模型头条每 10 分钟最多一次，写好后再换上。"""
    s = s or settings()
    now = now or _clock()
    async with _live_lock:
        with db() as c:
            latest = latest_digest(c)
        prev = body_of(latest) if latest else {}
        hours = latest["hours"] if latest and latest["hours"] in (24, 72) else 24
        body = build_body(hours, s)
        new, head, opens, want_model = live_head_plan(prev, body, bool(latest), kv_get("head_ts", 0), now, HEAD_GAP, model_head)
        if want_model:
            kv_set("head_ts", int(now))
        body["headline"] = valid_headline(head, opens)  # 旧头条说的事已勾完成/过期：这里就换掉，不等首页来修
        today = _ymd(now)
        body.update(stats=stats or {}, mode="live", auto=True, live=True, live_day=today, upto_id=kv_int("scan_id"))
        with db() as c:
            if latest and prev.get("live") and latest["hours"] == hours and prev.get("live_day") == today:
                c.execute("UPDATE digests SET ts=?, body=? WHERE id=?", (_now(), _jd(body), latest["id"]))
                body["id"] = latest["id"]
            else:  # 定时群报 / 手动整理之后、或跨天：开新的一期，之后原地更新
                body["id"] = c.execute("INSERT INTO digests(ts,hours,body) VALUES(?,?,?)",
                                       (_now(), hours, _jd(body))).lastrowid
    newtodo = [t for t in new if t in body["todos"]]
    if newtodo and s.get("push_digest"):  # 免打扰时 push 会攒着，到点合并成一条
        await push_new_todos(newtodo, s)
    if want_model and bg_head:  # 自动整理：模型头条放后台，不占这个群的「正在整理」时间
        spawn(_model_head(body, s, stats))
    elif want_model:
        await _model_head(body, s, stats)
    return body


async def _model_head(body, s, stats):
    try:
        mh = await make_headline(body, s, stats=stats)
        async with _live_lock:
            with db() as c:
                r = digest_by_id(c, body["id"], "body")
                if r:
                    cur = body_of(r)
                    mh = fresh_headline({**cur, "headline": mh})  # 模型写好时可能已经有事被勾完成：按当前状态校验
                    cur["headline"] = mh
                    c.execute("UPDATE digests SET ts=?, body=? WHERE id=?", (_now(), _jd(cur), body["id"]))
                    body["headline"] = mh
    except Exception as ex:
        _log.warning("模型头条失败，保留规则头条: %s", ex)


async def auto_tick(s: dict | None = None, now: float | None = None) -> float | None:
    """一次调度：收尾水位 + 启动到点的群（不超过并发上限）。返回下一次该醒的时间。"""
    s = s or settings()
    stale = (now or _clock()) - (AUTO_RUN_LIMIT * 2 + 60)
    for k in [k for k, t0 in AUTO["running"].items() if t0 < stale]:  # 任务异常没清占位：释放，别让这个群永远卡在「整理中」
        AUTO["running"].pop(k, None)
        _log.warning("自动整理占位超时已释放: %s", k[1])
    auto_sweep(s)
    ready, nxt = auto_plan(s, now)
    room = AUTO_PARALLEL - len(AUTO["running"])
    for k, rs, why in ready[:clamp(room, 0)]:
        AUTO["running"][k] = now or _clock()  # 先占位，避免下一轮重复启动
        spawn(auto_run_chat(k, rs, s, now, why))
    if len(ready) > room:
        nxt = _clock() + 1
    return nxt


def auto_status(s: dict | None = None) -> dict:
    s = s or settings()
    if not s.get("auto_on"):
        return {"state": "off"}
    f = auto_blocked(s)
    if f:
        return {"state": "failed", "reason": f["short"], "err": f["err"], "fatal": True}
    if AUTO["running"]:
        return {"state": "running", "n": len(AUTO["running"]), "chats": [k[1] for k in AUTO["running"]][:6]}
    fails = list(AUTO["fail"].values())
    if fails:
        last = max(fails, key=lambda v: v["ts"])
        # 偶发失败（限流、超时）后台自己退避重试，用户无感；连续失败超过 5 分钟、期间没有任何群整理成功才提示
        since = min(v.get("since", v["ts"]) for v in fails)
        if last["ts"] > AUTO["ok_ts"] and not _within(since, AUTO_FAIL_SHOW):
            return {"state": "failed", "reason": llm_short(last["code"], last["err"]), "err": last["err"], "fatal": False,
                    "retry_in": _retry_in(fails), "n": len(fails)}
    return {"state": "idle"}


def data_rev(s: dict | None = None) -> str:
    """首页/群页数据的轻量版本号：事项、群要点、群报、@我、完成/置顶、设置任一变化就变。"""
    s = s or settings()
    with db() as c:
        a = tuple(c.execute("SELECT COUNT(*), COALESCE(MAX(updated_ts),0), COALESCE(SUM(pinned),0), "
                            "COALESCE(SUM((CASE status WHEN 'open' THEN 1 WHEN 'done' THEN 2 ELSE 3 END) * (id % 9973)),0) FROM items").fetchone())
        b = tuple(c.execute("SELECT COALESCE(MAX(updated_ts),0), COUNT(*) FROM chat_state").fetchone())
        d = latest_digest(c, "id, ts")
        m = c.execute("SELECT COALESCE(MAX(id),0) FROM msgs WHERE at_me=1").fetchone()[0]
        x = (c.execute("SELECT COUNT(*) FROM todo_done").fetchone()[0], c.execute("SELECT COUNT(*) FROM pins").fetchone()[0])
    raw = repr((a, b, tuple(d) if d else None, m, x, _shash(s)))
    return hashlib.md5(raw.encode()).hexdigest()[:12]


def updated_ts():
    with db() as c:
        d = latest_digest(c, "ts")
    return max(d["ts"] if d else 0, kv_int("checked_ts")) or None


async def auto_loop():
    ev = asyncio.Event()
    _WAKE.append(ev)
    while True:
        nxt = None
        try:
            nxt = await auto_tick()
        except Exception as ex:
            _log.warning("自动整理调度出错: %s", ex)
        wait = AUTO_TICK if nxt is None else clamp(nxt - _clock() + 0.05, 0.3, AUTO_TICK)
        try:
            await asyncio.wait_for(ev.wait(), wait)
            await asyncio.sleep(0.3)  # 收到消息被唤醒：稍等一下，让同一批消息一起落库
        except asyncio.TimeoutError:
            pass
        ev.clear()


def _item_from_key(k: str):
    if isinstance(k, str) and k.startswith("item:") and k[5:].isdigit():
        with db() as c:
            return c.execute("SELECT id,status,title,chat,due FROM items WHERE id=?", (int(k[5:]),)).fetchone()
    return None


RETRY_WINDOW = 600  # 稍后提醒没送达时最多补试 10 分钟


async def check_snoozed():
    now = _now()
    with db() as c:
        rows = c.execute("SELECT k,title,until,chat,due FROM snooze WHERE until<=?", (now,)).fetchall()
    done = done_records()
    sent = 0
    for r in rows:
        with db() as c:
            drop_snooze(c, r["k"])
        it = _item_from_key(r["k"])
        if it is not None:  # 挂在事项 id 上：完成了 / 已关闭就不提醒
            if it["status"] != "open":
                continue
            t = {"title": it["title"], "chat": it["chat"], "id": it["id"], "due": it["due"] or ""}
            with db() as c:  # 用户亲手定的时间到了，系统自动的「还剩 N 小时」就不必再响一遍
                c.execute("UPDATE items SET reminded=1 WHERE id=?", (it["id"],))
        else:
            if r["k"].startswith("item:") and r["k"][5:].isdigit():  # 事项已被清理：不能拿「item:123」当标题推出去
                if not r["title"] or r["title"] == r["k"]:
                    continue
            t0, ch0 = split_key(r["k"])
            t = {"title": r["title"] or t0, "chat": r["chat"] or ch0, "due": r["due"] or ""}
            if find_match(t, done):
                continue
        nd = _nowdt()
        tail = due_tail(t.get("due") or "", parse_due(t["due"], nd) if t.get("due") else None, nd)
        ok = await push("提醒：" + t["title"], t["chat"] + tail, force=True, level="timeSensitive", url=f"/#todo/{t['id']}" if t.get("id") else "",
                        _retrying=True)
        if not ok and not in_quiet(settings()) and now - (r["until"] or 0) < RETRY_WINDOW:  # 网络抖动没送达：留着，下一轮再试，别让用户亲手定的提醒悄悄丢掉
            with db() as c:
                c.execute("INSERT OR REPLACE INTO snooze(k,title,until,chat,due) VALUES(?,?,?,?,?)",
                          (r["k"], r["title"], r["until"], r["chat"], r["due"]))
            continue
        sent += 1
    return sent


async def _fire_due_reminder(t, now, n, s):
    """待办进了「截止前 n 小时」窗口就推一条提醒；返回是否算送达。"""
    due = parse_due(t.get("due", ""), now)
    if not due or not (remind_start(due, n, s) <= now <= due):
        return False
    left = int((due - now).total_seconds() // 60)
    when = "不到 1 分钟" if left < 1 else f"{left} 分钟" if left < 60 else f"{left // 60} 小时" + (f" {left % 60} 分钟" if left % 60 else "")  # 整点不再写「2 小时 0 分钟」
    ok = await push(f"还剩 {when}：{t.get('title', '')}", f"截止 {t.get('due')} · {t.get('chat', '')}", force=True, level="timeSensitive",
                    url=f"/#todo/{t['id']}" if t.get("id") else "", tag=f"due-{t.get('id') or todo_key(t)}", _retrying=True)
    return ok or in_quiet(s)  # 没送达就不记「已提醒」，下一轮再试（截止前一直有效）；免打扰期间已攒起来，算送达


async def check_reminders():
    await check_snoozed()
    s = settings()
    n = clamp(_int(s.get("remind_hours")) or 0, 0, 10**9)
    if n <= 0 or not has_push(s):
        return 0
    now = _nowdt()
    sent = 0

    async def fire(t):
        return await _fire_due_reminder(t, now, n, s)
    with db() as c:  # 新：挂在事项 id 上，每件事只提醒一次，完成的不提醒
        # 已设了稍后提醒的事项：用户自己选了时间，自动提醒让路，免得同一件事连响两次
        its = c.execute("SELECT id,source,chat,title,due FROM items WHERE kind='todo' AND status='open' AND reminded=0 AND due!='' "
                        "AND 'item:'||id NOT IN (SELECT k FROM snooze WHERE until>?)", (_clock(),)).fetchall()
    for it in its:
        if in_digest(it["source"], it["chat"], s) and await fire(dict(it)):
            with db() as c:
                c.execute("UPDATE items SET reminded=1 WHERE id=?", (it["id"],))
            sent += 1
    # 兼容：旧版群报（没有事项 id）里的待办
    with db() as c:
        d = latest_digest(c)
        done = _records(c, "todo_done")
        seen = _records(c, "reminded")
    for t in (body_of(d).get("todos", []) if d else []):
        if t.get("id") or find_match(t, done) or find_match(t, seen):
            continue
        if await fire(t):
            with db() as c:
                c.execute("INSERT OR REPLACE INTO reminded(k,ts,title,chat,due) VALUES(?,?,?,?,?)",
                          (todo_key(t), _now(), t.get("title") or "", t.get("chat") or "", t.get("due") or ""))
            seen.append({"k": todo_key(t), "title": t.get("title") or "", "chat": t.get("chat") or "", "due": t.get("due") or ""})
            sent += 1
    return sent


def migrate_items():
    """旧数据迁移：items 表为空而有旧群报时，把最近一期的待办/通知导入（保留已完成、置顶），
    各群要点导入 chat_state，水位设到当前，避免第一次就把所有旧消息重新整理一遍。"""
    with db() as c:
        if c.execute("SELECT 1 FROM items LIMIT 1").fetchone() or kv_get("migrated_items"):
            return 0
        d = latest_digest(c, where="hours<168")
        if not d:
            return 0
        body = body_of(d)
        done, pins = _records(c, "todo_done"), _records(c, "pins")
        srcs = {r["chat"]: r["source"] for r in c.execute("SELECT chat, source FROM msgs GROUP BY chat")}
        top = c.execute("SELECT MAX(id) i FROM msgs").fetchone()["i"] or 0
        n = 0
        for kind, lst in (("todo", body.get("todos") or []), ("notice", body.get("notices") or [])):
            for t in lst:
                if not t.get("title"):
                    continue
                st = "done" if kind == "todo" and find_match(t, done) else "open"
                c.execute("INSERT INTO items(source,chat,kind,title,detail,due,sender,quote,urgency,status,first_ts,updated_ts,pinned) "
                          "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (srcs.get(t.get("chat"), "QQ"), t.get("chat") or "", kind, t["title"], t.get("detail") or "", t.get("due") or "",
                           t.get("sender") or "", t.get("quote") or "", t.get("urgency") if t.get("urgency") in ("high", "mid", "low") else "mid",
                           st, d["ts"], d["ts"], int(bool(find_match(t, pins)))))
                n += 1
        c.executemany("INSERT OR REPLACE INTO chat_state(source,chat,last_msg_id,summary,updated_ts) VALUES(?,?,?,?,?)",
                      [(srcs.get(g["chat"], "QQ"), g["chat"], top, g.get("gist") or "", d["ts"])
                       for g in body.get("groups") or [] if g.get("chat")])
        kv_set("scan_id", body.get("upto_id") or top, c)
        kv_set("migrated_items", 1, c)
    return n


LOOP_RESTARTS: dict[str, int] = {}  # 守护循环重启次数，healthz 暴露：非零说明后台循环出过错，去看日志


async def supervise(name: str, make, retry: float = 5.0, cap: float = 120.0):
    """常驻循环的守护：循环体意外抛错（数据库瞬时锁、坏数据）时记日志并重启，而不是悄悄死掉让整理/提醒永远停摆。
    连续失败时间隔翻倍直到 cap（稳定运行超过 cap 后重置），避免坏数据让它每 5 秒刷一条堆栈。"""
    wait = retry
    while True:
        t0 = _clock()
        try:
            await make()
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            if _clock() - t0 > cap:  # 跑了很久才出错是偶发，不该继承之前攒下的退避
                wait = retry
            LOOP_RESTARTS[name] = LOOP_RESTARTS.get(name, 0) + 1
            _log.exception("%s循环异常退出，%ss 后重启", name, wait)
            await asyncio.sleep(wait)
            wait = clamp(wait * 2, 0, cap)


async def _timed_digests(s, now, last):
    """整点总结 + 周日晚周报；返回 (本轮是否跑了, 更新后的已跑集合)。"""
    ran = False
    if now.hour in digest_hours(s) and (now.date(), now.hour) not in last:
        ran = True
        last = {(now.date(), now.hour)}
        try:
            d = await make_digest(24)
            if s.get("push_digest"):
                n = len([t for t in d.get("todos", []) if not t.get("done")])
                await push(("群报 · " + (f"{n} 件待办" if n else "没什么要你管的")), d.get("headline", ""), force=True, web=False)
        except Exception as ex:
            _log.warning("自动总结失败: %s", ex)
    if (s.get("weekly_digest") and now.weekday() == 6 and now.hour == 20
            and ("wk", now.date()) not in last):
        last = last | {("wk", now.date())}
        ran = True
        try:
            d = await make_digest(168)
            if s.get("push_digest"):
                await push(weekly_title(d), f"{d.get('count', 0)} 条消息 · {d.get('chats', 0)} 个群。" + d.get("headline", ""), force=True, web=False)
        except Exception as ex:
            _log.warning("周报失败: %s", ex)
    return ran, last


async def _daily_prune(now):
    """每天清理过期消息+备份。"""
    if now.hour >= 4 and kv_get("pruned_day") != _today():  # 每天清理过期消息+备份：4 点后第一次醒来就做，记在库里——4 点那会儿服务不在（重启/升级）也会补上，重启也不会重做
        kv_set("pruned_day", _today())
        with contextlib.suppress(Exception):
            probs = await asyncio.to_thread(prune_db)
            if probs:  # 备份失败 / 磁盘将满：不再只写日志，Bark 提醒一次（每天凌晨最多一条）
                await push("群报需要留意", "；".join(probs), key="sys-health", force=True, level="active", web=False)


async def scheduler():
    async def loop():
        last, qq_cleaned = set(), 0.0
        if kv_get("rule_backfill") != VERSION:  # 升级后补一遍最近几小时漏掉的查寝/点名/开会待办（每个版本一次）
            kv_set("rule_backfill", VERSION)
            try:
                if rule_backfill():
                    await refresh_live(settings(), model_head=False)
            except Exception as ex:
                _log.warning("规则补建待办失败: %s", ex)
        while True:
            now = _nowdt()
            s = settings()
            ran, last = await _timed_digests(s, now, last)
            if not ran and s.get("auto_on"):
                try:  # 截止过了 / 通知过期：代码规则关闭（不调模型），首页跟着更新
                    if expire_items():
                        await refresh_live(s)
                except Exception as ex:
                    _log.warning("过期事项整理失败: %s", ex)
            try:
                await flush_held()
                await check_reminders()
            except Exception as ex:
                _log.warning("截止提醒失败: %s", ex)
            for alert in (stall_alert, offline_alert, wx_alert, token_alert, llm_alert, pend_alert, disk_alert, backup_alert):  # 各自独立：一个报错不挡住后面的
                try:
                    await alert()
                except Exception as ex:
                    _log.warning("系统提醒 %s 失败: %s", alert.__name__, ex)
            if not _within(qq_cleaned, 6 * 3600):  # 每 6 小时清一次 QQ 媒体缓存（启动后先清一次）
                qq_cleaned = _clock()
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(clean_qq_cache)
            await _daily_prune(now)
            await asyncio.sleep(60)
    return asyncio.gather(supervise("定时任务", loop), supervise("自动整理", auto_loop))


# 保留期表：每天凌晨统一清理，新增要清的表只改这里。(表, 时间列, 保留天数, 额外条件)
RETENTION = [
    ("sessions", "exp", 0, ""),                  # 已过期的登录会话
    ("pushed", "ts", 30, ""),                    # 推送去重记录
    ("llm_log", "ts", 3, ""),                    # 大模型调用统计
    ("digests", "ts", 90, ""),                   # 历史整理
    ("reminded", "ts", 60, ""),                  # 提醒记录
    ("todo_done", "ts", 90, ""),                 # 勾掉记录
    ("pins", "ts", 365, ""),                     # 置顶待办记录：一年前置顶的早已不在任何整理里（置顶中的事项本身在 items 里不受影响）
    ("snooze", "until", 30, ""),                 # 早已触发的稍后提醒
    ("chat_brief", "ts", 30, ""),                # 群聊速览缓存（整段摘要，改名/退群/不再点开的群会一直留着）；过期重算即可
    ("push_subs", "ts", 180, "ok_ts=0"),         # 订阅了半年从没推成功过的设备（换机/清缓存后残留，发了也到不了）
    ("qq_names", "ts", 400, ""),                 # QQ 号→名字缓存（@ 还原人名用）
    ("items", "updated_ts", 90, "status!='open' AND pinned=0"),  # 已完成/过期的旧事项
]


def load_qq_names():
    """启动时把落库的 QQ 名字读回内存（按时间先后，最近的留在后面）：重启后没发过言的人被 @ 也还是人名，不是「@某人」。"""
    with db() as c:
        for r in c.execute("SELECT uid, name FROM qq_names ORDER BY ts LIMIT 5000"):
            _QQ_NAMES[r[0]] = r[1]


load_qq_names()


class DBCorrupt(RuntimeError):
    """快照自检没过：数据库本身疑似损坏（不是磁盘/权限的小毛病）。"""


def backup_db(keep=None):
    """每天一份数据库快照（sqlite 在线备份，不阻塞写入）放在数据库同目录 backups/，只留最近 keep 份；失败不影响主流程。"""
    import sqlite3 as _sq
    d = os.path.join(os.path.dirname(DB) or ".", "backups")
    os.makedirs(d, exist_ok=True)
    for f in os.listdir(d):  # 上次备份中途被强杀（OOM/断电）会留下 .tmp，不清掉就一直占着磁盘
        if f.endswith(".db.tmp"):
            with contextlib.suppress(OSError):
                os.remove(os.path.join(d, f))
    free, size = disk_free_mb(), os.path.getsize(DB) // 1048576 if os.path.exists(DB) else 0
    if free is not None and free < size * 2 + HEALTH_MIN_DISK_MB:  # 快照要写一份和库一样大的文件；磁盘紧张时硬写会把库本身挤到写不进
        raise RuntimeError("磁盘剩余 %s MB，不够再存一份 %s MB 的快照，跳过" % (free, size))
    dst = os.path.join(d, "qunbao-" + _today().replace("-", "") + ".db")
    tmp = dst + ".tmp"  # 先写临时文件、校验通过再换名：写到一半断电/写满，不会留下半份快照顶掉今天的好快照
    try:
        src = db(); out = _sq.connect(tmp)
        try:
            src.backup(out)
        finally:
            out.close(); src.close()
        chk = _sq.connect(tmp)
        try:
            ok = chk.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        finally:
            chk.close()
        if not ok:
            raise DBCorrupt("backup quick_check failed")
        os.replace(tmp, dst)
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)
    for f in sorted(x for x in os.listdir(d) if x.startswith("qunbao-") and x.endswith(".db"))[:-(keep or BACKUP_KEEP)]:
        os.remove(os.path.join(d, f))
    return dst


def backup_age_h():
    """最近一份数据库快照距今多少小时；还没有快照返回 None（healthz 里能看出备份是否在正常运行）。"""
    d = os.path.join(os.path.dirname(DB) or ".", "backups")
    try:
        t = max(os.path.getmtime(os.path.join(d, f)) for f in os.listdir(d) if f.endswith(".db"))
    except (OSError, ValueError):
        return None
    return round(_age(t) / 3600, 1)


HEALTH_MIN_DISK_MB = 20


def last_msg_age_min():
    """最近一条入库消息距今多少分钟；还没有消息返回 None（healthz 里能看出 QQ/微信是否悄悄断流）。"""
    try:
        with db() as c:
            r = c.execute("SELECT MAX(ts) t FROM msgs").fetchone()
    except Exception as ex:  # 读库失败不能和「还没有消息」混成一样：记一行，healthz 照旧返回 None
        _log.warning("读最近消息时间失败: %s", ex)
        return None
    return round(_age(r["t"]) / 60) if r and r["t"] else None


def stall_limit_min(hour):
    """悄悄断流多久算异常：凌晨本来就安静，早 9 点前要静默 12 小时，其余 6 小时（首页黄条和 Bark 提醒共用这一条口径）。"""
    return 720 if hour < 9 else 360


def stall_minutes():
    """通道显示在线、却已异常久没收到消息时返回静默分钟数，否则 None。"""
    age = last_msg_age_min()
    if age is None or age < stall_limit_min(_nowdt().hour):
        return None
    if not (_within(kv_int("heartbeat"), 180) or _within(kv_int("seen_wx"), 6 * 3600)):
        return None  # 通道本来就离线，设置页已经显示离线，不算「悄悄」
    return age


ALERT_REPEAT_S = 24 * 3600


async def sys_alert(flag, key, bad, ok):
    """系统提醒统一规则：出问题时只推一次（kv 标记），恢复后静音推一条；深夜（23–7 点）出问题也静音。
    bad=(标题, 正文) 表示正在出问题，None 表示正常；ok=(标题, 正文) 是恢复提示。"""
    # 推送真发出去（或被免打扰攒住）才记标记：Bark 临时不通时下一轮还会再试，不会悄悄吞掉提醒
    if bad is None:
        if kv_get(flag) and (await push(ok[0], ok[1], key=key, force=True, level="passive", web=False) or in_quiet(settings())):
            kv_set(flag, ""); kv_set(flag + "_n", "")
        return
    night = _nowdt().hour < 7 or _nowdt().hour >= 23
    last = kv_int(flag)
    if last:
        # 问题一整天还没解决：白天再提醒一次（只推一次容易被淹没），之后每 24 小时一次；旧版标记「1」按刚提醒过处理
        if last < 10**9:
            kv_set(flag, str(int(_now())))
            return
        # 深夜那条是静音推的，早上多半没人看：白天（过 1 小时后）补一次，之后才按 24 小时一次
        slept = bool(kv_get(flag + "_n"))
        if night or _now() - last < (3600 if slept else ALERT_REPEAT_S):
            return
        bad = ("[仍未解决] " + bad[0], bad[1])
    if await push(bad[0], bad[1], key=key, force=True, level="passive" if night else "active", web=False) or in_quiet(settings()):
        kv_set(flag, str(int(_now())))
        kv_set(flag + "_n", "1" if night else "")


def dur_zh(m):
    """分钟数说成人话：不到 2 小时写分钟，不到 2 天写小时，再长写天（提醒标题共用，「50 小时」不再让人自己换算）。"""
    m = int(m)
    return "%d 分钟" % m if m < 120 else "%d 小时" % (m // 60) if m < 2880 else "%d 天" % (m // 1440)


async def stall_alert():
    """悄悄断流（手机转发被杀/NapCat 掉线）时提醒；每次断流只提醒一回。"""
    age = stall_minutes()
    await sys_alert("stall_alert", "sys-stall",
                    None if age is None else ("群报：已 %s没收到消息" % dur_zh(age), "QQ/微信显示在线，但一直没有新消息。检查转发手机的后台权限，或 NapCat 是否还登录着。"),
                    ("群报：消息恢复了", "又收到新消息了，转发已恢复正常。断流期间的消息可能漏收，重要的群建议翻一下原文。"))


OFFLINE_MIN = 30


def qq_offline_minutes():
    """QQ（NapCat）心跳曾经有过、却已超过 30 分钟没来时返回掉线分钟数，否则 None。从没连过 QQ（没有心跳记录）不算。"""
    hb = kv_int("heartbeat")
    if not hb:
        return None
    m = int((_now() - hb) // 60)
    return m if m >= OFFLINE_MIN else None


async def offline_alert():
    """NapCat 掉线（容器挂了/QQ 被踢下线）时提醒：断流提醒只管「显示在线却没消息」，通道已离线时以前谁也不会通知你。"""
    m = qq_offline_minutes()
    await sys_alert("offline_alert", "sys-offline",
                    None if m is None else ("群报：QQ 通道掉线了（%s）" % dur_zh(m), "NapCat 的心跳停了，QQ 群消息现在收不到。检查 NapCat 容器是否在跑、QQ 是否被踢下线。"),
                    ("群报：QQ 通道恢复了", "NapCat 心跳回来了。掉线期间的 QQ 群消息可能漏收。"))


WX_SILENT_H = 24


def wx_silent_hours():
    """微信转发悄悄停了：以前收过微信消息、微信已超过 24 小时没新消息，而 QQ 最近 2 小时还在收（说明整套服务是活的、只有微信这路没了）。
    返回微信静默小时数，否则 None；只用 QQ 在线作对照，纯微信用户不会误报。"""
    c = db()
    try:
        w = c.execute("SELECT MAX(ts) t FROM msgs WHERE source='微信'").fetchone()["t"]
        q = c.execute("SELECT MAX(ts) t FROM msgs WHERE source='QQ'").fetchone()["t"]
    finally:
        c.close()
    if not w or not q or _now() - q > 2 * 3600:
        return None
    h = int((_now() - w) // 3600)
    return h if h >= WX_SILENT_H else None


async def wx_alert():
    """微信那路手机转发被杀/通知权限丢了时提醒：整体断流提醒只在所有通道都没消息时才响，QQ 一直有消息就盖住了微信的沉默。"""
    h = wx_silent_hours()
    await sys_alert("wx_alert", "sys-wx",
                    None if h is None else ("群报：微信已 %s没收到消息" % dur_zh(h * 60), "QQ 还在正常收，只有微信这路停了。检查备用安卓机的转发 App：后台权限、通知读取权限、是否被系统杀掉。"),
                    ("群报：微信消息恢复了", "又收到微信消息了。停转发期间的微信群消息漏收了，重要的群建议在微信里翻一下。"))


async def token_alert():
    """转发口令对不上（改了 token 却没改手机/NapCat、或抄错）时提醒：这种请求会被 401 挡掉，整条通道悄悄没消息，断流提醒要等好几个小时才响。"""
    ch = token_rejected()
    await sys_alert("token_alert", "sys-token",
                    None if ch is None else ("群报：%s转发的口令被拒了" % ch, "%s那路最近连续被拒收（口令不对），消息没有入库。核对%s里填的口令和服务器 .env 是否一致。" % (ch, "NapCat 上报设置" if ch == "QQ" else "转发 App")),
                    ("群报：转发口令恢复了", "口令对上了，转发恢复。口令错期间的消息没有收进来。"))


async def llm_alert():
    """大模型报错（余额/密钥/地址）时提醒：没人开首页就看不到黄条，消息却一直没人整理。"""
    err = llm_err_shown()
    await sys_alert("llm_alert", "sys-llm", ("群报：大模型调用失败，消息暂停整理", err) if err else None,
                    ("群报：大模型恢复了", "又能正常整理消息了，积压的会自动补上。"))


BACKUP_STALE_H = 72
PEND_STUCK_MIN = 60


async def pend_alert():
    """有消息等了超过 60 分钟还没整理（自动整理开着、且不是大模型报错——那个有单独提醒）时提醒；积压清掉后静音推一条恢复。"""
    s = settings()
    stuck = None
    if s.get("auto_on") and not llm_err_shown():
        rows, d = await asyncio.to_thread(pending_info, s)
        if rows and d.get("oldest", 0) >= PEND_STUCK_MIN * 60:
            stuck = (d["msgs"], d["oldest"] // 60)
    await sys_alert("pend_alert", "sys-pend",
                    None if stuck is None else ("群报：%d 条消息 %s没整理" % (stuck[0], dur_zh(stuck[1])), "自动整理好像卡住了，消息先存着没丢。看一眼服务是否在跑、模型接口是否可达；首页状态行也会写原因。"),
                    ("群报：积压整理完了", "待整理的消息已经清空，自动整理恢复正常。"))


async def backup_alert():
    """数据库快照超过 72 小时没更新时提醒（每天凌晨自动备份，停了说明备份挂了而没人知道）；还没有快照不算。"""
    age = backup_age_h()
    await sys_alert("backup_alert", "sys-backup",
                    ("群报：数据库已 %d 天没备份" % (age // 24), "每天凌晨的自动快照停了。看一眼磁盘空间和服务日志；设置页「数据库快照」可手动备份。") if age is not None and age >= BACKUP_STALE_H else None,
                    ("群报：备份恢复了", "数据库快照又在正常更新了。"))


DISK_WARN_MB = 100


async def disk_alert():
    """磁盘只剩不到 100 MB 时提醒（写满后消息存不进去，比 healthz 503 早一步）；回到两倍阈值以上才算恢复，避免抖动。"""
    free = disk_free_mb()
    if free is None or (DISK_WARN_MB <= free < DISK_WARN_MB * 2):
        return
    await sys_alert("disk_alert", "sys-disk",
                    ("群报：服务器磁盘快满了（剩 %d MB）" % free, "写满后新消息会存不进去。清理 docker 镜像/日志，或扩容磁盘；设置页「数据库快照」可删旧快照。") if free < DISK_WARN_MB else None,
                    ("群报：磁盘空间恢复了", "剩余空间够用了，消息可以正常入库。"))


def disk_free_mb():
    """数据目录所在磁盘剩余空间（MB）；读不到返回 None。小服务器磁盘写满会让数据库写入失败。"""
    try:
        return int(shutil.disk_usage(os.path.dirname(DB) or ".").free // 1048576)
    except OSError:
        return None


def shrink_db(min_free_mb=100):
    """清理后空闲页占文件 1/4 以上且超过 min_free_mb 时 VACUUM 回收磁盘（备份之后做，磁盘不够就不做）。返回回收的 MB。"""
    try:
        c = db()
        try:
            ps = c.execute("PRAGMA page_size").fetchone()[0]
            fl = c.execute("PRAGMA freelist_count").fetchone()[0] * ps
            total = c.execute("PRAGMA page_count").fetchone()[0] * ps
            if fl < min_free_mb * 1048576 or fl * 4 < total:
                return 0
            free = disk_free_mb()
            if free is not None and free * 1048576 < total * 1.2:
                return 0
            c.execute("VACUUM")
            return fl // 1048576
        finally:
            c.close()
    except Exception as e:
        _log.warning("数据库瘦身失败: %s", e)
        return 0


def prune_db(now=None):
    """每天一次：按保留期表清旧记录和过期消息（keep_days 可设置），再刷新索引统计并截断 WAL。"""
    now = int(now or _clock())
    keep = clamp(_int(settings().get("keep_days")) or KEEP_DAYS, 1, 10**9)
    with db() as c:
        for table, col, days, cond in RETENTION:
            c.execute(f"DELETE FROM {table} WHERE {col}<?" + (f" AND {cond}" if cond else ""), (now - days * 86400,))
        c.execute("DELETE FROM msgs WHERE ts<?", (now - keep * 86400,))
        # 群状态（水位+要点）：群已没有任何保留期内的消息、也这么久没整理过（退群/改名的旧群）就清掉；msgs.id 只增不减，群再活跃会从新消息重新开始，不会重复整理
        c.execute("DELETE FROM chat_state WHERE updated_ts<? AND NOT EXISTS (SELECT 1 FROM msgs m WHERE m.source=chat_state.source AND m.chat=chat_state.chat)", (now - keep * 86400,))
    with contextlib.suppress(Exception):
        c = db(); c.execute("PRAGMA optimize"); c.execute("PRAGMA wal_checkpoint(TRUNCATE)"); c.close()
    probs = []
    try:
        backup_db()
    except Exception as e:
        _log.warning("数据库备份失败: %s", e)
        probs.append("数据库自检没通过，疑似损坏。旧快照原样保留，不会被覆盖；请在服务器上用 digest/restore.py 从最近的快照恢复" if isinstance(e, DBCorrupt) else "数据库备份失败（%s）" % str(e)[:60])
    shrink_db()
    free = disk_free_mb()
    if free is not None and free < 500:
        probs.append("数据盘仅剩 %d MB，快写满了" % free)
    return probs


# ---------------- 清 NapCat 里 QQ 的媒体缓存 ----------------
# 群报显示图片直接从 QQ 服务器加载（过期换 rkey），不用 QQ 本地缓存；这些缓存只占空间。
# 只删 nt_data 下的 Pic / Video / Ptt / Thumb 目录里超过 6 小时的文件，登录数据、数据库一律不碰。
from urgent import is_urgent, shash as _shash, _hooks as _urgent_hooks, URGENT_WORDS, DUE_TASK_RE, DUE_WHEN_RE  # noqa: E402,F401 (0.34.37 拆出)
_urgent_hooks.update(chat_mode=lambda *a: chat_mode(*a), rule_event=lambda r: rule_event(r))
from qqcache import QQ_CACHE_DIRS, clean_qq_cache  # noqa: E402,F401 (0.34.35 拆出)


# ---------------- 网页接口 ----------------
URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&*+=%]+")


def extract_links(rows, limit=20, s=None):
    seen, out = set(), []
    for r in rows:
        if AD_RE.search(r["text"] or "") or (s is not None and "source" in r.keys() and not in_digest(r["source"], r["chat"], s)):
            continue
        for u in URL_RE.findall(r["text"] or ""):
            u = u.rstrip(".,;!?，。；！？、")
            if u in seen:
                continue
            seen.add(u)
            out.append({"url": u, "chat": r["chat"], "sender": r["sender"], "ts": r["ts"]})
            if len(out) >= limit:
                return out
    return out


def todo_diff(cur: dict, prev: dict | None) -> dict | None:
    if prev is None:
        return None
    old, new = prev.get("todos", []) or [], cur.get("todos", []) or []
    if any(t.get("id") for t in new):  # 新版：按事项 id 对比
        oi = {t.get("id") for t in old if t.get("id")}
        ni = {t.get("id") for t in new if t.get("id")}
        return {"new": [t["title"] for t in new if t.get("id") and t["id"] not in oi and not t.get("done")],
                "gone": len(oi - ni), "kept": len(ni & oi)}
    added = [t.get("title", "") for t in new if not find_match(t, [{"k": todo_key(p), **p} for p in old])]
    gone = sum(1 for p in old if not find_match(p, [{"k": todo_key(t), **t} for t in new]))
    return {"new": added, "gone": gone, "kept": len(new) - len(added)}


def body_of(row) -> dict:
    """digests 行的 body JSON 解析只在这一处。"""
    try:
        b = json.loads(row["body"])
    except (ValueError, TypeError):
        _log.warning("摘要 #%s 的内容解析失败（数据库可能损坏），按空内容处理；首页该期会显示为空", row["id"] if "id" in row.keys() else "?")
        return {}
    return b if isinstance(b, dict) else {}


def digest_row(d):
    body = body_of(d)
    body["id"] = d["id"]
    return body


def valid_headline(head, opens, gone=None) -> str:
    """头条校验：规则见 headline.check_headline；这里只负责补上最近 7 天已完成/过期的标题。"""
    if gone is None:
        with db() as c:
            gone = [r["title"] for r in c.execute(
                "SELECT title FROM items WHERE status!='open' AND updated_ts>=? ORDER BY updated_ts DESC LIMIT 300",
                (_now() - 7 * 86400,))]
    return check_headline(head, opens, gone)


def fresh_headline(body):
    """头条说的那件事已经勾完成 / 过期了，就别再挂在最上面：换成还没做的最要紧的一件（不调模型）。周报不动。"""
    head = body.get("headline") or ""
    if body.get("mode") == "weekly":
        return head
    opens = [t for t in body.get("todos", []) if not t.get("done")] + (body.get("notices") or [])
    gone = [t.get("title", "") for t in body.get("todos", []) if t.get("done")]
    with db() as c:
        gone += [r["title"] for r in c.execute(
            "SELECT title FROM items WHERE status!='open' AND updated_ts>=? ORDER BY updated_ts DESC LIMIT 300",
            (_now() - 7 * 86400,))]
        # 这一期存的事项可能是旧的：以数据库里事项的当前状态为准（勾完成那一刻 items 已改，这一期还没重拼）
        st = {r["id"]: r["status"] for r in c.execute("SELECT id, status FROM items")}
    opens = [t for t in opens if not t.get("id") or st.get(t["id"], "open") == "open"]
    return valid_headline(head, opens, gone)


def fix_latest_headline():
    """勾完成 / 取消完成之后马上校验最新一期的头条并存回（不等首页轮询、不等下一次整理）。返回现在的头条。"""
    with db() as c:
        d = latest_digest(c)
    if not d:
        return None
    body = body_of(d)
    with db() as c:
        st = {r["id"]: r["status"] for r in c.execute("SELECT id, status FROM items")}
    for t in body.get("todos", []):  # 这一期存的 done 是旧的：按事项当前状态
        if t.get("id") in st:
            t["done"] = st[t["id"]] == "done"
    body["notices"] = [n for n in body.get("notices") or [] if st.get(n.get("id"), "open") == "open"]
    fixed = fresh_headline(body)
    if fixed != body.get("headline"):
        with db() as c:
            cur = body_of(digest_by_id(c, d["id"], "body"))
            cur["headline"] = fixed
            c.execute("UPDATE digests SET body=? WHERE id=?", (_jd(cur), d["id"]))
    return fixed


def view_headline(hours, body):
    """3 天 / 7 天视图的头条：今天已为这个范围写过就沿用，否则用规则从未完成事项里挑一句（不调模型）。"""
    today = _today()
    c = kv_json(f"head_{hours}", {})
    if c.get("day") == today and c.get("h"):
        return c["h"]
    opens = [t for t in body.get("todos", []) if not t.get("done")] + body.get("notices", [])
    return rule_headline(opens) or "这段时间群里没什么要你管的"


@app.get("/api/digest.md", dependencies=[Depends(auth)])
def digest_md(hours: int | None = None, id: int | None = None, view: int = 0):
    """把首页正看着的群报导出成 Markdown（与屏幕同一份：同样的范围、往期、群档位过滤，由 state() 一处决定）。只含已整理的事项，不含原文。"""
    st = state(id=id, hours=hours)
    b = st["digest"] or {"todos": [], "notices": [], "groups": []}
    day = _ymd(st["digest_ts"]) if st.get("digest_ts") and not st["is_latest"] else _today()
    rng = {24: '今天', 72: '这 3 天', 168: '这一周'}.get(st['hours'], '最近')
    one = lambda x: " ".join(str(x or "").split())  # 模型给的标题/要点里偶有换行：折成一行，否则 Markdown 列表会断开
    for k in ("todos", "notices", "groups"):
        b = {**b, k: [{f: (one(v) if isinstance(v, str) else v) for f, v in x.items()} for x in b.get(k) or []]}
    b["headline"] = one(b.get("headline"))
    out = [f"# 群报 {day}（{rng}）", ""]
    if b.get("headline"):  # 导出的文字也先给一句结论，转发给别人一眼知道重点
        out += [f"> {b['headline']}", ""]
    opens = sorted((t for t in b["todos"] if not t["done"]), key=lambda t: t.get("due_ts") or 1 << 62)  # 有截止的按时间先后排前面，与首页一致
    dones = [t for t in b["todos"] if t["done"]]
    out.append(f"## 待办（{len(opens)}）")
    ref = _now() if st["is_latest"] or not st.get("digest_ts") else st["digest_ts"]  # 往期以那一期整理时的时刻为准，别拿今天去判昨天的待办逾期
    late = lambda t: bool(t.get("due_ts") and t["due_ts"] < ref)  # 已过截止的明说，转发出去对方才知道急
    tag = lambda *a: f"（{'，'.join(x for x in a if x)}）" if any(a) else ""  # 群名/截止都缺时不留空括号
    out += [f"- [ ] {t['title']}{tag(t.get('chat'), t.get('due'), '已逾期' if late(t) else '')}" for t in opens] or ["- 暂无"]
    def section(title, rows, label):  # 已完成/通知同一个收口：转发出去的文字最多列 8 条，其余合并一行
        if rows:
            out.extend(["", f"## {title}"] + rows[:8] + ([f"- …另有 {len(rows) - 8} 条{label}"] if len(rows) > 8 else []))
    section(f"已完成（{len(dones)}）", [f"- [x] {t['title']}{tag(t.get('chat'))}" for t in dones], "已完成")
    section("通知", [f"- {n['title']}{tag(n.get('chat'))}" for n in b["notices"]], "通知")
    section("各群要点", [f"- {g['chat'] + '：' if g.get('chat') else ''}{g['gist']}" for g in b["groups"] if g.get("gist")], "群要点")  # 没写出要点的群不留空行
    out += ["", f"—— 群报导出于 {_nowdt().strftime('%m-%d %H:%M')}（之后的变化不在内）"]  # 转发出去的文字是快照，注明时间
    if view:  # 复制/直接看（微信、QQ 不渲染 Markdown）：去掉 # > - [ ] 标记，换成 ☐ ✅ •，粘贴出去就是干净的文字
        mark = (("# ", ""), ("## ", "【"), ("> ", "▎"), ("- [ ] ", "☐ "), ("- [x] ", "✅ "), ("- ", "• "))
        def plain(ln):
            for a, z in mark:
                if ln.startswith(a):
                    ln = z + ln[len(a):]
                    return ln + "】" if a == "## " else ln
            return ln
        return PlainTextResponse("\n".join(plain(ln) for ln in out) + "\n", media_type="text/plain; charset=utf-8")
    return PlainTextResponse("\n".join(out) + "\n", media_type="text/markdown; charset=utf-8",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote('群报-' + day + {72: '-3天', 168: '-一周'}.get(st['hours'], '') + '.md')}"})  # 按日期命名，多次导出不互相覆盖


def latest_digest(c, cols="*", where=""):
    """最新一期整理（全站取「最新一期」只此一处）；where 为可选过滤条件（常量，不含用户输入）。"""
    return c.execute(f"SELECT {cols} FROM digests{' WHERE ' + where if where else ''} ORDER BY id DESC LIMIT 1").fetchone()


def digest_by_id(c, id, cols="*"):
    """按 id 取一期整理（全站按 id 取只此一处）。"""
    return c.execute(f"SELECT {cols} FROM digests WHERE id=?", (id,)).fetchone()


def system_status(now, last, hb_ts, seen_wx, last_qq, last_wx):
    """/api/state 的 status：QQ/微信在线判断（心跳 3 分钟内或 30 分钟内有 QQ 消息；微信 6 小时内有转发）+ 运行健康指标，一处决定。"""
    wx_ts = max(seen_wx, last_wx or 0) or None
    qq_on = bool(hb_ts and now - hb_ts < 180) or bool(last_qq and now - last_qq < 1800)
    wx_on = bool(wx_ts and now - wx_ts < 6 * 3600)
    return {"last_msg": last, "heartbeat": hb_ts, "online": qq_on or wx_on,
            "qq": {"online": qq_on, "seen": hb_ts or last_qq, "last": last_qq, "ready": bool(ONEBOT_TOKEN)},
            "wx": {"online": wx_on, "seen": wx_ts, "last": last_wx, "ready": bool(INGEST_TOKEN)},
            "llm": bool(LLM_KEY), "llm_err": llm_err_shown(), "push": has_push(), "push_fail": push_fail_count(),
            "llm_err_ts": LLM_STATE["ts"], "version": VERSION, "backup_age_h": backup_age_h(), "disk_free_mb": disk_free_mb(),
            "last_msg_age_min": last_msg_age_min(), "wx_silent_h": wx_silent_hours(), "qq_offline_min": qq_offline_minutes(),
            "loop_lag_s": _watchdog.lag_s(), "loop_restarts": dict(LOOP_RESTARTS), "sessions": session_count(), "session_days": SESSION_DAYS}


def state_body(d, H, latest_id, pv, srcs, s):
    """/api/state 的 digest 本体：按时间范围现拼（不调模型）→ 头条换成还没做的事（并存回）→ 按群档位过滤 → 待办补 due_ts。"""
    if d and H != d["hours"]:
        vb = build_body(H, settings())
        vb["headline"] = view_headline(H, vb) or body_of(d).get("headline", "")
        vb.update(id=d["id"], view=True)
        body = annotate_todos(vb)
    else:
        body = annotate_todos(digest_row(d)) if d else None
    if body and body.get("headline") and (not d or d["id"] == latest_id):
        fixed = fresh_headline(body)
        if fixed != body["headline"]:
            body["headline"] = fixed
            if not body.get("view"):  # 存回去：头条说的事已经勾完成/过期了，换成还没做的最要紧的一件
                with contextlib.suppress(Exception), db() as c:
                    cur = body_of(digest_by_id(c, d["id"], "body"))
                    cur["headline"] = fixed
                    c.execute("UPDATE digests SET body=? WHERE id=?", (_jd(cur), d["id"]))
    if body:  # 刚改了档位：「不看/只看@我」的群立刻从首页拿掉，不用等下次整理
        sf = lambda x: in_digest(x.get("source") or srcs.get(x.get("chat"), "QQ"), x.get("chat") or "", s)
        for k in ("todos", "notices", "groups"):
            body[k] = [x for x in body.get(k) or [] if sf(x)]
    nowdt = _nowdt()
    for t in (body or {}).get("todos", []):
        dd = parse_due(t.get("due", ""), nowdt)
        t["due_ts"] = int(dd.timestamp()) if dd else None
    return body


def _state_rows(c, now, id, hours):
    """/api/state 要的原始行：一次连接里读完（当前期、时间窗内的@我/各群条数/网址消息、在线时间点、自动收起数）。"""
    d = digest_by_id(c, id) if id else latest_digest(c)
    # 切「今天/3天/7天」只是换个时间范围看已经整理好的事项：现拼，不调模型、不重新整理、不新建一期
    H = hours if (hours in (24, 72, 168) and not id and d) else (d["hours"] if d else 24)
    span = H * 3600
    lt = latest_digest(c, "id")
    latest_id = lt["id"] if lt else None
    pv = latest_digest(c, "body", f"id<{int(d['id'])}") if d else None
    ref = now if (not d or d["id"] == latest_id) else d["ts"]
    ats = c.execute("SELECT id, ts, source, chat, sender, text FROM msgs WHERE at_me=1 AND ts>=? AND ts<=? ORDER BY ts DESC LIMIT 30",
                    (ref - span, ref + 3600 * 24)).fetchall()
    per = c.execute("SELECT source, chat, COUNT(*) n FROM msgs WHERE ts>=? AND ts<=? GROUP BY source, chat",
                    (ref - span, ref)).fetchall()
    link_rows = c.execute("SELECT ts, source, chat, sender, text FROM msgs WHERE text LIKE '%http%' AND ts>=? AND ts<=? ORDER BY ts DESC LIMIT 300",
                          (ref - span, ref)).fetchall()
    today = c.execute("SELECT COUNT(*) n FROM msgs WHERE ts>=?", (now - 86400,)).fetchone()["n"]
    last = c.execute("SELECT MAX(ts) t FROM msgs").fetchone()["t"]
    hb_ts = kv_int("heartbeat", 0, c) or None
    seen_wx = kv_int("seen_wx", 0, c)
    last_qq = c.execute("SELECT MAX(ts) t FROM msgs WHERE source='QQ'").fetchone()["t"]
    last_wx = c.execute("SELECT MAX(ts) t FROM msgs WHERE source='微信'").fetchone()["t"]
    ex = c.execute("SELECT COUNT(*) n, MAX(updated_ts) t FROM items WHERE " + EXPIRED_TODO_WHERE,
                   (now - EXPIRED_HINT_DAYS * 86400,)).fetchone()
    return {"d": d, "H": H, "latest_id": latest_id, "pv": pv, "ats": ats, "per": per, "link_rows": link_rows,
            "today": today, "last": last, "hb_ts": hb_ts, "seen_wx": seen_wx, "last_qq": last_qq, "last_wx": last_wx, "ex": ex}


def _done_pins(body):
    """已完成/置顶的 key：存着的原始 key + 当前这期里被模糊匹配上的 key（前端两者都认）。"""
    with db() as c:
        done = [r["k"] for r in c.execute("SELECT k FROM todo_done ORDER BY ts DESC LIMIT 500")]
        pins = [r["k"] for r in c.execute("SELECT k FROM pins")]
    todos = (body or {}).get("todos", [])
    done += [t["key"] for t in todos if t.get("done") and t["key"] not in done]
    pins += [t["key"] for t in todos if t.get("pinned") and t["key"] not in pins]
    return done, pins


@app.get("/api/state", dependencies=[Depends(auth)])
def state(id: int | None = None, hours: int | None = None):
    now = _now()
    with db() as c:
        R = _state_rows(c, now, id, hours)
    d, H, latest_id, pv, ats, per = R["d"], R["H"], R["latest_id"], R["pv"], R["ats"], R["per"]
    today, last, hb_ts, seen_wx, last_qq, last_wx = R["today"], R["last"], R["hb_ts"], R["seen_wx"], R["last_qq"], R["last_wx"]
    link_rows, ex, latest = R["link_rows"], R["ex"], latest_id
    srcs = {r["chat"]: r["source"] for r in per}  # 群→来源直接取自上面按群计数的结果，不再单查一遍
    s = settings()
    body = state_body(d, H, latest_id, pv, srcs, s)
    done, pins = _done_pins(body)
    _, pend = pending_info(s)
    ats = [r for r in ats if chat_mode(r["source"], r["chat"], s) != "off"]
    nchats = len({(r["source"], r["chat"]) for r in per})
    return {
        "digest": body,
        "auto_on": bool(s.get("auto_on")),
        "auto": auto_status(s),
        "rev": data_rev(s),
        "updated_ts": updated_ts(),
        "pending": pend,
        "checked_ts": kv_int("checked_ts") or None,
        "llm_calls": kv_int("llm_calls"),
        "llm_tokens": kv_int("llm_tokens"),
        "llm_hour": llm_calls_since(3600),
        "diff": todo_diff(digest_row(d), body_of(pv)) if d and pv else None,
        "day_start": _day0(),
        "digest_ts": d["ts"] if d else None,
        "hours": H,
        "is_latest": (not d) or d["id"] == latest,
        "per_chat": {r["chat"]: r["n"] for r in per},
        "per_src": {ckey(r["source"], r["chat"]): r["n"] for r in per},
        "modes_tip": (not s.get("modes_tip_done")) and nchats >= 8,
        "nchats": nchats,
        "expired_recent": {"n": ex["n"], "ts": ex["t"] or 0},  # 近 3 天自动收起的没截止待办：首页给一条可关的提示，设置里可恢复
        "chat_src": srcs,
        "at_me": at_me_view(ats, body),
        "today": today,
        "links": extract_links(link_rows, s=s),
        "done": done,
        "pins": pins,
        "chat_pins": s.get("chat_pins") or {},
        "status": system_status(now, last, hb_ts, seen_wx, last_qq, last_wx),
    }


@app.get("/api/rev", dependencies=[Depends(auth)])
def rev():
    """前端每 8 秒轮询的极轻接口：数据版本号 + 自动整理状态 + 待整理条数 + 最新消息 id（群页追加新消息用）。"""
    s = settings()
    _, pend = pending_info(s)
    with db() as c:
        mrev = c.execute("SELECT COALESCE(MAX(id),0) FROM msgs").fetchone()[0]
    return {"rev": data_rev(s), "auto": auto_status(s), "pending": pend, "updated_ts": updated_ts(), "mrev": mrev}


@app.get("/api/auto/log", dependencies=[Depends(auth)])
def auto_log(limit: int = 100):
    """自动整理的真实成本：最近每次整理的群 / 原因 / 条数 / 送模型条数 / 调用次数 / 耗时 / 等待，及最近 1 小时、24 小时汇总。"""
    return {"recent": list(AUTO_LOG)[-clamp(limit, 1, 500):][::-1], "hour": auto_log_summary(3600), "day": auto_log_summary(86400),
            "params": {"quiet": AUTO_QUIET, "burst": AUTO_BURST, "max_wait": AUTO_MAX_WAIT, "force": AUTO_FORCE, "urgent_quiet": AUTO_URGENT_QUIET,
                       "urgent_wait": AUTO_URGENT_WAIT, "min_gap": AUTO_MIN_GAP, "parallel": AUTO_PARALLEL, "rpm": AUTO_RPM},
            "llm_hour": llm_calls_since(3600)}


def _flag(v) -> bool:
    """JSON 里的开关统一解析：字符串 "false"/"0"/"off"/"no"/空 视为假，不再被 bool() 当成真。"""
    if isinstance(v, str):
        return v.strip().lower() not in ("", "0", "false", "off", "no", "null", "none")
    return bool(v)


@app.post("/api/digest", dependencies=[Depends(auth)])
async def digest_now(req: Request):
    d = await json_obj(req)
    hours = _int(d.get("hours"))
    return await make_digest(clamp(24 if hours is None else hours, 1, 168), full=_flag(d.get("full")))


@app.get("/api/digests", dependencies=[Depends(auth)])
def digests(limit: int = 30):
    limit = clamp(limit, 1, 200)
    with db() as c:  # 先只读 id/ts/hours 挑出每天一期，再只取选中的那几期正文，不把几千期整段正文读进内存
        light = c.execute("SELECT id, ts, hours FROM digests ORDER BY ts DESC, id DESC LIMIT ?", (limit * 40,)).fetchall()
        pick, seen = [], set()
        for r in light:
            # 往期每天只留一期（当天最新那期；周报单独一期）：旧版每半小时整理一次会存一堆几乎一样的
            k = (_ymd(r["ts"]), r["hours"] >= 168)
            if k in seen:
                continue
            seen.add(k)
            pick.append(r["id"])
            if len(pick) >= limit:
                break
        rows = c.execute(f"SELECT id, ts, hours, body FROM digests WHERE id IN ({','.join('?' * len(pick))}) ORDER BY ts DESC, id DESC", pick).fetchall() if pick else []
    out = []
    for r in rows:
        b = body_of(r)
        out.append({"id": r["id"], "ts": r["ts"], "hours": r["hours"], "headline": b.get("headline", ""),
                    "todos": len([t for t in b.get("todos", []) if not t.get("done")]), "count": b.get("count", 0), "auto": bool(b.get("auto"))})
    return out


@app.get("/api/expired", dependencies=[Depends(auth)])
def expired_todos():
    """最近 EXPIRED_VIEW_DAYS 天被自动收起的「没写截止」待办（带截止且已过的是真过期，不列）。恢复走 /api/todo done:false。"""
    with db() as c:
        since = _now() - EXPIRED_VIEW_DAYS * 86400
        rows = c.execute("SELECT id, title, chat, updated_ts FROM items WHERE " + EXPIRED_TODO_WHERE + " "
                         "ORDER BY updated_ts DESC LIMIT 30", (since,)).fetchall()
        total = c.execute("SELECT COUNT(*) FROM items WHERE " + EXPIRED_TODO_WHERE, (since,)).fetchone()[0]
    # total 是真实总数：列表最多给 30 条，「全部恢复」恢复的是 total 条，前端据此写「共 N 条」而不是猜「30+」
    return {"total": total, "items": [{"key": f"item:{r['id']}", "title": r["title"], "chat": r["chat"], "ts": r["updated_ts"]} for r in rows]}


@app.post("/api/expired/restore", dependencies=[Depends(auth)])
async def restore_expired(req: Request):
    """放回首页：一次请求、一个事务（逐条请求断网会只恢复一部分，还受列表 30 条上限限制）。body {ids:[...]} 只放回这几条（单条恢复），不带则全部；
    返回 ids 供前端「撤销」原样收起。单条与全部同走这里：first_ts 都重置，否则「马上开会」类恢复后下一轮又被收起。"""
    d = await json_obj(req)
    want = [int(i) for i in d.get("ids") or [] if str(i).lstrip("-").isdigit()]
    now = _now()
    with db() as c:
        rows = c.execute("SELECT id FROM items WHERE " + EXPIRED_TODO_WHERE, (now - EXPIRED_VIEW_DAYS * 86400,)).fetchall()
        ids = [r[0] for r in rows if not want or r[0] in want]
        c.executemany("UPDATE items SET status='open', updated_ts=?, first_ts=? WHERE id=?", [(now, now, i) for i in ids])
    return {"ok": True, "n": len(ids), "ids": ids}


@app.post("/api/expired/undo", dependencies=[Depends(auth)])
async def undo_restore_expired(req: Request):
    """撤销「恢复」：把刚放回的这几条（仍是未完成的）再收起。"""
    d = await json_obj(req)
    ids = [int(i) for i in d.get("ids") or [] if str(i).lstrip("-").isdigit()]
    with db() as c:
        ids = [i for i in ids if c.execute("SELECT 1 FROM items WHERE id=? AND status='open'", (i,)).fetchone()]
        _expire_items(c, ids, _now())
    return {"ok": True, "n": len(ids)}


@app.post("/api/todo", dependencies=[Depends(auth)])
async def todo(req: Request):
    d = await json_obj(req)
    it = _item_from_key(d.get("key"))
    if it is not None:  # 新版：直接改事项状态
        with db() as c:
            if "pin" in d:
                c.execute("UPDATE items SET pinned=? WHERE id=?", (int(_flag(d["pin"])), it["id"]))
            else:
                fin = _flag(d.get("done"))
                c.execute("UPDATE items SET status=?, updated_ts=? WHERE id=?", ("done" if fin else "open", _now(), it["id"]))
                if fin:  # 勾掉了：挂着的稍后提醒一并撤掉，取消勾选后也不会凭空响
                    drop_snooze(c, str(d["key"]))
        head = None
        if "pin" not in d:
            with contextlib.suppress(Exception):
                head = fix_latest_headline()
        return {"ok": True, "id": it["id"], "headline": head}
    t0, ch0 = split_key(d["key"])
    t = {"title": d.get("title") or t0, "chat": d.get("chat") or ch0, "due": d.get("due") or ""}
    table, on = ("pins", _flag(d["pin"])) if "pin" in d else ("todo_done", _flag(d.get("done")))
    with db() as c:
        if on:
            c.execute(f"INSERT OR REPLACE INTO {table}(k,ts,title,chat,due) VALUES(?,?,?,?,?)",
                      (d["key"], _now(), t["title"], t["chat"], t["due"]))
            if table == "todo_done":
                drop_snooze(c, d["key"])
        else:  # 取消时把模糊匹配到的旧记录一起删掉，否则下次整理又会被认成已完成
            ks = [r["k"] for r in _records(c, table) if r["k"] == d["key"] or same_todo(t, r)]
            c.executemany(f"DELETE FROM {table} WHERE k=?", [(k,) for k in ks])
    return {"ok": True}


def build_ics(title: str, due: str, detail: str = "", chat: str = "") -> str:
    now = _nowdt()
    return ics_build(title, due, parse_due(due, now), now, detail, chat, int(settings().get("remind_hours") or 0))


@app.get("/api/ics/all", dependencies=[Depends(auth)])
def ics_all():
    """最新一期里还没做完、截止时间还没到的待办，一个日历文件全部加进去。"""
    now = _nowdt()
    with db() as c:
        d = latest_digest(c)
    body = annotate_todos(body_of(d)) if d else {}
    st = settings()
    evs = []
    for t in body.get("todos", []) or []:
        if not in_digest(t.get("source") or "QQ", t.get("chat") or "", st):  # 首页不显示的（「不看/只看@我」的群）也不进日历，否则数量对不上
            continue
        dt = parse_due(t.get("due") or "", now) if not t.get("done") else None
        if dt and dt > now:
            evs.append((str(t.get("title") or "")[:200], str(t["due"])[:60], dt, now, str(t.get("detail") or "")[:500], str(t.get("chat") or "")[:80]))
    if not evs:
        raise HTTPException(404, "没有可加入日历的待办")
    return Response(build_ics_many(evs, int(st.get("remind_hours") or 0)), media_type="text/calendar; charset=utf-8",
                    headers={"Content-Disposition": "inline; filename=todos.ics"})


@app.get("/api/ics", dependencies=[Depends(auth)])
def ics(title: str = "", due: str = "", detail: str = "", chat: str = ""):
    if not title.strip():
        raise HTTPException(400, "缺少标题")
    return Response(build_ics(title[:200], due[:60], detail[:500], chat[:80]), media_type="text/calendar; charset=utf-8",
                    headers={"Content-Disposition": "inline; filename=todo.ics"})


def activity_stats(days: int = 7, source: str = "", now: int = 0):
    now = now or _now()
    since = now - days * 86400
    hours = [0] * 24
    groups = {}
    with db() as c:
        # 数据库里按分钟 / 按群先聚合，不把几万条消息逐条搬进 Python
        for r in c.execute("SELECT ts/60 AS m, COUNT(*) AS n FROM msgs WHERE ts>=? AND (?='' OR source=?) GROUP BY m", (since, source, source)):
            hours[_dt(r["m"] * 60).hour] += r["n"]
        for r in c.execute("SELECT source, chat, COUNT(*) AS n FROM msgs WHERE ts>=? AND (?='' OR source=?) GROUP BY source, chat", (since, source, source)):
            groups[(r["source"], r["chat"])] = r["n"]
    top = sorted(groups.items(), key=lambda x: -x[1])[:5]
    st = settings()
    return {"days": days, "hours": hours, "total": sum(hours), "quiet": quiet_hours(st),
            "top": [{"source": k[0], "chat": k[1], "n": v, "mode": chat_mode(k[0], k[1], st)} for k, v in top]}


@app.get("/api/activity", dependencies=[Depends(auth)])
def activity(days: int = 7, source: str = ""):
    return activity_stats(clamp(days, 1, 90), source)


def set_chat_pin(source, chat, on):
    s = settings()
    pins = dict(s.get("chat_pins") or {})
    if on:
        pins[ckey(source, chat)] = _clock()
    else:
        pins.pop(ckey(source, chat), None)
    s["chat_pins"] = pins
    store_settings(s)


@app.post("/api/chat_pin", dependencies=[Depends(auth)])
async def chat_pin_api(req: Request):
    """置顶 / 取消置顶一个群：{"source":"QQ","chat":"群名","pin":true}"""
    d = await json_obj(req)
    if not d.get("chat") or not isinstance(d["chat"], str):
        raise HTTPException(400, "没有选群")
    set_chat_pin(str(d.get("source") or "QQ"), str(d["chat"]), _flag(d.get("pin")))
    return {"ok": True, "pin": _flag(d.get("pin"))}


def _per_chat(c, cols, where, args, n, only_id=False, keep=None):
    """每个群各取满足 where 的最近 n 条（一次窗口查询）：{(source, chat): [行或 id, 新→旧]}。"""
    out = {}
    for q in c.execute(f"""SELECT {cols}, source, chat FROM (SELECT {cols}, source, chat, ROW_NUMBER() OVER
                       (PARTITION BY source, chat ORDER BY id DESC) rn FROM msgs WHERE {where}) WHERE rn<=? ORDER BY id DESC""",
                       (*args, n)):
        if keep is None or keep(q):
            out.setdefault((q["source"], q["chat"]), []).append(q["id"] if only_id else q)
    return out


@app.get("/api/chats", dependencies=[Depends(auth)])
def chats(hours: int = 168, source: str = ""):
    s = settings()
    day0 = _day0()
    with db() as c:
        since = _now() - clamp(hours, 1, 24 * 366) * 3600  # 传负数/超大值不再 500 或查出未来
        # 一次扫表同时得出「时间窗内」和「今天」两组计数，不再各扫一遍
        rows = c.execute("""SELECT chat, source, SUM(ts>=?1) n, SUM(ts>=?2) today,
                            MAX(CASE WHEN ts>=?1 THEN ts END) last_ts, SUM(at_me AND ts>=?1) ats,
                            MAX(CASE WHEN ts>=?1 THEN id END) last_id FROM msgs
                            WHERE ts>=MIN(?1,?2) AND (?3='' OR source=?3) GROUP BY chat, source
                            HAVING SUM(ts>=?1)>0 ORDER BY last_ts DESC""", (since, day0, source)).fetchall()
        nopen = {(r["source"], r["chat"]): r["n"] for r in c.execute(
            "SELECT source, chat, COUNT(*) n FROM items WHERE status='open' AND kind='todo' GROUP BY source, chat")}
        # 每群最后一条、每群最近 50 个 @我：各一次查完，不再每群查两次
        last = {r["id"]: r for r in c.execute("SELECT id, sender, text FROM msgs WHERE id IN (%s)"
                                              % ",".join(str(r["last_id"]) for r in rows))} if rows else {}
        at_ids = _per_chat(c, "id", "at_me=1 AND ts>=?", (since,), 50, only_id=True)
        tail = _per_chat(c, "id", "ts>=?", (since,), 99, only_id=True)  # 每群时间窗内最近 99 条消息 id：前端用来数「N 条新消息」
        top_at = [v[0] for v in at_ids.values()]  # 每群最新一条 @我：群里还有没看的 @我 时，列表预览显示它而不是最后一句闲聊
        atm = {r["id"]: r for r in c.execute("SELECT id, sender, text FROM msgs WHERE id IN (%s)" % ",".join(map(str, top_at)))} if top_at else {}
        # 群列表预览：最后一句是「收到/哈哈/[图片]」这类噪音时，改显示它之前最近一条有内容的话（最多回看 8 条）
        noisy = {(r["source"], r["chat"]) for r in rows if last.get(r["last_id"]) and is_noise(last[r["last_id"]]["text"])}
        if noisy:  # 一次窗口查询取出这些群各自最近 8 条，不再每个噪音群单独查一次
            recent = _per_chat(c, "id, sender, text", "ts>=? AND (?='' OR source=?)", (since, source, source), 8,
                               keep=lambda q: (q["source"], q["chat"]) in noisy)
            for r in rows:
                for q in recent.get((r["source"], r["chat"]), []):
                    if q["id"] <= r["last_id"] and not is_noise(q["text"]):
                        last[r["last_id"]] = q
                        break
        out = []
        for r in rows:
            m = last.get(r["last_id"])
            a = (at_ids.get((r["source"], r["chat"])) or [0])[0]
            am = atm.get(a)
            out.append({"at_last": f"{am['sender']}：{am['text']}" if am else "", "chat": r["chat"], "source": r["source"], "n": r["n"], "last_ts": r["last_ts"],
                        "ats": r["ats"] or 0, "at_ids": at_ids.get((r["source"], r["chat"]), []), "tail_ids": tail.get((r["source"], r["chat"]), []), "last": f"{m['sender']}：{m['text']}" if m else "",
                        "open": nopen.get((r["source"], r["chat"]), 0),
                        "pin": (s.get("chat_pins") or {}).get(ckey(r["source"], r["chat"]), 0),
                        "mode": chat_mode(r["source"], r["chat"], s), "today": r["today"],
                        "muted": chat_mode(r["source"], r["chat"], s) == "off", "last_id": r["last_id"]})
    return out


SEARCH_DAYS = {"今天": (0, 1), "昨天": (1, 0), "本周": (6, 1), "上周": (13, -6)}  # 词 → (起点往前几天, 终点相对今天0点往后几天)


def search_days(w: str):
    """时间范围词 → (起点往前几天, 终点往后几天)；「近N天/周/个月」通用（最多 365 天），不是时间词返回 None。"""
    if w in ("本月", "上月"):  # 按自然月：本月=1号起；上月=上个月1号到本月1号前
        d0 = _tznow().replace(hour=0, minute=0, second=0, microsecond=0)
        first = d0.replace(day=1)
        if w == "本月":
            return (d0.day - 1, 1)
        prev = (first - timedelta(days=1)).replace(day=1)
        return ((d0 - prev).days, -(d0 - first).days)
    m = re.fullmatch(r"近(\d{1,3})(天|周|个?月)", w)
    return (clamp(int(m.group(1)) * {"天": 1, "周": 7}.get(m.group(2), 30), 1, 365) - 1, 1) if m else SEARCH_DAYS.get(w)


def like_pat(t) -> str:
    """搜索词 → LIKE 模式：% _ 按字面匹配（搜「100%」不再命中所有消息），限长 200。"""
    t = str(t)[:200]
    return "%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


# 「有xx」类搜索词 → SQL 条件；有数字 = 连续4位以上数字（取件码、验证码、门牌、群号）；有时间 = 含 14:30 / 3点 / 3月5日 / 周三 这类时刻（找通知里的开会、截止时间）
# 「有XX」搜索词：关键词表，一行一个；新增只加一行（SQL 由 _flag_sql 统一生成）
_FLAG_WORDS = {
    "有链接": ("http", "www.", "b23.tv", "t.cn/"),
    "有截止": ("截止", "ddl", "deadline", "最晚", "之前交", "前提交"),
    "有文件": (".pdf", ".doc", ".xls", ".ppt", ".zip", "[文件]", "群文件"),
    "有地点": ("教室", "教学楼", "校区", "会议室", "报告厅", "操场", "食堂", "楼%室"),
    "有金额": ("*[0-9]元*", "*[0-9]块*", "￥", "¥", "费用", "收费", "缴费", "班费", "转账", "AA制"),
    "有考试": ("考试", "期末", "期中", "考场", "补考", "测验", "答辩", "准考证"),
    "有调整": ("调课", "停课", "改期", "延期", "推迟", "取消", "改到", "换到", "补课"),
    "有报名": ("报名", "接龙", "问卷", "填表", "签到", "腾讯文档", "金山文档", "表单"),
    "有快递": ("快递", "取件", "驿站", "外卖", "菜鸟", "丰巢", "顺丰"),
    "有作业": ("作业", "实验报告", "论文", "大作业", "课件", "打卡", "提交", "交一下"),
    "有招聘": ("实习", "兼职", "招聘", "内推", "校招", "宣讲", "简历", "面试", "offer"),
    "有活动": ("讲座", "比赛", "社团", "志愿", "招新", "晚会", "团日", "竞赛", "活动"),
    "有成绩": ("成绩", "绩点", "挂科", "查分", "分数线", "排名", "奖学金", "保研"),
    "有宿舍": ("宿舍", "寝室", "查寝", "停水", "停电", "热水", "报修", "门禁", "宿管", "断网"),
    "有会议": ("开会", "会议", "例会", "班会", "集合", "到场", "线上会", "腾讯会议", "钉钉会议"),
    "有选课": ("选课", "抢课", "退课", "补选", "课表", "教务", "加课", "停开"),
    "有放假": ("放假", "假期", "调休", "寒假", "暑假", "开学", "返校", "离校", "校历"),
    "有请假": ("请假", "销假", "假条", "病假", "事假", "辅导员", "审批", "离校申请"),
    "有失物": ("失物", "招领", "捡到", "丢失", "遗失", "校园卡", "找到了", "认领"),
    "有投票": ("投票", "评选", "评优", "表决", "推选", "选举", "票选", "民主评议"),
    "有体检": ("体检", "疫苗", "核酸", "医保", "校医院", "看病", "接种", "保险"),
    "有出行": ("校车", "班车", "高铁", "火车票", "车票", "购票", "机票", "拼车", "大巴", "接送"),
    "有资助": ("助学金", "助学贷款", "勤工", "补贴", "补助", "贫困", "困难认定", "资助"),
    "有图书馆": ("图书馆", "借书", "还书", "续借", "逾期", "占座", "研讨间", "闭馆", "开馆"),
    "有竞赛": ("竞赛", "大赛", "挑战杯", "数模", "建模", "蓝桥杯", "ACM", "赛题", "参赛", "获奖"),
    "有租房": ("租房", "转租", "合租", "房东", "中介", "押金", "校外住", "房源"),
    "有社团": ("社团", "招新", "纳新", "面试", "学生会", "部门", "团支部", "志愿者", "志愿"),
    "有毕业": ("毕业", "学位", "答辩", "论文查重", "离校", "档案", "户口", "就业协议", "三方", "派遣", "毕业照"),
    "有升学": ("考研", "保研", "推免", "调剂", "复试", "雅思", "托福", "四六级", "考公", "选调"),
    "有证明": ("证明", "盖章", "证书", "在读证明", "成绩单", "材料", "公章", "签字", "审核"),
}
_FLAG_GLOB = {  # 数字/时间形态：GLOB 匹配
    "有数字": ("*[0-9][0-9][0-9][0-9]*",),
    "有时间": ("*[0-9]:[0-9][0-9]*", "*[0-9]：[0-9][0-9]*", "*[0-9]点*", "*[0-9]月[0-9]*日*", "*[0-9]号*", "*周[一二三四五六日]*"),
}


def _flag_sql(words):
    """一组词 → SQL 条件：以 * 开头的按 GLOB（数字形态），其余 LIKE 子串；所有「有XX」词表共用这一处。"""
    return " AND (" + " OR ".join(f"text GLOB '{w}'" if w.startswith("*") else f"text LIKE '%{w}%'" for w in words) + ")"


_FLAG_SQL = {"有图": " AND img<>''", **{k: _flag_sql(v) for k, v in {**_FLAG_WORDS, **_FLAG_GLOB}.items()}}
SEARCH_FLAGS = dict(_FLAG_SQL)  # 顺序 = 前端搜索快捷词（渲染首页时注入）


def parse_search(q: str, since: int = 0, until: int = 0):
    """搜索框语法 → (SQL 片段, 参数, since, until)；所有搜索词语法收敛在这一处。
    「"词组"」整串一个词；空格隔开 = 都要出现（最多 6 个）；每个词在正文或发言人里命中即可；「-词」「-有XX」不要出现；
    「群:名」限定群；「发言人:名」只看某人说的；「@我」；「有链接」「有图」「有截止」「有文件」「有XX」类快捷词（完整清单即 SEARCH_FLAGS，含有活动：讲座/比赛/社团/志愿）；时间范围词（今天/近7天/本月…）取最窄的一段。"""
    sql, args = "", []
    for w in re.findall(r'-?"[^"]+"|\S+', q.replace("“", '"').replace("”", '"'))[:6]:
        gm = re.match(r'^群[:：]"?(.+?)"?$', w)
        if gm:
            sql += " AND chat LIKE ? ESCAPE '\\'"; args.append(like_pat(gm.group(1)))
        elif re.match(r'^(?:发言人|谁)[:：]"?.+', w):
            sql += " AND sender LIKE ? ESCAPE '\\'"; args.append(like_pat(re.sub(r'^(?:发言人|谁)[:：]"?|"$', '', w)))
        elif w in ("@我", "@me"):
            sql += " AND at_me=1"
        elif w.lstrip("-") in SEARCH_FLAGS:  # 「-有链接」= 排除；条件统一以 " AND " 开头，取反只加 NOT
            sql += SEARCH_FLAGS[w.lstrip("-")].replace(" AND ", " AND NOT ", 1) if w.startswith("-") else SEARCH_FLAGS[w]
        elif search_days(w):
            d0 = _tznow().replace(hour=0, minute=0, second=0, microsecond=0)
            a, b = search_days(w)
            lo, hi = int((d0 - timedelta(days=a)).timestamp()), int((d0 + timedelta(days=b)).timestamp())
            since, until = (max(since, lo) if since else lo), (min(until, hi) if until else hi)
        else:
            neg = w.startswith("-") and len(w) > 1
            w = (w[1:] if neg else w).strip('"') or w
            sql += f" AND {'NOT ' if neg else ''}(text LIKE ? ESCAPE '\\' OR sender LIKE ? ESCAPE '\\')"; args += [like_pat(w)] * 2
    return sql, args, since, until


@app.get("/api/messages", dependencies=[Depends(auth)])
def messages(chat: str = "", q: str = "", before: int = 0, limit: int = 60, source: str = "",
             sender: str = "", since: int = 0, until: int = 0, after: int = 0, around: int = 0):
    before, after, around, since, until = (clamp(v, 0, 10**15) for v in (before, after, around, since, until))  # 负数游标/时间一律当没给，不再返回空列表
    if around and chat:  # 跳到某条消息：取它前后各一段上下文
        older = messages(chat=chat, source=source, before=around + 1, limit=clamp(limit, 2, 100) // 2 + 1)
        newer = messages(chat=chat, source=source, after=around, limit=clamp(limit, 2, 100) // 2)
        return sorted(older + newer, key=lambda m: (m["ts"], m["id"]))
    sql, args = "SELECT id, ts, chat, sender, text, source, at_me, img FROM msgs WHERE 1=1", []
    q, sender, chat, source = q[:100], sender[:100], chat[:200], source[:20]  # 搜索词/发言人/群名限长：超长 LIKE 模式只会拖慢整表扫描
    if chat:
        sql += " AND chat=?"; args.append(chat)
    if source:
        sql += " AND source=?"; args.append(source)
    qsql, qargs, since, until = parse_search(q, since, until)
    sql += qsql; args += qargs
    if sender:
        sql += " AND sender LIKE ? ESCAPE '\\'"; args.append(like_pat(sender))
    if since:
        sql += " AND ts>=?"; args.append(since)
    if until:
        sql += " AND ts<?"; args.append(until)
    if before:
        sql += " AND id<?"; args.append(before)
    if after:  # 群聊轮询：只要比这条新的
        sql += " AND id>?"; args.append(after)
    sql += (" ORDER BY id ASC LIMIT ?" if after else " ORDER BY id DESC LIMIT ?"); args.append(clamp(limit, 1, 200))
    with db() as c:
        rows = c.execute(sql, args).fetchall()
    out = [{"id": r["id"], "ts": r["ts"], "chat": r["chat"], "sender": r["sender"], "text": r["text"],
            "source": r["source"], "at_me": bool(r["at_me"]),
            "imgs": r["img"].split() if r["img"] else []} for r in rows]
    if not (q or sender or since or until):  # 群聊页按发送时间排（迟到的消息放回它该在的位置）；翻页游标仍按收到顺序（id）
        out.sort(key=lambda m: (m["ts"], m["id"]))
    elif not after:
        out.reverse()
    return out


@app.post("/api/chat_mode", dependencies=[Depends(auth)])
async def chat_mode_api(req: Request):
    """设某个（或一批）群怎么盯：{"chats":[{"source":"QQ","chat":"群名"}], "mode":"atonly"}"""
    d = await json_obj(req)
    mode = d.get("mode")
    if mode not in MODES:
        raise HTTPException(400, "档位只能是 focus / normal / atonly / off")
    pairs = [(str(x.get("source") or "QQ"), _s(x, "chat")) for x in dicts(d.get("chats")) if x.get("chat")]
    if not pairs:
        raise HTTPException(400, "没有选群")
    set_modes(pairs, mode)
    return {"ok": True, "n": len(pairs), "mode": mode, "name": MODE_NAME[mode]}


def suggest_quiet(s=None, days: int = 3):
    """很吵但没要紧事的群：近几天消息多、从没产生过待办/通知，或者一大半是线报广告/表情水。只建议，不自动改。"""
    s = s or settings()
    since = _now() - days * 86400
    with db() as c:
        # 先在库里按群聚合，只把「够多条、没人 @ 过我、且不是已静音/私聊」的群的消息读进内存
        cand = c.execute("SELECT source, chat FROM msgs WHERE ts>=? GROUP BY source, chat "
                         "HAVING COUNT(*)>=15 AND SUM(at_me)=0", (since,)).fetchall()
        cand = [k for k in cand if chat_mode(k["source"], k["chat"], s) in ("normal", "focus") and not k["chat"].startswith("私聊")]
        rows = [r for k in cand for r in c.execute(
            "SELECT id, source, chat, sender, text, at_me FROM msgs WHERE ts>=? AND source=? AND chat=?", (since, k["source"], k["chat"]))]
        has_items = {(r["source"], r["chat"]) for r in c.execute("SELECT DISTINCT source, chat FROM items")}
    by = {}
    for r in rows:
        by.setdefault((r["source"], r["chat"]), []).append(r)
    out = []
    for (src, chat), rs in by.items():
        if chat_mode(src, chat, s) not in ("normal", "focus") or chat.startswith("私聊") or len(rs) < 15:
            continue
        if any(r["at_me"] for r in rs):  # 有人 @ 过我的群不建议静音，免得漏掉点名
            continue
        ad = sum(1 for r in rs if AD_RE.search(r["text"] or "")) / len(rs)
        noise = sum(1 for r in rs if not r["at_me"] and classify(r, {**s, "modes": {}, "default_mode": "normal"}) == "drop") / len(rs)
        if ad >= 0.25:
            why = "多是线报/广告"
        elif noise >= 0.6:
            why = "多是表情和水聊"
        elif (src, chat) not in has_items and len(rs) >= 30:
            why = "消息多但没整理出过事"
        else:
            continue
        out.append({"source": src, "chat": chat, "n": len(rs), "why": why})
    return sorted(out, key=lambda x: -x["n"])


@app.get("/api/chat_suggest", dependencies=[Depends(auth)])
def chat_suggest():
    return suggest_quiet()


BARK_NOKEY = "Bark 地址里没有设备 Key：打开 Bark App，复制首页示例里的整条地址"


def with_bark_issue(r: dict) -> dict:  # 保存和读取共用：Bark 地址里缺设备 Key 就带上说明，设置页重进也一直提示，不只在填完那一下
    u = r.get("bark_url")
    if u and not bark_mod.has_key(u):
        r["bark_issue"] = BARK_NOKEY
    return r


@app.get("/api/settings", dependencies=[Depends(auth)])
def get_settings():
    return with_bark_issue(settings())


@app.get("/api/backup.db", dependencies=[Depends(auth)])
def api_backup_db():
    """下载数据库快照（原样 sqlite 文件，可直接放回 data/ 还原）；现场生成一份最新的。"""
    try:
        path = backup_db()
    except Exception as e:
        _log.warning("手动下载备份失败：%s（检查 data/ 目录权限和磁盘空间）", e)
        raise HTTPException(500, "备份失败：%s" % e)
    return FileResponse(path, media_type="application/octet-stream", filename="qunbao.db")


@app.get("/api/export", dependencies=[Depends(auth)])
def export_all():
    """导出 JSON：消息/往期逐行流式输出，不把整库先读进内存再序列化；格式不变。"""
    st = settings()
    st.pop("bark_url", None)

    def rows(table):
        with db() as c:
            for r in c.execute(f"SELECT * FROM {table} ORDER BY id"):
                yield _jd(dict(r))

    def gen():
        yield '{"version": %s, "exported": %s, "settings": %s' % (
            _jd(VERSION), _jd(_now()), _jd(st))
        for key, table in (("digests", "digests"), ("messages", "msgs")):
            yield ', "%s": [' % key
            first = True
            for line in rows(table):
                yield line if first else ", " + line
                first = False
            yield "]"
        yield "}"

    return StreamingResponse(gen(), media_type="application/json",
                             headers={"Content-Disposition": f'attachment; filename="qunbao-{_nowdt():%Y%m%d}.json"'})


@app.post("/api/settings", dependencies=[Depends(auth)])
async def post_settings(req: Request):
    return with_bark_issue(save_settings(await json_obj(req)))  # 填完就说：别等点「测试」才知道地址里缺 Key


@app.get("/api/push/key", dependencies=[Depends(auth)])
def push_key(endpoint: str = ""):
    """网页通知的公钥（浏览器订阅时用），以及这台设备的订阅服务器上还在不在。"""
    _, pub = vapid_keys()
    known = False
    if endpoint:
        with db() as c:
            known = c.execute("SELECT 1 FROM push_subs WHERE endpoint=?", (endpoint,)).fetchone() is not None
    return {"key": pub, "subs": push_sub_count(), "known": known}


MAX_SUBS = 20


def push_endpoint_ok(ep: str) -> bool:
    """订阅地址必须是公网域名的 https 地址：服务器会往这个地址发请求，不能让它指到本机/内网（SSRF）。"""
    from urllib.parse import urlsplit
    import ipaddress
    try:
        u = urlsplit(ep)
        h = (u.hostname or "").lower()
    except ValueError:
        return False
    if u.scheme != "https" or len(ep) > 1000 or "." not in h or h.endswith((".local", ".internal", ".localhost")) or u.username:
        return False
    try:
        ipaddress.ip_address(h)
        return False  # 推送服务都是域名，IP 字面量一律拒绝
    except ValueError:
        return True


def push_keys_ok(keys: dict) -> bool:
    """订阅密钥必须是合法 base64url：p256dh 解出 65 字节（未压缩公钥），auth 解出 16 字节；否则永远发不出去。"""
    import base64
    def n(v):
        v = str(v or "")
        try:
            return len(base64.urlsafe_b64decode(v + "=" * (-len(v) % 4)))
        except Exception:
            return -1
    return n(keys.get("p256dh")) == 65 and n(keys.get("auth")) == 16


@app.post("/api/push/sub", dependencies=[Depends(auth)])
async def push_sub(req: Request):
    """存一台设备的订阅（PushSubscription.toJSON()）；同一 endpoint 覆盖。带 remove:true 等同删除。"""
    d = await json_obj(req)
    sub = d.get("sub") if isinstance(d.get("sub"), dict) else d
    ep = _s(sub, "endpoint")
    if d.get("remove"):
        return push_unsub_ep(ep)
    keys = sub.get("keys") if isinstance(sub.get("keys"), dict) else {}
    if not push_endpoint_ok(ep) or not push_keys_ok(keys):
        raise HTTPException(400, "订阅信息不完整")
    now = _now()
    with db() as c:
        c.execute("INSERT OR REPLACE INTO push_subs(endpoint,p256dh,auth,ua,ts,ok_ts,fails) VALUES(?,?,?,?,?,0,0)",
                  (ep, str(keys["p256dh"])[:200], str(keys["auth"])[:100], (req.headers.get("user-agent") or "")[:200], now))
        extra = c.execute("SELECT endpoint FROM push_subs ORDER BY ts DESC LIMIT -1 OFFSET ?", (MAX_SUBS,)).fetchall()
        c.executemany("DELETE FROM push_subs WHERE endpoint=?", [(r["endpoint"],) for r in extra])
    return {"ok": True, "subs": push_sub_count()}


def push_unsub_ep(ep: str):
    with db() as c:
        n = c.execute("DELETE FROM push_subs WHERE endpoint=?", (ep,)).rowcount
    return {"ok": True, "removed": n, "subs": push_sub_count()}


@app.delete("/api/push/sub", dependencies=[Depends(auth)])
async def push_unsub(req: Request):
    d = await json_obj(req)
    return push_unsub_ep(_s((d.get("sub") or d), "endpoint"))


@app.post("/api/push/test", dependencies=[Depends(auth)])
async def push_test(req: Request):
    try:
        d = await json_obj(req)
    except HTTPException:
        d = {}
    if (d or {}).get("channel") == "web":
        ep = _s(d, "endpoint")
        n = await webpush_all({"title": "群报", "body": "通知开好了。之后有新待办、有人 @你，会直接提醒你。", "url": "/",
                               "tag": "test", "badge": open_todo_count()}, endpoint=ep)
        if not n:
            raise HTTPException(502, "没发出去：这台设备的订阅失效了，关掉再开一次通知试试" if ep else "还没有设备开启通知")
        return {"ok": True, "sent": n}
    if not settings().get("bark_url"):
        raise HTTPException(400, "先填 Bark 推送地址")
    if not bark_mod.has_key(settings().get("bark_url")):
        raise HTTPException(400, BARK_NOKEY)
    ok = await push("群报", "推送通了。之后有人 @你 或说到关键词，会第一时间提醒你。", force=True, test=True, web=False)
    if not ok:
        raise HTTPException(502, "推送失败：" + (bark_mod.LAST_ERR or "检查 Bark 地址是否正确"))
    push_track(True)  # 测试通了，首页「提醒没送到」黄条随之消失
    return {"ok": True}


ASK_LINES = env_int("ASK_LINES", 220, lo=1)      # 一次问答最多送多少条原文
ASK_CHARS = env_int("ASK_CHARS", 16000, lo=1)
from askfmt import CITE_RE, _q_terms, cite, tidy_bullets  # noqa: E402,F401 (0.34.41 拆出)


def ask_context(q: str, s: dict, chat: str = "", source: str = "", since_id: int = 0, hours: int = 72, prior: str = ""):
    """问答检索：限定群（任何档位都能问）或全局（排除「不看」的群）；先去噪，消息太多时按关键词 + 重点 + 最新挑一部分。"""
    since = _now() - hours * 3600
    sql, args = "SELECT id, ts, source, chat, sender, text, at_me FROM msgs WHERE ts>=?", [since]  # 只取问答用到的列
    if chat:
        sql += " AND chat=?"; args.append(chat)
        if source:
            sql += " AND source=?"; args.append(source)
    if since_id:
        sql += " AND id>?"; args.append(since_id)
    with db() as c:
        rows = c.execute(sql + " ORDER BY id", args).fetchall()
    s2 = {**s, "modes": {}, "default_mode": "normal"}  # 问答时不按档位过滤，只去噪
    if not chat:
        rows = [r for r in rows if chat_mode(r["source"], r["chat"], s) != "off"]
    cls = {r["id"]: classify(r, s2) for r in rows}
    rows = [r for r in rows if cls[r["id"]] != "drop" or r["at_me"]]
    # 追问（「那后来定了吗」）自己没几个检索词，把上一个问题的词也带上，消息多时才不会漏掉话题
    terms = _q_terms(q)
    terms += [t for t in _q_terms(prior) if t not in terms][:8]
    line = lambda r: (f"#{r['id']} [{_dt(r['ts']):%m-%d %H:%M}]"
                      f"{'' if chat else '[' + r['source'] + '·' + r['chat'] + ']'} {r['sender']}"
                      f"{' (@我)' if r['at_me'] else ''}: {(r['text'] or '')[:300]}")
    if len(rows) > ASK_LINES or sum(len(r["text"] or "") for r in rows) > ASK_CHARS:
        def score(r):
            t = (r["text"] or "").lower()
            return (sum(3 for k in terms if k in t or k in (r["sender"] or "").lower()) + (2 if r["at_me"] else 0)
                    + (1 if cls[r["id"]] == "key" else 0))
        hit = sorted(rows, key=lambda r: (-score(r), -r["id"]))[: ASK_LINES * 2 // 3]
        recent = rows[-(ASK_LINES // 3):]
        keep = {r["id"] for r in hit} | {r["id"] for r in recent}
        rows = [r for r in rows if r["id"] in keep]
    lines, n = [], 0
    for r in reversed(rows):  # 超字数时保留最新的
        ln = line(r)
        if n + len(ln) > ASK_CHARS:
            break
        lines.append(ln); n += len(ln) + 1
    lines.reverse()
    return rows, lines


_ASK_CACHE: dict = {}
ASK_CACHE_TTL = 600


def _ask_extra(s: dict) -> str:
    """全局问答先给整理好的事项和各群要点，原文作为依据。"""
    b = build_body(72, s)
    return "\n已整理的事项：\n" + "\n".join(f"- {t['title']}（{t['chat']}{'，截止 ' + t['due'] if t['due'] else ''}{'，已完成' if t['done'] else ''}）"
                                         for t in b["todos"][:20] + b["notices"][:10])


def _ask_remember(key, out: dict):
    while len(_ASK_CACHE) >= 100:  # 只淘汰最旧的一条，不再满了就整表清空（热门问题不会一起失效）
        _ASK_CACHE.pop(next(iter(_ASK_CACHE)))
    _ASK_CACHE[key] = (_clock(), out)


@app.post("/api/ask", dependencies=[Depends(auth)])
async def ask(req: Request):
    """问答。可限定一个群（chat + source；「不看」的群也能问），也可从上次已读位置起（since_id）。
    回答里的引用只能是给定消息的 id，返回 citations 供前端跳到原文。"""
    body = await json_obj(req)
    q = _s(body, "q").strip()[:500]  # 限长：问题会进提示词、检索和缓存键，粘贴整屏聊天记录不该烧一次大模型调用
    if not q:
        return {"a": "", "citations": []}
    chat, source = _s(body, "chat"), _s(body, "source")
    since_id = clamp(_int(body.get("since_id")) or 0, 0, 10**15)  # 负数起点会被当成「有已读位置」，走 7 天窗口、污染缓存键
    hist = [{"role": m["role"], "content": str(m["content"])[:2000]} for m in dicts(body.get("history"))[-6:]
            if m.get("role") in ("user", "assistant")]
    s = settings()
    prior = " ".join(m["content"] for m in hist if m["role"] == "user")[-200:]
    rows, lines = ask_context(q, s, chat, source, since_id, hours=168 if since_id else 72, prior=prior)
    now = _nowdt()
    scope = f"「{chat}」这个群（{source or '群聊'}）" if chat else "用户所有的群"
    if not lines:
        return {"a": ("这段时间你没看的部分没有新消息。" if since_id else f"最近 3 天{scope}里没有相关消息。"), "citations": []}
    extra = "" if chat else _ask_extra(s)
    key = (re.sub(r"\s+", "", q), chat, source, since_id, _jd(hist), hash("\n".join(lines)), bool(extra))
    hit = _ASK_CACHE.get(key)
    if hit and _within(hit[0], ASK_CACHE_TTL):  # 同一问题、同样的聊天记录：直接复用，不再花一次模型调用
        return {**hit[1], "reused": True}
    a = await llm([
        {"role": "system", "content": f"【问答】你是用户的群消息秘书。现在是 {_nowline(now)}。{about_me(s)}\n"
                                      f"只根据下面{scope}的聊天记录回答。像朋友帮忙转述一样说人话、口语、简短，不要报告腔，不要「综上所述」「以下是」：先一句话直接回答，需要时再用「- 」列 2–4 个要点，每点不超过 30 字。"
                                      "用户追问（如「那后来定了吗」）时接着上文回答：只答新问的那部分，上文已经说过的不要再讲一遍，没有新信息就一句话说「没有新的进展」。"
                                      "每个要点末尾用 [#消息编号] 标出依据，编号只能用记录里出现过的 #数字，没有依据就不要编。"
                                      "记录里没有就直说没有。可以用 **加粗** 标重点，不要标题和表格。"},
        {"role": "user", "content": "聊天记录（#数字 是消息编号）：\n" + "\n".join(lines) + extra},
        {"role": "assistant", "content": "好的，我看完了，请问。"}, *hist,
        {"role": "user", "content": q}])
    ids = {int(ln[1:].split(" ", 1)[0]) for ln in lines}
    valid = {r["id"]: r for r in rows if r["id"] in ids}
    text, cites = cite(tidy_bullets(a), valid)
    out = {"a": text, "citations": cites, "scope": {"chat": chat, "source": source}, "used": len(lines)}
    _ask_remember(key, out)
    return out


@app.get("/api/chat_brief", dependencies=[Depends(auth)])
async def chat_brief(chat: str, source: str = "", since_id: int = 0, refresh: int = 0):
    """点开群时最上面那段「这个群最近聊了啥」：从上次已读起（没有就最近 24 小时），3–5 条口语要点带引用。
    结果按 (群, 起点, 截至消息) 缓存；没有新消息就不调模型。任何档位的群都能看。"""
    since_id = clamp(since_id, 0)  # 负数起点不进缓存键
    with db() as c:
        q = "SELECT MAX(id) m FROM msgs WHERE chat=?" + (" AND source=?" if source else "")
        maxid = c.execute(q, (chat, source) if source else (chat,)).fetchone()["m"] or 0
        cached = c.execute("SELECT since_id,upto_id,body FROM chat_brief WHERE source=? AND chat=?", (source, chat)).fetchone()
    old = body_of(cached) if cached else None
    if since_id and since_id >= maxid:  # 上次看过之后没有新消息：给上一段要点，不调模型
        return {**(old or {"a": "", "citations": []}), "nothing_new": True, "upto_id": maxid, "cached": bool(old)}
    if cached and not refresh and cached["since_id"] == since_id and cached["upto_id"] == maxid:
        return {**old, "cached": True, "upto_id": maxid}
    s = settings()
    rows, lines = ask_context("这个群聊了啥", s, chat, source, since_id, hours=(7 * 24 if since_id else 24))
    if not lines and not since_id:
        rows, lines = ask_context("这个群聊了啥", s, chat, source, 0, hours=7 * 24)
    if not lines:
        out = {"a": "这段时间都是表情和闲聊，没啥要紧的。", "citations": [], "n": 0}
    else:
        now = _nowdt()
        a = await llm([
            {"role": "system", "content": f"【群简报】你是用户的群消息秘书，现在是 {_nowline(now)}。{about_me(s)}\n"
                                          f"用户没空看「{chat}」这个群，你用口语告诉他{'他上次看过之后' if since_id else '最近'}群里聊了啥："
                                          "3–5 条「- 」开头的要点，每条一句话、不超过 30 字，末尾用 [#消息编号] 标依据（只能用记录里的编号）。"
                                          "有要他做的事或 @他 的放第一条；闲聊一笔带过；全是闲聊就只说一句「都是闲聊，没啥要紧的」。不要报告腔，不要开场白。"},
            {"role": "user", "content": "聊天记录（#数字 是消息编号）：\n" + "\n".join(lines)}])
        ids = {int(ln[1:].split(" ", 1)[0]) for ln in lines}
        text, cites = cite(tidy_bullets(a), {r["id"]: r for r in rows if r["id"] in ids})
        out = {"a": text, "citations": cites, "n": len(lines)}
    out.update(since_id=since_id, ts=_now())
    with db() as c:
        c.execute("INSERT OR REPLACE INTO chat_brief(source,chat,since_id,upto_id,body,ts) VALUES(?,?,?,?,?,?)",
                  (source, chat, since_id, maxid, _jd(out), _now()))
    return {**out, "cached": False, "upto_id": maxid}


_pages: dict = {}  # 文件名 → (mtime, 占位符替换后的 html, etag)：整页每次请求不必重读 200KB 再算哈希


def _render(name: str, **sub) -> tuple:
    path = os.path.join(HERE, name)
    mt = os.path.getmtime(path)
    hit = _pages.get(name)
    if not hit or hit[0] != mt:
        with open(path, encoding="utf-8") as f:
            html = f.read()
        for k, v in sub.items():
            html = html.replace(k, v)
        hit = _pages[name] = (mt, html, '"%s"' % hashlib.md5(html.encode()).hexdigest()[:16])
    return hit[1], hit[2]


def _page(req: Request, name: str, **sub):
    """整页 HTML 统一出口：按文件修改时间缓存渲染结果；内容没变就 304（页面不含群消息，数据走 /api）"""
    html, tag = _render(name, **sub)
    hd = {"ETag": tag, "Cache-Control": "no-cache"}
    if req.headers.get("if-none-match") == tag:
        return Response(status_code=304, headers=hd)
    return HTMLResponse(html, headers=hd)


@app.get("/", response_class=HTMLResponse)
def index(req: Request, resp: Response):
    if not WEB_PASS:
        return HTMLResponse("请先在 .env 里设置 WEB_PASS", 500)
    if not (_session_ok(req, resp) or _basic_ok(req)):
        return RedirectResponse("/login", 303)
    return _page(req, "index.html", __SYN_FLAGS__=_jd(list(SEARCH_FLAGS)))  # 搜索快捷词清单只在服务端词表维护


@app.get("/login", response_class=HTMLResponse)
def login_page(req: Request, resp: Response):
    if WEB_PASS and _session_ok(req, resp):  # 已登录还点到登录页（书签/返回键）：直接进今日页
        return RedirectResponse("/", 303)
    return HTMLResponse(_render("login.html", **{"{{DAYS}}": str(SESSION_DAYS)})[0])  # 保持天数读配置，不写死


@app.post("/api/login")
async def login(req: Request):
    if not WEB_PASS:
        raise HTTPException(500, "请先在 .env 里设置 WEB_PASS")
    ip, now = _client_ip(req), _clock()
    if _locked(ip):
        raise _locked_exc(ip)
    d = await json_obj(req)
    u, p = str(d.get("user") or WEB_USER), _s(d, "password")
    if not (_ceq(u, WEB_USER) and _ceq(p, WEB_PASS)):
        _fail(ip)
        await asyncio.sleep(0.6)
        left = 8 - len(_fails.get(ip, []))  # 还剩几次机会：快锁了就提前说，别等人撞墙
        raise HTTPException(401, "用户名或密码不对" + (f"，还能试 {left} 次" if 0 < left <= 3 else ""))
    _fails.pop(ip, None)
    tok = secrets.token_urlsafe(32)
    with db() as c:
        c.execute("DELETE FROM sessions WHERE exp<?", (int(now),))
        c.execute("INSERT INTO sessions VALUES(?,?,?,?,?)", (_h(tok), int(now), int(now) + SESSION_DAYS * 86400,
                                                             _pw_tag(), req.headers.get("user-agent", "")[:200]))
        c.execute("DELETE FROM sessions WHERE h NOT IN (SELECT h FROM sessions ORDER BY rowid DESC LIMIT ?)", (SESSION_MAX,))
    resp = JSONResponse({"ok": True, "days": SESSION_DAYS})
    _set_cookie(resp, tok, req)
    return resp


@app.post("/api/logout")
def logout(req: Request, others: int = 0, endpoint: str = ""):
    tok = req.cookies.get(COOKIE, "")
    if others:  # 手机丢了/借给别人登录过：踢掉其余设备，本机保持登录
        if not _session_ok(req):
            raise HTTPException(401, "未登录")
        with db() as c:
            n = c.execute("DELETE FROM sessions WHERE h!=?", (_h(tok),)).rowcount
        return {"ok": True, "n": n}
    if endpoint and _session_ok(req):  # 退出时一并注销这台设备的通知订阅，别在已退出的手机上继续弹群消息
        push_unsub_ep(endpoint[:1000])
    if tok:
        with db() as c:
            c.execute("DELETE FROM sessions WHERE h=?", (_h(tok),))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    return resp


def _static(name: str, media: str, cache: str, **extra):
    """digest/ 下静态文件的统一出口：缓存策略一处定；FileResponse 自带 ETag/Last-Modified，没变回 304。"""
    return FileResponse(os.path.join(HERE, name), media_type=media, headers={"Cache-Control": cache, **extra})


@app.get("/icon.png")
@app.get("/icon-maskable.png")  # 安卓自适应图标：内容缩进安全区，圆形/圆角蒙版不切掉右上角红点
def icon(request: Request):
    return _static("icon-maskable.png" if "maskable" in request.url.path else "icon.png", "image/png", "public, max-age=86400")


@app.get("/sw.js")
def sw():
    return _static("sw.js", "application/javascript", "no-cache", **{"Service-Worker-Allowed": "/"})


@app.get("/manifest.json")
def manifest():
    return JSONResponse(_MANIFEST, headers={"Cache-Control": "public, max-age=3600"})  # 内容固定，不必每次重建/重下


_ICON = {"src": "/icon.png", "sizes": "512x512", "type": "image/png"}
_SHORTCUTS = (("问群报", "向群报提问今天的群消息", "/#view/ask"), ("搜索", "搜索群消息原文", "/#view/search"),
              ("原文", "查看各群原文", "/#view/msgs"), ("设置", "群报设置", "/#view/set"))
_MANIFEST = {
    "name": "群报", "short_name": "群报", "lang": "zh-CN", "dir": "ltr", "id": "/", "scope": "/", "start_url": "/",
    "description": "把被你静音的群消息整理成待办和通知",
    "display": "standalone", "display_override": ["standalone", "minimal-ui"], "orientation": "portrait",
    "launch_handler": {"client_mode": ["navigate-existing", "auto"]}, "prefer_related_applications": False,
    "categories": ["productivity", "utilities"], "background_color": "#F5F3EE", "theme_color": "#F5F3EE",
    "shortcuts": [{"name": n, "short_name": n, "description": d, "url": u, "icons": [_ICON]} for n, d, u in _SHORTCUTS],
    "icons": [{**_ICON, "purpose": "any"}, {**_ICON, "src": "/icon-maskable.png", "purpose": "maskable"}],
}


@app.get("/healthz")
def healthz():
    try:  # 数据库打不开/损坏时返回 503，docker 会标 unhealthy
        with db() as c:
            c.execute("SELECT 1").fetchone()
    except Exception as e:
        _log.error("healthz 数据库不可用: %s", e)
        return JSONResponse({"ok": False, "version": VERSION}, status_code=503)
    free = disk_free_mb()
    if free is not None and free < HEALTH_MIN_DISK_MB:  # 磁盘快写满：数据库写入会失败，让 docker 标 unhealthy
        _log.error("healthz 磁盘仅剩 %s MB", free)
        return JSONResponse({"ok": False, "version": VERSION, "disk_free_mb": free}, status_code=503)
    return {"ok": True, "version": VERSION, "backup_age_h": backup_age_h(), "disk_free_mb": free, "last_msg_age_min": last_msg_age_min(), "wx_silent_h": wx_silent_hours(), "qq_offline_min": qq_offline_minutes(), "loop_lag_s": _watchdog.lag_s(), "loop_restarts": dict(LOOP_RESTARTS)}


migrate_items()
migrate_modes()
with contextlib.suppress(Exception):  # 第一次启动就生成网页通知的密钥，之后不变
    vapid_keys()
