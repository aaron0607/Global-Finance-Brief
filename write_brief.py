#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DeepSeek 直连写稿器：根据行情快照 + 聚合新闻池 + 模板，生成 content_YYYYMMDD.json。

服务器上替代 headless Claude Code 的写稿环节（无 Anthropic key 时）。
流程：读 market_snapshot.json（as_of/行情）→ 过滤 news_feed.json 到 24h 窗口 →
构造提示词调 DeepSeek API → 解析/清洗 JSON（修正 as_of、日期、来源时效）→
写 content_YYYYMMDD.json → 跑 build_brief.py 校验字数 → 携带上一版 JSON 定向修复（最多6次）。

环境变量：
    DEEPSEEK_API_KEY  必需，DeepSeek API key（服务器写入 .secrets.env，chmod 600）

用法：
    .venv/bin/python write_brief.py                 # 按 market_snapshot.run_started_at 日期
    .venv/bin/python write_brief.py 20260806        # 指定日期
    .venv/bin/python write_brief.py --views views.txt   # 附带飞书观点文本
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from content_validation import (excluded_leader_news, leader_news_errors, word_limits, SUNDAY_MODE, NONTRADING_MODE, INCREMENTAL_MODES, follows_nontrading_day, CALENDAR_REQUIRED_FROM, ensure_emphasis, trim_long_emphasis,
                                validate_calendar, validate_emphasis, validate_no_structure_leaks)

BASE = Path(__file__).parent
BRIEF_TZ = ZoneInfo("Asia/Shanghai")
API_URL = "https://api.deepseek.com/chat/completions"
MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")
MAX_ATTEMPTS = 6
# 2026-10-11：硬下限 6000→5000、目标 6300-6600→5500-6200；上限 7000 不变。
TARGET_MIN, TARGET_MAX = 5500, 6200
HARD_MIN, HARD_MAX = 5000, 7000
WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
NEWS_CAP = 100
# 新闻池来源分级：1=海外一手媒体（优先入池）、2=国内实时快讯、3=国内聚合热榜；未登记来源按 3 级。
# 海外一手最多占 OVERSEAS_CAP 席，为 A 股/国内视角保留余量；二、三级不足时再由剩余海外条目补满。
SOURCE_TIERS = {
    "bloomberg": 1, "reuters": 1, "ap": 1, "official": 1, "cnbc": 1, "cnbc-tech": 1, "cnbc-world": 1,
    "futu-news-search": 2, "jin10-flash": 2, "jin10-news": 2, "wscn-live": 2,
    "cls": 3, "wallstreetcn": 3, "xueqiu": 3,
}
OVERSEAS_CAP = 60
TITLE_LINE_MAX = 24
TITLE_MIN_CHARS = 8  # 低于此长度只可能是“费半上涨”式的指数涨跌，不是新闻标题
TITLE_REPAIR_ATTEMPTS = 2
# 不适合作标题的资讯类型（日历、申购、早餐、互动易等），兜底选标题时直接跳过
TITLE_NOISE_WORDS = ("早餐", "申购", "日历", "一览", "提醒", "前瞻", "互动易", "解禁",
                     "指南", "盘前", "热榜", "要闻", "|", "｜",
                     "为什么", "如何", "是否", "能否", "还是", "吗", "呢")
ALERT_MIN, ALERT_MAX = 180, 260
NOTE_MIN, NOTE_MAX = 30, 100
TITLE_FORBIDDEN_PHRASES = (
    "蓄势", "主线浮现", "机会浮现", "布局良机", "布局机会", "买点",
    "看多", "看空", "受益方向", "静待方向", "静待突破", "变盘在即",
    "风云再起", "谁主沉浮", "狂欢开启", "利好", "利空",
)
TITLE_FACT_VERBS = (
    "发布", "宣布", "上调", "下调", "加码", "入股", "收购", "增持", "减持",
    "收涨", "收跌", "上涨", "下跌", "大涨", "大跌", "暴涨", "暴跌", "飙涨", "飙升",
    "反弹", "回落", "领涨", "领跌", "逆袭", "走高", "走低", "走强", "走弱", "持稳",
    "突破", "站上", "失守", "跌破", "创新高", "创新低",
    "升温", "降温", "拦截", "封锁", "达成", "终止", "重启", "扩大", "收窄",
    "增长", "下降", "上升", "降息", "加息", "维持", "入选", "获批", "推出",
    "翻倍", "跳涨", "攀升", "上扬", "下挫", "重挫", "企稳", "签署", "完成",
    "恢复", "暂停", "澄清", "改组", "离职", "上市", "落地", "揭晓", "磋商",
    "涨", "跌",
)
# 旧版高质量简报的三条逻辑线：科技主线（紫）、宏观逆风（红）、独立变量（绿）。
PATH_COLORS = ["#534AB7", "#A32D2D", "#0F6E56"]

# 少而完整的“论证段”结构，避免把同一主题切成大量模板化小段。
BULLET_RULES = {
    "focus": (3, 4),
    "ai_tech": (4, 5),
    "stock_rotation": (2, 3),
    "iran": (3, 3),
    "macro": (3, 4),
    "commodity": (2, 2),
}
# 单段硬底线只拦截失去论证性的碎段；更高的目标长度由提示词与整稿
# 5000-7000 字硬校验共同约束。否则模型会把全部重试浪费在补十几个字，
# 反而没有机会修正真正重要的整稿篇幅。
MIN_BULLET_CHARS = {
    "focus": 100,
    "ai_tech": 100,
    "stock_rotation": 100,
    "iran": 100,
    "macro": 100,
    "commodity": 100,
}
# ── 淡日感知 + 降级放行档位 ──────────────────────────────
# 正常档沿用上面的常量。淡日=美股休市/长假后首日（隔夜无新成交、过夜新闻偏少），
# 此时放宽整稿字数下限与 ai_tech 条数下限，避免模型为凑字注水或整篇被判死。
# ACCEPT_MIN：降级放行下限——结构/时效/日历/强调色全过、build rc=0，仅整稿略短于硬下限时接受。
ACCEPT_MIN = 4500

NORMAL_PROFILE = {
    "thin": False,
    "target_min": TARGET_MIN, "target_max": TARGET_MAX,
    "hard_min": HARD_MIN, "hard_max": HARD_MAX,
    "accept_min": ACCEPT_MIN,
    "bullet_rules": BULLET_RULES,
    "min_bullet_chars": MIN_BULLET_CHARS,
}
THIN_PROFILE = {
    "thin": True,
    "target_min": 5000, "target_max": 5700,
    "hard_min": 4500, "hard_max": HARD_MAX,
    "accept_min": 4200,
    "bullet_rules": {**BULLET_RULES, "ai_tech": (3, 5)},
    "min_bullet_chars": {sid: 90 for sid in MIN_BULLET_CHARS},
}
NONTRADING_PROFILE = {
    "thin": True, "edition": NONTRADING_MODE,
    "target_min": 5000, "target_max": 5600,
    "hard_min": 4500, "hard_max": 6000, "accept_min": 4500,
    "bullet_rules": {"focus": (2, 3), "ai_tech": (3, 4), "stock_rotation": (1, 1),
                     "iran": (1, 3), "macro": (1, 2), "commodity": (1, 2)},
    "min_bullet_chars": {sid: 90 for sid in MIN_BULLET_CHARS},
}

SUNDAY_PROFILE = NONTRADING_PROFILE  # 旧调用兼容，实际按交易日触发

NOTE_FLOOR_SUFFIXES = {
    "focus": "后续重点观察关键事件、数据与盘面能否形成同向验证。",
    "ai_tech": "后续重点观察订单、资本开支与业绩指引能否继续验证。",
    "stock_rotation": "后续关注成交、利率与领涨结构能否确认轮动级别。",
    "iran": "后续以谈判进展、通航状态与油价反应作为验证。",
    "macro": "后续重点观察数据、收益率与政策表态是否同向。",
    "commodity": "后续重点观察实际利率、美元与油价是否形成共振。",
}
# bullet 差几个字的碎段兜底：在段末追加一句板块专属验证条件（不引入新事实/数字），
# 与 NOTE_FLOOR_SUFFIXES 同理。措辞与 note 版不同，避免同段落尾句雷同。
BULLET_FLOOR_SUFFIXES = {
    "focus": "这一分化能否延续，仍取决于后续盘面与数据的同向验证。",
    "ai_tech": "订单、资本开支与业绩指引能否兑现，是后续的关键验证点。",
    "stock_rotation": "轮动能否升级，仍取决于成交、利率与领涨结构的确认。",
    "iran": "后续仍需以谈判进展、通航状态与油价反应作为验证。",
    "macro": "数据、收益率与政策表态是否同向，将决定下一步定价。",
    "commodity": "实际利率、美元与油价能否形成共振，仍需持续跟踪。",
}
DEFAULT_BULLET_SUFFIX = "后续仍需持续跟踪相关数据与盘面能否相互验证。"
ALERT_FLOOR_SUFFIX = "后续以关键数据、利率与盘面反应作为验证。"

# ── 超限侧确定性压缩 ──────────────────────────────────────
# 对称于偏短侧的 ensure_length_floors / 超长着色的 trim_long_emphasis：
# 模型在硬上限附近反复微调、连续 6 次收敛不进区间时（2026-09-16 顽疾，与
# 09-08/09-09 同源，只是发生在上边界），作为最后兜底删除板块 bullet 中
# “既无数字也无强调色”的纯衔接/解读冗余句，把整稿压回硬区间内部。
# 只保留每条首句(主题)与全部含数字/强调色的句子，可见正文里的事实、数字、
# 机构观点与多空方向因此原样保留，仅去掉重复背景与软性过渡。
COMPRESS_MARGIN = 40        # 压到 hard_max - 余量，落在区间内部而非贴边
OVERSHOOT_TOLERANCE = 800   # 仅当超出硬上限 <= 该值才自动压缩，过多则交人工复核
                            # （20261015：7438 字超 438 被拒，实测可压 560 字；压缩后仍以 build 复核为准）


def now_bjt() -> dt.datetime:
    return dt.datetime.now(BRIEF_TZ).replace(microsecond=0)


def parse_iso(value) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(BRIEF_TZ)
    except (TypeError, ValueError):
        return None


def load_snapshot() -> dict:
    path = BASE / "market_snapshot.json"
    if not path.exists():
        sys.exit("✗ 缺 market_snapshot.json —— 先运行 fetch_market.py")
    snap = json.loads(path.read_text(encoding="utf-8"))
    if snap.get("valid") is not True or snap.get("schema_version") != 2:
        sys.exit("✗ 行情快照无效，禁止写稿")
    return snap


def source_tier(source_id: str) -> int:
    return SOURCE_TIERS.get(source_id or "", 3)


# ── 旧闻转载 / 泛称主语过滤（2026-10-10 事故） ─────────────────────
# 富途把 10-08 的三星 Q3 初步业绩改写成"芯片巨头单季利润800亿美元"，10-10 08:32 带新时间戳
# 重新发布、无摘要；它落在 24h 窗口内，模型照抄"芯片巨头"写成头条，既无主语又是两天前的旧闻。
NEWS_HISTORY_FILE = "news_history.json"
# 行业泛称 + 单数事件动词/指标 = 指代某一家公司却不点名（"科技巨头资本开支"等复数用法不拦）
VAGUE_SUBJECT_RE = re.compile(
    r"(?:芯片|存储|半导体|科技|AI|算力|能源|石油|汽车|手机|电商|互联网|金融|银行|医药|消费|软件|云计算|晶圆|代工)"
    r"(?:巨头|龙头|大厂|霸主)(?=单季|季度|宣布|发布|计划|拟|将|称|表示|股价|市值|利润|营收|净利|CEO|旗下|公布|首次|刷新|创下)"
    r"|某(?:公司|巨头|芯片商|厂商|企业|大厂|科技公司|龙头)"
)
_AMOUNT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(万亿|亿)")
_PCT_RE = re.compile(r"(\d+\.\d+)\s*%")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def vague_subject_hits(text: str) -> list[str]:
    """返回文本中不点名的泛称主语（如"芯片巨头单季…""某公司"）。"""
    return [m.group(0) for m in VAGUE_SUBJECT_RE.finditer(text or "")]


def _number_tokens(text: str) -> set[str]:
    """标题里有辨识度的数字：带"亿/万亿"的金额与带小数的百分比（货币单位忽略）。"""
    tokens = {num + unit for num, unit in _AMOUNT_RE.findall(text or "")}
    tokens |= {num + "%" for num in _PCT_RE.findall(text or "")}
    return tokens


def _bigrams(text: str) -> set[str]:
    grams = set()
    for run in _CJK_RUN_RE.findall(text or ""):
        grams |= {run[i:i + 2] for i in range(len(run) - 1)}
    return grams


def is_stale_rehash(title: str, older_titles: list[str]) -> str | None:
    """窗口内条目若与更早（窗口外）新闻共享同一辨识度数字、且标题至少 2 个中文双字重合，
    视为旧闻换时间戳转载，返回命中的旧标题；否则 None。"""
    nums = _number_tokens(title)
    if not nums:
        return None
    grams = _bigrams(title)
    for old in older_titles:
        if nums & _number_tokens(old) and len(grams & _bigrams(old)) >= 2:
            return old
    return None


