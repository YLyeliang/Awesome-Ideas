from __future__ import annotations

import random
import re

POST_OPENERS = [
    "看盘间隙记录一个观察：",
    "最近复盘美股科技板块，越来越觉得：",
    "抛开短期情绪，聊一个值得跟踪的变量：",
    "今天翻了几份财报和行业数据，有个小感触：",
    "做长期投资久了，反而更看重一件事：",
    "晚间随笔，记录一下今天对市场的思考：",
]

POST_BODIES = [
    "市场真正定价的不是当季数字超不超预期，而是管理层对下两季资本开支和利润率的指引。\nAI基础设施投入还在高位，兑现节奏比故事本身更关键。",
    "估值高低从来不能脱离利率环境和自由现金流增速单独看。\n好公司遇到情绪回调时，反而是核对核心护城河有没有变坏的最好窗口。",
    "半导体周期里，设备、材料、设计与代工的反应顺序差很远。\n与其押注单点爆发，不如盯紧下游产能利用率与库存拐点。",
    "科技股里最容易被低估的，不是新产品发布会上的概念，而是已经渗透进企业工作流、替换成本极高的软件和生态。",
    "仓位管理比预测涨跌更决定长期曲线。\n给自己留足现金缓冲和安全边际，才能在波动放大时保持冷静判断。",
    "宏观噪音每天都有，但真正决定三年回报率的，往往只有三五个核心基本面变量。\n把清单写短，反而更容易拿得住。",
]

POST_CLOSERS = [
    "你最近最关注哪条主线？欢迎聊聊。",
    "理性交流，记录思考，不构成投资建议。",
    "如果只留一只观察股过完今年，你会看哪方向？",
    "欢迎分享你的观察视角，一起复盘。",
]

REPLY_TEMPLATES: dict[str, list[str]] = {
    "question": [
        "好问题，我一般会重点看现金流、毛利率变化和估值安全边际，具体还要结合行业周期一起判断。",
        "这个确实值得拆开看，目前我更关注业绩兑现节奏，后续有新数据再继续复盘。",
        "我的习惯是先看基本面假设有没有变化，再决定仓位怎么处理，不一定急着给单边结论。",
    ],
    "thanks": [
        "谢谢支持，一起保持理性观察，多复盘少追高。",
        "感谢交流，有不同视角也欢迎随时讨论。",
        "客气了，后续有新的财报和行业数据我会继续更新。",
    ],
    "emoji": [
        "感谢互动，继续保持观察。",
        "谢谢关注，欢迎多交流看法。",
        "收到，一起盯紧接下来的数据变化。",
    ],
    "short": [
        "确实是这样，接下来看数据怎么验证了。",
        "同感，保持耐心等关键节点明朗。",
        "嗯，这一块后续变化很值得持续跟踪。",
    ],
    "general": [
        "感谢你的观点，把短期情绪和长期基本面分开看会清晰很多。",
        "这个角度很有启发，我自己也会结合估值和宏观节奏再交叉验证一下。",
        "说得挺实在，市场总在波动，做好自己的跟踪清单最重要。",
    ],
}

URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
MENTION_RE = re.compile(r"@[A-Za-z0-9_]+")
MD_PREFIX_RE = re.compile(r"^\s*(?:[-*•]+|\d+[.)、])\s*")
MULTI_SPACE_RE = re.compile(r"[ \t\u3000]+")
MULTI_NEWLINE_RE = re.compile(r"\n{2,}")
HASHTAG_RE = re.compile(r"#[^\s#]+")
ONLY_EMOJI_OR_PUNCT_RE = re.compile(r"^[\W_]+$", re.UNICODE)


def _strip_surrounding_quotes(text: str) -> str:
    t = text.strip()
    pairs = [('"', '"'), ("'", "'"), ("“", "”"), ("「", "」"), ("`", "`")]
    for left, right in pairs:
        if len(t) >= 2 and t.startswith(left) and t.endswith(right):
            t = t[1:-1].strip()
    return t


