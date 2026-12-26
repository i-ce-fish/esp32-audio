"""从单台设备的故事记录重建主题库与兴趣证据。"""

import json
import random
import unicodedata
from collections import Counter

from .storage import now

ALIASES = {
    "宇宙黑洞": "黑洞",
    "潮汐现象": "潮汐",
    "月球引力作用": "月球引力",
    "地球的自转": "地球自转",
}
REPLAY, SIMILAR = 2, 3
EVIDENCE = {-4: -1, 4: 1, -1: -0.2, 1: 0.1, REPLAY: 0.3, SIMILAR: 0.5}
DAY = 86400000


def canonical(value):
    if not isinstance(value, str):
        return ""
    name = " ".join(unicodedata.normalize("NFKC", value).split()).casefold()
    return ALIASES.get(name, name)


def topics(meta):
    tags = meta.get("tags")
    tags = tags.get("主题", []) if isinstance(tags, dict) else []
    names = [meta.get("primary_topic")]
    for values in (meta.get("related_topics"), tags):
        names.extend(values if isinstance(values, list) else [values])
    return list(dict.fromkeys(n for v in names if (n := canonical(v))))[:4]


def labels(meta):
    category = canonical(meta["category"])
    branch = canonical(meta["subcategory"])
    if category and category != "虚构故事":
        yield "领域=" + category, 0.25
        if branch:
            yield f"分支={category}/{branch}", 0.5
    for i, topic in enumerate(topics(meta)):
        yield "主题=" + topic, 0.15 if i else 1.0


class Interests:
    def __init__(self, rows):
        timestamp = now()
        self.catalog = {}
        self.history = []
        self.positive, self.negative = Counter(), Counter()
        weak = [Counter(), Counter()]
        limits = Counter()
        for row in rows:
            meta = json.loads(row["metadata"])
            self.history.append((meta, json.loads(row.get("vector") or "null")))
            names = topics(meta)
            if names:
                self.catalog.setdefault(names[0], meta["category"])
            code = row["feedback"]
            if code not in EVIDENCE:
                continue
            strong = abs(code) == 4
            age = max(
                0,
                timestamp - (row.get("feedback_at") or row.get("created") or timestamp),
            )
            decay = 0.5 ** (age / DAY / (90 if strong else 30))
            target = self.negative if code < 0 else self.positive
            if not strong:
                target = weak[code < 0]
            for key, weight in labels(meta):
                limits[key] = max(limits[key], weight / 2)
                target[key] += abs(EVIDENCE[code]) * weight * decay

        # 正负弱证据共用额度，按比例缩放，防止长期播放造成过高置信度。
        for key in weak[0].keys() | weak[1].keys():
            cap = limits[key]
            scale = cap / max(cap, weak[0][key] + weak[1][key])
            self.positive[key] += weak[0][key] * scale
            self.negative[key] += weak[1][key] * scale
        self.samples = {}

    def scores(self):
        keys = self.positive.keys() | self.negative.keys()
        return {k: round(self.positive[k] - self.negative[k], 4) for k in keys}

    def sample(self, key):
        if key not in self.samples:
            self.samples[key] = random.betavariate(
                1 + self.positive[key], 1 + self.negative[key]
            )
        return self.samples[key]
