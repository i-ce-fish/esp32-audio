"""睡前选题、文稿和播放队列。"""

import json
import logging
import math
import random
import re
from collections import Counter
from difflib import SequenceMatcher

import httpx

from .storage import require

CATEGORIES = "历史 人文 科学 自然 地理 生活 心理 哲学 文学 虚构故事 艺术 工艺".split()
FIELDS = ("title", "summary", "category", "subcategory")
LIST_TAGS = ("主题", "氛围", "场景", "叙述风格")
LEVELS = ("知识密度", "情节强度", "理解难度")
BANNED = re.compile("悬疑|推理|恐怖|惊悚|凶杀|鬼故事")
RULES = (
    "你是睡前陪伴助手。题材开放，排除悬疑、推理、恐怖、惊悚。"
    "禁止引用个人信息、真实经历或复述记忆。只提炼抽象兴趣。"
)
PITCH = RULES + (
    "生成三个彼此不同的具体选题，返回 candidates 数组，每项包含 title、summary、"
    "category（一级分类）、subcategory（二级分类）字符串。遵守选题方向，"
    "方向为具体分类时 category 必须与方向完全一致。用户明确指定的主题优先。将用户要求的风格和难度体现在摘要中。避免历史内容的同义改写，续写时延续前篇。"
)
WRITE = RULES + (
    "严格围绕给定选题，按目标中文字数创作一篇完整的独立文稿，仅要求续写时承接前篇。"
    "按题材调整身份、视角和语气。直接以有趣具体的画面开讲，不报标题，不询问选择。"
    "中段自然展开，后半逐渐降低信息密度、情节起伏和理解难度，安静收尾，不提问或邀请继续。"
    "自然口语适合朗读，避免说教、鸡汤、煽情、堆砌和机械重复。允许文学加工，"
    "知识类不得捏造关键事实，不确定的细节略去。原样复制原选题的 title、summary、category、"
    "subcategory，content 为纯朗读正文，tags 对象必须含主题、氛围、场景、叙述风格四个非空"
    "字符串数组和知识密度、情节强度、理解难度三个字符串，可扩展。"
    "完成后自评开头雷同、后段密度、口语自然度，另用 review 字符串给下篇一句改进建议，"
    "不推测用户喜好，不摘录原文。"
)


def split_text(text, limit=96):
    start = 0
    while len(text) - start > limit:
        window = text[start : start + limit]
        end = max(map(window.rfind, "。！？；\n"))
        if end < limit // 2:
            end = max(end, window.rfind("，"), window.rfind("、"))
        size = end + 1 if end >= limit // 2 else limit
        yield window[:size]
        start += size
    if text[start:]:
        yield text[start:]


def preferences(rows):
    strong, weak = Counter(), Counter()
    for row in rows:
        value = row["feedback"]
        if not value:
            continue
        meta = json.loads(row["metadata"])
        labels = {meta["category"], meta["subcategory"]}
        for key, values in meta["tags"].items():
            if isinstance(values, (list, str)):
                labels.update(
                    f"{key}={v}"
                    for v in (values if isinstance(values, list) else [values])
                )
        for label in labels:
            if abs(value) == 1:
                weak[label] += value
            else:
                strong[label] += value
    return {
        k: strong[k] + max(-2, min(2, weak[k])) for k in strong.keys() | weak.keys()
    }


def strategy(rows, automatic):
    recent = [json.loads(r["metadata"]) for r in rows[:12]]
    counts = Counter(m["category"] for m in recent)
    scores = preferences(rows)
    autos = [r["explored"] for r in rows if r["explored"] is not None]
    sparse = not any(abs(r["feedback"]) == 4 for r in rows[:8])
    explore = automatic and (
        not rows
        or (len(autos) >= 3 and not any(autos[:3]))
        or random.random() < (0.75 if sparse else 0.25)
    )
    direction = "按用户指定主题"
    if explore:
        pool = [c for c in CATEGORIES if scores.get(c, 0) >= 0] or CATEGORIES
        least = min(counts[c] for c in pool)
        direction = random.choice([c for c in pool if counts[c] == least])
    elif automatic:
        direction = "保留喜爱的叙述风格和难度，优先近期少见的题材、场景与视角"
    top = sorted(scores, key=lambda k: abs(scores[k]), reverse=True)[:40]
    return explore, dict(
        方向=direction,
        偏好分数={k: scores[k] for k in top if scores[k]},
        近期内容=recent,
        创作经验=[r["review"] for r in rows[:3] if r["review"]],
    )