def load_older_titles(feed_items: list[dict], window_start: dt.datetime) -> list[str]:
    """窗口开始前发布的新闻标题：来自本次 news_feed 的旧条目 + news_history.json 累积历史。"""
    items = list(feed_items)
    path = BASE / NEWS_HISTORY_FILE
    if path.exists():
        try:
            items += json.loads(path.read_text(encoding="utf-8")).get("items", [])
        except ValueError:
            pass
    titles = []
    for item in items:
        published = parse_iso(item.get("published_at"))
        if published and published < window_start and item.get("title"):
            titles.append(item["title"])
    return titles


def filter_stale_and_vague(candidates: list[dict], older_titles: list[str]) -> tuple[list[dict], list[str]]:
    """剔除旧闻转载与"泛称主语且无摘要"的标题党条目，返回 (保留, 剔除说明)。"""
    kept, dropped = [], []
    for item in candidates:
        title = item.get("title", "")
        if not item.get("summary") and vague_subject_hits(title):
            dropped.append("泛称主语且无摘要：%s" % title)
            continue
        old = is_stale_rehash(title, older_titles)
        if old:
            dropped.append("疑似旧闻转载：%s ≈ %s" % (title, old))
            continue
        kept.append(item)
    return kept, dropped


def build_news_pool(window_start: dt.datetime, window_end: dt.datetime) -> list[dict]:
    """读 news_feed.json，过滤到 24h 窗口、去重，按来源分级截断，返回候选池。

    海外一手媒体（Bloomberg/Reuters/CNBC）优先入池、最多 OVERSEAS_CAP 条；其余席位依次给
    国内实时快讯、国内热榜；仍有空位时再用剩余海外条目补满。池内按（级别, 发布时间倒序）排列。"""
    path = BASE / "news_feed.json"
    if not path.exists():
        sys.exit("✗ 缺 news_feed.json —— 先运行 fetch_news.py")
    feed = json.loads(path.read_text(encoding="utf-8"))
    feed_items = list(feed.get("items", []))
    supplemental = BASE / "supplemental_news.json"
    if supplemental.exists():
        try:
            for item in json.loads(supplemental.read_text(encoding="utf-8")).get("items", []):
                if (item.get("verified") is True and item.get("url", "").startswith("https://")
                        and item.get("title") and item.get("published_at")):
                    feed_items.append(item)
        except (ValueError, OSError, TypeError) as exc:
            print("⚠️ 补查新闻读取失败：%s" % exc, file=sys.stderr)
    candidates = []
    for item in feed_items:
        if excluded_leader_news((item.get("title"), item.get("summary"))):
            continue

        if (item.get("timestamp_basis") == "ranking_updated_at"
                or (item.get("source") == "alphaear" and item.get("verified") is not True)):
            continue
        published = parse_iso(item.get("published_at"))
        if not published or not (window_start <= published <= window_end):
            continue
        source_id = item.get("source_id") or ""
        candidates.append({
            "source_name": item.get("source_name") or item.get("source", "未知"),
            "source_id": source_id,
            "tier": source_tier(source_id),
            "title": (item.get("title") or "").strip()[:400],
            "summary": (item.get("summary") or "").strip()[:1500],
            "url": item.get("url", ""),
            "published_at": published.isoformat(),
            "_ts": published.timestamp(),
        })
    candidates, dropped = filter_stale_and_vague(
        candidates, load_older_titles(feed.get("items", []), window_start))
    for note in dropped:
        print("  ⚠️ 新闻池剔除 %s" % note, file=sys.stderr)
    candidates.sort(key=lambda it: (it["tier"], -it["_ts"]))
    seen, unique = set(), []
    for item in candidates:
        key = re.sub(r"\s+", "", item["title"])[:80]
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    # Reserve candidates for both core beats before source-tier truncation.
    topic_patterns = (r"AI|人工智能|芯片|半导体|英伟达|微软|Meta|Microsoft|Nvidia|TSMC|Anthropic",
                      r"伊朗|霍尔木兹|胡塞|中东|以色列|Iran|Hormuz|Houthi|Israel|Ukraine")
    reserved = []
    for pattern in topic_patterns:
        reserved.extend([it for it in unique if re.search(pattern, it["title"] + it["summary"], re.I)][:12])
    overseas = [it for it in unique if it["tier"] == 1]
    domestic = [it for it in unique if it["tier"] != 1]
    pool = overseas[:OVERSEAS_CAP]
    pool += domestic[:NEWS_CAP - len(pool)]
    pool += overseas[OVERSEAS_CAP:][:NEWS_CAP - len(pool)]
    combined, keys = [], set()
    for item in reserved + pool + unique:
        key = (item["source_id"], item["title"])
        if key not in keys:
            keys.add(key)
            combined.append(item)
    pool = combined[:NEWS_CAP]
    pool.sort(key=lambda it: (it["tier"], -it["_ts"]))
    for item in pool:
        del item["_ts"]
    return pool


CALENDAR_FEED_MAX_AGE_H = 12


def load_calendar_feed() -> tuple[list[dict], list[str]]:
    """读 fetch_calendar.py 产出的 calendar_feed.json。

    日历条目由结构化日历源确定，模型不再决定日期；文件缺失/过期时返回空列表，
    由调用方决定是告警还是终止。
    """
    path = BASE / "calendar_feed.json"
    if not path.exists():
        return [], ["缺 calendar_feed.json —— 先运行 fetch_calendar.py"]
    try:
        feed = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return [], ["calendar_feed.json 解析失败：%s" % exc]
    if feed.get("schema_version") != 1:
        return [], ["calendar_feed.json 版本不符，需重新运行 fetch_calendar.py"]
    fetched_at = parse_iso(feed.get("fetched_at"))
    if not fetched_at:
        return [], ["calendar_feed.json 缺 fetched_at"]
    age_h = (now_bjt() - fetched_at).total_seconds() / 3600
    if age_h > CALENDAR_FEED_MAX_AGE_H:
        return [], ["calendar_feed.json 已过期(%.1f 小时前) —— 重新运行 fetch_calendar.py" % age_h]
    events = [e for e in feed.get("events", []) if isinstance(e, dict) and e.get("date") and e.get("event")]
    return events, []


def format_calendar_feed(events: list[dict]) -> str:
    lines = []
    for event in events:
        lines.append("- %s %s %s（重要性 %s）" % (
            event.get("date", ""), event.get("time", ""), event.get("event", ""),
            "⭐" * int(event.get("stars", 1) or 1)))
    return "\n".join(lines)


def apply_calendar_feed(content: dict, events: list[dict]) -> list[str]:
    """用确定性日历覆盖模型输出的 calendar，杜绝空表与编造日期。"""
    if not events:
        return []
    content["calendar"] = [{
        "date": event["date"],
        "date_iso": event.get("date_iso", ""),
        "event": event["event"],
        "stars": int(event.get("stars", 1) or 1),
    } for event in events]
    return ["本周财经日历由 calendar_feed.json 确定性回填 %d 条" % len(events)]


def format_market(snap: dict) -> str:
    lines = [snap.get("index_date_label", ""), snap.get("index_price_label", "")]
    lines.append("指数:")
    for row in snap.get("indices", []):
        lines.append("  %s %s %s" % (row["name"], row["price"], row["chg"]))
    lines.append("大宗/外汇:")
    for row in snap.get("commodities", []):
        lines.append("  %s %s %s" % (row["name"], row["price"], row["chg"]))
    return "\n".join(lines)


def _expected_prev_us_session(brief_date: dt.date) -> dt.date:
    """给定简报日期，返回“正常情况下”最近的一个美股交易日（周末回退到周五）。
    仅用星期数学，不依赖外部交易日历——足以把长假/临时休市识别为“最近交易日更旧”。"""
    weekday = brief_date.weekday()  # 周一=0 … 周日=6
    if weekday == 0:      # 周一 → 上周五
        delta = 3
    elif weekday == 5:    # 周六 → 周五
        delta = 1
    elif weekday == 6:    # 周日 → 周五
        delta = 2
    else:                 # 周二至周五 → 前一天
        delta = 1
    return brief_date - dt.timedelta(days=delta)


def is_thin_session(snap: dict, brief_date: dt.date) -> bool:
    """淡日判定：美股最近交易日比“应有的上一交易日”更旧，说明中间有休市日
    （长假/节日），隔夜无新成交、过夜新闻偏薄。每天早晨美股都处于“休市”状态，
    因此不能用 market_state，而要看 session_date 是否落后于预期。"""
    session_date = snap.get("price_index_session_date")
    if not session_date:
        return False
    try:
        session = dt.date.fromisoformat(str(session_date))
    except ValueError:
        return False
    return session < _expected_prev_us_session(brief_date)



def select_profile(snap: dict, brief_date: dt.date) -> dict:
    if follows_nontrading_day(brief_date, snap.get("price_index_session_date")):
        return NONTRADING_PROFILE
    return THIN_PROFILE if is_thin_session(snap, brief_date) else NORMAL_PROFILE


def load_previous_issue(day: str) -> dict | None:
    previous_day = dt.datetime.strptime(day, "%Y%m%d").date() - dt.timedelta(days=1)
    path = BASE / ("content_%s.json" % previous_day.strftime("%Y%m%d"))
    if not path.exists():
        return None
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
        if content.get("date_yyyymmdd") != previous_day.strftime("%Y%m%d"):
            return None
        if not isinstance(content.get("sections"), list) or not content["sections"]:
            return None
        return content
    except (ValueError, OSError):
        return None


def event_plain(text: str) -> str:
    text = re.sub(r"\[\[(?:red|green|c):(.+?)\]\]", r"\1", text or "")
    text = re.sub(r"<[^>]+>|\*\*", "", text).lower()
    # Same product in English and Chinese is still the same event.
    return (text.replace("wallet", "钱包").replace("chatgpt 钱包", "chatgpt钱包")
            .replace("费半", "费城半导体指数").replace("纳指", "纳斯达克综合")
            .replace("道指", "道琼斯"))


def previous_sentences(previous: dict) -> list[str]:
    return re.split(r"<br\s*/?>|[·｜|]", previous.get("main_title", "")) + [sentence for sec in previous.get("sections", []) if isinstance(sec, dict)
            for bullet in sec.get("bullets", []) if isinstance(bullet, str)
            for sentence in _split_sentences(bullet)]


def repeated_event(text: str, earlier: list[str], threshold: float = 0.78) -> str | None:
    plain = event_plain(text)
    clauses = [plain]
    first = re.split(r"[，,；;：:。！？]", plain)[0]
    if not re.search(r"新增|进一步|恢复|宣布|决定|更新|扩大|已完成", plain[len(first):]):
        clauses.append(first)
    nums = _fact_numbers(plain)
    for old in earlier:
        old_plain = event_plain(old)
        if nums - _fact_numbers(old_plain):
            continue
        for clause in clauses:
            grams = _bigrams_cn(clause)
            if len(grams) < 8:
                continue
            shared = grams & _bigrams_cn(old_plain)
            if len(shared) >= 8 and len(shared) / len(grams) >= threshold:
                return old

    return None


def filter_previous_events(pool: list[dict], previous: dict) -> tuple[list[dict], list[str]]:
    earlier = previous_sentences(previous)
    kept, dropped = [], []
    for item in pool:
        text = item["title"] + "。" + item.get("summary", "")
        if repeated_event(text, earlier):
            dropped.append(item["title"])
        else:
            kept.append(item)
    return kept, dropped


def previous_issue_errors(content: dict, previous: dict) -> list[str]:
    earlier = previous_sentences(previous)
    errors, hits = [], []
    for part in re.split(r"<br\s*/?>|[·｜|]", content.get("main_title", "")):
        if repeated_event(part, earlier, 0.65):
            errors.append("休市次日标题重复昨日已讲事件：%s；必须改为窗口内新进展，不得以旧收盘涨跌作头条" % part)
    for sec in content.get("sections", []):
        for bi, bullet in enumerate(sec.get("bullets", []), 1):
            for sentence in _split_sentences(bullet):
                if not re.search(r"宣布|发布|推出|辞职|离职|收涨|收跌|下跌|上涨|上调|下调|警告", event_plain(sentence)):
                    continue
                if repeated_event(sentence, earlier):
                    hits.append("%s[%d]：%s" % (sec["id"], bi, event_plain(sentence)[:75]))
    if len(hits) >= 2:
        errors.append("休市次日正文重复昨日事件：%s。删去复述；背景最多保留一句，只写可在本期新闻池核对的新增事实。" % "；".join(hits[:4]))
    return errors


def sunday_context(previous: dict | None) -> str:
    prior = {"date": previous.get("date_yyyymmdd"), "title": previous.get("main_title"),
             "already_covered": previous_sentences(previous)} if previous else None
    return ("\n【休市次日增量版专用要求】\n"
            "只写昨日简报截止点之后的新进展；上一交易日收盘及昨日讲过的事件不得再当头条、"
            "不得换措辞再展开，行情旧收盘数字只留表格。新评论/新转载时间不代表事件更新。"
            "同一事件有新增声明、决定、数据或实质进展时继续追踪，不得因昨日讲过就整条排除；背景最多一句。"
            "必须主动补查海外媒体及官方信息，科技/地缘有实质进展时重点展开。"
            "只有focus必填，其余板块无新进展直接省略。focus 2-3段，ai_tech 3-4段，stock_rotation 1段，macro 1-2段，"
            "commodity 1-2段，只写有新进展的黄金或能源；iran有新实质进展时1-3段。每段200-300字，"
            "核心科技可稍长，逻辑框架合计300-450字。无需填满所有主题，禁止为凑字重复宏观/金油背景。"
            "无新增投行研报时不要为满足普通日条款重用昨日机构观点。"
            "昨日成稿是去重对照，绝不是本期可引用素材；只能引用本期新闻池和行情。"
            "\n【昨日已覆盖事件，只用于避重】\n" + json.dumps(prior, ensure_ascii=False) + "\n")


