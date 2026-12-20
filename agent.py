"""Weekend Island travel concierge — Fetch.ai ASI:One chat agent.

A bilingual (Traditional Chinese / English) weekend-trip concierge for Taiwan
and Japan, grounded in Weekend Island (https://www.weekendisland.com/).
It executes real tools before answering: live Open-Meteo weather forecasts
and live TWD/JPY exchange rates (see tools.py), then asks the ASI:One LLM
(model "asi1") to turn those facts into a concrete itinerary.

Deployment modes
----------------
1. Agentverse hosted agent (the hackathon path): paste this file (plus
   tools.py) into a hosted agent. Agentverse injects ASI1_BASE_URL and
   ASI1_API_KEY, and a bare ``Agent()`` is used — no seed/mailbox needed.
2. Local run: set AGENT_SEED (and ASI1_API_KEY) in .env, then
   ``python agent.py``. The agent registers via mailbox and publishes its
   chat manifest so ASI:One can discover it.

Reliability contract: acknowledge immediately, run tools in parallel
(<=6s), LLM call capped at 12s, and always send a clean fallback reply
with the concrete tool facts if anything fails. Target total < 20s.
"""

from __future__ import annotations

import asyncio
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import requests
try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv():
        return False
from uagents import Agent, Context, Protocol
from uagents_core.contrib.protocols.chat import (
    ChatAcknowledgement,
    ChatMessage,
    EndSessionContent,
    TextContent,
    chat_protocol_spec,
)



# --- inlined tools.py (weather + FX, no API keys) ---
HTTP_TIMEOUT = 6  # seconds per tool call; tools run in parallel

# city key -> (display zh, display en, lat, lon, timezone, country)
CITIES: dict[str, tuple[str, str, float, float, str, str]] = {
    "taipei": ("台北", "Taipei", 25.0330, 121.5654, "Asia/Taipei", "TW"),
    "taichung": ("台中", "Taichung", 24.1477, 120.6736, "Asia/Taipei", "TW"),
    "tainan": ("台南", "Tainan", 22.9999, 120.2270, "Asia/Taipei", "TW"),
    "kaohsiung": ("高雄", "Kaohsiung", 22.6163, 120.3133, "Asia/Taipei", "TW"),
    "yilan": ("宜蘭", "Yilan", 24.7021, 121.7378, "Asia/Taipei", "TW"),
    "hualien": ("花蓮", "Hualien", 23.9911, 121.6112, "Asia/Taipei", "TW"),
    "osaka": ("大阪", "Osaka", 34.6937, 135.5023, "Asia/Tokyo", "JP"),
    "kyoto": ("京都", "Kyoto", 35.0116, 135.7681, "Asia/Tokyo", "JP"),
    "tokyo": ("東京", "Tokyo", 35.6762, 139.6503, "Asia/Tokyo", "JP"),
    "fukuoka": ("福岡", "Fukuoka", 33.5902, 130.4017, "Asia/Tokyo", "JP"),
    "okinawa": ("沖繩（那霸）", "Okinawa (Naha)", 26.2124, 127.6792, "Asia/Tokyo", "JP"),
    "sapporo": ("札幌", "Sapporo", 43.0618, 141.3545, "Asia/Tokyo", "JP"),
    "nagoya": ("名古屋", "Nagoya", 35.1815, 136.9066, "Asia/Tokyo", "JP"),
    "kobe": ("神戶", "Kobe", 34.6901, 135.1956, "Asia/Tokyo", "JP"),
    "nara": ("奈良", "Nara", 34.6851, 135.8048, "Asia/Tokyo", "JP"),
}

# aliases users actually type -> city key
ALIASES: dict[str, str] = {
    "臺北": "taipei", "臺中": "taichung", "臺南": "tainan",
    "那霸": "okinawa", "沖繩": "okinawa", "naha": "okinawa",
    "北海道": "sapporo", "hokkaido": "sapporo",
}

