# AI 智能填充与班级助手：用户自带 API Key，服务端加密保存并代理模型请求
from __future__ import annotations

import base64
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from nacl.secret import SecretBox
from nacl.utils import random as nacl_random

from .config import config

NL = chr(10)
try:
    CN_TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    CN_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")

# 只允许列表内的 OpenAI 兼容服务，避免用户传入任意 URL 造成 SSRF
PROVIDERS = {
    "deepseek": {
        "base": "https://api.deepseek.com/v1",
        "models": {"deepseek-chat", "deepseek-reasoner"},
    },
    "qwen": {
        "base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "models": {"qwen-plus", "qwen-turbo", "qwen-max"},
    },
    "moonshot": {
        "base": "https://api.moonshot.cn/v1",
        "models": {"moonshot-v1-8k", "moonshot-v1-32k"},
    },
    "zhipu": {
        "base": "https://open.bigmodel.cn/api/paas/v4",
        "models": {"glm-4-flash", "glm-4-plus"},
    },
    "openai": {
        "base": "https://api.openai.com/v1",
        "models": {"gpt-4o-mini", "gpt-4o", "gpt-4.1-mini"},
    },
    "siliconflow": {
        "base": "https://api.siliconflow.cn/v1",
        "models": {"Qwen/Qwen2.5-7B-Instruct"},
    },
}

MODEL_LABELS = {
    "deepseek-chat": "DeepSeek Chat",
    "deepseek-reasoner": "DeepSeek Reasoner",
    "qwen-plus": "通义千问 Plus",
    "qwen-turbo": "通义千问 Turbo",
    "qwen-max": "通义千问 Max",
    "moonshot-v1-8k": "Kimi 8K",
    "moonshot-v1-32k": "Kimi 32K",
    "glm-4-flash": "GLM-4-Flash",
    "glm-4-plus": "GLM-4-Plus",
    "gpt-4o-mini": "GPT-4o mini",
    "gpt-4o": "GPT-4o",
    "gpt-4.1-mini": "GPT-4.1 mini",
    "Qwen/Qwen2.5-7B-Instruct": "SiliconFlow Qwen2.5 7B",
}


def now_label() -> str:
    return datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M（北京时间）")


def public_models() -> list[dict]:
    rows = []
    for provider, item in PROVIDERS.items():
        for model in sorted(item["models"]):
            rows.append(
                {
                    "provider": provider,
                    "model": model,
                    "name": MODEL_LABELS.get(model, model),
                }
            )
    return rows


def validate_model(provider: Any, model: Any) -> tuple[str, str]:
    p = str(provider or "").strip()
    m = str(model or "").strip()
    item = PROVIDERS.get(p)
    if not item or m not in item["models"]:
        raise ValueError("不支持的模型")
    return p, m


def _secret_key() -> bytes:
    secret = config.ai_key_secret or config.web_panel_secret
    if not secret:
        raise RuntimeError("未配置 AI_KEY_SECRET 或 WEB_PANEL_SECRET")
    return hashlib.sha256(("huiyingzhai-ai:" + secret).encode("utf-8")).digest()


def encrypt_key(plain: str) -> str:
    key = _secret_key()
    box = SecretBox(key)
    nonce = nacl_random(SecretBox.NONCE_SIZE)
    encrypted = box.encrypt(plain.encode("utf-8"), nonce)
    return base64.b64encode(bytes(encrypted)).decode("ascii")


def decrypt_key(token: str) -> str:
    key = _secret_key()
    raw = base64.b64decode(str(token or "").encode("ascii"))
    return SecretBox(key).decrypt(raw).decode("utf-8")


def key_hint(plain: str) -> str:
    text = str(plain or "")
    return ("****" + text[-4:]) if len(text) > 4 else "****"


