"""Generate natural, unscripted customer reviews and realistic full names via LLM."""
import json
import os
import random
import re
import time
from urllib.parse import urlsplit

import requests


class FeedbackGenerationError(RuntimeError):
    """The API failed or could not produce a valid draft."""


_REQUIRED_FIELDS = {"reviewer_name", "rating", "review_title", "review_body"}


_RECENT_NAMES = []


def _pick_length_rule():
    """纯短评分布：彻底取消长评，全部采用真实手机端随手留评的极简字数。"""
    roll = random.random()
    if roll < 0.20:
        # 20% 概率：懒人复制粘贴型（标题和正文完全一致，1~2个词）
        return (
            "EFFORT & LENGTH (20% lazy copy-paste shopper): "
            "The buyer is in a rush and puts the exact same short text in both review_title and review_body. "
            "Pick one simple, casual 1-to-2-word phrase in the product's language (such as 'Good', 'Nice', "
            "'Great', 'Love it', 'Tökéletes', 'Nagyon jó', 'Szuper', or 'OK') and set review_title and review_body "
            "to that IDENTICAL string."
        )
    elif roll < 0.85:
        # 65% 概率：极简随手短句（标题 1~2 个词，正文严格 3~8 个词）
        return (
            "EFFORT & LENGTH (65% ultra-short offhand note): "
            "The buyer is typing quickly on their phone. Write a 1-to-2-word casual title "
            "and strictly ONE ultra-short sentence for the body (3 to 8 words maximum, e.g. 'Fits true to size, very happy.' "
            "or 'Great quality and fast shipping.'). Do NOT write more than 8 words."
        )
    else:
        # 15% 概率：稍完整一点的普通短评（标题 1~3 个词，正文 8~14 个词）
        return (
            "EFFORT & LENGTH (15% brief everyday comment): "
            "Write a short, natural title (1 to 3 words) and a brief, casual comment (8 to 14 words total) "
            "about fit, material, or comfort. Keep it concise and unpolished."
        )


def _pick_name_rule():
    """按真实邮件留评比例控制姓名形态：85% 完整全名，15% 单个名字，禁用首字母缩写。"""
    if random.random() < 0.85:
        return (
            "Generate an ordinary, realistic customer FULL NAME (given name + family name, "
            "matching the language and cultural region of the product). "
            "Do NOT abbreviate the surname to an initial (no 'John D.' format)."
        )
    else:
        return (
            "Generate an ordinary, realistic customer FIRST NAME only (single given name, "
            "matching the language and cultural region of the product)."
        )


def _validate_draft(content):
    try:
        draft = json.loads(content)
    except (ValueError, TypeError) as exc:
        raise FeedbackGenerationError("模型返回的内容不是有效 JSON") from exc
    if not isinstance(draft, dict) or set(draft) != _REQUIRED_FIELDS:
        raise FeedbackGenerationError("模型返回的字段不符合要求")
    if type(draft["rating"]) is not int or draft["rating"] not in (4, 5):
        raise FeedbackGenerationError("rating 必须是整数 4 或 5")
    for key in ("reviewer_name", "review_title", "review_body"):
        if not isinstance(draft[key], str) or not draft[key].strip():
            raise FeedbackGenerationError(f"{key} 必须是非空字符串")

    name = draft["reviewer_name"].strip()
    # 如果模型仍输出占位符或带点号的缩写姓氏，触发自动重试让模型重新生成真实全名
    if name.lower() in ("sample reviewer", "customer", "user", "anonymous", "buyer"):
        raise FeedbackGenerationError("模型输出了占位名字，触发重新生成")
    if re.search(r"\b[A-Za-z]\.$", name):
        raise FeedbackGenerationError("模型输出了缩写姓氏，触发重新生成全名")

    return draft


def generate_feedback(product_title, description, features, *, api_key=None,
                      base_url=None, model=None, max_attempts=3, timeout=30, session=None):
    """Return an unscripted, natural customer review draft."""
    if not isinstance(product_title, str) or not product_title.strip():
        raise ValueError("product_title 必须是非空字符串")
    if not isinstance(description, str):
        raise ValueError("description 必须是字符串")
    if not isinstance(features, list) or not all(isinstance(x, str) and x.strip() for x in features):
        raise ValueError("features 必须是字符串列表")
    if type(max_attempts) is not int or max_attempts < 1:
        raise ValueError("max_attempts 必须是正整数")

    key = api_key or os.getenv("LLM_API_KEY")
    endpoint = (base_url or os.getenv("LLM_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    model = model or os.getenv("LLM_MODEL")
    if not key or not model:
        raise ValueError("需要提供 LLM_API_KEY 和 LLM_MODEL")

    parsed = urlsplit(endpoint)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("LLM_BASE_URL 必须是没有凭据、查询参数或片段的 HTTPS 地址")

    length_rule = _pick_length_rule()
    name_rule = _pick_name_rule()
    target_rating = 5 if random.random() < 0.88 else 4

    avoid_clause = ""
    if _RECENT_NAMES:
        recent_str = ", ".join(_RECENT_NAMES[-25:])
        avoid_clause = f"Do NOT use any of these names or surnames used recently: {recent_str}. Pick a completely different surname and given name. "

    system_prompt = (
        "You are a real local shopper leaving a product review from an email follow-up link after receiving your order. "
        "Detect the language of the provided product information and write everything (reviewer_name, review_title, review_body) "
        "in that exact same language using authentic, idiomatic native phrasing—never awkward word-for-word translation or typos. "
        "Do NOT use line breaks (\\n) inside review_body; keep it as a single continuous line of text. "
        f"NAME REQUIREMENT: {name_rule} {avoid_clause}"
        f"RATING: Set rating to the integer {target_rating}. "
        f"{length_rule} "
        "Return ONLY a valid JSON object with exact keys: reviewer_name, rating, review_title, review_body."
    )

    payload = {
        "model": model,
        "temperature": 1.0,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps({"product_title": product_title, "description": description}, ensure_ascii=False)},
        ],
        "response_format": {"type": "json_object"},
    }

    http = session or requests
    last_error = None
    for attempt in range(max_attempts):
        try:
            response = http.post(
                endpoint + "/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json=payload,
                timeout=timeout,
                allow_redirects=False,
            )
            if response.status_code in (408, 429) or 500 <= response.status_code < 600:
                raise FeedbackGenerationError(f"LLM 接口暂时不可用 (HTTP {response.status_code})")
            if not 200 <= response.status_code < 300:
                raise ValueError(f"LLM 接口请求失败 (HTTP {response.status_code})")
            try:
                content = response.json()["choices"][0]["message"]["content"]
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                raise FeedbackGenerationError("LLM 接口返回结构无效") from exc
            draft = _validate_draft(content)
            _RECENT_NAMES.append(draft["reviewer_name"])
            return draft
        except (requests.Timeout, requests.ConnectionError, FeedbackGenerationError) as exc:
            last_error = exc
            if attempt + 1 < max_attempts:
                time.sleep(min(2 ** attempt, 8))
    raise FeedbackGenerationError(f"生成草稿失败，已尝试 {max_attempts} 次: {last_error}") from last_error