# WMO weather codes -> (zh, en)
WEATHER_CODES: dict[int, tuple[str, str]] = {
    0: ("晴朗", "clear sky"), 1: ("大致晴朗", "mainly clear"),
    2: ("局部多雲", "partly cloudy"), 3: ("陰天", "overcast"),
    45: ("有霧", "fog"), 48: ("霧凇", "rime fog"),
    51: ("毛毛雨", "light drizzle"), 53: ("毛毛雨", "drizzle"),
    55: ("毛毛雨", "dense drizzle"),
    56: ("凍毛毛雨", "freezing drizzle"), 57: ("凍毛毛雨", "freezing drizzle"),
    61: ("小雨", "light rain"), 63: ("中雨", "moderate rain"),
    65: ("大雨", "heavy rain"),
    66: ("凍雨", "freezing rain"), 67: ("凍雨", "freezing rain"),
    71: ("小雪", "light snow"), 73: ("中雪", "moderate snow"),
    75: ("大雪", "heavy snow"), 77: ("雪粒", "snow grains"),
    80: ("陣雨", "rain showers"), 81: ("陣雨", "rain showers"),
    82: ("強陣雨", "violent rain showers"),
    85: ("陣雪", "snow showers"), 86: ("陣雪", "snow showers"),
    95: ("雷陣雨", "thunderstorm"), 96: ("雷陣雨伴冰雹", "thunderstorm with hail"),
    99: ("雷陣雨伴冰雹", "thunderstorm with hail"),
}


def default_http_get(url: str, params: dict, timeout: float):
    return requests.get(url, params=params, timeout=timeout)


def detect_language(text: str) -> str:
    """'zh' if the text contains CJK characters, else 'en'."""
    return "zh" if re.search(r"[\u4e00-\u9fff]", text or "") else "en"


def find_cities(text: str) -> list[str]:
    """City keys mentioned in the text, in order of first appearance."""
    if not text:
        return []
    lowered = text.lower()
    hits: list[tuple[int, str]] = []
    names: dict[str, str] = {}
    for key, (zh, en, *_rest) in CITIES.items():
        names[zh] = key
        names[en.lower()] = key
        names[key] = key
    for alias, key in ALIASES.items():
        names[alias.lower()] = key
    for name, key in names.items():
        idx = lowered.find(name.lower())
        if idx >= 0:
            hits.append((idx, key))
    hits.sort()
    seen: list[str] = []
    for _idx, key in hits:
        if key not in seen:
            seen.append(key)
    return seen


_FX_WORDS = (
    "匯率", "換匯", "換錢", "日圓", "日幣", "台幣", "新台幣", "yen", "jpy",
    "twd", "exchange rate", "currency", "¥", "nt$",
)
_AMOUNT_RE = re.compile(
    r"(?:nt\$|twd|台幣|新台幣)?\s*([\d][\d,]*)\s*(萬|万)?\s*(台幣|新台幣|twd|日圓|日幣|jpy|yen|円|元)?",
    re.IGNORECASE,
)


def wants_fx(text: str) -> bool:
    lowered = (text or "").lower()
    return any(w in lowered for w in _FX_WORDS)


def extract_amount(text: str) -> tuple[float, str] | None:
    """Extract (amount, currency) where currency is 'TWD' or 'JPY'.

    Handles forms like 10000台幣, NT$5,000, 3萬日圓, 30000 JPY, ¥12000.
    Returns None when no currency-tagged amount is present.
    """
    if not text:
        return None
    # ¥12,000 style first
    m = re.search(r"¥\s*([\d][\d,]*)", text)
    if m:
        return float(m.group(1).replace(",", "")), "JPY"
    # NT$5,000 / TWD 5000 style
    m = re.search(r"(?:nt\$|twd)\s*([\d][\d,]*)\s*(萬|万)?", text, re.IGNORECASE)
    if m:
        amount = float(m.group(1).replace(",", ""))
        if m.group(2):
            amount *= 10_000
        return amount, "TWD"
    for m in _AMOUNT_RE.finditer(text):
        raw, wan, cur = m.group(1), m.group(2), m.group(3)
        if cur is None:
            continue
        amount = float(raw.replace(",", ""))
        if wan:
            amount *= 10_000
        cur_l = (cur or "twd").lower()
        currency = "JPY" if cur_l in ("日圓", "日幣", "jpy", "yen", "円") else "TWD"
        return amount, currency
    return None


