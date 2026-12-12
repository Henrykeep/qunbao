"""待办导出 .ics（RFC5545），纯函数，不依赖 app.py。"""
import hashlib
import re
from datetime import timedelta
from zoneinfo import ZoneInfo


def _ics_esc(t: str) -> str:
    return (t or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r", "").replace("\n", "\\n")


def _ics_fold(line: str) -> str:
    """RFC5545：每行不超过 75 字节，超出折行（按字符边界，不切断中文）。"""
    out, cur, n = [], "", 0
    for ch in line:
        b = len(ch.encode())
        if n + b > (75 if not out else 74):
            out.append(cur); cur, n = "", 0
        cur += ch; n += b
    out.append(cur)
    return "\r\n ".join(out)


def _ics_fold_all(t: str) -> str:
    return "\r\n".join(_ics_fold(l) for l in t.split("\r\n")) 


def _vevent(title: str, due: str, dt, now, detail: str = "", chat: str = "", remind_h: int = 1) -> str:
    """一个 VEVENT 块（单条与批量导出共用）。dt：已解析的到期时间（None 则整天事件）；now：带时区的当前时间。"""
    # 提醒跟设置里「截止前几小时」走（0=到点响）；没写钟点的整天事件，从当天 0 点起算 9 小时 = 早上 9 点（原来 -1 小时落在前一天 23 点，早已过去，等于没响）
    # 只写了日期的截止（解析成 23:59）是整天事件：落在那一天而不是当晚 23:59 起的一小时，早上 9 点提醒
    # 但原文明写了钟点（「23:59」「24点前」「晚上11点」）就是真截止，按定时事件处理
    # 完全没有截止的待办（dt 为 None）事件 ID 不带日期：否则每天导出一次就多出一条「今天」的重复事件；稳定 ID 让再次导入把它更新到今天
    undated = dt is None
    if dt and (dt.hour, dt.minute) == (23, 59) and not re.search(r"\d\s*[:：点时]|[零一二三四五六七八九十两]\s*点", due or ""):
        d0, dt = dt.date(), None
    else:
        d0 = now.date()
    # 离截止已不足设置的提前量（比如 30 分钟后到期、设了提前 1 小时），照原样提醒时刻早已过去、永远不响：缩短到「现在起还来得及」的最长提前量
    # 已经逾期的待办（截止时刻早过了）：定时事件落在过去、提醒永远不响，在日历里还看不见；改成今天的整天事件，UID 仍按原截止时刻，同一条再导入不会重复
    key = dt
    if dt and dt <= now:
        d0, dt = now.date(), None
    lead = min(remind_h * 60, int((dt - now).total_seconds() // 60) - 1) if dt else 0
    trig = ("-PT%dH" % remind_h if lead >= remind_h * 60 else "-PT%dM" % lead if lead > 0 else "PT0S") if dt and remind_h > 0 else "PT0S" if dt else "PT9H"
    utc = lambda x: x.astimezone(ZoneInfo("UTC"))
    # 整天事件落在今天、而早上 9 点已过（上午 10 点才加到日历）：9 点提醒早已过去不会响，改成半小时后响一次
    trig_line = f"TRIGGER:{trig}"
    if not dt and d0 == now.date() and now.hour >= 9:
        trig_line = f"TRIGGER;VALUE=DATE-TIME:{utc(now + timedelta(minutes=30)):%Y%m%dT%H%M%SZ}"
    # SEQUENCE 随导出时刻递增（分钟）：同一 UID 再导入时，苹果日历只认序号更大的为更新（比如逾期待办从定时事件改成整天事件）
    stamp = f"{utc(now):%Y%m%dT%H%M%SZ}"
    uid = hashlib.md5(f"{title}|{'undated' if undated else key or d0}".encode()).hexdigest() + "@qunbao"
    if dt:
        s = utc(dt)
        e = s + timedelta(hours=1)
        when = f"DTSTART:{s:%Y%m%dT%H%M%SZ}\r\nDTEND:{e:%Y%m%dT%H%M%SZ}"
    else:
        when = f"DTSTART;VALUE=DATE:{d0:%Y%m%d}\r\nDTEND;VALUE=DATE:{d0 + timedelta(days=1):%Y%m%d}"
    # 定时截止且设了提前量：另加一条到点再响的提醒（提前那条容易被划掉，到点再提醒一次）；提前量已缩到 0 或到点本身就是触发时不重复
    due_alarm = "BEGIN:VALARM\r\nTRIGGER:PT0S\r\nACTION:DISPLAY\r\nDESCRIPTION:待办到期\r\nEND:VALARM\r\n" if dt and trig != "PT0S" else ""
    desc = "\n".join(x for x in [detail, f"来自群：{chat}" if chat else "", f"原定：{due}" if due else ""] if x)
    return (f"BEGIN:VEVENT\r\nUID:{uid}\r\nDTSTAMP:{stamp}\r\n{when}\r\nSUMMARY:{_ics_esc(title)}\r\n"
            f"DESCRIPTION:{_ics_esc(desc)}\r\nTRANSP:TRANSPARENT\r\nCATEGORIES:群报\r\nSTATUS:CONFIRMED\r\nLAST-MODIFIED:{stamp}\r\nSEQUENCE:{int(now.timestamp() // 60)}\r\n" + (f"LOCATION:{_ics_esc(chat)}\r\n" if chat else "") + "BEGIN:VALARM\r\n"
            f"{trig_line}\r\nACTION:DISPLAY\r\nDESCRIPTION:待办提醒\r\nEND:VALARM\r\n" + due_alarm + "END:VEVENT\r\n")


def build_ics_many(events: list, remind_h: int = 1) -> str:
    """events：[(title, due, dt, now, detail, chat)…]；一个日历文件含多条，iPhone 点一下全部加入。"""
    # UID 用「标题+解析后的截止时刻」而不是原话（「明天」下周再加会撞上旧事件被覆盖）；按截止时间先后排；标题+截止时刻相同的（多个群发同一件事）UID 相同，日历只认一条，这里先去重，文件里不留重复块
    seen, blocks = set(), []
    for e in sorted(events, key=lambda e: (e[2] is None, e[2] and e[2].timestamp())):
        k = (e[0], e[2] or "undated")
        if k not in seen:
            seen.add(k); blocks.append(_vevent(*e, remind_h=remind_h))
    return _ics_fold_all("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//qunbao//CN\r\nCALSCALE:GREGORIAN\r\nMETHOD:PUBLISH\r\nX-WR-CALNAME:群报待办\r\n" + "".join(blocks) + "END:VCALENDAR\r\n")


def build_ics(title: str, due: str, dt, now, detail: str = "", chat: str = "", remind_h: int = 1) -> str:
    return build_ics_many([(title, due, dt, now, detail, chat)], remind_h)
