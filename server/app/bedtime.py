"""睡前选题、文稿和播放队列。"""

import json
import logging
import math
import random
import re
from collections import Counter
from difflib import SequenceMatcher

import httpx

from .interests import Interests, canonical, labels, topics
from .storage import require

CATEGORIES = [
    "历史",
    "人文",
    "科学",
    "自然",
    "地理",
    "生活",
    "心理",
    "哲学",
    "文学",
    "艺术",
    "工艺",
]
FIELDS = ("title", "summary", "category", "subcategory")
LIST_TAGS = ("主题", "氛围", "场景", "叙述风格")
LEVELS = ("知识密度", "情节强度", "理解难度")
BANNED = re.compile("悬疑|推理|恐怖|惊悚|凶杀|鬼故事")
RULES = (
    "采用大学教师面向大众的科普讲解风格。把用户指令里的「讲故事」视为开讲请求。"
    "围绕真实知识展开，排除虚构情节、人物对话、场景铺垫及悬疑、推理、恐怖、惊悚题材。"
    "禁止引用用户的个人信息、个人经历或复述记忆。只提炼抽象主题兴趣。"
)
PROMPT_LIMIT = 12000
PITCH_FORMAT = (
    "生成三个彼此不同的具体选题，返回 candidates 数组，每项包含 title、summary、"
    "category（一级分类）、subcategory（二级分类）字符串。遵守选题方向，"
    "一级分类从历史、人文、科学、自然、地理、生活、心理、哲学、文学、艺术、工艺中选。"
    "每项另含 primary_topic（单个核心知识概念）和 related_topics（最多三个关联概念的数组）。"
    "同义概念复用已有主题的规范名，相关概念保持独立。偏好正数表示喜欢，负数表示不喜欢。"
    "方向为具体分类时 category 必须与方向完全一致。不得选择「虚构故事」分类。"
)
DEFAULT_PITCH = (
    "用户明确指定的主题优先。摘要说明要回答的具体问题、值得解释的机制或背景，以及可用的实例。"
    "避免近期主题的同义改写。续写时从前篇提取相关概念，选一个尚未解释清楚的问题。"
)
WRITE_BRIEF = (
    "按目标中文字数撰写完整讲稿。开头直述主题和核心结论，解释关键概念、原理和证据，"
    "用具体实例说明，结尾简要归纳。全篇保持信息密度，避免反复重述。"
    "续写时从前文提取相关知识并继续讲解，避免延续情节或原有文风。"
)
DEFAULT_WRITE = (
    "面向没有专业背景的成年人，第一次遇到术语时用一句话解释。"
    "按题材选择论据，例如用观察或实验解释自然现象，用史料和时代背景解释历史。"
    "每段围绕一个知识点，用自然口语和简短的过渡句串起内容。"
)
WRITE_FORMAT = (
    "不得捏造事实、数字或来源。区分已知事实与仍有争议的解释，略去无法确认的细节。"
    "原样复制原选题的 title、summary、category、"
    "subcategory，content 为纯朗读正文，tags 对象必须含主题、氛围、场景、叙述风格四个非空"
    "字符串数组和知识密度、情节强度、理解难度三个字符串，可扩展。"
    "主题数组首项为核心知识概念，其余最多三个关联概念。仅当核心与相近主题中的概念完全同义时，"
    "在 canonical_topic 字段填写该规范名，否则留空。不得合并上下位或仅相关的概念。"
    "另用 review 字符串记录一句关于讲解清晰度、知识密度或口语表达的改进建议，"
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


def strategy(rows, automatic, profile=None):
    profile = profile or Interests(rows)
    recent = [meta for meta, _ in profile.history[:12]]
    counts = Counter(m["category"] for m in recent)
    scores = profile.scores()
    autos = [r["explored"] for r in rows if r["explored"] is not None]
    sparse = not any(abs(r["feedback"]) == 4 for r in rows[:8])
    explore = automatic and (
        not rows
        or (len(autos) >= 3 and not any(autos[:3]))
        or random.random() < (0.75 if sparse else 0.25)
    )
    direction = "按用户指定主题"
    if automatic:
        pool = CATEGORIES
        if explore:
            least = min(counts[c] for c in pool)
            pool = [c for c in pool if counts[c] == least]
        direction = max(pool, key=lambda c: profile.sample("领域=" + c))
    top = sorted(scores, key=lambda k: (-abs(scores[k]), k))[:40]
    known = [
        name
        for name, category in profile.catalog.items()
        if not automatic or category == direction
    ][:40]
    return explore, {
        "方向": direction,
        "已有主题": known,
        "偏好分数": {k: scores[k] for k in top if scores[k]},
        "近期内容": [
            {k: item[k] for k in ("title", "category", "subcategory")}
            for item in recent
        ],
    }


def valid_pitch(item):
    return (
        isinstance(item, dict)
        and all(
            isinstance(item.get(k), str)
            and item[k].strip()
            and not BANNED.search(item[k])
            for k in FIELDS
        )
        and item["category"] in CATEGORIES
        and not any(BANNED.search(name) for name in topics(item))
    )


def cosine(a, b):
    if not a or not b or len(a) != len(b):
        return 0
    norm = math.hypot(*a) * math.hypot(*b)
    return sum(x * y for x, y in zip(a, b)) / norm if norm else 0


async def choose(cloud, d, context, rows, sequel, profile=None):
    profile = profile or Interests(rows)
    history = profile.history
    instructions = d.get("pitch_prompt") or DEFAULT_PITCH
    task = f"{instructions}\n{RULES}{PITCH_FORMAT}"
    for _ in range(2):
        result = await cloud.structured(d, task, context, 1200)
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
        ranked = []
        for item, vec in zip(items, vectors):
            similarity = max((cosine(vec, prior) for _, prior in history), default=0)
            if not sequel and (
                similarity >= 0.88
                or any(
                    item["title"].strip() == old["title"].strip()
                    or SequenceMatcher(None, item["summary"], old["summary"]).ratio()
                    >= 0.82
                    for old, _ in history
                )
            ):
                continue
            pitch = {k: item[k] for k in FIELDS}
            names = topics(item)
            if names:
                pitch.update(primary_topic=names[0], related_topics=names[1:])
            if sequel or context["方向"] not in CATEGORIES:
                return pitch, vec
            factors = list(labels(pitch))
            interest = sum(profile.sample(k) * w for k, w in factors)
            score = interest / sum(w for _, w in factors) - 0.2 * similarity
            ranked.append((score, pitch, vec))
        if ranked:
            _, pitch, vec = max(ranked, key=lambda result: result[0])
            return pitch, vec
        context["排除选题"] = [p["title"] for p in items]
    raise ValueError("暂无合适的新选题")


async def compose(cloud, d, row, rows, previous):
    instruction = row["topic"]
    sequel = bool(previous)
    automatic = row["explored"] is not None
    profile = Interests(rows)
    explore, context = strategy(rows, automatic, profile)
    context.update(共享记忆=d["memory"], 用户指令=instruction, 续写前文=previous)
    pitch, vector = await choose(cloud, d, context, rows, sequel, profile)
    neighbors = sorted(
        (
            (cosine(vector, prior), topics(meta))
            for meta, prior in profile.history
            if prior and vector
        ),
        reverse=True,
    )
    aliases = [
        names[0] for similarity, names in neighbors[:5] if similarity > 0 and names
    ]
    target = round(row["budget"] / 60000 * 180 * d["rate"])
    # 写作阶段不传原始个人记忆和语音指令。
    brief = {
        "选题": pitch,
        "相近主题": aliases,
        "目标字数": target,
        "续写前文": previous,
        "偏好分数": context["偏好分数"],
    }
    instructions = d.get("write_prompt") or DEFAULT_WRITE
    task = f"{instructions}\n{RULES}{WRITE_BRIEF}{WRITE_FORMAT}"
    draft = await cloud.structured(d, task, brief, 2 * target + 1200)
    text, tags = draft.get("content"), draft.get("tags")
    require(isinstance(text, str) and text.strip() and not BANNED.search(text))
    require(
        not text.lstrip().startswith(("{", "[", "```"))
        and not text.rstrip().endswith(("?", "？"))
    )
    require(
        draft.get("title") == pitch["title"] and valid_pitch(draft), "文稿与选题不符"
    )
    require(isinstance(tags, dict))
    for key in LEVELS:
        value = tags.get(key)
        if not isinstance(value, str) or not value.strip():
            tags[key] = "未评估"
    require(not BANNED.search(json.dumps(tags, ensure_ascii=False)))
    for key in LIST_TAGS:
        values = tags.get(key)
        require(
            isinstance(values, list)
            and values
            and all(isinstance(v, str) and v.strip() for v in values)
        )
    names = topics(pitch) or topics({"tags": tags})
    require(names)
    proposed = canonical(draft.get("canonical_topic"))
    if proposed in aliases and not BANNED.search(proposed):
        names = list(dict.fromkeys([proposed, *names[1:]]))
    pitch.update(primary_topic=names[0], related_topics=names[1:])
    tags["主题"] = names
    review = draft.get("review")
    return (
        dict(**pitch, tags=tags),
        vector,
        int(explore) if automatic else None,
        (review[:300] if isinstance(review, str) else None),
        text.strip(),
    )
