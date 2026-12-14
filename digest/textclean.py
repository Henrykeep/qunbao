"""广告判定与事项标题整理（纯函数，不依赖 app.py）：is_ad_sure / tidy_title / same_text。"""
import json
from fastapi import HTTPException
import re
from difflib import SequenceMatcher

from todo_match import norm_title

AD_CATS = (("promo", re.compile(r"券后|优惠券|领券|返利|返现|包邮|秒杀|神价|线报|速度冲|速冲|到手价|历史低价|好价|白菜价|限时抢", re.I)),
           ("shop", re.compile(r"淘口令|￥[A-Za-z0-9]{6,}￥|复制这条|打开手淘|打开淘宝|m\.tb\.cn|u\.jd\.com|s\.click\.taobao|uland\.taobao|yangkeduo|pinduoduo|拼多多|item\.jd\.com|tb\.cn/", re.I)),
           ("chop", re.compile(r"砍一刀|帮我砍|助力一下|帮忙助力|点一下助力")),
           ("gig", re.compile(r"代取快递|代拿|跑腿|可小刀|出闲置|低价出|私聊下单|招代理|兼职日结|日结|刷单|宝妈")),
           ("price", re.compile(r"[¥￥]\s?\d+(?:\.\d+)?|\d+(?:\.\d+)?\s?元")))
_AT_WHO = "(?:成员|队员|组员|会员|同学|学生|师生|家长|老师|教师|职工|员工|干部|朋友|同志|人员|男生|女生|室友|舍友)"
AT_ALL_RE = re.compile(r"[@＠]\s?(?:全体(?:" + _AT_WHO + r"们?)?|所有(?:人|" + _AT_WHO + r")|各位" + _AT_WHO + r"(?!好)|全部(?:人|" + _AT_WHO + r")|在座(?:各位|的?同学)|诸位|大伙(?:儿)?|大家伙(?:儿)?|全(?:班|年级|院|校|组|队|宿舍|系)(?:同学)?|全员|everyone|all(?![a-z])|(?:大家|各位|同学们)(?![\u4e00-\u9fffA-Za-z0-9_]))", re.I)


def is_at_all(text) -> bool:
    """群友 @全体成员/@所有人（含全角＠、@全体同学/@全体学生、@all/@everyone）：判定集中在这一处。"""
    return bool(AT_ALL_RE.search(text or ""))


AD_VETO = re.compile(r"缴费|交费|班费|学费|报名费|资料费|书费|通知|老师|辅导员|导员|班主任|班长|学委|团支书|学院|作业|考试|开会|班会|签到|查寝|点名|截止前|务必|学校")


def is_ad_sure(text: str) -> bool:
    t = text or ""
    if AD_VETO.search(t) or is_at_all(t):  # @全体 统一用 is_at_all（0.44.326）
        return False
    cats = {n for n, rx in AD_CATS if rx.search(t)}
    return len(cats) >= 2 and bool(cats & {"promo", "chop", "gig"})


URL_ONLY_RE = re.compile(r"https?://\S+")


DATE_IN_TITLE = re.compile(r"(?:(?:\d{4}[年/-])?\d{1,2}[月/-]\d{1,2}[日号]?|(?:本|这|下)?(?:周|星期)[一二三四五六日天](?:晚上?|早上?|上午|下午|中午)?|(?:今|明|后)(?:天|晚|早)|"
                           r"(?:凌晨|早上|上午|中午|下午|晚上|晚)?\s*\d{1,2}[:：]\d{2}|(?:凌晨|早上|上午|中午|下午|晚上|晚)?\s*\d{1,2}\s*点(?:半|\d{1,2}分?)?|"
                           r"凌晨|早上|上午|中午|下午|晚上)(?:\s*(?:之前|以前|前|截止))?")


_T = r"[，,。]\s*"  # 尾巴起点：标点
_ASK = r"(?:请|麻烦)?(?:大家|各位|同学们?)?"  # 「请大家」称呼
_E = r"[哦噢啊呀！!。]*$"  # 语气收尾

