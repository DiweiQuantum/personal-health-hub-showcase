"""Tool-using AI coach (L3). Guardrails:

- Only whitelisted tools (tools.TOOLS); unknown tools and invalid arguments come back to the
  model as errors and still count against the budget.
- At most MAX_TOOL_CALLS tool calls and MAX_WRITES writes per run, MAX_ROUNDS model calls.
  When the budget is spent the model is asked to answer without tools.
- Each tool result is capped at MAX_RESULT_BYTES.
- Every call is audited (ai_tool_audit): tool, arguments, ok/error, result size and sha256.
- The same consent and configuration gate as the single-shot coach (coach.service.load_config).
- Only aggregates leave the hub; the user's question is sent as written.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from ..checkin import today_hkt
from ..coach.context import build_context
from ..coach.fallback import ModelFallback
from ..coach.service import PROMPT_VERSION, load_config, render_report, report_evidence, report_messages
from .store import ensure_tables
from .tools import TOOLS, ToolContext, ToolError, validate

AGENT_PROMPT_VERSION = "coach-agent-v2"
MAX_TOOL_CALLS = 6
MAX_WRITES = 3
MAX_ROUNDS = 8
MAX_RESULT_BYTES = 12_000
HISTORY_MESSAGES = 12          # earlier user/assistant turns of the thread sent as context (text only, no tool results)
HISTORY_CHARS = 16_000

# Chinese labels for the "正在查看…" line in the chat UI (tool names stay internal)
TOOL_LABELS = {
    "get_overview": "训练负荷和整体状态", "get_daily_health": "每日健康数据", "get_sessions": "训练记录",
    "get_periods": "周/月汇总", "get_baseline": "个人基线", "get_power_records": "功率纪录和 FTP 估算",
    "get_glucose_patterns": "血糖模式", "get_scores": "恢复、睡眠和负荷分数", "get_annotations": "事件记录", "get_profile": "个人档案",
    "get_insights": "已记录的规律", "add_annotation": "记录事件", "set_profile": "更新个人档案",
    "add_insight": "记录规律",
}

SYSTEM_PROMPT = """你是一名耐力运动（以公路骑行为主）的训练顾问，在和用户进行多轮对话。你通过工具读取用户健康中枢里的聚合数据。
工具规则：
- 需要数据时先调用 get_overview，需要细节再调用其他读取工具。追问时如果前面对话里已有的数据足够，可以直接回答，不必重复调用。每次回答最多 6 次工具调用，用尽后必须直接回答。
- 只依据工具返回的数据说话，引用具体日期和数值；数据缺失或过期要直接说明，不要猜。
- 写入工具只用于长期知识：
  · add_annotation：用户在问题里明确说出的事件（生病、受伤、出差、比赛等），evidence 写用户的原话。不要把你推测的诊断写进去。
  · set_profile：用户明确说出的目标、比赛、可训练时间、限制或偏好。
  · add_insight：至少 4 周数据支持的稳定规律，evidence 写清楚数字、日期和用到的工具。一次性的观察不要写。
  · 不确定就不要写。每次最多写 3 条。
