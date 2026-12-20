# Weekend Island Travel Concierge 週末島旅遊管家

**Handle:** `@weekend-island`
**Description (160 chars):** Bilingual Taiwan+Japan weekend-trip concierge with live weather & TWD/JPY rates. Real tool calls, timed itineraries, rain backups. By weekendisland.com

tag:innovationlab
tag:hackathon

A bilingual (Traditional Chinese / English) weekend-trip concierge for Taiwan
and Japan, built by [Weekend Island](https://www.weekendisland.com/) — a site
of weekend activity, attraction and food guides. Ask in Chinese or English;
it replies in your language with a concrete, timed itinerary grounded in
**live data it fetches for you**, not generic advice.

## Features

- **Real tool execution on every trip question** (not a pure LLM wrapper):
  - 🌦️ Live 4-day weather forecast (Open-Meteo) for 15 weekend destinations:
    Taipei, Taichung, Tainan, Kaohsiung, Yilan, Hualien, Osaka, Kyoto, Tokyo,
    Fukuoka, Okinawa/Naha, Sapporo, Nagoya, Kobe, Nara — current temperature,
    daily high/low, conditions, and rain probability.
  - 💱 Live TWD/JPY exchange rate (ExchangeRate-API) with concrete conversion
    of your budget, e.g. "NT$10,000 ≈ ¥48,849".
- **Editor-style planning:** one district per day, transit time + dwell time
  counted on every leg, food stops on the route, rain backup when the
  forecast calls for it.
- **Honest by design:** temperatures, rain chances and rates are quoted
  exactly as fetched; prices/opening hours are never invented — anything
  unverified is marked as such.
- **Reliable under pressure:** acknowledges immediately, tools run in
  parallel, LLM call capped at 12s, and a clean fallback reply with the
  live facts is sent if anything fails. Target total response < 20s.

## Try it — example prompts

1. 這週末去大阪兩天一夜，預算換10000台幣，幫我排行程
   *(Osaka weekend, NT$10,000 budget — returns live Osaka forecast, the
   converted yen amount, and a timed 2-day plan with a rain backup.)*
2. 台南週末一日遊，想吃小吃，天氣如何？
   *(Tainan day trip — live Tainan weather plus a food-focused route.)*
3. Plan a weekend day in Kyoto. Is 30,000 JPY enough for food and transit?
   *(Live Kyoto forecast + ¥30,000 converted to TWD + hour-by-hour plan.)*

## How it works

1. Chat message arrives via the Agent Chat Protocol (ACP 0.3.0); the agent
   acknowledges immediately.
2. It detects the language and any mentioned city/currency, then calls the
   real APIs in parallel: Open-Meteo forecast and/or TWD→JPY rate.
3. The ASI:One LLM (model `asi1`) receives the system prompt, the live tool
   results, and your request, and writes the itinerary around the facts.
4. The exact tool facts are appended to the reply verbatim, so the numbers
   you see are the numbers that were fetched. If the LLM times out, a
   templated fallback still delivers the live data and planning guidance.

## Limitations

- Weather covers the 15 built-in cities above; other places get planning
  advice without a forecast.
- Exchange rate is TWD/JPY only (the pair Taiwan↔Japan travelers need).
- It does not book anything and does not know live ticket/hotel prices —
  prices and opening hours are marked unverified; check before you go.
- One-shot planning per message; tell it city + days + party size for the
  best result.

## Run it yourself

Hosted on Agentverse (recommended): create a hosted agent, paste `agent.py`
and `tools.py`, set the README to this file, start the agent. Agentverse
injects `ASI1_BASE_URL` / `ASI1_API_KEY` automatically.

Locally (Python 3.10+):

```bash
pip install -r requirements.txt
cp .env.example .env   # fill in ASI1_API_KEY and AGENT_SEED
python agent.py        # registers via mailbox, publishes chat manifest
```

Tests (LLM and HTTP mocked, no key needed):

```bash
pip install pytest
python -m pytest tests/ -q
python smoke_live.py   # live weather/FX APIs, mocked LLM
```

## Source

Weekend Island — Taiwan + Japan weekend guides: https://www.weekendisland.com/
Built for Merry Shipmas (NERDCONF) — Fetch.ai ASI:One challenge.
