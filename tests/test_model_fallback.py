import json

import pytest

from app.coach import fallback as F
from app.coach.service import generate_report
from app.knowledge.agent import run_agent
from test_coach import write_config

PRIMARY, SECOND, THIRD = "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6.1-sol"
CONFIG = {"model": PRIMARY}


def script(outcomes, calls):
    def chat(config, messages, tools=None, **kwargs):
        calls.append(config["model"])
        outcome = outcomes[config["model"]]
        if callable(outcome):
            return outcome(kwargs)
        if isinstance(outcome, BaseException):
            raise outcome
        return {"content": outcome, "tool_calls": [], "model": config["model"]}
    return chat


def test_default_and_configured_chains():
    assert F.model_chain(CONFIG) == [PRIMARY, SECOND, THIRD]
    assert F.model_chain({"model": PRIMARY, "fallback_models": []}) == [PRIMARY]
    assert F.model_chain({"model": PRIMARY, "fallback_models": ["x", PRIMARY, "", 3]}) == [PRIMARY, "x"]
    assert F.model_chain({"model": "other"}) == ["other"]


@pytest.mark.parametrize("error", [RuntimeError("provider_http_502"), RuntimeError("provider_http_429"),
                                   RuntimeError("provider_http_404"), RuntimeError("provider_unreachable:URLError"),
                                   RuntimeError("provider_bad_response"), ConnectionResetError(), TimeoutError()])
def test_falls_back_in_order_and_stays_there(error):
    calls = []
    chain = F.ModelFallback(script({PRIMARY: error, SECOND: "ok"}, calls), CONFIG)
    assert chain(CONFIG, [])["model"] == SECOND and chain(CONFIG, [])["model"] == SECOND
    assert calls == [PRIMARY, SECOND, SECOND]


def test_third_model_then_the_last_error():
    calls = []
    chat = script({PRIMARY: RuntimeError("provider_http_502"), SECOND: "  ", THIRD: "ok"}, calls)
    assert F.ModelFallback(chat, CONFIG)(CONFIG, [])["model"] == THIRD and calls == [PRIMARY, SECOND, THIRD]
    calls.clear()
    chat = script({m: RuntimeError("provider_http_503") for m in (PRIMARY, SECOND, THIRD)}, calls)
    with pytest.raises(RuntimeError, match="provider_http_503"):
        F.ModelFallback(chat, CONFIG)(CONFIG, [])
    assert calls == [PRIMARY, SECOND, THIRD]


@pytest.mark.parametrize("code", ["provider_http_401", "provider_http_402", "provider_http_403", "something_else"])
def test_key_balance_and_other_errors_are_not_retried(code):
    calls = []
    with pytest.raises(RuntimeError, match=code):
        F.ModelFallback(script({PRIMARY: RuntimeError(code)}, calls), CONFIG)(CONFIG, [])
    assert calls == [PRIMARY]


def hub(tmp_path):
    from app.db import Database
    db = Database(tmp_path / "hub.sqlite3")
    db.initialize()
    config = write_config(tmp_path / "ai-coach.json", model=PRIMARY)
    return db, config


def test_chat_answer_survives_a_half_streamed_failure(tmp_path):
    db, config = hub(tmp_path)
    calls, events = [], []

    def broken(kwargs):
        kwargs["on_delta"]("半句")
        raise ConnectionResetError()

    def good(kwargs):
        kwargs["on_delta"]("完整回答")
        return {"content": "完整回答", "tool_calls": [], "model": SECOND}

    got = run_agent(db.connection, config, "问题", chat=script({PRIMARY: broken, SECOND: good}, calls),
                    on_event=lambda kind, data: events.append((kind, data.get("text"))))
    assert got["answer"] == "完整回答" and got["model"] == SECOND and calls == [PRIMARY, SECOND]
    assert events == [("delta", "半句"), ("reset", None), ("delta", "完整回答")]
    assert tuple(db.connection.execute("SELECT status, model FROM ai_runs").fetchone()) == ("ok", SECOND)
    db.close()


def test_all_models_failing_is_still_recorded(tmp_path):
    db, config = hub(tmp_path)
    calls = []
    with pytest.raises(RuntimeError, match="provider_http_502"):
        run_agent(db.connection, config, "问题",
                  chat=script({m: RuntimeError("provider_http_502") for m in (PRIMARY, SECOND, THIRD)}, calls))
    assert calls == [PRIMARY, SECOND, THIRD]
    assert tuple(db.connection.execute("SELECT status, error FROM ai_runs").fetchone()) == ("failed", "provider_http_502")
    db.close()


def test_single_report_falls_back_too(tmp_path):
    db, config = hub(tmp_path)
    calls = []
    got = generate_report(db.connection, config,
                          chat=script({PRIMARY: RuntimeError("provider_http_502"), SECOND: "load"}, calls))
    assert got["model"] == SECOND and calls == [PRIMARY, SECOND]
    db.close()
