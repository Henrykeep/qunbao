"""入站消息解析：时间容错 / CQ 码清洗 / 微信通知格式。0.34.37 从 app.py 拆出（纯函数，无状态）。"""
import os, re, time, unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo

from textclean import is_at_all
from tz import TZ, clock as _clock  # 0.39.626


def norm_ts(ts, now=None) -> int:
    """消息时间容错：毫秒/字符串/ISO/0/负数/来自未来（手机时间不准）/早于保留期的，都收敛成合理的秒数；拿不准就用收到的时间。"""
    now = int(now or _clock())
    try:
        if isinstance(ts, str):
            t = ts.strip()
            if re.fullmatch(r"\d+(\.\d+)?", t):
                v = float(t)
            else:  # 2026-10-09 20:01:02 / 2026-10-09T20:01:02+08:00
                d = datetime.fromisoformat(t.replace("Z", "+00:00").replace("/", "-"))
                v = (d if d.tzinfo else d.replace(tzinfo=TZ)).timestamp()
        else:
            v = float(ts)
    except (TypeError, ValueError, OverflowError):
        return now
    if v > 1e11:  # 毫秒
        v /= 1000
    if v != v or v < 1e9 or v > now + 300 or v < now - 30 * 86400:
        return now
    return int(v)



CQ = re.compile(r"\[CQ:(\w+)([^\]]*)\]")
CQ_NAME = {"image": "[图片]", "face": "", "record": "[语音]", "video": "[视频]", "file": "[文件]",
           "reply": "", "forward": "[聊天记录]", "json": "[卡片]", "xml": "[卡片]", "mface": "[表情]", "bface": "[表情]", "dice": "[表情]", "rps": "[表情]",
           "share": "[链接]", "location": "[位置]", "contact": "[名片]", "music": "[链接]", "poke": ""}


def cq_images(raw: str) -> str:
    """提取 CQ 图片的 http(s) URL，空格分隔，最多 4 张。"""
    out = []
    for m in CQ.finditer(raw or ""):
        if m.group(1) == "image":
            u = re.search(r"url=(https?://[^,\]]+)", m.group(2))
            if u:
                out.append(u.group(1).replace("&amp;", "&"))
    return " ".join(out[:4])


def _card_title(kind: str, args: str) -> str:
    """分享/卡片里带的标题（share 的 title、json 的 prompt），占位后面跟上它，列表和整理才知道是什么链接。"""
    import html, json
    if kind == "file":
        m = re.search(r"(?:^|,)(?:name|file)=([^,\]]+)", args)
        t = html.unescape(m.group(1)) if m else ""
        return t.strip()[:60]
    if kind in ("share", "music", "location"):
        m = re.search(r"(?:title|content)=([^,\]]+)", args)
        t = html.unescape(m.group(1)) if m else ""
    else:
        m = re.search(r"data=([^\]]+)", args)
        raw = html.unescape(m.group(1)) if m else ""
        try:
            j = json.loads(raw) if raw.lstrip().startswith("{") else {}
            t = str(j.get("prompt") or "")
            if j.get("app") == "com.tencent.multimsg":  # 合并转发卡片：带上前两行内容摘要，不再是光秃秃的「[卡片]」
                news = [str(n.get("text") or "").strip() for n in (((j.get("meta") or {}).get("detail") or {}).get("news") or []) if isinstance(n, dict)]
                t = " / ".join(x for x in news[:2] if x)[:80] or t
        except (ValueError, AttributeError, TypeError):
            t = ""
        if not t and "<" in raw:  # xml 卡片：取 brief 或 <title>
            x = re.search(r'brief="([^"]+)"', raw) or re.search(r"<title>([^<]+)</title>", raw)
            t = x.group(1) if x else ""
    t = re.sub(r"^\[[^\]]{1,8}\]", "", t.strip()).strip()  # 去掉 prompt 自带的「[QQ小程序]」前缀
    return t[:40 if kind != "json" or " / " not in t else 80]


_QQ_NAMES: dict = {}  # QQ 号→最近见过的群名片/昵称；NapCat 的 @ 常不带名字，靠它还原成「@张三」而不是「@某人」


def remember_qq(uid, name) -> bool:
    """记下 QQ 号的最新名字；名字是新的或改了返回 True（调用方据此落库，重启后 @ 仍能还原成人名）。"""
    uid, name = str(uid or ""), str(name or "").strip()[:20]
    if not (uid.isdigit() and name and name != uid):
        return False
    changed = _QQ_NAMES.get(uid) != name
    _QQ_NAMES.pop(uid, None)
    _QQ_NAMES[uid] = name
    if len(_QQ_NAMES) > 5000:  # 只留最近 5000 个，防无限增长
        _QQ_NAMES.pop(next(iter(_QQ_NAMES)))
    return changed


def clean_cq(raw: str, self_id: str) -> str:
    def rep(m):
        kind, args = m.group(1), m.group(2)
        if kind == "at":
            q = re.search(r"qq=(\w+)", args)
            if q and q.group(1) == "all":
                return "@全体成员"
            if q and q.group(1) == self_id:
                return "@我"
            n = re.search(r"name=([^,\]]+)", args)
            if n:
                return f"@{n.group(1)}"
            return f"@{_QQ_NAMES[q.group(1)]}" if q and q.group(1) in _QQ_NAMES else "@某人"
        if kind in ("share", "music", "location", "json", "xml", "file"):
            return CQ_NAME[kind] + _card_title(kind, args)
        if kind == "contact":  # 推荐名片：区分推荐的是人还是群，并带上号码，原文能看出推荐了谁
            i = re.search(r"id=(\d+)", args)
            return ("[群名片]" if "type=group" in args else "[名片]") + (i.group(1) if i else "")
        if kind == "mface":  # 商城表情带名字（summary=[哈哈]），占位后面跟上，原文能看出是什么表情
            n = re.search(r"summary=(?:\[|&#91;)?([^,\]&]{1,12})", args)
            return "[表情]" + (n.group(1) if n else "")
        if kind == "image" and re.search(r"sub_type=1\b|summary=(?:\[|&#91;)?动画表情", args):
            return "[表情]"  # 聊天里发的动画表情（贴纸）也走 NapCat image 段，别当成「图片」
        return CQ_NAME.get(kind, "")
    out = CQ.sub(rep, raw).replace("&#91;", "[").replace("&#93;", "]").replace("&#44;", ",").replace("&amp;", "&").strip()
    return _fold_repeats(out)