回答规则：
- 负荷是基于心率的 TRIMP，不能和功率 TSS 或其他平台的数值比较；基线位置 above/within/below 只表示相对个人近期范围，不代表好坏。
- 恢复/睡眠/负荷分数（get_scores）是本系统自定义算法，未经验证，不等于 Garmin 身体电量或训练准备度；版本以每项的 algorithm_version 为准，引用时说清是哪几项拉高或拉低了分数（看 components）；HRV 变异系数仅展示、不计权。
- 血糖只描述分布（TIR 等），不做任何医学判断；不给医学诊断或治疗建议，出现可能的健康问题时建议咨询医生。
- 用简体中文，像自然对话一样直接回答，不要套话和客套开头。长度随问题调整：简单问题几句话；需要分析时用 Markdown 小标题、列表或表格，一般不超过 600 字。
- 问题含糊、缺少关键信息（比如目标、可训练时间）时，先给出基于现有数据的最好回答，再在结尾问一个具体的问题。
- 承接上文：用户说“那”“这个”“刚才”等指代时，按前面的对话理解。"""

DAILY_QUESTION = "选择晨间简报事实的显示顺序。"

Chat = Callable[[dict[str, Any], list[dict[str, Any]], list[dict] | None], dict[str, Any]]


class Cancelled(Exception):
    """The client went away (chat stream closed); the run is recorded as cancelled."""


def _stream_reply(response, on_delta: Callable[[str], None], cancelled: Callable[[], bool] | None,
                  fallback_model: str) -> dict[str, Any]:
    """Parse an OpenAI-compatible SSE stream: content deltas go to on_delta, tool-call deltas are assembled."""
    content: list[str] = []
    calls: dict[int, dict[str, Any]] = {}
    model, usage, total = fallback_model, {}, 0
    for raw in response:
        if cancelled and cancelled():
            raise Cancelled()
        total += len(raw)
        if total > 8_000_000:
            raise RuntimeError("provider_response_too_large")
        line = raw.decode("utf-8", errors="replace").strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
        except ValueError:
            continue
        model = chunk.get("model") or model
        if chunk.get("usage"):
            usage = chunk["usage"]
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            if delta.get("content"):
                content.append(delta["content"])
                on_delta(delta["content"])
            for tc in delta.get("tool_calls") or []:
                slot = calls.setdefault(int(tc.get("index", len(calls))), {"id": None, "name": "", "arguments": ""})
                slot["id"] = tc.get("id") or slot["id"]
                fn = tc.get("function") or {}
                slot["name"] += fn.get("name") or ""
                slot["arguments"] += fn.get("arguments") or ""
    tool_calls = [{"id": str(c["id"] or f"call_{i}"), "name": c["name"], "arguments": c["arguments"] or "{}"}
                  for i, c in sorted(calls.items())]
    return {"content": "".join(content), "tool_calls": tool_calls, "model": model,
            "usage": {"prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": usage.get("completion_tokens")}}


def openai_compatible_tool_chat(config: dict[str, Any], messages: list[dict[str, Any]], tools: list[dict] | None,
                                timeout: float = 120.0, on_delta: Callable[[str], None] | None = None,
                                cancelled: Callable[[], bool] | None = None) -> dict[str, Any]:
    """One model call. With on_delta the reply is streamed (stream=true) and text is passed on as it arrives."""
    url = config["base_url"].rstrip("/") + "/chat/completions"
    payload: dict[str, Any] = {"model": config["model"], "messages": messages, "temperature": 0.3}
    if tools:
        payload["tools"] = tools
    if on_delta:
        payload["stream"] = True
        payload["stream_options"] = {"include_usage": True}
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {config['api_key']}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if on_delta:
                if "text/event-stream" in (response.headers.get("Content-Type") or ""):
                    return _stream_reply(response, on_delta, cancelled, config["model"])
                data = json.loads(response.read(4_000_000))     # provider ignored stream=true
            else:
                data = json.loads(response.read(4_000_000))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"provider_http_{exc.code}") from None
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise RuntimeError(f"provider_unreachable:{type(exc).__name__}") from None
    try:
        message = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        raise RuntimeError("provider_bad_response") from None
    calls = []
    for call in message.get("tool_calls") or []:
        fn = call.get("function") or {}
        calls.append({"id": str(call.get("id") or f"call_{len(calls)}"), "name": str(fn.get("name", "")),
                      "arguments": fn.get("arguments") or "{}"})
    usage = data.get("usage") or {}
    if on_delta and message.get("content") and not calls:
        on_delta(message["content"])
    return {"content": message.get("content") or "", "tool_calls": calls, "model": data.get("model") or config["model"],
            "usage": {"prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": usage.get("completion_tokens")}}


def _trim_history(history: list[dict[str, str]]) -> list[dict[str, str]]:
    """Newest HISTORY_MESSAGES user/assistant texts within HISTORY_CHARS, oldest first, starting on a user turn."""
    kept: list[dict[str, str]] = []
    size = 0
    for item in reversed(history[-HISTORY_MESSAGES:]):
        role, content = item.get("role"), str(item.get("content") or "")
        if role not in ("user", "assistant") or not content:
            continue
        if size + len(content) > HISTORY_CHARS:
            break
        kept.append({"role": role, "content": content})
        size += len(content)
    kept.reverse()
    while kept and kept[0]["role"] != "user":
        kept.pop(0)
    return kept


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _execute(connection: sqlite3.Connection, name: str, raw_args: Any, ctx: ToolContext,
             writes_left: int) -> tuple[str, bool, str | None, bool]:
    """(result json, ok, error, was_write)."""
    tool = TOOLS.get(name)
    try:
        if tool is None:
            raise ToolError("unknown_tool")
        if tool.kind == "write" and writes_left <= 0:
            raise ToolError("write_budget_exhausted")
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
        except ValueError:
            raise ToolError("arguments_not_json") from None
        result = tool.fn(connection, validate(tool.parameters, args or {}), ctx)
        text = json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str)
        if len(text.encode()) > MAX_RESULT_BYTES:
            text = json.dumps({"truncated": True, "hint": "ask for fewer days or a smaller limit",
                               "partial": text.encode()[:MAX_RESULT_BYTES - 200].decode(errors="ignore")}, ensure_ascii=False)
        return text, True, None, tool.kind == "write" and isinstance(result, dict) and bool(result.get("written"))
    except ToolError as exc:
        return json.dumps({"error": str(exc)}), False, str(exc), False
    except sqlite3.Error as exc:
        return json.dumps({"error": "database_error"}), False, f"database_error:{type(exc).__name__}", False


def run_agent(connection: sqlite3.Connection, config_path: Path, question: str, *, kind: str = "ask",
              chat: Chat = openai_compatible_tool_chat, today: date | None = None,
              history: list[dict[str, str]] | None = None, thread_id: int | None = None,
              on_event: Callable[[str, dict[str, Any]], None] | None = None,
              cancelled: Callable[[], bool] | None = None) -> dict[str, Any]:
    """Run one question to completion. Raises CoachNotConfigured before any call if not configured.

    history: earlier turns of the conversation ([{role: user|assistant, content}], oldest first).
    on_event(kind, data): live progress for the chat stream — "tool" (start/done), "delta" (answer text),
    "reset" (drop text streamed in a round that turned into tool calls). Without it the model is not streamed.
    cancelled(): checked between rounds and while streaming; a cancelled run is recorded as 'cancelled'.
    """
    config = load_config(config_path)
    ensure_tables(connection)
    today = today or today_hkt()
    daily_context = build_context(connection, today) if kind == "daily" else None
    prompt_version = PROMPT_VERSION if daily_context is not None else AGENT_PROMPT_VERSION
    provider = urlparse(config["base_url"]).hostname
    emit = on_event or (lambda kind, data: None)
    with connection:
        run_id = connection.execute(
            "INSERT INTO ai_runs(kind, question, status, provider_host, prompt_version, started_at, thread_id)"
            " VALUES (?,?,?,?,?,?,?)",
            (kind, question, "running", provider, prompt_version, _now(), thread_id)).lastrowid
    ctx = ToolContext(today=today, run_id=run_id)
    messages: list[dict[str, Any]]
    if daily_context is not None:
        messages = [dict(message) for message in report_messages(daily_context)]
    else:
        messages = [{"role": "system", "content": SYSTEM_PROMPT + f"\n今天的日期：{today.isoformat()}。"}]
        messages += _trim_history(history or [])
        messages.append({"role": "user", "content": question})
    streamed = {"any": False}

    def on_delta(text: str) -> None:
        streamed["any"] = True
        emit("delta", {"text": text})

    def drop_partial_answer() -> None:           # a model failed mid-answer: the next one starts over
        if streamed["any"]:
            emit("reset", {})
            streamed["any"] = False

    ask_model = ModelFallback(chat, config, on_switch=drop_partial_answer)

    def call_model(tools: list[dict] | None) -> dict[str, Any]:
        if cancelled and cancelled():
            raise Cancelled()
        if on_event is None or daily_context is not None:
            return ask_model(config, messages, tools)
        return ask_model(config, messages, tools, on_delta=on_delta, cancelled=cancelled)
    specs = [t.spec() for t in TOOLS.values()]
    calls = writes = rounds = 0
    tokens: dict[str, int | None] = {"prompt_tokens": None, "completion_tokens": None}
    model = config["model"]
    answer, status, error = "", "failed", None
    try:
        while True:
            rounds += 1
            budget_left = daily_context is None and calls < MAX_TOOL_CALLS and rounds < MAX_ROUNDS
            streamed["any"] = False
            reply = call_model(specs if budget_left else None)
            model = reply.get("model") or model
            for key in tokens:
                value = (reply.get("usage") or {}).get(key)
                if isinstance(value, int):
                    tokens[key] = (tokens[key] or 0) + value
            tool_calls = reply.get("tool_calls") or []
            if not tool_calls or not budget_left:
                answer = (render_report(daily_context, reply.get("content")) if daily_context is not None
                          else (reply.get("content") or "").strip())
                if not answer:
                    raise RuntimeError("empty_answer")
                if not streamed["any"]:
                    emit("delta", {"text": answer})
                status = "ok"
                break
            if streamed["any"]:
                emit("reset", {})
            messages.append({"role": "assistant", "content": reply.get("content") or "",
                             "tool_calls": [{"id": c["id"], "type": "function",
                                             "function": {"name": c["name"], "arguments": c["arguments"] if isinstance(c["arguments"], str)
                                                          else json.dumps(c["arguments"])}} for c in tool_calls]})
            for call in tool_calls:
                label = TOOL_LABELS.get(call["name"], call["name"])
                emit("tool", {"name": call["name"], "label": label, "status": "start"})
                if calls >= MAX_TOOL_CALLS:
                    result, ok, err, wrote = json.dumps({"error": "tool_budget_exhausted"}), False, "tool_budget_exhausted", False
                else:
                    calls += 1
                    result, ok, err, wrote = _execute(connection, call["name"], call["arguments"], ctx, MAX_WRITES - writes)
                    writes += wrote
                args_text = call["arguments"] if isinstance(call["arguments"], str) else json.dumps(call["arguments"])
                with connection:
                    connection.execute(
                        "INSERT INTO ai_tool_audit(run_id, seq, tool, args_json, ok, error, result_bytes, result_sha256)"
                        " VALUES (?,?,?,?,?,?,?,?)",
                        (run_id, calls, call["name"][:64], args_text[:2000], int(ok), err,
                         len(result.encode()), hashlib.sha256(result.encode()).hexdigest()))
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
                emit("tool", {"name": call["name"], "label": label, "status": "done", "ok": ok})
            if calls >= MAX_TOOL_CALLS:
                messages.append({"role": "user", "content": "工具调用次数已用完，请只根据已获得的信息直接回答。"})
    except Cancelled:
        status, error = "cancelled", "cancelled"
    except Exception as exc:  # recorded on the run; the caller gets a short code, never a traceback
        error = str(exc)[:120] if isinstance(exc, RuntimeError) else f"internal:{type(exc).__name__}"
    report_id = None
    with connection:
        if status == "ok":
            evidence = {"prompt_version": prompt_version, "run_id": run_id, "provider_host": provider,
                        "tool_calls": calls, "writes": writes}
            if daily_context is not None:
                evidence.update(report_evidence(daily_context))
            report_id = connection.execute(
                "INSERT INTO ai_reports(report_type, report_date, data_cutoff, evidence_json, model_name, uncertainty, content)"
                " VALUES (?,?,?,?,?,?,?)",
                ("coach_daily" if kind == "daily" else "coach_answer", today.isoformat(), _now(),
                 json.dumps(evidence, sort_keys=True), model,
                 "custom_unvalidated" if daily_context is not None else "tool_grounded", answer)).lastrowid
        connection.execute("UPDATE ai_runs SET status=?, model=?, tool_calls=?, writes=?, rounds=?, error=?, report_id=?,"
                           " finished_at=?, prompt_tokens=?, completion_tokens=? WHERE id=?",
                           (status, model, calls, writes, rounds, error, report_id, _now(),
                            tokens["prompt_tokens"], tokens["completion_tokens"], run_id))
    if status == "cancelled":
        raise Cancelled()
    if status != "ok":
        raise RuntimeError(error or "agent_failed")
    return {"run_id": run_id, "report_id": report_id, "answer": answer, "model": model,
            "tool_calls": calls, "writes": writes, "rounds": rounds, **tokens}
