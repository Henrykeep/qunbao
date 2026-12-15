"""待办文本匹配：自由文本截止时间解析 + 「是不是同一件事」判断。纯函数，无数据库依赖（0.34.21 从 app.py 拆出）。"""
import os, re
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo

from tz import TZ, now as _tznow  # 0.39.625


# 固定日期节点（月, 日）；农历节日按年查表（春节为基准日，其余节日在 _LUNAR_DAYS 里换算）
_FIXED_DAYS = {"元旦": (1, 1), "年底": (12, 31), "年末": (12, 31), "圣诞": (12, 25), "双十一": (11, 11), "双11": (11, 11), "国庆": (10, 1),
               "五一": (5, 1), "劳动节": (5, 1), "清明": (4, 5), "情人节": (2, 14), "妇女节": (3, 8), "女神节": (3, 8), "青年节": (5, 4), "教师节": (9, 10)}
_LUNAR_HOLIDAY = {"春节": [(2026, 2, 17), (2027, 2, 6), (2028, 1, 26), (2029, 2, 13), (2030, 2, 3)],
                  "端午": [(2026, 6, 19), (2027, 6, 9), (2028, 5, 28), (2029, 6, 16), (2030, 6, 5)],
                  "中秋": [(2026, 9, 25), (2027, 9, 15), (2028, 10, 3), (2029, 9, 22), (2030, 9, 12)]}
_LUNAR_DAYS = {"春节": (0, "春节"), "过年": (0, "春节"), "除夕": (-1, "春节"), "元宵": (14, "春节"), "端午": (0, "端午"), "中秋": (0, "中秋")}

