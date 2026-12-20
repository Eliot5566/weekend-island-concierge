"""Local tests: LLM and tool HTTP are mocked; no network, no API key."""

import asyncio
import os
import sys
from uuid import uuid4

os.environ["SKIP_AGENT_INIT"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import agent as agent_mod  # noqa: E402
import tools  # noqa: E402
from uagents_core.contrib.protocols.chat import (  # noqa: E402
    ChatAcknowledgement,
    ChatMessage,
    TextContent,
)

WEATHER_JSON = {
    "current": {"time": "2026-12-20T03:00", "temperature_2m": 7.2, "weather_code": 51},
    "daily": {
        "time": ["2026-12-20", "2026-12-21", "2026-12-22", "2026-12-23"],
        "temperature_2m_max": [8.3, 11.9, 13.4, 11.3],
        "temperature_2m_min": [5.6, 4.3, 3.3, 2.5],
        "precipitation_probability_max": [100, 51, 2, 29],
        "weather_code": [61, 3, 0, 53],
    },
}
FX_JSON = {"result": "success", "base_code": "TWD", "rates": {"JPY": 4.884947}}


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def fake_http_get(url, params, timeout):
    if "open-meteo" in url:
        return FakeResponse(WEATHER_JSON)
    if "er-api" in url:
        return FakeResponse(FX_JSON)
    raise AssertionError(f"unexpected url {url}")


def failing_http_get(url, params, timeout):
    raise ConnectionError("network down")


def fake_llm(user_text, tool_facts, lang):
    assert tool_facts, "LLM must receive tool facts"
    return "這是大阪一日行程（測試回覆）。" if lang == "zh" else "Here is your Osaka day plan (test reply)."


def timeout_llm(user_text, tool_facts, lang):
    raise TimeoutError("LLM timed out after 12s")


# --- language / intent helpers ------------------------------------------------

def test_detect_language():
    assert tools.detect_language("大阪天氣如何") == "zh"
    assert tools.detect_language("Osaka weather?") == "en"


def test_find_cities_bilingual_and_alias():
    assert tools.find_cities("週末去大阪和京都玩") == ["osaka", "kyoto"]
    assert tools.find_cities("Weekend in Okinawa and Naha") == ["okinawa"]
    assert tools.find_cities("臺北一日遊") == ["taipei"]
    assert tools.find_cities("hello there") == []


def test_extract_amount():
    assert tools.extract_amount("換10000台幣") == (10000.0, "TWD")
    assert tools.extract_amount("3萬日圓夠嗎") == (30000.0, "JPY")
    assert tools.extract_amount("NT$5,000 budget") == (5000.0, "TWD")
    assert tools.extract_amount("¥12000") == (12000.0, "JPY")
    assert tools.extract_amount("兩天一夜") is None


# --- tool formatting -----------------------------------------------------------

def test_weather_facts_concrete():
    out = tools.fetch_weather("osaka", "zh", http_get=fake_http_get)
    assert "大阪現在 7°C" in out
    assert "6–8°C" in out  # 5.6-8.3 rounded
    assert "降雨機率 100%" in out
    assert "2026-12-22" in out


def test_fx_facts_concrete():
    out = tools.fetch_fx("zh", amount=(10000.0, "TWD"), http_get=fake_http_get)
    assert "1 台幣 ≈ 4.88 日圓" in out
    assert "NT$10,000 ≈ ¥48,849" in out
    out2 = tools.fetch_fx("en", amount=(30000.0, "JPY"), http_get=fake_http_get)
    assert "¥30,000 ≈ NT$6,141" in out2


def test_gather_japan_city_triggers_weather_and_fx():
    facts = tools.gather_tool_facts("大阪週末行程", "zh", http_get=fake_http_get)
    assert "大阪" in facts and "匯率" in facts


def test_gather_taiwan_city_weather_only():
    facts = tools.gather_tool_facts("台南週末去哪玩", "zh", http_get=fake_http_get)
    assert "台南" in facts and "匯率" not in facts


def test_gather_tool_failure_is_reported_not_raised():
    facts = tools.gather_tool_facts("大阪天氣", "zh", http_get=failing_http_get)
    assert "查詢失敗" in facts


# --- compose_reply paths ---------------------------------------------------------

def test_compose_chinese_tool_path():
    reply = agent_mod.compose_reply(
        "這週末去大阪，幫我排行程，預算換10000台幣",
        llm_call=fake_llm, http_get=fake_http_get,
    )
    assert "大阪一日行程" in reply
    assert "降雨機率 100%" in reply          # concrete weather in reply
    assert "NT$10,000 ≈ ¥48,849" in reply    # concrete conversion in reply
    assert "weekendisland.com" in reply


def test_compose_english_tool_path():
    reply = agent_mod.compose_reply(
        "Plan a weekend day in Kyoto, is 30000 JPY enough?",
        llm_call=fake_llm, http_get=fake_http_get,
    )
    assert "Osaka day plan" in reply
    assert "rain chance 100%" in reply
    assert "¥30,000 ≈ NT$6,141" in reply
    assert "weekendisland.com" in reply


def test_compose_llm_timeout_fallback_keeps_facts():
    reply = agent_mod.compose_reply(
        "大阪天氣如何？", llm_call=timeout_llm, http_get=fake_http_get,
    )
    assert "暫時忙碌" in reply
    assert "大阪現在 7°C" in reply
    assert "weekendisland.com" in reply


def test_compose_all_tools_fail_still_answers():
    reply = agent_mod.compose_reply(
        "大阪行程", llm_call=timeout_llm, http_get=failing_http_get,
    )
    assert "查詢失敗" in reply
    assert "weekendisland.com" in reply


# --- handler: ack first ----------------------------------------------------------

class FakeLogger:
    def info(self, *args, **kwargs):
        pass


class FakeCtx:
    def __init__(self):
        self.sent = []
        self.logger = FakeLogger()

    async def send(self, destination, message):
        self.sent.append((destination, message))


def test_handler_acks_first_then_replies(monkeypatch):
    monkeypatch.setattr(
        agent_mod, "compose_reply",
        lambda text: "測試回覆 https://www.weekendisland.com/",
    )
    ctx = FakeCtx()
    msg = ChatMessage(
        msg_id=uuid4(),
        content=[TextContent(type="text", text="大阪行程")],
    )
    asyncio.run(agent_mod.handle_chat(ctx, "agent1qsender", msg))
    assert len(ctx.sent) == 2
    first = ctx.sent[0][1]
    assert isinstance(first, ChatAcknowledgement)
    assert first.acknowledged_msg_id == msg.msg_id
    second = ctx.sent[1][1]
    assert isinstance(second, ChatMessage)
    assert "測試回覆" in agent_mod.extract_text(second)


def test_handler_survives_compose_failure(monkeypatch):
    def boom(text):
        raise RuntimeError("everything broke")

    monkeypatch.setattr(agent_mod, "compose_reply", boom)
    ctx = FakeCtx()
    msg = ChatMessage(
        msg_id=uuid4(),
        content=[TextContent(type="text", text="Kyoto weekend?")],
    )
    asyncio.run(agent_mod.handle_chat(ctx, "agent1qsender", msg))
    assert isinstance(ctx.sent[0][1], ChatAcknowledgement)
    reply = agent_mod.extract_text(ctx.sent[1][1])
    assert "weekendisland.com" in reply


# --- reviewer-reported bugs 2026-12-20: weekday labels + currency mixing ------

def test_weather_weekday_labels_computed():
    # 2026-12-20 is a Sunday; 12-21 Mon, 12-22 Tue, 12-23 Wed.
    out = tools.fetch_weather("osaka", "zh", http_get=fake_http_get)
    assert "2026-12-20（週日）" in out
    assert "2026-12-21（週一）" in out
    out_en = tools.fetch_weather("osaka", "en", http_get=fake_http_get)
    assert "2026-12-20 (Sun)" in out_en


def test_date_context_coming_weekend():
    from datetime import datetime, timezone
    # Sunday 2026-12-20 19:50 Taipei = 11:50 UTC.
    ctx = agent_mod.date_context(datetime(2026, 12, 20, 11, 50, tzinfo=timezone.utc))
    assert "2026-12-20 (Sunday)" in ctx
    assert "Coming Saturday: 2026-12-26" in ctx
    assert "Coming Sunday: 2026-12-27" in ctx


def test_prompt_currency_and_date_rules():
    assert "never mix NT$ and ¥" in agent_mod.SYSTEM_PROMPT
    assert "never guess a weekday" in agent_mod.SYSTEM_PROMPT