def build_prompt(snap: dict, pool: list[dict], day: str, date_cn: str, alert_time: str,
                 as_of: str, index_note: str, qdii_label: str, views_text: str,
                 feedback: str | None = None, calendar_events: list[dict] | None = None,
                 profile: dict | None = None) -> str:
    profile = profile or NORMAL_PROFILE
    tmin, tmax = profile["target_min"], profile["target_max"]
    hmin, hmax = profile["hard_min"], profile["hard_max"]
    sunday_block = sunday_context(profile.get("previous_issue")) if profile.get("edition") in INCREMENTAL_MODES else ""
    thin_block = ("\n【淡日提示（重要）】今日为美股休市/长假后的第一个交易日：隔夜美股无新成交、"
                  "过夜新闻明显偏少。请勿为凑字硬造事实、堆砌碎段或重复背景；把篇幅重心放在宏观利率、"
                  "大宗商品、亚洲与欧洲盘面，以及【本周财经日历】的前瞻解读上。允许每条论证段略短、"
                  "板块条数取下限，整体字数下限已相应放宽——写满真实信息即可，不要注水。\n"
                  ) if profile.get("thin") else ""
    if profile.get("edition") in INCREMENTAL_MODES:
        thin_block = ""
    sections_hint = (
        "固定板块顺序：focus(头号焦点)、ai_tech(AI·芯片·科技，核心板块)、"
        "stock_rotation(资金轮动)、iran(中东地缘，仅当有实质进展时)、macro(宏观·利率)、"
        "commodity(大宗·外汇，固定用两段覆盖黄金，以及布伦特原油期货+美元指数)。\n"
        "每个板块对象包含 id/title/bullets/note。目标结构为 focus 3 条、ai_tech 4 条、"
        "stock_rotation 2 条、iran 3 条、macro 3 条、commodity 2 条；无 iran 时 focus 与 ai_tech "
        "可各增加 1 条。每条 bullet 是一个完整的主题论证段，不是资讯卡片。不要机械地给每段加"
        "**粗体小标题**；只在确有必要时用 [[c:结论短句]] 领起。每条 bullet 必须至少有 1 处"
        "强调色，focus 与 ai_tech 平均每条至少 2 处；用 [[red:上涨/改善/利多信号]]、"
        "[[green:下跌/恶化/利空信号]]、[[c:关键事实或判断]] 标记。强调色只包住 4-40 字的"
        "数字或短语，不得包整段；**粗体**不计入强调色。note 用一到两句压缩本节真正的交易结论。"
    )
    body_rules = '   板块内容规范：\n   - `focus`：3 条完整论证段，依次完成 ①核心事实与盘面 ②跨市场/产业交叉验证 ③课代表框架、反方信号与验证条件；无 iran 时可增至 4 条。\n   - `ai_tech`（核心板块，字数最多）：4 条完整论证段，按当天信息自然组合算力/芯片、AI前沿、云资本支出、政策生态及存储/CPO/PCB/电力冷却等“卖铲子”环节；不要为了覆盖目录而硬凑空段。无 iran 时可增至 5 条。\n   - `stock_rotation`：2 条，第一条讲市场风格与资金去向，第二条讲科技以外最有独立催化的板块/公司；确有第三条强信号时可增至 3 条。\n   - `iran`（地缘）：条件板块，无实质进展（战事/停火/制裁重大变化）就移除；有内容时固定 3 条，分别讲事实进展、通航/供应验证、油价→通胀→利率传导。\n   - `macro`：3 条，围绕利率定价、政策/数据、后续验证窗口组成一条因果链；重大宏观日可增至 4 条。\n   - `commodity`：固定 2 条；第一条黄金，第二条合并布伦特原油期货与美元指数，以三者的利率/地缘传导关系收束。'
    length_details = '不要靠增加碎段凑字。**focus 每段 260-340 字，ai_tech 每段 250-330 字，stock_rotation/iran/macro 每段 210-290 字，commodity 两段各 230-300 字**；这里指去掉 `[[c:]]`、`[[red:]]`、`[[green:]]` 和 `**` 后读者实际看到的字数。每段通常 3-5 句，内部顺序为“事实与数字→市场反应/交叉验证→传导逻辑→风险或验证条件”。alert 可见正文 180-240 字，logic_chain 合计 400-600 字，note 40-90 字。无 iran 时，把缺口集中补进 focus 与 ai_tech 的新增论证段。'
    if profile.get("edition") in INCREMENTAL_MODES:
        sections_hint = ("仅focus必填；其余无新进展可省略，保留原有板块相对顺序。"
                         "focus 2-3条、ai_tech 3-4条、stock_rotation 1条、macro 1-2条、"
                         "commodity 1-2条、iran有实质新增时1-3条。"
                         "每节仍须id/title/bullets/note及对应来源，每条至少1处强调色，科技与焦点平均2处。")
        body_rules = "每段只展开本期新增事实，无新事实的主题不设段落；不补写上一交易日收盘复盘。"
        length_details = ("每段200-300个可见字，科技可略长，alert 180-240字，"
                          "logic_chain合计300-450字，note 40-90字。优先补查科技与地缘新增事实，"
                          "不要因为缺少某板块而扩写其他板块凑篇幅。")
    news_lines = []
    for i, item in enumerate(pool, 1):
        text = item["title"] + ("。" + item["summary"] if item["summary"] else "")
        news_lines.append("[%d] %s | %s | %s" % (i, item["published_at"], item["source_name"], text))
    news_block = "\n".join(news_lines)

    views_block = ("\n【你的观点参考】（仅方向观点清单：各主题的多空判断与关注要点。"
                   "**只用于解读/点评的方向对齐，绝不是新闻事实来源，严禁直接引用其标题、措辞、数字或事件表述**）\n"
                   + views_text.strip()) if views_text.strip() else ""
    feedback_block = ("\n【上一次反馈】\n" + feedback + "\n必须针对该反馈修正后重新完整输出。") if feedback else ""
    calendar_block = ("\n【本周财经日历】（结构化日历源，日期与时间以此为准；"
                      "正文提到未来数据/事件时只能引用这里的日期，calendar 字段由脚本回填）\n"
                      + format_calendar_feed(calendar_events)) if calendar_events else ""
    return f"""你是一名财经简报主笔。请根据下面提供的【行情数据】【新闻池】【你的观点参考】【结构要求】写一份当天的全球财经简报，并把结果输出为**一个完整的 JSON 对象**（不要输出任何额外文字、解释或 markdown 代码块）。

【关键约束】
1. **事实与解读分离**：对新闻事实（谁、发生了什么、官方数据、公司财报数字）严格按【新闻池】与【行情数据】客观呈现，原样引用数字，不套用任何主观立场。
2. **新闻内容来源红线**：正文所有新闻事实、数据、事件、人物言论、公司财报数字，**只能来自【新闻池】与【行情数据】**。【你的观点参考】仅提供多空方向，**严禁**把它当作素材——不得引用其标题、措辞、价格/持仓数字或事件表述作为正文内容，也**严禁**把飞书标题或措辞改写成简报标题、alert、板块标题。**正文严禁出现"据XX报道""据报道""有报道称""据报""据XX称"等来源转述或出处表述**——事实直接客观陈述，不标注、不转述新闻来源（来源登记只存在于 JSON 的 sources 字段，由脚本自动挂接）。
3. **解读仅对齐方向**：解读/点评/路径/风险判断的**多空方向**必须与【你的观点参考】一致（最新观点优先），但要用市场通用的专业语言独立表达，不得照搬原文句子。
4. 不选涉及中国国家主席的资讯，包括行程、会晤、讲话、贺电及第三方转述。整条换成无关财经新闻，禁止简称或匿名改写。**主语必须点名**：涉及具体公司/机构的事实必须写出名称（如“三星电子”“美光”），严禁用“芯片巨头”“存储龙头”“某公司”等泛称指代单一主体；新闻池标题若只有泛称、无法确认是哪家公司，就不要使用该条。客户成稿只写事实、公开数据与投资解读，禁止出现"行情快照""脚本""新闻池""fetch""project""观点参考"等内部机制词；解读用"课代表框架/视角"，不要出现"用户视角"。
5. 输出 JSON 必须包含字段：date_yyyymmdd、date_cn、as_of、main_title、alert_time、alert、index_note、qdii_date_label、logic_chain、calendar、sources、sections。**禁止**写 indices/commodities 字段。
6. **main_title 必须是高信息密度的两行新闻标题（重要）**：标题要让读者一眼看到当天最重要的交易结构，不得写成投资观点、行情预测或空泛研报摘要。
   - **结构**：优先写成两行；第一行放主事件及直接市场反应，第二行放另一条足以影响定价的科技、宏观、地缘或大宗副线。每行可容纳 1-2 个紧密相关的事实信号，但不得堆砌无关主题。只有当天确实只有一条核心增量时才用单行。
   - **主体与动词**：主体必须具体（公司/指数/央行/国家地区/资产），不能只写“市场/资金/情绪”。优先用“发布/宣布/上调/下调/加码/入股/收涨/收跌/反弹/回落/突破/升温”等已发生、可验证的动词。
   - **事实边界**：事件、数字、方向和因果都必须能在【新闻池】或【行情数据】逐项核对。只有新闻原文明确建立因果时才能写“因……上涨/下跌”；否则并列陈述，不自行归因。
   - **禁止写法**：不用问句、感叹号、口号、隐喻、悬念或标题党；不得使用“蓄势/主线浮现/机会浮现/布局良机/买点/看多/看空/利好/利空/受益方向/静待方向/静待突破/变盘在即/风云再起/谁主沉浮/狂欢开启”等观点、预测或情绪词；不得出现来源转述、内部取数机制或飞书文章标题/改写。
   - **格式**：最多两行，用 `<br>` 分隔，每行最多 **24 个字符**（数字和标点均计数）；不要为了短而删除关键主体、数字或第二条定价主线。
   - **正反例**：合格“存储飙涨领衔·全球科技反弹<br>油价上行·黄金守住关键位”“英伟达扩建算力·费半反弹<br>美债收益率回落·布油上涨”；不合格“科技回调黄金蓄势”（观点+模糊预测）“AI主线机会浮现”（投资结论）“油金谁主沉浮？”（悬念问句）。
   alert 为"**过去24小时核心变化**：..."开头的短导读，控制在 180-240 字，只交代科技/市场、宏观/地缘和一句交易结构，禁止把正文再复述一遍；alert 必须有至少 2 处强调色。logic_chain 含 paths 三项：路径A写当天科技/产业主线，路径B写宏观或利率逆风，路径C写地缘/黄金/其他独立变量；每项含 name/color/body/sub，body 用 <br> 分隔短句，名称必须随当天事实变化；**三路径 color 固定为：路径A=#534AB7(紫) 路径B=#A32D2D(红) 路径C=#0F6E56(绿)**。calendar 字段输出空数组 []，本周财经日历由脚本按结构化日历源确定性回填；正文若要提到未来事件，日期必须与【本周财经日历】一致。
7. **板块结构（schema 必须严格遵守）**：{sections_hint}
{body_rules}
8. **海外投行研报（加分铁律）**：在 `ai_tech`/`stock_rotation`/`macro` 附 1-2 条当日市场热议的海外投行/机构研报解读，**必须点名机构**（高盛/摩根士丹利/摩根大通/美银/花旗/Rosenblatt/Wedbush/巴克莱等），如评级/目标价调整、行业规模预测、多空研判；只列热门研报，冷门不列；观点客观呈现（谁说了什么），解读走课代表框架。**新闻池没有对应研报内容时不得虚构机构名与数字。**
9. **主线判断与解读框架（对齐项目聚焦方向）**：
   - AI 上游=超级产业周期（设备/材料/存储/CPO/PCB/电力冷却等"卖铲子"环节是主线），科技回调=交易层面（拥挤度/涨太高）而非基本面逆转；下游应用/老登板块反弹=日线级高切低，难成主线。
   - 黄金由利率预期主导：地缘经"油价→通胀→利率"链条影响黄金（霍尔木兹关闭→油↑→通胀↑→加息预期→实际利率↑→黄金承压；开放→黄金受益），**禁止写"封锁海峡→黄金上行触发器"**这类链条。
   - 美联储路径：按【新闻池】里的最新政策动作与市场定价设基准/偏好/偏坏三种情景（如已进入加息周期则围绕加息节奏展开），不固定套用“不降息/降1次/加1次”；油价回落→CPI降温→加息预期修正。
10. **时效铁律**：以最近 12 小时为主体、24 小时为上限；**已公布数据（CPI/PPI/NFP 等）不得作为头条/alert 的"最新"事件**，只能作背景引用或列入 calendar 的待发布项；宏观板块须以当日最新角度开篇（利率定价/官员表态/当日数据/前瞻窗口）。**未来日期严禁凭记忆填写**：正文提到的未来数据/事件日期只能来自【本周财经日历】或【新闻池】原文；calendar 字段留空数组，由脚本用结构化日历源回填。
11. **海外一手媒体优先**：新闻池中 Bloomberg/Reuters/CNBC 为海外一手媒体（英文原文须准确译成中文，公司名、人名、机构名用通行中文译名）。同一事件多源报道时，事实表述、数字、时间以海外一手媒体为准；国内快讯/热榜与之冲突时采用海外一手版本，国内来源只补充 A 股/港股/国内政策视角。来源名仅用于核对，正文仍不得出现来源转述。
12. **头号焦点优先级**：AI大模型发布/重大突破 > 芯片/半导体重大事件 > 科技巨头财报 > CEO重磅发言 > 宏观政策 > 地缘（仅战争升级/停火/制裁重大变化级别）。
13. 字数（最重要）：渲染后正文目标 **{tmin}-{tmax} 字**，硬范围 {hmin}-{hmax}。{length_details}
14. **编辑感铁律**：板块标题必须写出本节核心矛盾或结论，格式为“板块名 | 结论/反差”，不能只是罗列新闻名词；段落之间用事实推进。同一事实只在最相关板块完整展开，其他板块只写其新增含义，禁止重复背景、万能结论和“短线波动不改长期趋势”式套话。**头号焦点与后文不得重复**：focus 只讲当天定价权重最高的那一件事并讲透；focus 里出现过的公司+数字（金额、涨跌幅、指数点位、持仓/订单规模），ai_tech/stock_rotation/macro/iran/commodity 不得再次叙述，只允许写该事件在本板块的增量含义（产业链位置、机构观点、反方风险）或改写其他独有事实；alert 是全文摘要不受此限。ai_tech 应优先选择 focus 没有覆盖的算力/存储/云资本开支/政策等其他事件展开。
{thin_block}
{sunday_block}
【日期与标识】（照抄以下值）
- date_yyyymmdd = "{day}"
- date_cn = "{date_cn}"
- as_of = "{as_of}"
- alert_time = "{alert_time}"
- index_note = "{index_note}"
- qdii_date_label = "{qdii_label}"

【行情数据】
{format_market(snap)}

【新闻池】（共 {len(pool)} 条，均落在 {snap["news_window"]["start"]} 至 {snap["news_window"]["end"]} 窗口内；每行格式为「序号 发布时间 | 来源 | 标题。摘要」，按海外一手媒体→国内快讯→国内热榜排序）
{news_block}
{calendar_block}
{views_block}
{feedback_block}"""