# 结尾客套/提醒/公文尾巴。表驱动：整句规则 + 共用「标点+称呼…语气收尾」骨架的短语列表，新增只往列表加一行
_TAIL_FULL = (
    r"(?:[，,]?\s*(?:谢谢|感谢|多谢|辛苦了?|拜托了?)[大家各位！!]*|[哦噢啦呀哈喔]+|~+|～+)+$",
    r"[，,。]\s*(?:请)?(?:大家|各位|同学们?)?(?:注意|知悉|留意|周知|查收|查看|关注|悉知)(?:一下|下)?[！!。]*$",
    r"\s*[（(](?:详见|详情见|见|附)[^）)]{0,12}[）)]$",
    r"[，,。；;]\s*(?:望周知|特此(?:通知|告知|提醒)|以上)[！!。]*$",
    r"[，,：:]\s*(?:具体|详情|详细)?(?:如下|见下|见群公告|见通知|见附件|请看(?:群公告|附件)|请见(?:群公告|附件))[：:。！!]*$",
    r"[，,。]\s*(?:收到|看到|有问题|有疑问)(?:的|后)?(?:请|麻烦)?(?:大家|同学)?(?:回复|私聊我?|联系我?|在群里说)[一下！!。]*$",
    r"[，,。]\s*(?:如有|若有)(?:任何)?(?:疑问|问题|不清楚)(?:的话)?[，,]?\s*(?:请|可以|欢迎)?(?:随时)?(?:联系|咨询|私聊|询问)[^，。]{0,6}[！!。]*$",
    r"[，,。]\s*(?:祝|愿)(?:大家|各位|同学们?)[^，。]{0,10}[！!。]*$",
    r"[，,。]\s*(?:以免|免得|避免)(?:耽误|错过|影响|遗漏|漏掉)[^，。]{0,8}[！!。]*$",
    r"[，,。]\s*(?:名额有限|先到先得|额满为止|先报先得)[！!。]*$",
)
_TAIL_ASK = (  # 「，请大家 X 哦」
    r"(?:准时|按时|积极|踊跃)(?:参加|到场|参与|出席|完成|提交)",
    r"(?:积极)?(?:配合|支持|理解)(?:一下|下)?(?:工作)?",
    r"(?:带好|带上|携带)(?:好)?(?:学生证|身份证|证件|笔|电脑|资料)",
    r"(?:不要|别|切勿|千万别?)(?:迟到|缺席|错过|漏了|忘(?:了|记))",
    r"(?:互相|相互|互)?(?:转告|转达|告知|通知)(?:一下|下)?(?:其他|身边)?(?:同学|室友|朋友)?",
    r"(?:抓紧|抓紧时间|尽早|早点|早些)(?:时间)?(?:办理|完成|处理|提交|填写|报名)?",
    r"(?:在群里)?(?:接龙|回复收到|回复1|扣1|打卡)(?:一下|确认)?",
    r"(?:勿|不要|请勿|切勿)(?:外传|转发|外泄|泄露|扩散)",
)
_TAIL_PLAIN = (  # 「，X 哦」不带称呼
    r"(?:逾期|过时|过期|迟到|截止后)(?:不候|不补|不再受理|不予受理|视为放弃|无效|不接受补交|不予补交|不予补办)",
    r"(?:逾期|过期|超时)(?:视为|按|算)(?:放弃|自动放弃|弃权|无效|缺席)",
    r"(?:有(?:事|问题)|不能(?:来|参加)|来不了)(?:的|请)?(?:提前|先)?(?:请假|说一声|告知|跟我说)",
    r"(?:逾期|过期|迟到|缺席|未完成)?(?:者|的话)?(?:后果自负|后果自行承担|责任自负|自行负责|自行承担(?:后果|责任))",
    r"(?:谢绝|不接受)(?:迟到|补交|代签)",
    r"(?:请)?(?:不要|勿|别)在群里(?:回复|刷屏|讨论)",
)
TAIL_FILLERS = _TAIL_FULL + tuple(_T + _ASK + x + _E for x in _TAIL_ASK) + tuple(_T + x + _E for x in _TAIL_PLAIN)

LEAD_FILLERS = (
    r"^(?:(?:温馨)?提醒|通知|紧急通知|重要通知|注意)[：:]\s*",
    r"^(?:麻烦|请)?(?:各位|大家|全体)(?:同学|小伙伴|老师)?(?:们)?[，,\s]*",
    r"^(?:请于|请在|请|麻烦|需要|记得|别忘了|不要忘记)\s*",
    r"^(?:转发|转|再次提醒|再提醒|再强调|强调)(?:一下)?[：:，,]\s*",
    r"^[（(](?:紧急|重要|急|必看|置顶)[）)]\s*",
    r"^(?:(?:务必|尽快|及时|抓紧|赶紧|千万别?)\s*)+",
)


_EMOJI = r"[\s\u2600-\u27bf\u2b50\u2b55\u203c\u2049\ufe0f\U0001F000-\U0001FAFF]"