def valid_pitch(item):
    return isinstance(item, dict) and all(
        isinstance(item.get(k), str) and item[k].strip() and not BANNED.search(item[k])
        for k in FIELDS
    )


def cosine(a, b):
    if not a or not b or len(a) != len(b):
        return 0
    norm = math.hypot(*a) * math.hypot(*b)
    return sum(x * y for x, y in zip(a, b)) / norm if norm else 0


async def choose(cloud, d, context, rows, sequel):
    history = [
        (json.loads(r["metadata"]), json.loads(r["vector"] or "null")) for r in rows
    ]
    for _ in range(2):
        result = await cloud.structured(d, PITCH, context, 1200)
        candidates = result.get("candidates")
        if not isinstance(candidates, list):
            continue
        items = [p for p in candidates if valid_pitch(p)][:3]
        if context["方向"] in CATEGORIES:
            items = [p for p in items if p["category"] == context["方向"]]
        if not items:
            continue
        try:
            vectors = await cloud.embed(
                [p["title"] + "。" + p["summary"] for p in items]
            )
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            logging.getLogger(__name__).warning(
                "睡前选题向量不可用，使用标题与摘要去重"
            )
            vectors = [None] * len(items)
        for item, vec in zip(items, vectors):
            if sequel or not any(
                item["title"].strip() == old["title"].strip()
                or SequenceMatcher(None, item["summary"], old["summary"]).ratio()
                >= 0.82
                or cosine(vec, prior) >= 0.88
                for old, prior in history
            ):
                return {k: item[k] for k in FIELDS}, vec
        context["排除选题"] = [p["title"] for p in items]
    raise ValueError("暂无合适的新选题")


async def compose(cloud, d, row, rows, previous):
    instruction = row["topic"]
    sequel = bool(previous)
    automatic = row["explored"] is not None
    explore, context = strategy(rows, automatic)
    context.update(共享记忆=d["memory"], 用户指令=instruction, 续写前文=previous)
    pitch, vector = await choose(cloud, d, context, rows, sequel)
    target = round(row["budget"] / 60000 * 180 * d["rate"])
    # 写作阶段不传原始个人记忆和语音指令。
    brief = dict(
        选题=pitch,
        目标字数=target,
        续写前文=previous,
        创作经验=context["创作经验"],
        偏好分数=context["偏好分数"],
    )
    draft = await cloud.structured(d, WRITE, brief, 2 * target + 1200)
    text, tags = draft.get("content"), draft.get("tags")
    require(isinstance(text, str) and text.strip() and not BANNED.search(text))
    require(
        not text.lstrip().startswith(("{", "[", "```"))
        and not text.rstrip().endswith(("?", "？"))
    )
    require(
        draft.get("title") == pitch["title"] and valid_pitch(draft), "文稿与选题不符"
    )
    require(
        isinstance(tags, dict)
        and not BANNED.search(json.dumps(tags, ensure_ascii=False))
    )
    for key in LIST_TAGS:
        values = tags.get(key)
        require(
            isinstance(values, list)
            and values
            and all(isinstance(v, str) and v.strip() for v in values)
        )
    for key in LEVELS:
        require(isinstance(tags.get(key), str) and tags[key].strip())
    review = draft.get("review")
    return (
        dict(**pitch, tags=tags),
        vector,
        int(explore) if automatic else None,
        (review[:300] if isinstance(review, str) else None),
        text.strip(),
    )