def build_repair_prompt(content: dict, feedback: str, pool: list[dict], day: str,
                        date_cn: str, alert_time: str, as_of: str, index_note: str,
                        qdii_label: str, profile: dict | None = None) -> str:
    """Build a focused revision request around the last parseable candidate."""
    profile = profile or NORMAL_PROFILE
    tmin, tmax = profile["target_min"], profile["target_max"]
    hmin, hmax = profile["hard_min"], profile["hard_max"]
    repair_structure = 'sections 顺序必须是 focus、ai_tech、stock_rotation、iran（仅有实质进展时）、macro、commodity。目标为 focus 3 条、ai_tech 4 条、stock_rotation 2 条、iran 3 条、macro 3 条、commodity 2 条；无 iran 时 focus/ai_tech 可各增加 1 条，重大信号充足时 stock_rotation/macro 可各增加 1 条。每个板块必须有 id/title/bullets/note。'
    if profile.get("edition") in INCREMENTAL_MODES:
        repair_structure = "只有focus必填，其余无新增板块可省略；相对顺序不变。focus 2-3条、ai_tech 3-4条、stock_rotation 1条、macro/commodity 1-2条、iran有新增时1-3条，每节保留id/title/bullets/note与来源。"
    news_lines = []
    for i, item in enumerate(pool, 1):
        text = item["title"] + ("。" + item["summary"] if item["summary"] else "")
        news_lines.append("[%d] %s | %s" % (i, item["published_at"], text))
    extra_context = sunday_context(profile.get("previous_issue")) if profile.get("edition") in INCREMENTAL_MODES else ""
    candidate = json.dumps(content, ensure_ascii=False, indent=2)
    return f"""你正在修订一份已有的财经简报 JSON。请根据【校验反馈】定向修复【上一版 JSON】，只输出修复后的一个完整 JSON 对象，不要输出解释或 markdown。

【修订原则】
1. 保留上一版中已正确的内容和事实，只修改校验反馈指向的字段；不要无关重写整篇。
2. 若反馈指出某个 alert/bullet/note 低于最低字数，必须保留该字段现有文字不动，只在末尾追加 1-3 句已有事实的传导含义、反方风险或验证条件，写到最低值以上再额外留 10-20 字余量；禁止同义改写后长度不变，也禁止缩短其他合格字段。不得编造新事实、新数字或机构观点。
3. 字数超限时，按反馈中的分段字数优先压缩最大板块，删除重复解读，保留事实、关键数字和结论。
4. {repair_structure}
5. logic_chain 必须有 paths 三项和非空 priority，每条路径必须有 name/color/body/sub；priority 必须是单个字符串，不能是数组。calendar 由脚本确定性回填，保持原样不要改动。
6. sections+alert+logic_chain+calendar 最终必须在 {hmin}-{hmax} 字，优先收敛到 {tmin}-{tmax} 字。
7. 正文事实只能来自下方新闻池或上一版已有内容；禁止出现“据XX报道”“据报道”“有报道称”、“新闻池”、“行情快照”、“脚本”等客户不可见表述。
8. 以下标识必须原样使用：date_yyyymmdd={day}；date_cn={date_cn}；as_of={as_of}；alert_time={alert_time}；index_note={index_note}；qdii_date_label={qdii_label}。禁止输出 indices/commodities。
9. 若反馈涉及强调色，只在原有事实中圈选短语加标记，不改写或新增事实：每条 bullet 至少 1 处，focus/ai_tech 合计至少为 bullet 数的 2 倍，alert 至少 2 处；red=上涨/改善/利多，green=下跌/恶化/利空，c=关键事实/机构观点/结论/验证条件；单处不超过 40 字，禁止整段着色，**粗体**不计数。

10. 若反馈指出“头号焦点与后文重复”，focus 保持原样不动；只改写反馈点名的后文句子：删除重复事实，或只写其在该板块的增量含义，或换成新闻池里该板块独有的其他事实（不得编造）。改写后保持该 bullet 的字数不低于最低值，同时不得让整稿变长：删掉多少就最多补回多少，其余板块原样保留。

{extra_context}
【校验反馈】
{feedback}

【上一版 JSON】
{candidate}

【可用新闻池】
{chr(10).join(news_lines)}
"""


def extract_stance(views_text: str) -> str:
    """把飞书文章提炼成【立场清单】：只保留各主题的多空方向与关注要点，
    剥离标题、措辞、具体数字与事件细节，防止飞书素材被当作简报内容引用。
    失败时返回空串（调用方回退到不参考观点）。"""
    prompt = (
        "以下是投资者『股市马斯克』最近 3 篇飞书文章。请提炼成一个【立场清单】，"
        "供一份财经简报的解读部分对齐方向。要求：\n"
        "- 只输出各主题的多空方向判断与关注要点（如：黄金看多/看空/中性、原油、美元、"
        "美联储加息预期、AI/半导体、存储、中东地缘、中国股市等）；\n"
        "- 每个主题一行，'主题：方向（一句话要点）'，共 6-12 行；\n"
        "- 严禁照搬原文标题、措辞、具体价格/百分比/事件细节、持仓数字；\n"
        "- 只输出清单本身，不要任何其他文字。\n\n文章如下：\n" + views_text[:36000]
    )
    raw, _ = call_deepseek(prompt)
    raw = re.sub(r"```(?:json)?\s*", "", raw).strip()
    lines = [
        l.strip().strip('"').strip().rstrip(",").strip()
        for l in raw.splitlines()
        if l.strip() and l.strip() not in ("[", "]", "```", "```json")
    ]
    return "\n".join(lines)[:4000]


def call_deepseek(prompt: str) -> str:
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        sys.exit("✗ 未配置 DEEPSEEK_API_KEY")
    resp = requests.post(
        API_URL,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        json={
            "model": MODEL,
            "messages": [{"role": "system", "content": "你是专业的财经简报主笔，只输出符合要求的 JSON。"},
                         {"role": "user", "content": prompt}],
            # deepseek-flash 默认开思维模式，推理 token 会挤占 max_tokens 导致正文被截断（20261013 事故）
            "thinking": {"type": "disabled"},
            "temperature": 0.6,
            "max_tokens": 16384,
            "stream": False,
        },
        timeout=300,
    )
    if resp.status_code != 200:
        sys.exit("✗ DeepSeek API HTTP %s: %s" % (resp.status_code, resp.text[:300]))
    data = resp.json()
    try:
        choice = data["choices"][0]
        return choice["message"]["content"], choice.get("finish_reason")
    except (KeyError, IndexError, TypeError):
        sys.exit("✗ DeepSeek 返回格式异常: %s" % str(data)[:300])


def extract_json(text: str) -> dict | None:
    """从模型输出提取 JSON 对象（容忍 ```json 包裹或前后杂质）。"""
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    start = text.find("{")
    if start < 0:
        return None
    # 从第一个 { 到最后一个 } 截取
    end = text.rfind("}")
    if end <= start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except (ValueError, TypeError):
        return None


def _relevance_score(item: dict, text: str) -> float:
    """粗略主题相关度：text 中出现于该新闻标题/摘要的词（英文词或中文双字）越多分越高。"""
    target = (item["title"] + " " + item["summary"]).lower()
    words = re.findall(r"[a-z]{2,}", text.lower())
    chars = re.findall(r"[一-鿿]{2}", text)
    stop = {"过去", "核心", "变化", "以及", "还是", "今日", "昨天", "今天", "一些", "一个", "可以",
            "进行", "市场", "数据", "美元", "可能", "显示", "出现", "开始", "继续", "相关", "主要"}
    hits = sum(1 for w in words if w in target)
    hits += sum(1 for c in chars if c not in stop and c in target)
    return hits


def auto_sources(content: dict, pool: list[dict], section_ids: set[str]) -> None:
    """按各板块正文与新闻池的关键词相关度，为每个板块自动挂 1 条最相关真实来源。
    完全由脚本确定，不依赖模型生成 sources，保证时效与语义都可靠。"""
    sources_map = {}  # (source_name, title, published_at) -> set(section_ids)
    for sec in content.get("sections", []):
        if not isinstance(sec, dict):
            continue
        sid = sec.get("id")
        if sid not in section_ids:
            continue
        text = " ".join([
            sec.get("title", ""), sec.get("note", ""),
            *[str(b) for b in (sec.get("bullets") or [])],
        ])
        text = re.sub(r"[\*\[\]:,，。；;：（）()0-9.%/\-—–·]", " ", text)
        best, best_score = None, 0.0
        for item in pool:
            score = _relevance_score(item, text)
            if score > best_score:
                best, best_score = item, score
        if not best:
            best = pool[-1] if pool else None
        if best:
            key = (best["source_name"], best["title"], best["published_at"])
            sources_map.setdefault(key, set()).add(sid)
    content["sources"] = [
        {"source": k[0], "title": k[1], "published_at": k[2], "used_in": sorted(v)}
        for k, v in sources_map.items()
    ]


def sanitize_content(content: dict) -> None:
    """把模型输出里的 None 递归替换为空字符串，并保证关键结构存在，防止 build 崩溃。"""
    if isinstance(content, dict):
        for key, value in list(content.items()):
            if value is None:
                content[key] = ""
            elif isinstance(value, (dict, list)):
                sanitize_content(value)
    elif isinstance(content, list):
        for i, value in enumerate(content):
            if value is None:
                content[i] = ""
            elif isinstance(value, (dict, list)):
                sanitize_content(value)
    lc = content.get("logic_chain") if isinstance(content, dict) else None
    if isinstance(lc, dict):
        lc.setdefault("priority", "")
        for path in lc.get("paths") or []:
            if not isinstance(path, dict):
                continue
            for field in ("name", "color", "body", "sub"):
                path[field] = str(path.get(field) or "")
    if isinstance(content, dict):
        for field in ("alert", "main_title", "index_note", "qdii_date_label", "date_cn", "alert_time"):
            if field in content:
                content[field] = str(content.get(field) or "")
        sections = content.get("sections")
        if isinstance(sections, list):
            for sec in sections:
                if not isinstance(sec, dict):
                    continue
                for field in ("id", "title", "note"):
                    sec[field] = str(sec.get(field) or "")
                if not isinstance(sec.get("bullets"), list):
                    sec["bullets"] = []
                normalized_bullets = []
                for bullet in sec["bullets"]:
                    # DeepSeek occasionally emits {"text": ..., "emphasis": ...} even
                    # though the schema requires strings. Extract the actual copy; never
                    # stringify the object, which would leak Python/JSON syntax to readers.
                    if isinstance(bullet, dict) and isinstance(bullet.get("text"), str):
                        normalized_bullets.append(bullet["text"])
                    elif bullet is None:
                        normalized_bullets.append("")
                    else:
                        normalized_bullets.append(bullet)
                sec["bullets"] = normalized_bullets
        calendar = content.get("calendar")
        if isinstance(calendar, list):
            for entry in calendar:
                if isinstance(entry, dict):
                    for field in ("date", "event"):
                        entry[field] = str(entry.get(field) or "")


