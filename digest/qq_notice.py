"""QQ 通知 → 原文里一条系统提示的「规则表」：新增一种通知只在这里加一行，app.py 负责落库。
describe(e, me, who) 返回 (发送者, 文本, 是否@我) 或 None（该通知不记）。"""
from textclean import int_or


def _poke(e, me, uid, who):
    if e.get("sub_type") == "poke" and str(e.get("target_id")) == me and uid != me:
        return "系统", f"[系统]{who}戳了你一下", True


def _upload(e, me, uid, who):
    name = str((e.get("file") if isinstance(e.get("file"), dict) else {}).get("name") or "").strip()
    if name and uid != me:
        return who, f"[文件]{name[:60]}", False


def _ban(e, me, uid, who):
    if uid in ("0", "None", ""):  # 全员禁言（user_id 为 0）：不@我
        return "系统", "[系统]本群开启了全员禁言" if e.get("sub_type") == "ban" else "[系统]本群解除了全员禁言", False
    if uid == me:
        mins = int_or(e.get("duration")) // 60
        txt = f"你被管理员禁言了{mins}分钟" if e.get("sub_type") == "ban" and mins else "你被解除禁言了"
        return "系统", f"[系统]{txt}", True


def _admin(e, me, uid, who):
    if uid == me:
        return "系统", "[系统]你被设为本群管理员" if e.get("sub_type") == "set" else "[系统]你的本群管理员被取消了", True


def _increase(e, me, uid, who):
    if uid == me:
        return "系统", "[系统]你加入了这个群", False


def _decrease(e, me, uid, who):
    if e.get("sub_type") in ("kick_me", "disband"):
        return "系统", "[系统]你被移出了这个群" if e.get("sub_type") == "kick_me" else "[系统]这个群已被解散", True


_GROUP = {"notify": _poke, "group_upload": _upload, "group_ban": _ban, "group_admin": _admin,
          "group_increase": _increase, "group_decrease": _decrease}


def describe(e: dict, me: str, who: str):
    """群通知（有 group_id）。"""
    fn = _GROUP.get(e.get("notice_type"))
    return fn(e, me, str(e.get("user_id")), who) if fn else None