def tidy_title(t: str, limit: int = 22, due: str = "") -> str:
    """模型给的事项标题兜底：去链接/@/套话，有截止时间时把日期从标题里拿掉（卡片上另有截止标签），
    罗列多件事只留第一件，太长在标点或空格处截断。"""
    t = re.sub(r"\s*https?(?::\S*)?", "", URL_ONLY_RE.sub("", t or ""))  # 含被截断的半截链接
    t = re.sub(r"\*\*|__|`", "", t)  # 模型偶尔写成 Markdown 加粗/行内代码，卡片和推送里不显示符号
    t = re.sub(r"^\s*(?:(?:[-*•]\s+)?(?:\[[ xX]?\]|[☐☑✅✔]️?)\s*|#{1,6}\s+|[-*•]\s+|[（(]?\d{1,2}[.、)）]\s*(?=\D))", "", t)  # 列表符/复选框/（1）序号/标题井号：模型把标题写成清单行时去掉
    t = re.sub(r"^\s*>+\s*", "", t) or t  # 引用行（> 开头）
    t = re.sub(r"^" + _EMOJI + "+", "", t) or t  # 开头的 📢🔔‼️ 等喇叭/表情：群公告常见，卡片和推送标题不要
    t = re.sub(_EMOJI + r"+$", "", t) or t  # 结尾的 😊☔️ 同理
    t = re.sub(r"^[「『]\s*(?:重要|紧急|通知|提醒|必看|置顶)\s*[」』]\s*|^《(.+)》$", r"\1", t) or t  # 「重要」标签、整句《》书名号
    if due and len(t) > 10:
        t2 = re.sub(r"\s*(?:之?前|以前|截止)?\s*(?=$|[，,。])", "", DATE_IN_TITLE.sub(" ", t)).strip()
        t2 = re.sub(r"^\s*(?:前|之前|以前)\s*", "", re.sub(r"\s{2,}", " ", t2)).strip(" ，,")
        t2 = re.sub(r"^[\s\-–—~～·]+|[\s\-–—~～·]+$", "", re.sub(r"\s+[\-–—~～]+\s+", " ", t2))
        if len(re.sub(r"\W", "", t2)) >= 4:
            t = t2
    t = AT_ALL_RE.sub("", t); t = re.sub(r"@我|【[^】]{0,8}】", "", t).strip(" ，,。；;:：!！")
    t = re.sub(r"^关于(.+?)的?(通知事项|通知|事项|事宜)$", r"\1", t)
    for _ in range(3):  # 前缀套话（通知：/各位同学/请务必…）可叠加，一处循环剥干净
        t0 = t
        for pat in LEAD_FILLERS:
            t = re.sub(pat, "", t).strip() or t
        if t == t0:
            break
    for pat in TAIL_FILLERS:  # 结尾客套/提醒/公文尾巴，表驱动
        t = re.sub(pat, "", t).strip() or t
    parts = re.split(r"[，,；;]\s*(?:并且|并|还要|另外|以及|同时|还有)|；|;", t)
    t = parts[0].strip(" ，,。") if parts and len(parts[0].strip()) >= 4 else t
    if len(t) <= limit:
        return t.rstrip("，、；,;。 ")
    cut = max((m.end() for m in re.finditer(r"[，。；！？、,;!? ]", t[:limit + 1])), default=0)
    if cut >= 8:
        return t[:cut].rstrip("，。；、,; ").strip()
    return t[:limit - 1].rstrip("，、；,; ") + "…"


def same_text(a: str, b: str) -> bool:
    """详情是不是只把标题换个说法（卡片上就不重复显示）：标题的 2 字片段六成以上出现在详情里。"""
    x, y = re.sub(r"\d+", "", norm_title(a)), re.sub(r"\d+", "", norm_title(b))
    if not x or not y:
        return False
    if x in y or y in x or SequenceMatcher(None, x, y).ratio() >= 0.7:
        return True
    g = [x[i:i + 2] for i in range(len(x) - 1)]
    return bool(g) and sum(1 for t in g if t in y) / len(g) >= 0.6


def _jparse(out: str) -> dict:
    m = re.search(r"\{.*\}", out or "", re.S)
    try:
        d = json.loads(m.group(0) if m else out)
    except (json.JSONDecodeError, TypeError):
        raise HTTPException(502, "大模型返回的不是合法 JSON，再试一次")
    return d if isinstance(d, dict) else {}


def _int(x):
    try:
        return int(x)
    except (TypeError, ValueError):
        return None


def int_or(v, default=0):
    """脏值（空串/非数字/inf/nan）一律回 default；小数取整。"""
    try:
        return int(float(v))
    except (TypeError, ValueError, OverflowError):
        return default


def clamp(v, lo, hi=None):
    """统一限幅：整数入参按整数，小数按小数；防传负数或超大值。hi 省略＝只设下限。"""
    if hi is None:
        return max(lo, int(v) if isinstance(lo, int) else v)
    return max(lo, min(int(v) if isinstance(lo, int) and isinstance(hi, int) else v, hi))