def ensure_note_floor(content: dict) -> int:
    """Pad only undersized notes with a section-specific verification sentence."""
    changed = 0
    for section in content.get("sections", []):
        if not isinstance(section, dict):
            continue
        note = section.get("note")
        if not isinstance(note, str) or len(note) >= NOTE_MIN:
            continue
        suffix = NOTE_FLOOR_SUFFIXES.get(section.get("id"), "后续继续观察关键数据与盘面信号能否相互验证。")
        separator = "" if not note or note.endswith(("。", "！", "？")) else "。"
        expanded = note + separator + suffix
        if len(expanded) < NOTE_MIN:
            expanded += "并持续跟踪后续变化。"
        section["note"] = expanded
        changed += 1
    return changed


def _pad_visible_to_floor(text: str, floor: int, suffix: str) -> str:
    """在文本末尾追加验证句，直到可见字数达到 floor（不引入新事实/数字）。"""
    guard = 0
    while visible_text_length(text) < floor and guard < 6:
        stripped = text.rstrip()
        separator = "" if not stripped or stripped.endswith(("。", "！", "？", "”")) else "。"
        text = stripped + separator + suffix
        guard += 1
    return text


def ensure_length_floors(content: dict, min_bullet_chars: dict | None = None) -> int:
    """把差几个字的 alert / bullet 碎段补到可见字数下限：段末追加一句板块专属验证条件，
    与 ensure_note_floor 同理，避免因 1-2 字缺口触发整篇无效重试。只补非空字段，
    空 bullet 仍由结构校验拦截（不凭空造整段）。幂等。"""
    min_bullet_chars = min_bullet_chars or MIN_BULLET_CHARS
    changed = 0
    alert = content.get("alert")
    if isinstance(alert, str) and 0 < visible_text_length(alert) < ALERT_MIN:
        content["alert"] = _pad_visible_to_floor(alert, ALERT_MIN, ALERT_FLOOR_SUFFIX)
        changed += 1
    for section in content.get("sections", []):
        if not isinstance(section, dict) or not isinstance(section.get("bullets"), list):
            continue
        floor = min_bullet_chars.get(section.get("id"))
        if not floor:
            continue
        suffix = BULLET_FLOOR_SUFFIXES.get(section.get("id"), DEFAULT_BULLET_SUFFIX)
        new_bullets = []
        for bullet in section["bullets"]:
            if isinstance(bullet, str) and 0 < visible_text_length(bullet) < floor:
                bullet = _pad_visible_to_floor(bullet, floor, suffix)
                changed += 1
            new_bullets.append(bullet)
        section["bullets"] = new_bullets
    return changed


ALERT_TRIM_TARGET = 245  # 收窄到上限内部而非贴边


def _split_alert_clauses(text: str) -> list[str]:
    """按 。！？； 切分句/分句（保留标点），不在强调色标记内部切分。"""
    pieces, buf, depth, i = [], "", 0, 0
    while i < len(text):
        if text.startswith("[[", i):
            depth += 1
            buf += "[["
            i += 2
            continue
        if text.startswith("]]", i) and depth:
            depth -= 1
            buf += "]]"
            i += 2
            continue
        ch = text[i]
        buf += ch
        i += 1
        if depth == 0 and ch in "。！？；":
            pieces.append(buf)
            buf = ""
    if buf:
        pieces.append(buf)
    return pieces


def ensure_alert_ceiling(content: dict) -> int:
    """alert 超出可见字数上限时，确定性删除末尾方向的分句压回区间，返回删除的分句数。

    2026-10-10 线上事故：DeepSeek 连续 6 次把 alert 写到 268-370 字，修复轮在上限附近
    来回摆动始终不进 180-260。alert 只是导读，事实在正文板块均有完整展开，故允许删句：
    首句（"过去24小时核心变化"开头）永不删；优先删既无数字也无强调色的分句，其次从后往前
    删含事实的分句；结果须 >= ALERT_MIN。末尾若停在"；"则改为"。"。幂等。"""
    alert = content.get("alert")
    if not isinstance(alert, str) or visible_text_length(alert) <= ALERT_MAX:
        return 0
    keep = _split_alert_clauses(alert)
    if len(keep) <= 1:
        return 0
    removed = 0

    def total():
        return visible_text_length("".join(k for k in keep if k))

    for allow_fact in (False, True):
        for j in range(len(keep) - 1, 0, -1):
            if total() <= ALERT_TRIM_TARGET:
                break
            piece = keep[j]
            if piece is None or (not allow_fact and _sentence_has_fact(piece)):
                continue
            if total() - visible_text_length(piece) < ALERT_MIN:
                continue
            keep[j] = None
            removed += 1
    if not removed:
        return 0
    text = "".join(k for k in keep if k).rstrip()
    if text.endswith("；"):
        text = text[:-1] + "。"
    content["alert"] = text
    return removed


def visible_text_length(text: str) -> int:
    """Count reader-visible copy, excluding lightweight formatting syntax."""
    if not isinstance(text, str):
        return 0
    text = re.sub(r"\[\[(?:red|green|c):(.+?)\]\]", r"\1", text)
    text = text.replace("**", "")
    text = re.sub(r"<br\s*/?>", "", text, flags=re.I)
    return len(text)


def _split_sentences(text: str) -> list[str]:
    """按中文句末标点切句，保留标点及完整强调色标记。"""
    spans = [m.span() for m in re.finditer(r"\[\[(?:red|green|c):.*?\]\]", text)]
    parts, start = [], 0
    for match in re.finditer(r"[。！？]", text):
        if any(left <= match.start() < right for left, right in spans):
            continue
        parts.append(text[start:match.end()])
        start = match.end()
    if start < len(text):
        parts.append(text[start:])
    return parts


def _sentence_has_fact(sentence: str) -> bool:
    """含数字或强调色的句子视为事实/关键结论，压缩时绝不删除。"""
    return bool(re.search(r"\d", sentence) or re.search(r"\[\[(?:red|green|c):", sentence))


def compress_bullets(content: dict, need_cut: int, min_bullet_chars: dict | None = None) -> int:
    """确定性压缩：删除板块 bullet 中“既无数字也无强调色”的冗余句，返回删除的可见字数。

    安全约束：只动 sections[].bullets（不碰 alert / logic_chain / note / 标题 / 日历 / 来源）；
    每条 bullet 保留首句与全部含数字或强调色的句子，只删中间/末尾的纯衔接或解读句，
    首句永不删，且至少保留两句、不低于板块字数下限。可见正文里的所有事实、数字、机构
    观点与多空方向因此原样保留，仅去掉重复背景与软性过渡。分两轮：先删中间句（保护结论
    末句），仍不足再允许删末句。幂等：无可删句或已在区间内时返回 0。"""
    if need_cut <= 0:
        return 0
    min_bullet_chars = min_bullet_chars or MIN_BULLET_CHARS
    removed = 0
    sections = [s for s in content.get("sections", [])
                if isinstance(s, dict) and isinstance(s.get("bullets"), list)]

    def sec_size(sec):
        return sum(visible_text_length(b) for b in sec["bullets"] if isinstance(b, str))

    for allow_last in (False, True):  # 优先删中间句，第二轮才允许删末句(结论)
        if removed >= need_cut:
            break
        for section in sorted(sections, key=sec_size, reverse=True):
            if removed >= need_cut:
                break
            floor = min_bullet_chars.get(section.get("id"), 0)
            order = sorted(
                range(len(section["bullets"])),
                key=lambda i: (visible_text_length(section["bullets"][i])
                               if isinstance(section["bullets"][i], str) else 0),
                reverse=True,
            )
            for i in order:
                if removed >= need_cut:
                    break
                bullet = section["bullets"][i]
                if not isinstance(bullet, str):
                    continue
                keep = _split_sentences(bullet)
                if len(keep) <= 2:
                    continue
                last_idx = len(keep) - 1
                for j in range(last_idx, 0, -1):  # 首句(0)永不删
                    if removed >= need_cut:
                        break
                    if j == last_idx and not allow_last:
                        continue
                    s = keep[j]
                    if s is None or _sentence_has_fact(s):
                        continue
                    alive = [k for k in keep if k]
                    if len(alive) <= 2:  # 至少保留两句
                        break
                    cand = visible_text_length(s)
                    if visible_text_length("".join(alive)) - cand < floor:
                        continue  # 不得低于板块字数下限
                    keep[j] = None
                    removed += cand
                new_bullet = "".join(k for k in keep if k)
                if new_bullet != bullet:
                    section["bullets"][i] = new_bullet
    return removed


def repair_overlong_by_deletion(content: dict, need_cut: int, day: str,
                                profile: dict) -> dict | None:
    """Ask for sentence IDs to delete, never model-authored replacement copy.

    Work on a copy. Reject invalid plans atomically; caller still rebuilds and
    checks the actual rendered count before accepting the result.
    """
    if need_cut <= 0:
        return None
    sentences = {}
    choices = []
    for section in content["sections"]:
        sid = section["id"]
        for bi, bullet in enumerate(section["bullets"]):
            parts = _split_sentences(bullet)
            sentences[(sid, bi)] = parts
            for si, sentence in enumerate(parts):
                # Keep the lead fact and final risk/conclusion. A marker spanning
                # punctuation must not be cut in half.
                if si in (0, len(parts) - 1):
                    continue
                if sentence.count("[[") != sentence.count("]]"):
                    continue
                choices.append({"section_id": sid, "bullet_index": bi,
                                "sentence_index": si,
                                "chars": visible_text_length(sentence), "text": sentence})
    if not choices:
        return None
    prompt = (
        "这份财经简报超出字数。只选择原句删除，不改写、不新增文字。"
        "需要删除至少 %d、最多 %d 个可见字。优先删除跨板块重复事实、"
        "重复背景与次要解读；保留独有核心事实、机构观点、多空方向与风险条件。"
        "索引从0开始。每段至少保留两句，且不低于该板块字数底线。"
        "只输出 {\"cuts\":[{\"section_id\":\"macro\",\"bullet_index\":0,"
        "\"sentence_index\":1}]}，禁止返回整篇JSON或替换正文。\n"
        "板块字数底线：%s\n完整原稿：%s\n可删除句子：%s"
        % (need_cut, need_cut + 150,
           json.dumps(profile["min_bullet_chars"], ensure_ascii=False),
           json.dumps(content, ensure_ascii=False), json.dumps(choices, ensure_ascii=False))
    )
    raw, finish = call_deepseek(prompt)
    plan = extract_json(raw)
    if finish == "length" or not isinstance(plan, dict) or not isinstance(plan.get("cuts"), list):
        return None
    allowed = {(c["section_id"], c["bullet_index"], c["sentence_index"]) for c in choices}
    selected = set()
    for cut in plan["cuts"]:
        if not isinstance(cut, dict):
            return None
        sid, bi, si = (cut.get(k) for k in ("section_id", "bullet_index", "sentence_index"))
        if not isinstance(sid, str) or type(bi) is not int or type(si) is not int:
            return None
        key = (sid, bi, si)
        if key not in allowed or key in selected:
            return None
        selected.add(key)
    proposed_chars = sum(visible_text_length(sentences[(sid, bi)][si])
                         for sid, bi, si in selected)
    if proposed_chars > need_cut + 150:
        # Treat an oversized response as a candidate list, never as permission
        # to delete everything. Prefer repeated copy outside the main focus.
        grams = {(sid, bi, si): _bigrams(_plain(part))
                 for (sid, bi), parts in sentences.items()
                 for si, part in enumerate(parts)}

        def redundancy(key):
            own = grams[key]
            return max((len(own & other) / max(1, min(len(own), len(other)))
                        for other_key, other in grams.items()
                        if other_key != key), default=0)

        ranked = sorted(selected, key=lambda key: (
            key[0] == "focus", -redundancy(key), key))
        bounded, sizes, remaining = set(), {}, {}
        removed_chars = 0
        for sid, bi, si in ranked:
            if removed_chars >= need_cut:
                break
            parts = sentences[(sid, bi)]
            size = sizes.get((sid, bi), sum(visible_text_length(p) for p in parts))
            count = remaining.get((sid, bi), len(parts))
            cut_chars = visible_text_length(parts[si])
            floor = profile["min_bullet_chars"].get(sid, 100)
            if (count <= 2 or size - cut_chars < floor
                    or removed_chars + cut_chars > need_cut + 150):
                continue
            bounded.add((sid, bi, si))
            sizes[(sid, bi)] = size - cut_chars
            remaining[(sid, bi)] = count - 1
            removed_chars += cut_chars
        selected = bounded
        print("  模型选句超出预算（%d 字），限额执行 %d 字。"
              % (proposed_chars, removed_chars), file=sys.stderr)
    result = copy.deepcopy(content)
    removed = 0
    for section in result["sections"]:
        sid = section["id"]
        floor = profile["min_bullet_chars"].get(sid, 100)
        for bi, bullet in enumerate(section["bullets"]):
            parts = sentences[(sid, bi)]
            kept = [part for si, part in enumerate(parts) if (sid, bi, si) not in selected]
            if len(kept) != len(parts):
                text = "".join(kept)
                if len(kept) < 2 or visible_text_length(text) < floor:
                    return None
                section["bullets"][bi] = text
                removed += visible_text_length(bullet) - visible_text_length(text)
    if not need_cut <= removed <= need_cut + 150:
        return None
    # Re-mark existing phrases only; no visible text is introduced.
    ensure_emphasis(result)
    if validate_required(result, day, profile["bullet_rules"], profile["min_bullet_chars"]):
        return None
    if profile.get("previous_issue") and previous_issue_errors(result, profile["previous_issue"]):
        return None
    print("  按句精简删除 %d 个可见字，正文只删原句、未新增或改写。" % removed, file=sys.stderr)
    return result