def _extract_json(content: str) -> dict:
    text = str(content or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("模型没有返回 JSON")
    data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("模型返回格式不正确")
    return data


def _normalize_type(value: Any) -> str:
    text = str(value or "").strip().lower()
    mapping = {
        "homework": "homework",
        "作业": "homework",
        "activity": "activity",
        "活动": "activity",
        "volunteer": "volunteer",
        "志愿活动": "volunteer",
        "志愿": "volunteer",
        "notice": "notice",
        "通知": "notice",
        "subject": "subject",
        "学科任务": "subject",
        "学科作业": "subject",
        "subject_multi": "subject_multi",
        "多学科": "subject_multi",
        "多学科作业": "subject_multi",
    }
    return mapping.get(text, "")


async def _chat_completion(
    provider: str,
    model: str,
    api_key: str,
    messages: list[dict],
    *,
    max_tokens: int = 800,
    temperature: float = 0.1,
) -> str:
    p, m = validate_model(provider, model)
    base = PROVIDERS[p]["base"].rstrip("/")
    payload = {
        "model": m,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    headers = {"Authorization": "Bearer " + api_key}
    try:
        async with httpx.AsyncClient(timeout=45) as client:
            resp = await client.post(base + "/chat/completions", json=payload, headers=headers)
    except Exception as exc:
        raise RuntimeError("无法连接模型服务：%s" % exc) from exc

    if resp.status_code in (401, 403):
        raise RuntimeError("API Key 无效或没有该模型权限")
    if resp.status_code >= 300:
        detail = resp.text[:200]
        raise RuntimeError("模型服务返回 HTTP %s：%s" % (resp.status_code, detail))
    try:
        body = resp.json()
        return str(body["choices"][0]["message"]["content"])
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("模型返回格式异常") from exc


async def fill_fields(
    provider: str, model: str, api_key: str, text: str, subject_names=None
) -> dict:
    subject_hint = ""
    if isinstance(subject_names, list):
        names = [str(name).strip() for name in subject_names if str(name).strip()]
        if names:
            subject_hint = "当前账号可发布的科目：" + "、".join(names[:20]) + "。subject 必须优先从这些科目中选择；"
    system = " ".join(
        [
            "你是班级发布助手。请从用户提供的文字中提取发布信息，只输出一个 JSON 对象，",
            "不要输出 Markdown、代码块或解释。当前时间：" + now_label() + "。",
            "遇到今天、明天、周五、下周等相对时间，必须换算成绝对时间。字段：",
            "type: homework（班级作业）/ activity（活动）/ volunteer（志愿活动）/ notice（通知）/ subject（单科学科作业）/ subject_multi（多学科作业）之一；",
            "判断优先级：原文明确是通知、活动或志愿活动时按对应类型；否则只要出现科目名称或简称（如高数、数学、英语、物理、心理、思政、体育、职业生涯等）且内容是作业，就必须用 subject 或 subject_multi。",
            "只有完全没有科目信息的作业才用 homework；不要因为出现“作业”二字就判定为 homework。",
            subject_hint,
            "单科学科作业 type=subject，并填写 subject 为完整科目名称；多个学科 type=subject_multi，并输出 items。",
            "title: 标题；content: 完整正文或说明；",
            "deadline: 截止时间；time: 活动或志愿开始时间；end: 结束时间；",
            "时间格式统一为 YYYY-MM-DD HH:mm，不要带时区或秒；",
            "place: 地点；subject: 学科名称（如 高等数学、大学英语）；",
            "organizer: 组织单位；quota: 招募人数；contact: 联系方式；signupUrl: 报名链接。",
            "没有信息的字段用空字符串。",
            "尽量保留原文中的 emoji、表情符号、换行、列表和语气，不要主动删除或用文字替代 emoji。",
            "content 尽量保留原文完整内容，不要概括、不要省略；按语义分成短段落，方便阅读。",
            "title 也保留原文中的 emoji 和关键词。",
            "如果原文同时包含多个学科（例如数学、英语各自有内容），type 填 subject_multi，",
            "并输出 items 数组，每个学科一项：{subject, title, content, deadline}，",
            "每个学科的 content 只保留该学科原文内容并保留 emoji；不要合并成一个学科。",
        ]
    )
    content = await _chat_completion(
        provider,
        model,
        api_key,
        [
            {"role": "system", "content": system},
            {"role": "user", "content": str(text or "")[:6000]},
        ],
        max_tokens=800,
        temperature=0.1,
    )
    data = _extract_json(content)
    raw_type = _normalize_type(data.get("type"))
    if raw_type == "homework" and str(data.get("subject") or "").strip():
        raw_type = "subject"
    items = data.get("items")
    if raw_type == "subject_multi" or isinstance(items, list):
        cleaned = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            subject = str(item.get("subject") or "").strip()
            if not subject:
                continue
            cleaned.append(
                {
                    "subject": subject,
                    "title": str(item.get("title") or "").strip(),
                    "content": str(item.get("content") or "").strip(),
                    "deadline": str(item.get("deadline") or "").strip(),
                }
            )
        if cleaned:
            return {"type": "subject_multi", "items": cleaned}
    result = {
        "type": raw_type,
        "title": str(data.get("title") or "").strip(),
        "content": str(data.get("content") or "").strip(),
        "deadline": str(data.get("deadline") or "").strip(),
        "time": str(data.get("time") or "").strip(),
        "end": str(data.get("end") or "").strip(),
        "place": str(data.get("place") or "").strip(),
        "subject": str(data.get("subject") or "").strip(),
        "organizer": str(data.get("organizer") or "").strip(),
        "quota": str(data.get("quota") or "").strip(),
        "contact": str(data.get("contact") or "").strip(),
        "signupUrl": str(data.get("signupUrl") or "").strip(),
    }
    if not result["type"]:
        raise RuntimeError("模型没有识别出发布类型")
    return result


async def summarize(
    provider: str,
    model: str,
    api_key: str,
    kind: str,
    context: str,
    question: str = "",
) -> str:
    labels = {
        "homework": "最近需要完成的作业",
        "activity": "最近的活动",
        "volunteer": "最近的志愿活动",
        "overview": "最近的作业、活动和志愿活动",
        "custom": "用户问题",
    }
    system = " ".join(
        [
            "你是汇英斋班级助手，说话像班里负责提醒的同学：自然、友好、直接，不说套话。",
            "只能依据提供的数据回答，不要编造；没有数据就直说。",
            "先用一句话给结论（例如这周有多少项、最紧的是什么），再列具体事项。",
            "作业要写清科目/标题、内容要点、截止时间和未完成/已完成状态；学科作业按科目归类，不要只报标题。",
            "时间从近到远排列，明确标出已过期或即将截止的事项；保留标题和说明中有意义的 emoji。",
            "用短段落或「- 」项目列表，每项一行；不要输出 Markdown 代码块。当前时间：" + now_label() + "。",
        ]
    )
    user = (
        "任务：" + labels.get(kind, "近期事项总结") + NL
        + "数据：" + NL + str(context or "")[:6000] + NL
    )
    if question:
        user += NL + "用户问题：" + str(question)[:500]
    return await _chat_completion(
        provider,
        model,
        api_key,
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        max_tokens=700,
        temperature=0.2,
    )