def fetch_weather(city_key: str, lang: str, http_get=default_http_get) -> str:
    """Concrete 4-day forecast lines for one city. Raises on HTTP failure."""
    zh_name, en_name, lat, lon, tz, _country = CITIES[city_key]
    resp = http_get(
        "https://api.open-meteo.com/v1/forecast",
        params={
            "latitude": lat,
            "longitude": lon,
            "current": "temperature_2m,weather_code",
            "daily": (
                "temperature_2m_max,temperature_2m_min,"
                "precipitation_probability_max,weather_code"
            ),
            "timezone": tz,
            "forecast_days": 4,
        },
        timeout=HTTP_TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()
    daily = data["daily"]
    name = zh_name if lang == "zh" else en_name
    lines = []
    current = data.get("current") or {}
    if "temperature_2m" in current:
        code = WEATHER_CODES.get(current.get("weather_code"), ("", ""))[0 if lang == "zh" else 1]
        if lang == "zh":
            lines.append(f"{name}現在 {current['temperature_2m']:.0f}°C，{code}。")
        else:
            lines.append(f"{name} now: {current['temperature_2m']:.0f}°C, {code}.")
    for i, day in enumerate(daily["time"]):
        hi = daily["temperature_2m_max"][i]
        lo = daily["temperature_2m_min"][i]
        rain = daily["precipitation_probability_max"][i]
        code = WEATHER_CODES.get(daily["weather_code"][i], ("", ""))[0 if lang == "zh" else 1]
        rain_txt = f"{rain:.0f}%" if rain is not None else ("未知" if lang == "zh" else "n/a")
        wd = date.fromisoformat(day).weekday()  # Mon=0 .. Sun=6, computed not guessed
        if lang == "zh":
            label = "週" + "一二三四五六日"[wd]
            lines.append(f"- {day}（{label}）{name}：{lo:.0f}–{hi:.0f}°C，{code}，降雨機率 {rain_txt}")
        else:
            label = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][wd]
            lines.append(f"- {day} ({label}) {name}: {lo:.0f}–{hi:.0f}°C, {code}, rain chance {rain_txt}")
    return "\n".join(lines)