def _calendar_keywords(event: str) -> list[str]:
    """从事件名提取候选关键词：前缀 + 剥掉"二季度财报/财报/报告/数据"等后缀的实体名。"""
    kws = set()
    for n in (6, 4):
        if len(event) >= n:
            kws.add(event[:n])
    for suf in ("二季度财报", "季度财报", "财报", "就业报告", "通胀报告", "利率决议", "报告", "数据"):
        if event.endswith(suf) and len(event) > len(suf):
            kws.add(event[:-len(suf)])
    return [k for k in kws if k]


def sanitize_calendar(content: dict, pool: list[dict], as_of: str) -> list[str]:
    """calendar 每条必须有新闻依据，防止模型凭训练记忆编造日期（2026-08-07 曾把英伟达财报写成 8/10，实为 8/26）。
    依据规则：事件关键词须出现在新闻池；日期要么等于本期 as_of（"今晚/今日"类相对日期），
    要么以"X月X日 / YYYY-MM-DD / X-X"形式出现在新闻池原文。无日期依据的条目删除。"""
    if not isinstance(content.get("calendar"), list):
        return []
    pool_text = "\n".join(
        (it.get("title", "") + " " + it.get("summary", "") if isinstance(it, dict) else "")
        for it in pool
    )
    today = str(as_of)[:10]
    kept, warnings = [], []
    for c in content["calendar"]:
        if not isinstance(c, dict):
            continue
        date = str(c.get("date", ""))[:10]
        event = str(c.get("event", ""))
        # 事件关键词（实体名 + 前缀，避免"美国"这类过泛词导致误保留）
        kw_hit = any(k in pool_text for k in _calendar_keywords(event))
        if date == today:
            # "今晚/今日"类相对日期：事件词或当日时点标记须在新闻池
            if kw_hit or any(m in pool_text for m in ("今晚", "今日", "今天", "20:30")):
                kept.append(c)
            else:
                warnings.append("calendar「%s」日期 %s（今日）在新闻池无当日依据，已删除" % (event, date))
            continue
        # 未来日期：必须事件关键词 + 明确日期形式 都出现在新闻池，否则删除（防编造）
        if not kw_hit:
            warnings.append("calendar 事件「%s」在新闻池无依据，已删除" % event)
            continue
        try:
            m = int(date[5:7]); d = int(date[8:10])
        except ValueError:
            warnings.append("calendar「%s」日期 %s 无效，已删除" % (event, date))
            continue
        forms = ["%d月%d日" % (m, d), date, "%02d-%02d" % (m, d), "%d/%d" % (m, d)]
        if not any(f in pool_text for f in forms):
            warnings.append("calendar「%s」日期 %s 在新闻池无日期依据（避免编造日期），已删除" % (event, date))
            continue
        kept.append(c)
    # 财经日历必须按日期升序（2026-08-07 用户指出改完英伟达日期后未重排，导致 08-26 排在 08-11 前）
    content["calendar"] = sorted(kept, key=lambda c: str(c.get("date", ""))[:10])
    return warnings


def post_process(content: dict, snap: dict, pool: list[dict], day: str, date_cn: str,
                 alert_time: str, as_of: str, index_note: str, qdii_label: str,
                 calendar_events: list[dict] | None = None,
                 min_bullet_chars: dict | None = None,
                 bullet_rules: dict | None = None) -> list[str]:
    """统一修正日期标识、来源时效，禁止手写 indices/commodities。返回警告。"""
    warnings = []
    sanitize_content(content)
    # 强制三路径颜色为旧版高质量样式（科技紫/逆风红/独立变量绿）。
    lc = content.get("logic_chain") if isinstance(content, dict) else None
    if isinstance(lc, dict):
        for i, path in enumerate(lc.get("paths") or []):
            if isinstance(path, dict) and i < len(PATH_COLORS):
                path["color"] = PATH_COLORS[i]
        priority = lc.get("priority")
        if isinstance(priority, list) and all(isinstance(item, str) for item in priority):
            lc["priority"] = "；".join(item.strip() for item in priority if item.strip())
            warnings.append("logic_chain.priority 列表已归一化为字符串")
    content["date_yyyymmdd"] = day
    content["date_cn"] = date_cn
    content["as_of"] = as_of
    content["alert_time"] = alert_time
    content["index_note"] = index_note
    content["qdii_date_label"] = qdii_label
    content["main_title"] = normalize_main_title(content.get("main_title"))
    content.pop("indices", None)
    content.pop("commodities", None)
    # 过滤掉模型输出的非对象/无效 sections，防止后续崩溃
    sections = content.get("sections")
    if isinstance(sections, list):
        content["sections"] = [sec for sec in sections if isinstance(sec, dict) and sec.get("id")]
    else:
        content["sections"] = []
    section_ids = {sec.get("id") for sec in content.get("sections", []) if sec.get("id")}
    for sec in content.get("sections", []):
        sid = sec.get("id")
        minimum = (bullet_rules or BULLET_RULES).get(sid, (1, 99))[0]
        if not isinstance(sec.get("bullets"), list) or len(sec["bullets"]) < minimum:
            warnings.append("板块 %s bullets 少于%d条" % (sid, minimum))
    emphasis_trimmed = trim_long_emphasis(content)
    if emphasis_trimmed:
        warnings.append("已将 %d 处超长强调色收窄到 40 字内（不改可见正文）" % emphasis_trimmed)
    alert_trimmed = ensure_alert_ceiling(content)
    if alert_trimmed:
        warnings.append("alert 超出 %d 字上限，已删除 %d 个末尾方向的分句压回区间" % (ALERT_MAX, alert_trimmed))
    floors_filled = ensure_length_floors(content, min_bullet_chars)
    if floors_filled:
        warnings.append("已为 %d 个差几字的 alert/bullet 碎段补足板块专属验证条件" % floors_filled)
    notes_filled = ensure_note_floor(content)
    if notes_filled:
        warnings.append("已为 %d 个过短 note 补充板块专属验证条件" % notes_filled)
    emphasis_added = ensure_emphasis(content)
    if emphasis_added:
        warnings.append("已在不改正文文字的前提下确定性补齐 %d 处强调色" % emphasis_added)
    auto_sources(content, pool, section_ids)
    if calendar_events:
        warnings += apply_calendar_feed(content, calendar_events)
    else:
        # 兜底：日历源不可用时退回旧的新闻池溯源清洗，宁可少、不可错。
        warnings += sanitize_calendar(content, pool, as_of)
    return warnings


def title_ok(main_title) -> bool:
    """标题最多两行，每行不超过 24 字；允许短而有力的双线标题。"""
    if not isinstance(main_title, str):
        return False
    lines = [re.sub(r"\s+", "", line) for line in main_title.split("<br>") if line.strip()]
    if len(lines) == 1:
        return len(lines[0]) <= TITLE_LINE_MAX
    if len(lines) == 2:
        return all(len(line) <= TITLE_LINE_MAX for line in lines)
    return False


def normalize_main_title(main_title) -> str:
    """修复模型常见的纯格式错误，避免为了换行规则浪费一次完整写稿。

    - 一到两行且每行 <=24 字：保留原结构，双线标题不再被强制合并。
    - 合计 <=48 字但换行不合规：均衡分成两行。
    - 超过 48 字不截断语义，仍交给模型重写。
    """
    if not isinstance(main_title, str):
        return ""
    lines = [re.sub(r"\s+", "", line) for line in re.split(r"<br\s*/?>", main_title)
             if line.strip()]
    joined = "".join(lines)
    if 1 <= len(lines) <= 2 and all(len(line) <= TITLE_LINE_MAX for line in lines):
        return "<br>".join(lines)
    if len(joined) <= TITLE_LINE_MAX * 2:
        split_at = (len(joined) + 1) // 2
        return joined[:split_at] + "<br>" + joined[split_at:]
    return "<br>".join(lines)


def title_news_errors(main_title) -> list[str]:
    """标题内容的最小硬校验。

    真实性和重要性仍由新闻池与模型上下文约束；这里只拦截可确定识别的
    观点词、悬念标点、来源转述和完全没有事实动词的摘要式标题。
    """
    if not isinstance(main_title, str) or not main_title.strip():
        return ["标题为空"]
    plain = re.sub(r"<br\s*/?>|\s+", "", main_title)
    errors = []
    if len(plain) < TITLE_MIN_CHARS:
        errors.append("标题过短（%d 字），须写出具体主体、动作和关键数字，不得只写指数涨跌"
                      % len(plain))
    found = [phrase for phrase in TITLE_FORBIDDEN_PHRASES if phrase in plain]
    if found:
        errors.append("含观点型/模糊词：" + "、".join(found))
    if re.search(r"[!！?？]", plain):
        errors.append("不得使用问句或感叹号")
    if re.search(r"(?:据|有)(?:.{0,8})(?:报道|称|消息)", plain):
        errors.append("不得在标题中转述新闻来源")
    if not any(verb in plain for verb in TITLE_FACT_VERBS):
        errors.append("缺少已发生、可验证的事实动词")
    return errors


_TITLE_INDEX_ALIASES = {"标普500": "标普500", "纳斯达克综合": "纳指",
                        "道琼斯": "道指", "费城半导体": "费半"}
_TITLE_COMMODITY_ALIASES = (("黄金", "黄金"), ("布伦特", "布油"), ("美元指数", "美元指数"))


def _bigrams_cn(text: str) -> set[str]:
    chars = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", text)
    return {chars[i:i + 2] for i in range(len(chars) - 1)}


def _move_phrase(name: str, chg) -> str | None:
    match = re.search(r"[-+]?\d+(?:\.\d+)?", str(chg or ""))
    if not match or "bp" in str(chg).lower():
        return None
    value = float(match.group())
    if abs(value) < 0.005:
        return name + "持稳"
    return "%s%s%.2f%%" % (name, "上涨" if value > 0 else "下跌", abs(value))


def _market_title_lines(snap: dict) -> tuple[str | None, str | None]:
    """行情兜底的两行：指数行（涨跌幅最大的两个指数）、大宗行（黄金+布油/美元指数）。"""
    ranked = []
    for row in snap.get("indices", []):
        alias = _TITLE_INDEX_ALIASES.get(row.get("name"))
        match = re.search(r"[-+]?\d+(?:\.\d+)?", str(row.get("chg", "")))
        if alias and match:
            ranked.append((abs(float(match.group())), alias, row.get("chg")))
    ranked.sort(reverse=True)
    parts = [p for p in (_move_phrase(a, c) for _, a, c in ranked[:2]) if p]
    index_line = "·".join(parts) if parts else None
    comm = []
    for row in snap.get("commodities", []):
        for key, alias in _TITLE_COMMODITY_ALIASES:
            if key in str(row.get("name", "")):
                phrase = _move_phrase(alias, row.get("chg"))
                if phrase:
                    comm.append(phrase)
                break
    comm_line = "·".join(comm[:2]) if comm else None
    fits = lambda line: line if line and len(line) <= TITLE_LINE_MAX else None
    return fits(index_line), fits(comm_line)


def _clean_news_headline(raw: str) -> str | None:
    """把新闻池标题清洗成可直接做标题行的短句；不合规返回 None。"""
    text = re.sub(r"\s+", "", raw or "")
    text = re.sub(r"^【[^】]{1,12}】", "", text)
    text = re.sub(r"^[^，。：:]{0,8}?\d{1,2}月\d{1,2}日[电讯]?[，,：:]?", "", text)
    text = re.sub(r"^[^，。：:]{1,6}(?:电|讯)[，：:]", "", text)
    text = re.split(r"[。！!？?]", text)[0].strip("，,：: ")
    if len(text) > TITLE_LINE_MAX:
        first = re.split(r"[，,；;：:]", text)[0]
        text = first if len(first) >= TITLE_MIN_CHARS else ""
    if not (TITLE_MIN_CHARS <= len(text) <= TITLE_LINE_MAX):
        return None
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    if cjk < 4 or cjk < len(text) * 0.3 or any(word in text for word in TITLE_NOISE_WORDS):
        return None
    if title_news_errors(text):
        return None
    return text


def news_pool_title_lines(pool: list[dict], focus_text: str = "") -> list[str]:
    """从新闻池挑出至多两行互不重复的标题候选，优先与当天头号焦点相关的条目。"""
    focus_grams = _bigrams_cn(focus_text)
    scored = []
    for order, item in enumerate(pool or []):
        line = _clean_news_headline(item.get("title", ""))
        if not line:
            continue
        relevance = len(_bigrams_cn(line) & focus_grams)
        scored.append((-relevance, item.get("tier", 3), order, line))
    scored.sort()
    picked: list[str] = []
    for *_, line in scored:
        if all(len(_bigrams_cn(line) & _bigrams_cn(p)) < 3 and line != p for p in picked):
            picked.append(line)
        if len(picked) == 2:
            break
    return picked


