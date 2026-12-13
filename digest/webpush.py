"""Web Push 传输层：VAPID 密钥、发送、失效订阅清理（0.34.23 从 app.py 拆出）。
数据库访问由 app.py 启动时 bind(db, kv_get) 注入，本模块不 import app。"""
from envutil import env_str
from tz import clock as _clock
import os, json, time, asyncio, logging, base64, hashlib
log = logging.getLogger("qunbao.webpush")

db = None
kv_get = None


def bind(db_fn, kv_get_fn):
    global db, kv_get
    db, kv_get = db_fn, kv_get_fn


# ---------------- Web Push：iPhone 主屏幕网页 App 的原生通知 ----------------
# VAPID 密钥第一次启动自动生成，存在数据库 kv 表里（不用配置）。订阅按设备存在 push_subs，
# 推送服务回 404/410（用户删了 App、关了通知、换了设备）就自动删掉。
VAPID_SUB = env_str("VAPID_SUB", "mailto:qunbao@users.noreply.github.com")   # 联系方式：mailto: 或不带路径的 https 域名；苹果拒收 localhost
if "@" in VAPID_SUB and not VAPID_SUB.lower().startswith(("mailto:", "http")):
    VAPID_SUB = "mailto:" + VAPID_SUB   # 只写了邮箱：补 mailto:，否则苹果推送 403


def _b64u(b: bytes) -> str:
    import base64
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _vapid_saved():
    """读已存的 VAPID 密钥；缺失或写坏回 None（调用方重新生成，不 500）。"""
    try:
        d = json.loads(kv_get("vapid") or "")
        return d["priv"], d["pub"]
    except (ValueError, TypeError, KeyError):
        return None


def vapid_keys() -> tuple[str, str]:
    """(私钥：32 字节 raw 的 base64url, 公钥：非压缩点的 base64url，给浏览器 applicationServerKey 用)"""
    d = _vapid_saved()
    if d:
        return d
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    k = ec.generate_private_key(ec.SECP256R1())
    priv = _b64u(k.private_numbers().private_value.to_bytes(32, "big"))
    pub = _b64u(k.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
    with db() as c:  # 并发启动时只认第一份；写坏的旧值先清掉
        c.execute("DELETE FROM kv WHERE k='vapid'")
        c.execute("INSERT OR IGNORE INTO kv(k,v) VALUES('vapid',?)", (json.dumps({"priv": priv, "pub": pub}),))
    return _vapid_saved() or (priv, pub)


def _wp_send(sub: dict, data: str, priv: str, urgency: str = "high"):
    """真正发一条 Web Push（同步，放线程里跑）。测试里替换掉它。"""
    from pywebpush import webpush
    ttl = 7200 if urgency == "high" else 43200  # 手机关机/没网时推送服务代存：紧急的 2 小时后作废，普通的 12 小时，不再隔天才冒出来
    headers = {"Urgency": urgency}
    if topic := _topic(data):
        headers["Topic"] = topic
    return webpush(sub, data, vapid_private_key=priv, vapid_claims={"sub": VAPID_SUB}, ttl=ttl, timeout=10, headers=headers)


def _topic(data: str) -> str:
    """同一个群/事项的通知共用一个 Topic：手机离线期间攒下的旧提醒被新的顶替，开机后只弹最新一条，不是一串。"""
    try:
        tag = str(json.loads(data).get("tag") or "")
    except Exception:
        return ""
    return base64.urlsafe_b64encode(hashlib.sha1(tag.encode()).digest()).decode().rstrip("=")[:32] if tag else ""


def _wp_status(ex) -> int:
    r = getattr(ex, "response", None)
    return int(getattr(r, "status_code", 0) or 0) if r is not None else 0


MAX_FAILS = 30  # 连续失败这么多次才删：偶发网络错误不会误删好订阅（成功一次就清零）


MAX_PAYLOAD = 3800  # 推送服务单条上限约 4078 字节（中文 3 字节一个字），超了会被 413 拒收


def _fit(payload: dict) -> str:
    """序列化并保证不超上限：太长就截短正文（标题也兜底），不然整条被拒还会算进「订阅失效」。"""
    p = dict(payload)
    data = json.dumps(p, ensure_ascii=False)
    for k in ("body", "title"):
        while len(data.encode()) > MAX_PAYLOAD and len(str(p.get(k) or "")) > 20:
            p[k] = str(p[k])[:max(20, len(str(p[k])) - max(10, (len(data.encode()) - MAX_PAYLOAD) // 3 + 1))].rstrip() + "…"
            data = json.dumps(p, ensure_ascii=False)
    return data


async def webpush_all(payload: dict, endpoint: str = "", urgent: bool = True) -> int:
    """给所有订阅的设备（或指定的那一台）发一条，返回成功台数。失效的订阅自动删除。"""
    with db() as c:
        subs = c.execute("SELECT endpoint, p256dh, auth FROM push_subs" + (" WHERE endpoint=?" if endpoint else ""),
                         (endpoint,) if endpoint else ()).fetchall()
    if not subs:
        return 0
    try:
        priv, _ = vapid_keys()
    except Exception as ex:
        log.warning("Web Push 密钥不可用: %s", ex)
        return 0
    data = _fit(payload)

    def one(r):
        try:
            _wp_send({"endpoint": r["endpoint"], "keys": {"p256dh": r["p256dh"], "auth": r["auth"]}}, data, priv,
                     "high" if urgent else "normal")
            return "ok"
        except ImportError:
            return "noimp"
        except Exception as ex:
            code = _wp_status(ex)
            if code in (404, 410):
                return "gone"
            log.warning("Web Push 失败: %s", code or ex)
            # 只有 4xx（密钥/订阅本身有问题，429 除外）才计入失效；超时、断网、推送服务 5xx/限流是对方的事，不能因此删订阅
            return "err" if 400 <= code < 500 and code != 429 else "soft"
    res = await asyncio.gather(*(asyncio.to_thread(one, r) for r in subs))
    now = int(_clock())
    with db() as c:
        by = lambda st: [(r["endpoint"],) for r, x in zip(subs, res) if x == st]
        c.executemany("DELETE FROM push_subs WHERE endpoint=?", by("gone"))
        c.executemany("UPDATE push_subs SET ok_ts=?, fails=0 WHERE endpoint=?", [(now, *e) for e in by("ok")])
        c.executemany("UPDATE push_subs SET fails=fails+1 WHERE endpoint=?", by("err"))
        c.execute("DELETE FROM push_subs WHERE fails>=?", (MAX_FAILS,))  # 一直发不出去的订阅（密钥对不上等）别永远留着
    if "noimp" in res:
        log.warning("Web Push 需要 pywebpush：pip install pywebpush")
    return res.count("ok")


