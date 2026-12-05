"""AI coach: provider-agnostic LLM call over the aggregate context, stored in ai_reports.

Configuration (owner-only file, never in Dropbox or Git), e.g.
  ~/Library/Application Support/PersonalHealthHub/hub/secrets/ai-coach.json  (mode 0600)
  {
    "consent_send_aggregates": false,          # must be set to true by the user
    "base_url": "https://api.openai.com/v1",   # any OpenAI-compatible endpoint:
                                               #   Gemini  https://generativelanguage.googleapis.com/v1beta/openai
                                               #   xAI     https://api.x.ai/v1
                                               #   DeepSeek https://api.deepseek.com/v1
                                               #   OpenRouter https://openrouter.ai/api/v1
    "model": "<model id>",
    "api_key": "<key>",
    "language": "zh-CN"
  }
No call is made unless the file exists, is 0600 and owned by this user, has an api_key,
a model, an https base_url, and consent_send_aggregates is true.
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .context import CONTEXT_VERSION, build_context, context_digest
from .fallback import ModelFallback
from .training import advice_line

PROMPT_VERSION = "coach-prompt-v2"

SYSTEM_PROMPT = """你只为晨间训练报告选择事实显示顺序。只返回 load 或 recovery，不要输出其他文本。
只看聚合数据；未知不等于正常。training_advice_inputs.advice 是唯一可用的训练安排。
候选规则 custom_unvalidated。不可绕过刹车、自行加量或给出医学判断。"""


def report_messages(context: dict[str, Any]) -> list[dict[str, str]]:
    return [{"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "以下是聚合训练与恢复数据（JSON）：\n" +
             json.dumps(context, ensure_ascii=False, sort_keys=True, allow_nan=False)}]


def report_evidence(context: dict[str, Any]) -> dict[str, Any]:
    training = next(b for b in context["blocks"] if b["name"] == "training_advice_inputs")
    return {"context_version": CONTEXT_VERSION, "prompt_version": PROMPT_VERSION,
            "context_sha256": context_digest(context), "advice_version": training["algorithm"],
            "evidence_level": training["evidence_level"], "advice_status": training["advice"]["status"],
            "blocks": [b["name"] for b in context["blocks"]]}


def render_report(context: dict[str, Any], provider_choice: Any) -> str:
    """The provider can reorder facts, but no provider prose enters reports or the outbox."""
    blocks = {b["name"]: b for b in context["blocks"]}
    training = blocks["training_advice_inputs"]
    load = (blocks.get("training_load") or {}).get("latest")
    load_line = (f"负荷（{load['date']}）：CTL {load['ctl']}、ATL {load['atl']}、TSB {load['tsb']}。"
                 if load else "暂无负荷趋势。")
    latest_scores = {}
    for score in training["data"]["scores_v2"]:
        latest_scores[score["score"]] = score
    parts = []
    for key, label in (("recovery", "恢复"), ("sleep", "睡眠"), ("load", "负荷")):
        score = latest_scores.get(key)
        if score and score["value"] is not None:
            parts.append(f"{label} {score['value']:g}（{score['date']}）")
    scores_line = "自定义 v2 分数：" + ("、".join(parts) if parts else "暂无可用分数") + "。"
    focus = provider_choice.strip() if isinstance(provider_choice, str) else ""
    facts = (scores_line, load_line) if focus == "recovery" else (load_line, scores_line)
    return "\n".join((f"晨间训练简报 {context['as_of']}", *facts, advice_line(training["advice"])))


class CoachNotConfigured(Exception):
    pass


def load_config(path: Path) -> dict[str, Any]:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        raise CoachNotConfigured("config_missing") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise CoachNotConfigured("config_unsafe_permissions")
        raw = os.read(fd, 65536)
    finally:
        os.close(fd)
    try:
        config = json.loads(raw)
    except ValueError:
        raise CoachNotConfigured("config_invalid_json") from None
    if not isinstance(config, dict):
        raise CoachNotConfigured("config_invalid_json")
    if config.get("consent_send_aggregates") is not True:
        raise CoachNotConfigured("consent_not_given")
    if not config.get("api_key") or not config.get("model"):
        raise CoachNotConfigured("config_incomplete")
    if urlparse(str(config.get("base_url", ""))).scheme != "https":
        raise CoachNotConfigured("base_url_must_be_https")
    return config


def config_status(path: Path) -> dict[str, Any]:
    """Value-free view of the configuration (never returns the key)."""
    try:
        config = load_config(path)
    except CoachNotConfigured as exc:
        return {"configured": False, "reason": str(exc)}
    return {"configured": True, "provider_host": urlparse(config["base_url"]).hostname, "model": config["model"]}


def openai_compatible_chat(config: dict[str, Any], messages: list[dict[str, str]], timeout: float = 90.0) -> dict[str, Any]:
    url = config["base_url"].rstrip("/") + "/chat/completions"
    body = json.dumps({"model": config["model"], "messages": messages, "temperature": 0.3}).encode()
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {config['api_key']}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read(2_000_000))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"provider_http_{exc.code}") from None
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise RuntimeError(f"provider_unreachable:{type(exc).__name__}") from None
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise RuntimeError("provider_bad_response") from None
    return {"content": str(content), "model": data.get("model") or config["model"]}


def generate_report(connection: sqlite3.Connection, config_path: Path, *,
                    chat: Callable[[dict[str, Any], list[dict[str, str]]], dict[str, Any]] = openai_compatible_chat) -> dict[str, Any]:
    config = load_config(config_path)
    context = build_context(connection)
    reply = ModelFallback(chat, config)(config, report_messages(context))
    content = render_report(context, reply.get("content"))
    evidence = {**report_evidence(context), "provider_host": urlparse(config["base_url"]).hostname}
    stale = [b["name"] for b in context["blocks"] if b.get("stale")]
    uncertainty = "stale_inputs:" + ",".join(stale) if stale else "custom_unvalidated"
    now = datetime.now(timezone.utc).isoformat()
    with connection:
        cursor = connection.execute(
            "INSERT INTO ai_reports(report_type, report_date, data_cutoff, evidence_json, model_name, uncertainty, content)"
            " VALUES (?,?,?,?,?,?,?)",
            ("coach_daily", context["as_of"], now, json.dumps(evidence, sort_keys=True), reply["model"], uncertainty, content))
    return {"id": cursor.lastrowid, "report_date": context["as_of"], "model": reply["model"],
            "uncertainty": uncertainty, "content": content, "evidence": evidence}