def fallback_main_title(snap: dict, pool: list[dict] | None = None,
                        focus_text: str = "") -> str:
    """保底标题：优先用新闻池里的真实头条，行情只补位，永不输出“费半上涨”式短标题。

    顺序：新闻头条 ×2 → 新闻头条 + 指数行 → 指数行 + 大宗行 → 指数行/大宗行单独成题。
    """
    news = news_pool_title_lines(pool or [], focus_text)
    index_line, comm_line = _market_title_lines(snap or {})
    candidates = []
    if len(news) == 2:
        candidates.append(news)
    if news:
        candidates.append([news[0]] + ([index_line] if index_line else []))
    if index_line and comm_line:
        candidates.append([index_line, comm_line])
    for line in (index_line, comm_line):
        if line:
            candidates.append([line])
    for lines in candidates:
        title = "<br>".join(lines)
        if title_ok(title) and not title_news_errors(title):
            return title
    return "美股三大指数持稳"


def ensure_main_title(content: dict, snap: dict, pool: list[dict]) -> str | None:
    """确保标题合规；正文已经有效时只修标题，不重新生成整篇。

    模型修复最多 TITLE_REPAIR_ATTEMPTS 轮（每轮带上一轮的失败原因）；仍失败时用
    新闻池头条 + 行情兜底。返回一条供日志展示的修复说明；原标题已合规则返回 None。
    """
    original = normalize_main_title(content.get("main_title"))
    content["main_title"] = original
    original_errors = []
    if not title_ok(original):
        original_errors.append("格式违规")
    original_errors.extend(title_news_errors(original))
    if not original_errors:
        return None

    news_lines = []
    for item in pool[:20]:
        text = item["title"] + ("。" + item["summary"] if item["summary"] else "")
        news_lines.append("- " + text[:240])
    focus = next((sec for sec in content.get("sections", [])
                  if isinstance(sec, dict) and sec.get("id") == "focus"), {})
    last_errors = original_errors
    last_candidate = original
    for attempt in range(TITLE_REPAIR_ATTEMPTS):
        prompt = (
            "请只修复下面财经简报的 main_title。只输出一个 JSON 对象，格式为"
            "{\"main_title\":\"标题\"}，不要输出其他文字。\n"
            "这是新闻类文章的标题，要写成新闻媒体的标题（参考彭博、路透、华尔街见闻的头条写法）："
            "具体主体 + 已发生动作 + 关键数字，不是指数涨跌摘要。\n"
            "硬规则：事实只能来自候选新闻；"
            "写成两行用 <br> 分隔，第一行是主事件+市场反应，第二行是另一条影响定价的副线；"
            "每行 12-24 字符，总长不得少于 %d 字；"
            "禁止观点、预测、问句、感叹号和来源转述；"
            "禁止只写“某指数上涨/下跌”这类无事件的标题。"
            "必须含已发生、可验证的事实动词，例如发布、宣布、增长、翻倍、上涨、下跌、"
            "大涨、回落、推出、签署、恢复。\n"
            "上一版标题：%s\n上一版问题：%s\n头号焦点：%s\n摘要：%s\n候选新闻：\n%s"
            % (TITLE_MIN_CHARS, last_candidate, "；".join(last_errors),
               focus.get("title", ""), str(content.get("alert", ""))[:500],
               "\n".join(news_lines))
        )
        try:
            raw, _ = call_deepseek(prompt)
            repaired_obj = extract_json(raw)
            repaired = normalize_main_title(
                repaired_obj.get("main_title") if isinstance(repaired_obj, dict) else ""
            )
            problems = ([] if title_ok(repaired) else ["格式违规"]) + title_news_errors(repaired)
            if not problems:
                content["main_title"] = repaired
                return "main_title 已单独修复（第 %d 轮）：%s → %s" % (attempt + 1, original, repaired)
            last_candidate, last_errors = repaired or last_candidate, problems
        except (Exception, SystemExit) as exc:  # 标题修复失败不得拖垮整篇正文
            print("  ⚠️ 标题单独修复调用失败：%s" % exc, file=sys.stderr)

    focus_text = " ".join([
        str(focus.get("title", "")), str(content.get("alert", "")),
        " ".join(b for b in (focus.get("bullets") or []) if isinstance(b, str)),
    ])
    fallback = fallback_main_title(snap, pool, _plain(focus_text))
    content["main_title"] = fallback
    return "main_title 单独修复未通过，已使用新闻池头条/行情兜底：%s → %s" % (original, fallback)


# 头号焦点与后文重复：focus 把当天最大事件讲透，其他板块出现同一事件只写增量含义。
# 句级检测：两句共享辨识度数字且中文双字重合 >= OVERLAP_MIN_BIGRAMS，视为同一事实复述。
_FACT_NUM_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)(万亿|亿|万|%|点|美元|倍)?(?![\d年月日号时分周])")
OVERLAP_MIN_BIGRAMS = 5
OVERLAP_BLOCK_MIN = 2  # 累计复述 >= 2 句才要求重写
OVERLAP_SOFT_FROM = 4  # 只在前 3 轮拦截，后 3 轮只告警，给字数收敛留足轮次
                       # （20261015：去重占用 3 轮修复且每轮扩写，最后两轮字数未能压回）


def _plain(text: str) -> str:
    text = re.sub(r"\[\[(?:red|green|c):(.+?)\]\]", r"\1", text or "")
    return text.replace("**", "")


def _fact_numbers(sentence: str) -> set[str]:
    """句中有辨识度的数字：小数、>=3 位数、带亿/万亿/万的金额（日期、年份、个位数不计）。"""
    tokens = set()
    for digits, unit in _FACT_NUM_RE.findall(sentence):
        digits = digits.replace(",", "")
        if "." in digits or len(digits) >= 3 or unit in ("亿", "万亿", "万"):
            tokens.add(digits + unit)
    return tokens


def focus_overlap_hits(content: dict) -> list[tuple[int, str, str, int, str]]:
    """返回 (focus 段序号, focus 原句, 重复所在板块 id, 该板块段序号, 重复句)，每个 focus 句每板块最多一条。"""
    sections = [s for s in content.get("sections", []) if isinstance(s, dict)]
    focus = next((s for s in sections if s.get("id") == "focus"), None)
    if not focus:
        return []
    others = [s for s in sections if s.get("id") != "focus"]
    hits = []
    for f_index, bullet in enumerate(focus.get("bullets") or [], 1):
        if not isinstance(bullet, str):
            continue
        for f_sent in _split_sentences(_plain(bullet)):
            f_nums = _fact_numbers(f_sent)
            if not f_nums:
                continue
            f_grams = _bigrams(f_sent)
            for sec in others:
                found = False
                for o_index, o_bullet in enumerate(sec.get("bullets") or [], 1):
                    if not isinstance(o_bullet, str):
                        continue
                    for o_sent in _split_sentences(_plain(o_bullet)):
                        if (f_nums & _fact_numbers(o_sent)
                                and len(f_grams & _bigrams(o_sent)) >= OVERLAP_MIN_BIGRAMS):
                            hits.append((f_index, f_sent, str(sec.get("id")), o_index, o_sent))
                            found = True
                            break
                    if found:
                        break
    return hits


def focus_overlap_errors(content: dict) -> list[str]:
    hits = focus_overlap_hits(content)
    if len(hits) < OVERLAP_BLOCK_MIN:  # 偶发 1 处（如同一价位被引用）放行，避免为去重耗尽修复轮次
        return []
    details = []
    for f_index, f_sent, sid, o_index, o_sent in hits[:4]:
        details.append("focus 第%d段「%s」与 %s 第%d段「%s」复述同一事实"
                       % (f_index, f_sent[:36], sid, o_index, o_sent[:36]))
    return ["头号焦点与后文重复（共 %d 处）：%s。保留 focus 原文不动，改写后文对应句："
            "删除该事实，或只写该事件在本板块的增量含义（产业链/机构观点/反方风险），"
            "或换成新闻池里本板块独有的其他事实" % (len(hits), "；".join(details))]


def validate_required(content: dict, day: str, bullet_rules: dict | None = None,
                      min_bullet_chars: dict | None = None) -> list[str]:
    bullet_rules = bullet_rules or BULLET_RULES
    min_bullet_chars = min_bullet_chars or MIN_BULLET_CHARS
    errors = []
    try:
        word_limits(content)
    except ValueError as exc:
        errors.append(str(exc))
    errors.extend(leader_news_errors(content))
    errors.extend(validate_no_structure_leaks(content))
    for field in ("date_yyyymmdd", "date_cn", "as_of", "alert_time", "alert",
                  "index_note", "qdii_date_label", "logic_chain", "calendar", "sources", "sections"):
        if field not in content:
            errors.append("缺字段 " + field)
    if content.get("date_yyyymmdd") != day:
        errors.append("date_yyyymmdd 应为 %s" % day)
    if not isinstance(content.get("sections"), list) or not content.get("sections"):
        errors.append("sections 为空")
    if not isinstance(content.get("sources"), list) or not content.get("sources"):
        errors.append("sources 为空")
    alert = content.get("alert")
    if not isinstance(alert, str):
        errors.append("alert 应为字符串")
    elif not ALERT_MIN <= visible_text_length(alert) <= ALERT_MAX:
        errors.append("alert 可见正文应为 %d-%d 字，实际 %d 字" % (
            ALERT_MIN, ALERT_MAX, visible_text_length(alert)))
    sections = content.get("sections")
    if isinstance(sections, list):
        ids = [sec.get("id") for sec in sections if isinstance(sec, dict)]
        expected = ["focus", "ai_tech", "stock_rotation"]
        if "iran" in ids:
            expected.append("iran")
        expected.extend(["macro", "commodity"])
        if content.get("edition") in INCREMENTAL_MODES:
            expected = [sid for sid in expected if sid in ids]
            if "focus" not in ids:
                errors.append("休市次日增量版至少需要一个头号焦点")
        if ids != expected:
            errors.append("sections 顺序/集合应为 %s，实际为 %s" % (expected, ids))
        for index, sec in enumerate(sections):
            if not isinstance(sec, dict):
                errors.append("sections[%d] 不是对象" % index)
                continue
            sid = sec.get("id")
            for field in ("id", "title", "bullets", "note"):
                if sec.get(field) in (None, "", []):
                    errors.append("板块 %s 缺少/空字段 %s" % (sid or index, field))
            bullets = sec.get("bullets")
            if sid in bullet_rules and isinstance(bullets, list):
                low, high = bullet_rules[sid]
                if not low <= len(bullets) <= high:
                    expected_count = str(low) if low == high else "%d-%d" % (low, high)
                    errors.append("板块 %s bullets 应为 %s 条，实际 %d 条" % (
                        sid, expected_count, len(bullets)))
                for bullet_index, bullet in enumerate(bullets, 1):
                    if not isinstance(bullet, str) or not bullet.strip():
                        errors.append("板块 %s bullet[%d] 为空" % (sid, bullet_index))
                    elif (sid in min_bullet_chars
                          and visible_text_length(bullet) < min_bullet_chars[sid]):
                        errors.append("板块 %s bullet[%d] 可见正文至少 %d 字，实际 %d 字" % (
                            sid, bullet_index, min_bullet_chars[sid],
                            visible_text_length(bullet)))
            note = sec.get("note")
            if not isinstance(note, str):
                errors.append("板块 %s note 应为字符串" % sid)
            elif not NOTE_MIN <= len(note) <= NOTE_MAX:
                errors.append("板块 %s note 应为 %d-%d 字，实际 %d 字" % (
                    sid, NOTE_MIN, NOTE_MAX, len(note)))
    logic_chain = content.get("logic_chain")
    if not isinstance(logic_chain, dict):
        errors.append("logic_chain 不是对象")
    else:
        paths = logic_chain.get("paths")
        if not isinstance(paths, list) or len(paths) != 3:
            errors.append("logic_chain.paths 应固定为 3 项")
        else:
            for index, path in enumerate(paths, 1):
                if not isinstance(path, dict):
                    errors.append("logic_chain.paths[%d] 不是对象" % index)
                    continue
                missing = [field for field in ("name", "color", "body", "sub")
                           if not isinstance(path.get(field), str) or not path[field].strip()]
                if missing:
                    errors.append("logic_chain.paths[%d] 缺少/非字符串字段 %s" % (
                        index, ",".join(missing)))
        if not isinstance(logic_chain.get("priority"), str) or not logic_chain["priority"].strip():
            errors.append("logic_chain.priority 应为非空字符串")
    if not isinstance(content.get("calendar"), list):
        errors.append("calendar 应为数组")
    errors.extend(validate_calendar(content))
    errors.extend(validate_emphasis(content))
    vague = []
    for text in [content.get("main_title"), content.get("alert")] + [
            b for sec in content.get("sections", []) if isinstance(sec, dict)
            for b in (sec.get("bullets") or []) if isinstance(b, str)]:
        if isinstance(text, str):
            vague += vague_subject_hits(text)
    lc = content.get("logic_chain")
    if isinstance(lc, dict):
        for path in lc.get("paths") or []:
            if isinstance(path, dict):
                vague += vague_subject_hits(str(path.get("body", "")))
    if vague:
        errors.append("主语必须点名具体公司，禁止泛称：%s（写出公司名；无法确认是哪家公司就删掉该事实）"
                      % "、".join(sorted(set(vague))))
    return errors