_CHAR_REPEAT = re.compile(r"([哈呵嘿啊哦噢嗯草笑吧呀哇额？！~。，、…\U0001F300-\U0001FAFF\u2600-\u27BF])\1{5,}")  # 同一个字/标点连发 ≥6 次
_REPEAT = re.compile(r"(\[(?:图片|表情|语音|视频)\])(?:\s*\1){1,}")
_EMOJI_REPEAT = re.compile(r"(\[[\u4e00-\u9fa5]{1,4}\])(?:\s*\1){3,}")  # 微信/QQ 文字表情「[捂脸][捂脸][捂脸][捂脸]」连发 ≥4 次


def _fold_repeats(t: str) -> str:
    """连发多张图/表情/语音/视频时「[图片][图片][图片]」折成「[图片]×3」，原文不被占位刷屏。"""
    t = _REPEAT.sub(lambda m: f"{m.group(1)}×{len(re.findall(re.escape(m.group(1)), m.group(0)))}", t)
    t = _EMOJI_REPEAT.sub(lambda m: f"{m.group(1)}×{len(re.findall(re.escape(m.group(1)), m.group(0)))}", t)
    return _CHAR_REPEAT.sub(lambda m: m.group(1) * 3, t)  # 「哈哈哈哈哈哈哈哈」折成三个，不动数字/英文



AT_ME = re.compile(r"[@＠]我(?!们)")  # 「@我们」是在说我们，不是@我；全角＠也算


def qq_at_me(raw: str, self_id) -> bool:
    """QQ 消息是否@我：CQ:at 的 qq= 恰好等于我的号或 all。原先是子串判断——self_id 缺失时「qq=」永远命中，号码是别人号的前缀也会误判。"""
    ids = {"all"}
    if str(self_id or "").strip():
        ids.add(str(self_id).strip())
    return any(m.group(1) in ids for m in re.finditer(r"\[CQ:at,[^\]]*?qq=(\w+)", raw or ""))


def text_at_me(text, names) -> bool:
    """正文里是否有「@我的昵称」。NFKC 让全角＠/空格/全角字母两边同样折叠；名字后面不能紧跟字/数字——我叫「小李」，@小李子 是在叫别人。"""
    f = lambda x: re.sub(r"\s+", " ", unicodedata.normalize("NFKC", x or ""))  # 连续空格/制表折成一个，昵称「Li Ming」和消息里「@Li  Ming」才对得上
    t = f(text).replace("@ ", "@")
    return any(n and re.search("@" + re.escape(f(n).strip()) + r"(?![\w\u4e00-\u9fff])", t, re.I) for n in (names or []))


def replies_to_me(sender, names) -> bool:
    """被引用的那条是不是我发的：发送者名（NFKC 折叠）恰好等于我设置的某个昵称。"""
    f = lambda x: unicodedata.normalize("NFKC", x or "").strip().lower()
    return bool(f(sender)) and any(f(sender) == f(n) for n in (names or []) if f(n))


def wx_at_me(t: str) -> bool:
    """微信通知文本是否@我：[有人@我] 标记、@我、@全体——原生格式与通知格式共用这一处。"""
    return "[有人@我]" in t or bool(AT_ME.search(t)) or is_at_all(t)
WX_COUNT = re.compile(r"^\[\d+条\]\s*")
# 系统占位通知（整条正文就是这句）才跳过；群友真发的话里恰好含「正在运行」「条新消息」不能被吞
WX_SKIP = re.compile(r"^(?:你收到了一条消息|收到一条新消息|(?:微信)?正在运行|\[?\d+条\]?新消息|\d+条新消息)[。.!！]?$")


def _pick(d, *keys):
    for k in keys:
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def parse_wx(d: dict):
    """把各种通知转发 App 的格式统一成 (chat, sender, text, at_me)。
    支持：{chat,sender,text} 原生格式；{title,content|text|msg} 通知格式；只有一个 content/msg 字段时第一行当标题。"""
    if d.get("chat") and d.get("text"):
        t = _fold_repeats(str(d["text"]))
        return str(d["chat"]), str(d.get("sender") or ""), t, bool(d.get("at_me")) or wx_at_me(t)
    title = _pick(d, "title", "android.title", "name")
    body = _pick(d, "text", "content", "msg", "message", "body", "android.text")
    if not title and "\n" in body:
        title, body = body.split("\n", 1)
    title, body = title.strip(), body.strip()
    if not body or title in ("微信", "WeChat") or WX_SKIP.match(body):
        return None
    body = _fold_repeats(WX_COUNT.sub("", body))  # 微信也一样：连发的哈哈哈/图片占位折短
    at_me = wx_at_me(body)
    body = body.replace("[有人@我]", "").strip()
    m = re.match(r"^([^:：\n]{1,32})[:：]\s?(.+)$", body, re.S)
    if m:  # 群消息通知：标题是群名，内容是「发送人: 内容」
        return title or "未知群", m.group(1).strip(), m.group(2).strip(), at_me
    return f"私聊·{title or '未知'}", title, body, True  # 私聊通知：标题是好友名


