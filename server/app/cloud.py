import asyncio
import json
import os
import re
import uuid

import httpx
import websockets

from .storage import require

ASR_URL = "wss://dashscope.aliyuncs.com/api-ws/v1/inference/"
MODEL_URL = "https://wb.api.binyu.org/v1/chat/completions"
# 与 esp32-photo 共用的百炼业务空间端点和合成模型
TTS_URL = "wss://ws-ynkv7skybgeptimk.cn-beijing.maas.aliyuncs.com/api-ws/v1/inference"
TTS_MODEL = "cosyvoice-v3.5-flash"


class Cloud:
    def __init__(self):
        self.key = os.getenv("DASHSCOPE_API_KEY")
        self.enabled = bool(self.key)
        self.model_key = os.getenv("MODEL_KEY")
        self.model_url = os.getenv("MODEL_URL") or MODEL_URL
        self.volume = int(os.getenv("TTS_VOLUME") or 100)

    @property
    def chat_ready(self):
        return bool(self.model_key)

    def headers(self, key=None):
        require(key or self.key, "AI 未配置")
        return {"Authorization": "Bearer " + (key or self.key)}

    async def duplex(self, url, task, model, params, source):
        tid = uuid.uuid4().hex
        async with (
            asyncio.timeout(65),
            websockets.connect(
                url,
                additional_headers=self.headers(),
                close_timeout=1,
            ) as ws,
        ):

            async def send(action, **payload):
                await ws.send(
                    json.dumps(
                        dict(
                            header=dict(action=action, task_id=tid, streaming="duplex"),
                            payload=payload,
                        )
                    )
                )

            await send(
                "run-task",
                task_group="audio",
                task=task,
                function="SpeechSynthesizer" if task == "tts" else "recognition",
                model=model,
                parameters=params,
                input={},
            )

            async def upload():
                if task == "tts":
                    await send("continue-task", input={"text": source})
                else:
                    async for frame in source:
                        await ws.send(frame)
                await send("finish-task", input={})

            async with asyncio.TaskGroup() as group:
                async for msg in ws:
                    if isinstance(msg, bytes):
                        yield msg
                        continue
                    data = json.loads(msg)
                    evt = data["header"]["event"]
                    if evt == "task-started":
                        group.create_task(upload())
                    elif evt == "task-finished":
                        return
                    elif evt == "task-failed":
                        raise RuntimeError("语音服务失败")
                    elif evt == "result-generated" and task == "asr":
                        item = data["payload"]["output"]["sentence"]
                        if item.get("sentence_end") and item.get("text"):
                            yield item["text"]
                raise RuntimeError("语音连接中断")

    async def recognize(self, source):
        text = "".join(
            [
                p
                async for p in self.duplex(
                    ASR_URL,
                    "asr",
                    os.getenv("ASR_MODEL", "paraformer-realtime-v2"),
                    dict(format="pcm", sample_rate=16000),
                    source,
                )
            ]
        )
        require(text.strip())
        return text

    async def speak(self, d, text):
        require(d["voice"], "未配置音色")
        params = dict(
            text_type="PlainText",
            voice=d["voice"],
            format="pcm",
            sample_rate=16000,
            rate=d["rate"],
            volume=self.volume,
        )
        buf = bytearray()
        total = 0
        async for chunk in self.duplex(TTS_URL, "tts", TTS_MODEL, params, text):
            total += len(chunk)
            require(total <= 6400000)
            buf.extend(chunk)
            while len(buf) >= 16000:
                yield bytes(buf[:16000])
                del buf[:16000]
        require(total and not total % 2)
        if buf:
            yield bytes(buf)

    async def chat(self, d, text, history, story=None):
        task = "自然简短回答，不超过150字。"
        if story:
            prev, left = story
            task = (
                "睡前陪伴，直接开讲，首次自主选题，生活、自然、浅显科普、虚构故事均可。当次指令和最新明确反馈优先，舒缓易懂，不提问不设选择，不重复开头。约100字。"
                + ("本段收尾。" if left < 40000 else "后面还会续讲。")
                + "此前正文："
                + prev
            )
        messages = [
            dict(
                role="system",
                content=d["persona"]
                + "。"
                + task
                + "只输出朗读文字。没有设备配置权限。个人记忆："
                + d["memory"],
            )
        ]
        for r in history:
            messages.extend(
                [
                    dict(role="user", content=r["question"]),
                    dict(role="assistant", content=r["answer"]),
                ]
            )
        messages.append(dict(role="user", content=text))
        body = dict(
            model=d["model"],
            messages=messages,
            max_tokens=500,
            stream=True,
        )
        if d["model"] == "deepseek-v4.1-flash":
            body["thinking"] = {"type": "disabled"}
        buf = ""
        seen = False
        async with (
            httpx.AsyncClient(timeout=45) as client,
            client.stream(
                "POST",
                self.model_url,
                headers=self.headers(self.model_key),
                json=body,
            ) as r,
        ):
            r.raise_for_status()
            async for line in r.aiter_lines():
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                for item in json.loads(payload).get("choices", []):
                    buf += item["delta"].get("content") or ""
                if re.search("[。？！!?；]", buf):
                    yield buf
                    buf = ""
                    seen = True
        if buf.strip():
            yield buf
        elif not seen:
            raise ValueError("无内容")
