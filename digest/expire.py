"""自动收起规则（纯函数，不碰数据库；0.43.30 从 app.py 拆出）：哪些待办该过期。
四类规则（含通知 NOTICE_DAYS 天过期）：①「立刻/马上」类即时事项 6 小时后；②截止已过 1 天的待办；③没写截止的待办 14 天没动静。"""
import re
from datetime import timedelta

from envutil import env_int
from todo_match import parse_due

IMMEDIATE_RE = re.compile(r"立刻|马上|立即|即刻|速来|速到|赶紧|赶快|现在就|现在到|紧急(?:开会|集合|会议)")
STALE_TODO_DAYS = env_int("STALE_TODO_DAYS", 14, 1, 365)          # 没写截止的待办：14 天没人提、没人动，自动收起（置顶 / 挂着稍后提醒的不动）
IMMEDIATE_HOURS = env_int("IMMEDIATE_HOURS", 6, 1, 72)           # 「立刻 / 马上去开会」这种当下的事，没写具体截止：6 小时后自动算过期
NOTICE_DAYS = env_int("NOTICE_DAYS", 3, 1, 90)                     # 通知（不是待办）几天没更新就自动收起
EXPIRED_VIEW_DAYS = 14   # 设置里「自动收起的待办」回看多久
EXPIRED_HINT_DAYS = 3    # 首页提示只管近几天收起的
OVERDUE_GRACE = env_int("OVERDUE_GRACE_HOURS", 24, 1, 720) * 3600         # 带截止的待办，过了截止多久才收起


def immediate_dead(r, nd) -> bool:
    """r 是已超过 IMMEDIATE_HOURS 的未完成事项（含 title/detail/due/quote）：是不是「当下的事」且已过。"""
    d = parse_due(r["due"], nd) if r["due"] and not IMMEDIATE_RE.search(r["due"]) else None  # 「10月09日 马上」不算具体截止
    if d and d > nd - timedelta(hours=IMMEDIATE_HOURS):
        return False  # 有具体截止且还没过多久：按截止算
    text = " ".join(str(r[k] or "") for k in ("title", "detail", "due", "quote"))
    return bool(IMMEDIATE_RE.search(text)) and (not d or d < nd)


def overdue_dead(due, nd) -> bool:
    d = parse_due(due, nd)
    return bool(d) and (nd - d).total_seconds() > OVERDUE_GRACE


# 「自动收起的待办」的唯一口径（首页提示 / 设置列表 / 全部恢复共用，0.43.41 收敛）：只含没写截止的待办，带截止且已过的是真过期不算
EXPIRED_TODO_WHERE = "status='expired' AND kind='todo' AND due='' AND updated_ts>=?"