def write_content(path: Path, content: dict) -> None:
    """Always serialize generated content through json.dump()."""
    with path.open("w", encoding="utf-8") as handle:
        json.dump(content, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def run_build(day: str) -> tuple[int, str]:
    proc = subprocess.run(
        [str(BASE / ".venv/bin/python"), str(BASE / "build_brief.py"), str(BASE / ("content_%s.json" % day))],
        capture_output=True, text=True,
    )
    return proc.returncode, (proc.stdout + proc.stderr)


def parse_count(out: str) -> int | None:
    m = re.search(r"正文字符数\(去标签\):\s*(\d+)", out)
    return int(m.group(1)) if m else None


def parse_section_counts(out: str) -> str:
    m = re.search(r"分段字数:\s*(.+)", out)
    return m.group(1).strip() if m else ""


def main() -> int:
    args = sys.argv[1:]
    views_text = ""
    if "--views" in args:
        idx = args.index("--views")
        if idx + 1 < len(args):
            views_path = Path(args[idx + 1])
            if views_path.exists():
                views_text = views_path.read_text(encoding="utf-8", errors="ignore")[:36000]
            args = args[:idx] + args[idx + 2:]
    snap = load_snapshot()
    as_of = snap["run_started_at"]
    as_of_dt = parse_iso(as_of)
    if not as_of_dt:
        sys.exit("✗ market_snapshot.run_started_at 无效")
    day = args[0] if args else as_of_dt.strftime("%Y%m%d")
    date_cn = "%d年%d月%d日（%s）" % (as_of_dt.year, as_of_dt.month, as_of_dt.day,
                                     WEEKDAYS[as_of_dt.weekday()])
    alert_time = as_of_dt.strftime("%H:%M")
    price_session_date = snap.get("price_index_session_date") or snap["indices"][0]["session_date"]
    price_sd = dt.date.fromisoformat(price_session_date)
    idx_day = "%d月%d日" % (price_sd.month, price_sd.day)
    index_note = ("各标的均采用本次截止点前最新可得报价；美股指数为%s收盘，"
                  "黄金、布伦特与美元为本期截止前盘中报价，10年美债收益率为最近交易值。" % idx_day)
    qdii_label = "估算基于%d年%d月%d日（%s）最近交易日收盘" % (
        price_sd.year, price_sd.month, price_sd.day, WEEKDAYS[price_sd.weekday()]
    )

    # 淡日感知：美股休市/长假后首日隔夜无新成交、过夜新闻偏薄，放宽字数下限与 ai_tech 条数下限。
    profile = dict(select_profile(snap, as_of_dt.date()))
    if profile.get("edition") in INCREMENTAL_MODES:
        print("休市次日增量档：目标 %d-%d 字，硬范围 %d-%d；不复述昨日已讲事件" % (
            profile["target_min"], profile["target_max"], profile["hard_min"], profile["hard_max"]))
    elif profile["thin"]:
        print("淡日档位：美股最近交易日为 %s（长假/休市后首日），字数下限放宽至 %d，目标 %d-%d"
              % (price_session_date, profile["hard_min"], profile["target_min"], profile["target_max"]))

    window_start = parse_iso(snap["news_window"]["start"])
    window_end = parse_iso(snap["news_window"]["end"])
    pool = build_news_pool(window_start, window_end)
    previous = load_previous_issue(day) if profile.get("edition") in INCREMENTAL_MODES else None
    if previous:
        pool, dropped = filter_previous_events(pool, previous)
        profile["previous_issue"] = previous
        print("休市次日增量版：昨日事件去重剔除 %d 条，保留 %d 条" % (len(dropped), len(pool)))
    elif profile.get("edition") in INCREMENTAL_MODES:
        print("⚠️ 缺昨日成稿，无法做跨日事件比对；仍采用休市次日版规则", file=sys.stderr)
    print("新闻池：%d 条（窗口 %s 至 %s）" % (len(pool), snap["news_window"]["start"], snap["news_window"]["end"]))

    calendar_events, calendar_warnings = load_calendar_feed()
    for warning in calendar_warnings:
        print("⚠️ 财经日历：%s" % warning, file=sys.stderr)
    if calendar_events:
        print("本周财经日历：%d 条（确定性来源）" % len(calendar_events))
    elif day >= CALENDAR_REQUIRED_FROM:
        sys.exit("✗ 本周财经日历不可用，禁止写稿 —— 先运行 fetch_calendar.py")

    # 飞书观点先提炼为纯"方向立场清单"，防止其标题/措辞/素材被当作简报内容引用
    views_for_prompt = ""
    if views_text.strip():
        print("提炼飞书观点为立场清单 ...", file=sys.stderr)
        try:
            views_for_prompt = extract_stance(views_text)
            print("立场清单（%d 字）" % len(views_for_prompt), file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 - 提炼失败不阻断
            print("⚠️ 立场提炼失败(%s)，本次不参考观点" % exc, file=sys.stderr)
            views_for_prompt = ""

    feedback = None
    final_count = None
    final_build_rc = None
    parsed_any = False
    wrote_candidate = False
    candidate = None
    deletion_need = 0
    best_degraded = None  # (count, content)：结构全过、仅整稿略短于硬下限的最佳候选
    best_overshoot = None  # (count, content)：结构全过、build rc=0，仅整稿略高于硬上限的最佳候选
    for attempt in range(1, MAX_ATTEMPTS + 1):
        action = "生成初稿" if candidate is None else "定向修复"
        print("写稿尝试 %d/%d（%s）..." % (attempt, MAX_ATTEMPTS, action), file=sys.stderr)
        if candidate is None:
            prompt = build_prompt(snap, pool, day, date_cn, alert_time, as_of, index_note,
                                  qdii_label, views_for_prompt, feedback, calendar_events, profile)
        else:
            prompt = build_repair_prompt(
                candidate, feedback or "请修复并通过全部校验。", pool,
                day, date_cn, alert_time, as_of, index_note, qdii_label, profile,
            )
        if deletion_need:
            content = repair_overlong_by_deletion(candidate, deletion_need, day, profile)
            deletion_need = 0
            if content is None:
                print("  按句精简方案未通过校验，保留上一版并继续修复", file=sys.stderr)
                continue
        else:
            raw, finish_reason = call_deepseek(prompt)
            Path("/tmp/wb_last_raw.txt").write_text(raw, encoding="utf-8")
            print("  原始输出 %d 字符, finish=%s" % (len(raw), finish_reason), file=sys.stderr)
            if finish_reason == "length":
                feedback = "上次输出因过长被截断，请精简每条的措辞但保持全部板块与字段完整，确保输出完整 JSON。"
                print("  输出被截断，重试", file=sys.stderr)
                continue
            content = extract_json(raw)
            if content is None:
                feedback = "上次输出不是有效 JSON，请只输出一个 JSON 对象，不要任何其他文字。"
                print("  解析失败，重试", file=sys.stderr)
                continue
        parsed_any = True
        warnings = post_process(content, snap, pool, day, date_cn, alert_time, as_of, index_note,
                                qdii_label, calendar_events, profile["min_bullet_chars"], profile["bullet_rules"])
        if profile.get("edition") in INCREMENTAL_MODES:
            content["edition"] = profile["edition"]
            content["market_session_date"] = price_session_date
        else:
            content.pop("edition", None)
            content.pop("market_session_date", None)
        candidate = content
        errors = validate_required(content, day, profile["bullet_rules"], profile["min_bullet_chars"])
        if not errors and previous:
            errors.extend(previous_issue_errors(content, previous))
        if not errors:
            overlap = focus_overlap_errors(content)
            if overlap and attempt < OVERLAP_SOFT_FROM:
                errors = overlap
            elif overlap:
                warnings.append(overlap[0])
                print("  ⚠️ " + overlap[0], file=sys.stderr)
        if errors:
            feedback = "上次输出不完整：" + "；".join(errors)
            print("  结构校验失败：" + "；".join(errors), file=sys.stderr)
            continue
        title_warning = ensure_main_title(content, snap, pool)
        if title_warning:
            warnings.append(title_warning)
            print("  ⚠️ " + title_warning, file=sys.stderr)
        if previous and previous_issue_errors(content, previous):
            feedback = "；".join(previous_issue_errors(content, previous))
            continue
        out_path = BASE / ("content_%s.json" % day)
        write_content(out_path, content)
        wrote_candidate = True
        rc, out = run_build(day)
        final_build_rc = rc
        count = parse_count(out)
        if rc != 0:
            tail = "\n".join(out.strip().splitlines()[-6:])
            feedback = "构建校验失败，请只修正相关字段。错误：\n" + tail
            print("  构建校验失败", file=sys.stderr)
            print("  " + tail.replace("\n", "\n  "), file=sys.stderr)
            continue
        final_count = count
        if count is None:
            feedback = "无法解析字数，请确保结构完整。"
            print("  字数解析失败", file=sys.stderr)
            continue
        hmin, hmax = profile["hard_min"], profile["hard_max"]
        tmin, tmax = profile["target_min"], profile["target_max"]
        print("  正文 %d 字（硬约束 %d-%d，目标 %d-%d%s）"
              % (count, hmin, hmax, tmin, tmax, "，淡日档" if profile["thin"] else ""))
        if hmin <= count <= hmax:
            for w in warnings:
                print("  ⚠️ " + w, file=sys.stderr)
            print("✓ 写稿完成：%s" % out_path)
            return 0
        # 结构/时效/日历/强调色全过、build rc=0，仅整稿略短于硬下限——记为降级放行候选（取最长者）
        if profile["accept_min"] <= count < hmin and (best_degraded is None or count > best_degraded[0]):
            best_degraded = (count, content)
        # 仅整稿略高于硬上限——记为确定性压缩候选（取最接近上限者，尽量少删）
        if hmax < count <= hmax + OVERSHOOT_TOLERANCE and (best_overshoot is None or count < best_overshoot[0]):
            best_overshoot = (count, content)
        if hmax < count <= hmax + OVERSHOOT_TOLERANCE:
            # The next bounded attempt requests deletion IDs instead of another
            # full draft, which may otherwise be repeated verbatim indefinitely.
            deletion_need = count - (hmax - COMPRESS_MARGIN)
        delta = tmax - count
        direction = "增加" if delta > 0 else "减少"
        section_counts = parse_section_counts(out)
        if delta > 0:
            adjustment = (
                "扩充：优先整体扩写 focus/ai_tech 的现有 bullet，补足数据背景、"
                "产业链传导、交叉验证与风险情景；不得编造新事实或新数字。"
            )
        else:
            adjustment = (
                "精简：优先按分段字数压缩最大的 2-3 个板块，删掉重复背景和重复解读，"
                "保留新闻事实、关键数字、逻辑链与结论。"
            )
        feedback = ("上次正文 %d 字，需%s约 %d 字（向目标 %d-%d 靠拢）。"
                    "分段字数：%s。%s不要逐字微调，保留合格板块，"
                    "定向修订后输出完整 JSON。"
                    % (count, direction, abs(delta), tmin, tmax,
                       section_counts, adjustment))
        print("  字数 %s，重试" % ("偏少" if delta > 0 else "超限"), file=sys.stderr)

    # 超限侧确定性压缩兜底：模型在硬上限附近反复不收敛时，删除冗余衔接/解读句压回区间。
    # 压缩后落入 [hard_min, hard_max] 即完全合规（区别于偏短侧的降级放行），返回 0。
    if best_overshoot is not None:
        count, content = best_overshoot
        hmin, hmax = profile["hard_min"], profile["hard_max"]
        removed = compress_bullets(content, count - (hmax - COMPRESS_MARGIN),
                                   profile["min_bullet_chars"])
        if removed > 0:
            write_content(BASE / ("content_%s.json" % day), content)
            rc, out = run_build(day)
            new_count = parse_count(out)
            if rc == 0 and new_count is not None and hmin <= new_count <= hmax:
                print("⚠️ 确定性压缩：正文由 %d 字精简至 %d 字（删除 %d 可见字的冗余衔接/解读句，"
                      "保留全部数字、强调色与观点方向），已写入正式 content_%s.json 继续构建发布。"
                      % (count, new_count, removed, day), file=sys.stderr)
                print("✓ 写稿完成（超限侧确定性压缩）：content_%s.json" % day)
                return 0
            print("⚠️ 确定性压缩后仍未落入硬区间（%s 字，build rc=%s），转人工复核。"
                  % (new_count, rc), file=sys.stderr)

    if best_degraded is not None:
        count, content = best_degraded
        write_content(BASE / ("content_%s.json" % day), content)
        print("⚠️ 降级放行：正文 %d 字（低于硬下限 %d，但 ≥ 容差下限 %d，且结构/时效/日历/强调色全过、"
              "build rc=0），已保留为正式 content_%s.json 继续构建发布。"
              % (count, profile["hard_min"], profile["accept_min"], day), file=sys.stderr)
        print("✓ 写稿完成（降级放行，字数偏少）：content_%s.json" % day)
        return 3

    if wrote_candidate:
        print("✗ 连续 %d 次写稿未达硬约束（最后正文 %s 字，构建 rc=%s）；"
              "已保留最后一次 content_%s.json，请人工复核或手动调整。"
              % (MAX_ATTEMPTS, final_count, final_build_rc, day), file=sys.stderr)
    elif parsed_any:
        print("✗ 连续 %d 次均返回可解析 JSON，但结构校验未通过；"
              "未写入正式 content_%s.json。" % (MAX_ATTEMPTS, day), file=sys.stderr)
    else:
        print("✗ 连续 %d 次均未获得可解析 JSON；未写入 content_%s.json。"
              % (MAX_ATTEMPTS, day), file=sys.stderr)
    # 2=模型已返回 JSON，但内容校验未通过；1=API/响应解析层失败。
    return 2 if parsed_any else 1


if __name__ == "__main__":
    raise SystemExit(main())