def parse_due(text: str, now: datetime) -> datetime | None:
    """把「10月10日 23:59」「明天 18:00」「2026-10-10」之类的自由文本解析成时间；解析不了返回 None。"""
    t = (text or "").strip()
    if not t:
        return None
    t = re.sub(r"(周|星期|礼拜)六\s*[、,，和及]?\s*(?:周|星期|礼拜)?[日天]", r"\1日", t)  # 「周六日前」「周六周日」取周日（以前被当成已过去的周六）
    t = re.sub(r"([一二三四五六七八九十]{1,3})([月日号])(?![游])", lambda m: f"{_cn_hour(m.group(1))}{m.group(2)}", t)  # 「十五号前」「十二月二十日」中文数字日期
    t = re.sub(r"([一二两三四五六七八九十]{1,3})点", lambda m: f"{_cn_hour(m.group(1))}点", t)  # 「晚上八点」「下午三点半」中文钟点
    t = re.sub(r"早([六七八九十])(?![\d点时半])", lambda m: f"早上{_cn_hour(m.group(1))}点", t)  # 「后天早八」=早上 8 点（学生说法），以前按没给钟点算成当天 23:59
    t = re.sub(r"((?:下下|下个?|本|这)?(?:周|星期|礼拜))[一二三四五六日天]\s*(?:到|至|~|-|—)\s*(?:周|星期|礼拜)?([一二三四五六日天])", r"\1\2", t)  # 「下周一到周五」截止在周五，以前取了起点周一
    t = re.sub(r"(?<![\d一二三四五六七八九十两去前今明后每半多几整])年前", "除夕前", t)  # 「年前」=春节前（回家过年前交），不是「三年前」
    t = re.sub(r"(?<!\d)24\s*[:：点时](?:00|0)?", "23:59", t)  # 「明天24点前」= 当天午夜
    m = re.search(r"(半|\d{1,2}|[一二两三四五六七八九十]{1,2})\s*个?\s*(小时|钟头|分钟)\s*(?:之?内|以内|后|之后)", t)  # 「2小时内」「半小时内」「30分钟后」：从现在往后数
    if m:
        unit = 60 if m.group(2) != "分钟" else 1
        n = 0.5 if m.group(1) == "半" else int(m.group(1)) if m.group(1).isdigit() else _cn_hour(m.group(1))
        return (now + timedelta(minutes=n * unit)).replace(second=0, microsecond=0)
    day = None
    m = re.search(r"(?:(\d{4})[年/-])?(\d{1,2})[月/-](\d{1,2})[日号]?", t)
    if m:
        y = int(m.group(1) or now.year)
        try:
            day = datetime(y, int(m.group(2)), int(m.group(3)), tzinfo=now.tzinfo)
        except ValueError:
            return None
        if not m.group(1) and day.date() < now.date() - timedelta(days=30):
            day = day.replace(year=y + 1)
    else:
        for w, n in (("大后天", 3), ("今明", 1), ("明后天", 1), ("后天", 2), ("明天", 1), ("明日", 1), ("后日", 2), ("明晨", 1), ("今夜", 0), ("明儿", 1), ("今儿", 0), ("明早", 1), ("明晚", 1), ("今天", 0), ("今日", 0), ("当天", 0), ("当日", 0), ("今晚", 0), ("今早", 0)):
            if w in t:
                day = (now + timedelta(days=n)).replace(hour=0, minute=0, second=0, microsecond=0)
                break
    if day is None:  # 固定日期节点：「元旦前」「年底前」「春节前」「中秋」，取最近一个还没过的
        m = re.search(r"|".join(sorted([*_FIXED_DAYS, *_LUNAR_DAYS], key=len, reverse=True)), t)
        if m:
            w = m.group(0)
            cands = ([datetime(y, *_FIXED_DAYS[w]) for y in (now.year, now.year + 1)] if w in _FIXED_DAYS
                     else [datetime(*d) + timedelta(days=_LUNAR_DAYS[w][0]) for d in _LUNAR_HOLIDAY[_LUNAR_DAYS[w][1]]])
            day = next((d.replace(tzinfo=now.tzinfo) for d in cands if d.date() >= now.date()), None)
    if day is None:  # 「3天内」「三天后」「两天之内」「这两天」：从今天往后数
        m = re.search(r"(\d{1,2}|[一二两三四五六七八九十]{1,2})\s*[天日]\s*(?:之?内|以内|后|之后)|这(两|2)天()", t)
        if m:
            g = m.group(1) or m.group(2)
            n = int(g) if g.isdigit() else _cn_hour(g)
            day = (now + timedelta(days=int(n))).replace(hour=0, minute=0, second=0, microsecond=0)
    if day is None:  # 「一周内」「两周后」：从今天往后数 7 天的倍数（以前被「周内」误判成本周日）
        m = re.search(r"(\d{1,2}|[一二两三四五六七八九十]{1,2})\s*(?:个)?\s*(?:周|星期|礼拜)\s*(?:之?内|以内|后|之后)", t)
        if m:
            n = int(m.group(1)) if m.group(1).isdigit() else _cn_hour(m.group(1))
            day = (now + timedelta(days=7 * int(n))).replace(hour=0, minute=0, second=0, microsecond=0)
    if day is None:  # 「月上旬」=当月10号，「下旬」=当月最后一天；可带「下月」「12月」，没带且已过则顺延下月
        m = re.search(r"(下个?月|本月|这个?月|(\d{1,2})月)?\s*(上|下)旬", t)
        if m:
            mo = int(m.group(2)) if m.group(2) else now.month + (1 if (m.group(1) or "").startswith("下") else 0)
            for _ in range(2):
                y, mm = now.year + (mo - 1) // 12, (mo - 1) % 12 + 1
                day = datetime(y, mm, 10, tzinfo=now.tzinfo) if m.group(3) == "上" else datetime(y + mm // 12, mm % 12 + 1, 1, tzinfo=now.tzinfo) - timedelta(days=1)
                if m.group(1) or day.date() >= now.date():
                    break
                mo += 1
    if day is None and re.search(r"月中", t):  # 「月中」=本月15号，已过则下月15号；「下月中」=下月15号
        d15 = now.replace(day=15, hour=0, minute=0, second=0, microsecond=0)
        if re.search(r"下(?:个)?月中", t) or d15.date() < now.date():
            d15 = (now.replace(day=28) + timedelta(days=4)).replace(day=15, hour=0, minute=0, second=0, microsecond=0)
        day = d15
    if day is None and re.search(r"(?:本|这个?)?月内|月初", t):  # 「本月内」=本月最后一天；「下月初」「月初」=下月1号（月初多半已过）
        nxt = (now.replace(day=28) + timedelta(days=4)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        day = nxt if "月初" in t else nxt - timedelta(days=1)
    if day is None:  # 「12.20前」「12.20」点号日期（只认月 1-12、日 1-31，且后面不是数字，免得吃掉小数）
        m = re.search(r"(?<![\w.])(?:(20\d\d)\.)?(1[0-2]|[1-9])\.(3[01]|[12]\d|[1-9])(?![\d.])\s*(?:日|号)?\s*(?=前|之前|截止|\d{1,2}\s*[:：点]|$)", t)  # 「12.20 18:00」「2026.12.25前」带钟点/年份也认；「v1.5」不认
        if m:
            try:
                day = datetime(int(m.group(1) or now.year), int(m.group(2)), int(m.group(3)), tzinfo=now.tzinfo)
            except ValueError:
                return None
            if not m.group(1) and day.date() < now.date() - timedelta(days=30):
                day = day.replace(year=now.year + 1)
    if day is None:  # 没写月份：「25号前」「下个月5号」「本月25日」
        m = re.search(r"(下个?月|下下个?月|本月|这个月|这月)?\s*(\d{1,2})\s*[日号](?![楼线门院馆厅机教宿窗口食堂车厢座位组桌柜口岗区栋店库])", t)
        if m:
            add = 2 if (m.group(1) or "").startswith("下下") else 1 if (m.group(1) or "").startswith("下") else 0
            y, mo = now.year, now.month + add
            y, mo = y + (mo - 1) // 12, (mo - 1) % 12 + 1
            try:
                day = datetime(y, mo, int(m.group(2)), tzinfo=now.tzinfo)
            except ValueError:
                return None
            if not m.group(1) and day.date() < now.date() - timedelta(days=7):  # 只说「5号」且早过了一周：指下个月的5号
                day = datetime(y + mo // 12, mo % 12 + 1, int(m.group(2)), tzinfo=now.tzinfo) if int(m.group(2)) <= 28 else day
    if day is None and re.search(r"周末", t) and not re.search(r"周末[^前]*[一二三四五六日天]", t):  # 「周末」「本周末」「下周末」：取那周日
        base = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        day = base + timedelta(days=6 + (7 if "下周末" in t or "下个周末" in t else 0))
        if day.date() < now.date():
            day += timedelta(days=7)
    if day is None:
        m = re.search(r"(下下|下个?|本|这)?(?:周|星期|礼拜)([一二三四五六日天])", t)
        if m:
            wd = "一二三四五六日天".index(m.group(2)) % 7 if m.group(2) != "天" else 6
            base = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
            pre = m.group(1) or ""
            if pre.startswith("下下"):
                day = base + timedelta(days=14 + wd)
            elif pre.startswith("下"):
                day = base + timedelta(days=7 + wd)
            elif pre in ("本", "这"):
                day = base + timedelta(days=wd)
            else:  # 只说「周一」：指最近的下一个（今天是周四，说周一就是下周一）
                day = base + timedelta(days=wd)
                if day.date() < now.date():
                    day += timedelta(days=7)
        elif re.search(r"月底|月末", t):  # 「月底」「下月底」「下个月末」
            nxt = (now.replace(day=28) + timedelta(days=4)).replace(day=1)
            if re.search(r"下(?:个)?月[底末]", t):
                nxt = (nxt.replace(day=28) + timedelta(days=4)).replace(day=1)
            day = (nxt - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        elif re.search(r"(?:周|星期)(?:内|末前|日前)|周内|下(?:个)?(?:周|星期)(?![一二三四五六日天])", t):  # 「本周内」「周内」「下周」：取那周日
            base = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
            day = base + timedelta(days=6 + (7 if re.search(r"下(?:个)?(?:周|星期)", t) else 0))
        elif re.fullmatch(r"\s*(今天|今晚)?\s*(凌晨|早上|上午|中午|下午|晚上|晚)?\s*\d{1,2}\s*([:：]\d{2}|点(?:半|\d{1,2}分?)?)\s*(前|之前)?\s*", t) \
                or re.search(r"(?:凌晨|早上|上午|中午|下午|晚上)\s*\d{1,2}\s*(?:[:：]\d{2}|点(?:半|\d{1,2}分?)?)\s*(?:前|之前)", t):
            day = now.replace(hour=0, minute=0, second=0, microsecond=0)  # 只给了钟点（「下午4点前提交」带后文也算）：就是今天
    if day is None and re.search(r"下班|放学|午饭|午休|晚饭|晚自习|下课|早自习|早读", t):  # 只说了「下班前」：今天
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if day is None:
        return None
    hh, mm = 23, 59
    if not re.search(r"\d{1,2}\s*[:：点时]", t):  # 只说了上午/早上/中午，没给钟点
        if re.search(r"早自习|早读|一早|清早|明早|今早", t):  # 「后天一早」「大清早」= 早上 8 点（以前「一早」算成 12 点）
            hh, mm = 8, 0
        elif "凌晨" in t:  # 「后天凌晨」是那天一早，不是深夜 23:59
            hh, mm = 6, 0
        elif re.search(r"上午|早上|早晨|中午|(?<!端)午前", t):
            hh, mm = 12, 0
        elif re.search(r"下午", t):
            hh, mm = 18, 0
        elif re.search(r"午饭|午休", t):
            hh, mm = 12, 0
        elif re.search(r"下班|放学|晚饭|下课|傍晚", t):
            hh, mm = 18, 0
        elif "晚自习" in t:
            hh, mm = 19, 0
    m = re.search(r"(\d{1,2})\s*[:：点时]\s*(\d{1,2})?", t)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2) or (30 if re.search(r"\d\s*点半", t) else 0))
        if re.search(r"晚|今夜", t) and hh == 12 and not mm:  # 「今晚12点前」= 当天午夜，不是中午
            hh, mm = 23, 59
        elif re.search(r"下午|晚|今夜|PM|pm", t) and hh < 12:
            hh += 12
        elif re.search(r"中午", t) and hh < 6:
            hh += 12
        elif 1 <= hh <= 6 and not re.search(r"凌晨|早|上午|[:：]", t):  # 光说「五点前」是下午 5 点（以前算成凌晨 5 点，早就过了）
            hh += 12
        if hh > 23 or mm > 59:
            return None
    return day.replace(hour=hh, minute=mm)


# ---------------- 待办同一件事的判断（LLM 每次整理都会改写标题，不能只认 "标题|群"）----------------
_PUNCT = re.compile(r"[\s\W_]+", re.U)
_NUM_RE = re.compile(r"\d+|第[一二三四五六七八九十百]+|[一二三四五六七八九十]+[章节次课题号期周]")
_STOP = ("请", "记得", "需要", "务必", "按时", "尽快", "一下", "及时", "之前")
_SYN = (("提交", "交"), ("上交", "交"), ("缴纳", "交"), ("缴", "交"), ("参加", "去"), ("参与", "去"), ("安装", "下载"))


def todo_key(t: dict) -> str:
    return (t.get("title") or "") + "|" + (t.get("chat") or "")


def split_key(k: str):
    title, sep, chat = (k or "").rpartition("|")
    return (title, chat) if sep else (k or "", "")


def _cn_hour(w: str) -> int:
    d = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    if w == "十":
        return 10
    if w.startswith("十"):
        return 10 + d.get(w[1:], 0)
    if "十" in w:
        h, _, l = w.partition("十")
        return d.get(h, 1) * 10 + d.get(l, 0)
    return d.get(w, 0)


def norm_title(x: str) -> str:
    x = _PUNCT.sub("", (x or "").lower())
    for a, b in _SYN:
        x = x.replace(a, b)
    x = re.sub(r"([一二三四五六七八九十两]+)点", lambda m: str(_cn_hour(m.group(1))) + "点", x)
    for w in _STOP:
        x = x.replace(w, "")
    return x


def _norm_chat(x: str) -> str:
    return _PUNCT.sub("", (x or "").lower())


def _norm_due(x: str) -> str:
    x = (x or "").strip()
    if not x:
        return ""
    d = parse_due(x, _tznow())
    return d.strftime("%Y-%m-%d %H:%M") if d else _PUNCT.sub("", x)


_DAYWORDS = (("大后天", "d3"), ("后天", "d2"), ("明天", "d1"), ("明晚", "d1"), ("明早", "d1"), ("明日", "d1"), ("明儿", "d1"),
             ("今儿", "d0"), ("今天", "d0"), ("今晚", "d0"), ("今早", "d0"), ("今日", "d0"), ("今夜", "d0"))


def _day_tokens(x: str) -> set:
    """标题里的相对日期（今晚/明晚/后天）归一成可比较的标记。"""
    out = set()
    for w, k in _DAYWORDS:
        if w in x:
            out.add(k)
            x = x.replace(w, "")
    return out


def _grams(x: str) -> set:
    return {x[i:i + 2] for i in range(len(x) - 1)} or ({x} if x else set())


def same_todo(a: dict, b: dict, cross_chat: bool = False) -> bool:
    """同一个群里、归一化后标题足够像（或截止时间相同且有共同词）就算同一件事。cross_chat=True 时不比较群。"""
    ca, cb = _norm_chat(a.get("chat")), _norm_chat(b.get("chat"))
    if not cross_chat and ca and cb and ca != cb and ca not in cb and cb not in ca:
        return False
    da_, db2 = _day_tokens(a.get("title") or ""), _day_tokens(b.get("title") or "")
    if da_ and db2 and da_ != db2:  # 「明晚8点查寝」≠「今晚八点查寝」
        return False
    ta, tb = norm_title(a.get("title")), norm_title(b.get("title"))
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    na, nb = _NUM_RE.findall(ta), _NUM_RE.findall(tb)
    if na and nb and na != nb:  # 「交第一章作业」和「交第二章作业」不是一件事
        return False
    ops = [o for o in SequenceMatcher(None, ta, tb).get_opcodes() if o[0] != "equal"]
    if len(ops) == 1 and ops[0][0] == "replace" and not re.search(r"[\d一二三四五六七八九十日天]", ta[ops[0][1]:ops[0][2]] + tb[ops[0][3]:ops[0][4]]):  # 只换了一处动作/对象：「报名篮球赛」≠「报名辩论赛」
        return False
    if min(len(ta), len(tb)) >= 3 and (ta in tb or tb in ta):
        return True
    r = SequenceMatcher(None, ta, tb).ratio()
    ga, gb = _grams(ta), _grams(tb)
    ov = len(ga & gb) / max(1, min(len(ga), len(gb)))
    if r >= 0.6 or ov >= 0.5:
        return True
    m = SequenceMatcher(None, ta, tb).find_longest_match(0, len(ta), 0, len(tb))
    if m.size >= 4 and m.size / min(len(ta), len(tb)) >= 0.5:  # 共同的长关键词，如「实验报告」
        return True
    da, db_ = _norm_due(a.get("due")), _norm_due(b.get("due"))
    return bool(da and da == db_ and (r >= 0.3 or ov >= 0.25))


def find_match(t: dict, recs: list):
    k = todo_key(t)
    for r in recs:
        if r["k"] == k:
            return r
    for r in recs:
        if same_todo(t, r):
            return r
    return None


def merge_cross_chat(todos: list) -> list:
    """多个群提到同一件事只留一条（先出现的），其余群名记入 also。已完成的不参与合并。"""
    out = []
    for t in todos:
        if t.get("done"):
            out.append(t)
            continue
        host = next((o for o in out if not o.get("done") and _norm_chat(o.get("chat")) != _norm_chat(t.get("chat"))
                     and same_todo(o, t, cross_chat=True)), None)
        if host is None:
            out.append(t)
            continue
        also = host.setdefault("also", [])
        for c in [t.get("chat")] + (t.get("also") or []):
            if c and c != host.get("chat") and c not in also:
                also.append(c)
        if t.get("pinned"):
            host["pinned"] = True
    return out