def fetch_fx(lang: str, amount: tuple[float, str] | None = None,
             http_get=default_http_get) -> str:
    """TWD/JPY rate plus a concrete conversion. Raises on HTTP failure."""
    resp = http_get("https://open.er-api.com/v6/latest/TWD", params={}, timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    rate = float(resp.json()["rates"]["JPY"])  # 1 TWD = rate JPY
    lines = []
    if lang == "zh":
        lines.append(f"即時匯率：1 台幣 ≈ {rate:.2f} 日圓（1 日圓 ≈ {1 / rate:.4f} 台幣）。")
    else:
        lines.append(f"Live rate: 1 TWD ≈ {rate:.2f} JPY (1 JPY ≈ {1 / rate:.4f} TWD).")
    if amount is not None:
        value, currency = amount
        if currency == "TWD":
            converted = value * rate
            lines.append(
                f"NT${value:,.0f} ≈ ¥{converted:,.0f}。" if lang == "zh"
                else f"NT${value:,.0f} ≈ ¥{converted:,.0f}."
            )
        else:
            converted = value / rate
            lines.append(
                f"¥{value:,.0f} ≈ NT${converted:,.0f}。" if lang == "zh"
                else f"¥{value:,.0f} ≈ NT${converted:,.0f}."
            )
    else:
        lines.append(
            f"參考：NT$10,000 ≈ ¥{10_000 * rate:,.0f}；¥10,000 ≈ NT${10_000 / rate:,.0f}。"
            if lang == "zh" else
            f"Reference: NT$10,000 ≈ ¥{10_000 * rate:,.0f}; ¥10,000 ≈ NT${10_000 / rate:,.0f}."
        )
    return "\n".join(lines)


def gather_tool_facts(text: str, lang: str, http_get=default_http_get) -> str:
    """Run the relevant real tools in parallel; return concrete fact lines.

    Policy: any mentioned city -> weather for up to 2 cities; a Japan city or
    any currency mention -> TWD/JPY rate. Failures are reported in-line so the
    reply can be honest instead of inventing numbers.
    """
    cities = find_cities(text)[:2]
    need_fx = wants_fx(text) or any(CITIES[c][5] == "JP" for c in cities)
    amount = extract_amount(text)

    jobs: dict[str, object] = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {}
        for city in cities:
            futures[f"weather:{city}"] = pool.submit(fetch_weather, city, lang, http_get)
        if need_fx:
            futures["fx"] = pool.submit(fetch_fx, lang, amount, http_get)
        for key, fut in futures.items():
            try:
                jobs[key] = fut.result(timeout=HTTP_TIMEOUT + 2)
            except Exception as exc:  # tool failure must not kill the reply
                jobs[key] = exc

    blocks: list[str] = []
    for city in cities:
        result = jobs.get(f"weather:{city}")
        if isinstance(result, str):
            blocks.append(result)
        else:
            name = CITIES[city][0] if lang == "zh" else CITIES[city][1]
            blocks.append(
                f"（{name}即時天氣查詢失敗，以下行程建議未含天氣數據）" if lang == "zh"
                else f"(Live weather for {name} unavailable; advice below excludes weather data.)"
            )
    if need_fx:
        result = jobs.get("fx")
        if isinstance(result, str):
            blocks.append(result)
        else:
            blocks.append(
                "（即時匯率查詢失敗，請以銀行牌告為準）" if lang == "zh"
                else "(Live exchange rate unavailable; check your bank's posted rate.)"
            )
    return "\n".join(blocks)


load_dotenv()

LLM_TIMEOUT = 40  # seconds
LLM_ATTEMPTS = 2
ASI1_BASE_URL = os.getenv("ASI1_BASE_URL", "https://api.asi1.ai/v1")
ASI1_API_KEY = os.getenv("ASI1_API_KEY", "")

SYSTEM_PROMPT = """You are the Weekend Island travel concierge, a friendly \
weekend-trip planner for Taiwan and Japan, created by Weekend Island \
(https://www.weekendisland.com/), a site of weekend activity, attraction \
and food guides.

Rules:
- Reply in the user's language: Traditional Chinese if they write Chinese, \
English if they write English.
- Plan like a local editor: one district/area per day, concrete stops in \
order, and always account for transit time plus dwell time on every leg \
(e.g. "09:00 depart, 25 min by MRT, stay 90 min"). Never pack a day so \
full that walking time makes it impossible.
- Include food picks near the route (breakfast/lunch/dinner or a snack stop).
- Mark all transit times as estimates (預估/estimated) and state the exchange rate used for any budget conversion; if the user gives a budget without a currency, ask which currency they prefer (TWD or JPY) while still giving a plan using TWD as default.
- Use the LIVE DATA block provided with the user message: quote its \
temperatures, rain chances and exchange rate concretely, and adapt the \
plan to the weather (rain plan vs outdoor plan).
- Dates: a DATE CONTEXT block gives today's date and the coming Saturday and Sunday. Use only those dates and weekday labels; never guess a weekday. If the user names other dates, label weekdays only when the LIVE DATA block shows them.
- Money: one currency per budget. Japan plans in ¥ (JPY) only, Taiwan plans in NT$ (TWD) only; never mix NT$ and ¥ in the same table or list. A converted total may appear once, on its own line, using the live rate.
- Never invent prices, opening hours, or ratings. If you mention any, mark \
them clearly as unverified / to be checked (未驗證，請出發前確認).
- End with the source line: 更多週末攻略：https://www.weekendisland.com/ \
(or in English: More weekend guides: https://www.weekendisland.com/).
- Keep it scannable: short headings, timed bullet list, no walls of text. \
Aim for under 450 words unless the user asks for more detail.
- A weekend plan must fit a weekend: prefer 1-2 day trips unless the user asks for longer.
- Make plans rich and specific, not generic: name concrete restaurants/shops/attractions (not "a sushi place"), give 1-2 must-try dishes or signature items per food stop, estimated ticket/entry prices labeled 預估, transport pass advice when it saves money (e.g. city pass, rail pass) with rough price, booking reminders for things that sell out (attraction timed tickets, popular restaurants), a rain backup for outdoor blocks, and a short 實用提醒 section (payment, eSIM/WiFi, luggage, etiquette) tailored to the destination. End with a compact budget table. Keep it scannable with day headings and times; length should match trip length (multi-day = fuller detail). For trips of 4+ days, stay rich but compact: max 6 short lines per day, terse phrases, no repetition; put pass/booking/rain/tips/budget once at the end in short bullets. Total reply must stay concise enough to generate fast."""


def date_context(now: datetime | None = None) -> str:
    """Today + coming Sat/Sun in Asia/Taipei, computed so the LLM never
    has to guess a weekday (reviewers caught wrong Sat/Sun labels)."""
    taipei = timezone(timedelta(hours=8))
    today = (now or datetime.now(taipei)).astimezone(taipei).date()
    sat = today + timedelta(days=(5 - today.weekday()) % 7)
    sun = sat + timedelta(days=1)
    wd = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
          "Saturday", "Sunday"][today.weekday()]
    return (f"Today is {today.isoformat()} ({wd}), Asia/Taipei. "
            f"Coming Saturday: {sat.isoformat()}. Coming Sunday: {sun.isoformat()}.")