def sanitize_post(raw: str, hashtags: list[str] | None = None, max_chars: int = 200) -> str:
    t = raw.replace("\r\n", "\n").replace("\r", "\n")
    t = MD_LINK_RE.sub(r"\1", t)
    t = t.replace("**", "").replace("__", "").replace("`", "")
    t = URL_RE.sub("", t)
    t = MENTION_RE.sub("", t)
    t = _strip_surrounding_quotes(t)

    tag_list = [h if h.startswith("#") else f"#{h}" for h in (hashtags or []) if (h or "").strip()]
    strip_all_tags = len(tag_list) == 0

    cleaned_lines: list[str] = []
    for line in t.split("\n"):
        line = MD_PREFIX_RE.sub("", line)
        if strip_all_tags:
            line = HASHTAG_RE.sub("", line)
        else:
            tags_in_line = HASHTAG_RE.findall(line)
            if tags_in_line and HASHTAG_RE.sub("", line).strip() == "":
                continue
        line = MULTI_SPACE_RE.sub(" ", line).strip()
        if not line:
            continue
        cleaned_lines.append(line)

    body = "\n".join(cleaned_lines[:8]).strip()
    if "\n" not in body and len(body) > 48:
        parts = re.split(r"(?<=[。！？；])", body)
        parts = [p.strip() for p in parts if p.strip()]
        if len(parts) >= 2:
            body = "\n".join(parts[:6])

    tag_line = " ".join(tag_list[:5]).strip()
    for tg in tag_list[:5]:
        body = body.replace(tg, "").strip()
    body = MULTI_NEWLINE_RE.sub("\n", body).strip()

    if tag_line:
        reserve = len(tag_line) + 1
        allowed = max(30, max_chars - reserve)
        if len(body) > allowed:
            body = body[: allowed - 1].rstrip("，,；; ") + "…"
        result = f"{body}\n{tag_line}"
    else:
        if len(body) > max_chars:
            body = body[: max_chars - 1].rstrip("，,；; ") + "…"
        result = body.strip()

    return result


def sanitize_reply(raw: str, max_chars: int = 90) -> str:
    t = raw.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    t = t.replace("**", "").replace("__", "").replace("`", "")
    t = URL_RE.sub("", t)
    t = MENTION_RE.sub("", t)
    t = HASHTAG_RE.sub("", t)
    t = _strip_surrounding_quotes(t)
    t = MULTI_SPACE_RE.sub(" ", t).strip()
    if len(t) > max_chars:
        t = t[: max_chars - 1].rstrip("，,；; ") + "…"
    return t


def normalize_for_dedup(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", text.lower(), flags=re.UNICODE)


def generate_post_template(
    recent_texts: list[str],
    hashtags: list[str],
    max_chars: int = 150,
    rng: random.Random | None = None,
) -> str:
    r = rng or random.Random()
    recent_norm = {normalize_for_dedup(x) for x in recent_texts}
    for _ in range(25):
        candidate = f"{r.choice(POST_OPENERS)}{r.choice(POST_BODIES)}\n{r.choice(POST_CLOSERS)}"
        sanitized = sanitize_post(candidate, hashtags, max_chars=max_chars)
        if normalize_for_dedup(sanitized) not in recent_norm:
            return sanitized
    fallback = f"{r.choice(POST_OPENERS)}{r.choice(POST_BODIES)}\n{r.choice(POST_CLOSERS)}"
    return sanitize_post(fallback, hashtags, max_chars=max_chars)


def classify_comment(comment_text: str) -> str:
    t = comment_text.strip()
    low = t.lower()
    if not t or ONLY_EMOJI_OR_PUNCT_RE.match(t):
        return "emoji"
    if any(k in low for k in ["?", "？", "怎么看", "如何", "是不是", "能不能", "请问", "what", "how", "why"]):
        return "question"
    if any(k in low for k in ["谢谢", "感谢", "受教", "学到", "thanks", "thank you", "thx"]):
        return "thanks"
    if len(t) <= 6:
        return "short"
    return "general"


def generate_reply_template(
    comment_text: str,
    author: str,
    recent_texts: list[str],
    rng: random.Random | None = None,
) -> str:
    r = rng or random.Random()
    category = classify_comment(comment_text)
    choices = REPLY_TEMPLATES.get(category, REPLY_TEMPLATES["general"])[:]
    r.shuffle(choices)
    recent_norm = {normalize_for_dedup(x) for x in recent_texts}
    for cand in choices:
        if normalize_for_dedup(cand) not in recent_norm:
            return sanitize_reply(cand)
    handle = author.strip().lstrip("@")
    base = choices[0]
    if handle:
        return sanitize_reply(f"{base}（感谢 {handle} 的留言）")
    return sanitize_reply(base)
