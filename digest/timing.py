"""时间点与定时文案（纯函数，不依赖 app.py）：稍后提醒时间、日报整点、周报标题。"""
from datetime import datetime, timedelta
from textclean import clamp


def snooze_until(h, now: datetime) -> datetime:
    """稍后提醒的时间点。「明早 9 点」：凌晨 5 点前说「明天」，指的是睡醒后的今早 9 点，不是 30 多小时以后。"""
    if h == "tomorrow":
        t = now.replace(hour=9, minute=0, second=0, microsecond=0)
        return t if now.hour < 5 else t + timedelta(days=1)
    try:
        hrs = float(h or 1)
    except (TypeError, ValueError):
        hrs = 1.0
    if hrs != hrs:  # "nan" 能被 float() 吃下，却会让 timedelta 抛错 → 当成默认 1 小时
        hrs = 1.0
    return now + timedelta(hours=clamp(hrs, 0.1, 168.0))  # 负数/乱填不会设到过去，最长一周



def snooze_msg(h, now: datetime, at: datetime, due_txt: str = "", due=None) -> tuple:
    """设好稍后提醒后给用户的一句话与是否晚于截止：(文案, late)。文案只在这里定。"""
    when = (("今天" if at.date() == now.date() else "明天") + f" {at:%H:%M}") if h == "tomorrow" else f"{at:%H:%M}"
    if due and due <= at:  # 提醒晚于截止：提醒就没意义了，说清楚
        return f"提醒设在 {when}，但那时已过截止（{due_txt}）", True
    if h == "tomorrow":
        return f"{when} 提醒你", False
    mins = max(1, round((at - now).total_seconds() / 60))  # 不足 1 小时按分钟说，别写成「0 小时后」
    span = f"{mins} 分钟" if mins < 60 else f"{round(mins / 60)} 小时"
    return f"{span}后（{when}）提醒你", False


def due_tail(due_txt: str, due, now: datetime) -> str:
    """推送正文里的截止尾巴：响铃时已过截止就直说，别让人以为还来得及。"""
    if not due_txt:
        return ""
    return f" · 已过截止 {due_txt}" if due and due <= now else f" · 截止 {due_txt}"


def digest_hours(s: dict) -> set:
    hs = {int(s.get("digest_hour", 21))}
    h2 = int(s.get("digest_hour2", -1))
    if 0 <= h2 <= 23:
        hs.add(h2)
    return hs



def weekly_title(d: dict) -> str:
    n = len([t for t in d.get("todos", []) if not (isinstance(t, dict) and t.get("done"))])
    return "本周群报" + (f" · {n} 件待办" if n else "")