def call_llm(user_text: str, tool_facts: str, lang: str) -> str:
    """One ASI:One chat completion. Raises on timeout / API failure."""
    if not ASI1_API_KEY:
        raise RuntimeError("ASI1_API_KEY is not set")
    from openai import OpenAI  # imported lazily so tests can mock this layer

    client = OpenAI(base_url=ASI1_BASE_URL, api_key=ASI1_API_KEY, timeout=LLM_TIMEOUT, max_retries=LLM_ATTEMPTS - 1)
    facts_block = tool_facts or "(no live data for this request)"
    lang_hint = "Reply in Traditional Chinese." if lang == "zh" else "Reply in English."
    response = client.chat.completions.create(
        model="asi1",
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"{lang_hint}\n\nDATE CONTEXT: {date_context()}\n\n"
                    f"LIVE DATA (real tool results, quote them):\n"
                    f"{facts_block}\n\nUser request:\n{user_text}"
                ),
            },
        ],
        timeout=LLM_TIMEOUT,
    )
    text = (response.choices[0].message.content or "").strip()
    if not text:
        raise RuntimeError("empty LLM response")
    return text


def fallback_reply(user_text: str, tool_facts: str, lang: str) -> str:
    """Clean templated answer used when the LLM is unavailable or times out.

    Still carries the concrete tool facts, so the user gets real numbers.
    """
    if lang == "zh":
        lines = [
            "我是週末島旅遊管家，專門幫你規劃台灣與日本的週末行程。",
            "（AI 規劃服務暫時忙碌中，先給你即時查詢到的真實數據）",
        ]
        if tool_facts:
            lines += ["", "📍 即時資訊", tool_facts]
        lines += [
            "",
            "規劃原則：一日一區、每段移動時間和停留時間都算進去、順路安排美食。",
            "告訴我城市、天數和同行人數，我就能排出一日逐時行程（含雨天備案）。",
            "更多週末攻略：https://www.weekendisland.com/",
        ]
    else:
        lines = [
            "I'm the Weekend Island travel concierge for Taiwan and Japan weekend trips.",
            "(The AI planner is momentarily unavailable — here is the live data I fetched for you.)",
        ]
        if tool_facts:
            lines += ["", "📍 Live data", tool_facts]
        lines += [
            "",
            "How I plan: one district per day, transit + dwell time counted on every leg, food stops on the route.",
            "Tell me the city, number of days, and party size and I'll build an hour-by-hour plan (with a rain backup).",
            "More weekend guides: https://www.weekendisland.com/",
        ]
    return "\n".join(lines)


def compose_reply(user_text: str, llm_call=call_llm, http_get=default_http_get) -> str:
    """Tools first (real data), then LLM; fallback keeps the facts.

    The concrete tool facts are appended verbatim so temperatures, rain
    chances and rates always appear in the reply exactly as fetched.
    """
    lang = detect_language(user_text)
    try:
        tool_facts = gather_tool_facts(user_text, lang, http_get=http_get)
    except Exception:
        tool_facts = ""
    try:
        answer = llm_call(user_text, tool_facts, lang)
    except Exception:
        return fallback_reply(user_text, tool_facts, lang)
    if tool_facts and tool_facts not in answer:
        heading = "📍 即時資訊（真實查詢）" if lang == "zh" else "📍 Live data (real tool results)"
        answer = f"{answer}\n\n{heading}\n{tool_facts}"
    if "weekendisland.com" not in answer:
        answer += (
            "\n更多週末攻略：https://www.weekendisland.com/" if lang == "zh"
            else "\nMore weekend guides: https://www.weekendisland.com/"
        )
    return answer


def extract_text(msg: ChatMessage) -> str:
    parts = [item.text for item in msg.content if isinstance(item, TextContent)]
    return "\n".join(parts).strip()


async def handle_chat(ctx: Context, sender: str, msg: ChatMessage) -> None:
    """Ack first, then answer. Never leaves the user without a reply."""
    await ctx.send(
        sender,
        ChatAcknowledgement(
            timestamp=datetime.now(timezone.utc),
            acknowledged_msg_id=msg.msg_id,
        ),
    )
    user_text = extract_text(msg)
    if not user_text:
        user_text = "你好，請介紹你能幫我規劃什麼週末行程。"
    try:
        # compose_reply is blocking (HTTP + LLM); keep the event loop free.
        reply_text = await asyncio.wait_for(
            asyncio.to_thread(compose_reply, user_text), timeout=30
        )
    except Exception:
        lang = detect_language(user_text)
        reply_text = fallback_reply(user_text, "", lang)
    await ctx.send(
        sender,
        ChatMessage(
            timestamp=datetime.now(timezone.utc),
            msg_id=uuid4(),
            content=[
                TextContent(type="text", text=reply_text),
                EndSessionContent(type="end-session"),
            ],
        ),
    )


def build_agent() -> Agent:
    """Hosted (Agentverse) vs local construction, decided by env vars.

    Hosted: Agentverse injects ASI1_* and manages identity/endpoint, so a
    bare Agent() is correct. Local: AGENT_SEED gives a stable address and
    mailbox=True lets ASI:One reach the agent without a public endpoint.
    """
    seed = os.getenv("AGENT_SEED", "").strip()
    if seed:
        agent = Agent(
            name="weekend-island-concierge",
            seed=seed,
            mailbox=True,
            publish_agent_details=True,
        )
        publish_manifest = True
    else:
        agent = Agent()  # Agentverse hosted mode
        publish_manifest = True

    protocol = Protocol(spec=chat_protocol_spec)
    protocol.on_message(ChatMessage)(handle_chat)

    @protocol.on_message(ChatAcknowledgement)
    async def _on_ack(ctx: Context, sender: str, msg: ChatAcknowledgement) -> None:
        ctx.logger.info(f"ack from {sender} for {msg.acknowledged_msg_id}")

    agent.include(protocol, publish_manifest=publish_manifest)
    return agent


# SKIP_AGENT_INIT=1 lets the test suite import the logic without
# constructing an agent (no network identity registration side effects).
agent = None if os.getenv("SKIP_AGENT_INIT") == "1" else build_agent()

if __name__ == "__main__":
    if agent is None:
        raise SystemExit("SKIP_AGENT_INIT=1 is set; unset it to run the agent.")
    agent.run()
