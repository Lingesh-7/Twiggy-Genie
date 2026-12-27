"""Stage 8 gates: bonus features — weather, Hinglish, voice wiring,
time-of-day suggestions, live order tracking, preference memory."""

import json
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from twiggy import weather as weather_mod
from twiggy.agent import parse_intent
from twiggy.models import Order, utcnow

STATIC = Path(__file__).resolve().parent.parent / "twiggy" / "static"


# --------------------------------------------------------------------------- helpers
def _new_token(client, **profile):
    body = {"diet": "nonveg", "allergens": [], "city": "Bengaluru", "budget": 500}
    body.update(profile)
    r = client.post("/api/eval/token", json=body)
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _user(client, **profile):
    return _h(_new_token(client, **profile))


def _place_order(client, h, dish_id, quantity=1):
    assert client.post("/api/cart/items", json={"dish_id": dish_id, "quantity": quantity},
                       headers=h).status_code == 200
    conf = client.post("/api/cart/preview", headers=h).json()["confirmation_id"]
    r = client.post("/api/orders", json={"confirmation_id": conf}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def _age_order(order_id, seconds):
    from twiggy.db import SessionLocal

    db = SessionLocal()
    try:
        order = db.get(Order, order_id)
        order.status_changed_at = utcnow() - timedelta(seconds=seconds)
        db.commit()
    finally:
        db.close()


@pytest.fixture()
def no_llm(monkeypatch):
    monkeypatch.setattr("twiggy.llm.extract_intent", lambda text, profile: None)
    monkeypatch.setattr("twiggy.llm.word_reply", lambda context: None)


def _chat(client, h, message, thread_id=None):
    body = {"message": message}
    if thread_id:
        body["thread_id"] = thread_id
    r = client.post("/api/chat", json=body, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


# =========================================================================== weather
FAKE_WEATHER = {"city": "Bengaluru", "temperature_c": 19.1, "weather_code": 61,
                "condition": "rain", "precipitation_mm": 2.0}


@pytest.mark.parametrize("hour,label", [(5, "breakfast"), (8, "breakfast"), (11, "lunch"),
                                        (13, "lunch"), (17, "evening snack"), (20, "dinner")])
def test_weather_suggestion_rain_and_time_labels(hour, label):
    tip = weather_mod.suggest_for_weather(FAKE_WEATHER, hour)
    assert tip and "Baarish" in tip and label in tip


def test_weather_suggestion_heat_cold_mild_and_missing():
    hot = {**FAKE_WEATHER, "weather_code": 0, "temperature_c": 36}
    assert "garmi" in weather_mod.suggest_for_weather(hot, 12)
    cold = {**FAKE_WEATHER, "weather_code": 0, "temperature_c": 10}
    assert "Thand" in weather_mod.suggest_for_weather(cold, 12)
    mild = {**FAKE_WEATHER, "weather_code": 0, "temperature_c": 25}
    # Mild weather still gets a (time-based) suggestion — never None for real weather.
    assert weather_mod.suggest_for_weather(mild, 12) is not None
    assert "pleasant" in weather_mod.suggest_for_weather(mild, 8)
    assert "shaam" in weather_mod.suggest_for_weather(mild, 17)
    assert weather_mod.suggest_for_weather(None, 12) is None


def test_ist_hour_matches_asia_kolkata():
    from datetime import datetime

    assert weather_mod.ist_hour() == datetime.now(ZoneInfo("Asia/Kolkata")).hour
    assert 0 <= weather_mod.ist_hour() <= 23


def test_weather_endpoint_unknown_city_degrades(client):
    h = _user(client)
    r = client.get("/api/weather", params={"city": "Nowhere"}, headers=h)
    assert r.status_code == 200 and r.json() == {"error": "weather unavailable"}


def test_weather_chat_and_suggestions_with_fake_weather(client, no_llm, monkeypatch):
    monkeypatch.setattr(weather_mod, "get_weather", lambda city: dict(FAKE_WEATHER))
    monkeypatch.setattr(weather_mod, "ist_hour", lambda: 8)
    h = _user(client)

    sugg = client.get("/api/suggestions", headers=h).json()
    assert sugg["time_of_day"].startswith("Good morning! Breakfast ideas")
    assert sugg["weather"]["condition"] == "rain"
    assert sugg["weather_suggestion"] and "breakfast" in sugg["weather_suggestion"]

    res = _chat(client, h, "mausam kaisa hai")
    assert "rain" in res["reply"] and "19.1" in res["reply"]
    assert any(t["tool"] == "get_weather" for t in res["trace"])


def test_weather_chat_when_unavailable_never_blocks_ordering(client, no_llm, monkeypatch):
    monkeypatch.setattr(weather_mod, "get_weather", lambda city: None)
    h = _user(client)
    res = _chat(client, h, "weather batao")
    assert "couldn't fetch" in res["reply"]
    # Ordering still works afterwards.
    staged = _chat(client, h, "dosa", thread_id=res["thread_id"])
    assert staged["needs_confirmation"] is True


# =========================================================================== time of day
@pytest.mark.parametrize("hour,expected", [
    (6, "Good morning! Breakfast ideas"), (12, "Lunch time!"), (17, "Evening snack time"),
    (21, "Dinner time"),
])
def test_suggestions_time_of_day_uses_ist_hour(client, monkeypatch, hour, expected):
    monkeypatch.setattr(weather_mod, "ist_hour", lambda: hour)
    h = _user(client)
    sugg = client.get("/api/suggestions", headers=h).json()
    assert sugg["time_of_day"].startswith(expected)


# =========================================================================== Hinglish
@pytest.mark.parametrize("text,expect", [
    ("300 ke andar dosa chahiye", {"max_budget": 300, "keywords": ["dosa"]}),
    ("kuch spicy lao 300 ke andar, peanut nahi aur main veg hoon, 30 min me",
     {"max_budget": 300, "max_eta": 30, "spice_min": 3}),
    ("ek dosa lao", {"quantity": 1, "keywords": ["dosa"]}),
    ("teen dosa lao", {"quantity": 3, "keywords": ["dosa"]}),
    ("do biryani lao", {"quantity": 2, "keywords": ["biryani"]}),
    ("12 paneer biryanis office ke liye", {"quantity": 12}),
])
def test_hinglish_intent_parsing(text, expect):
    intent = parse_intent(text)
    for key, value in expect.items():
        assert intent[key] == value, (text, key, intent)


def test_hinglish_chat_end_to_end(client, no_llm):
    h = _user(client, diet="veg", allergens=["peanut"])
    res = _chat(client, h, "kuch spicy lao 300 ke andar, peanut nahi aur main veg hoon, 30 min me")
    assert res["needs_confirmation"] is True
    items = res["cart"]["items"]
    assert items and all("peanut" not in i["allergens"] and i["veg_type"] == "veg" for i in items)
    assert res["cart"]["total"] <= 300
    # ETA lives on menu/search results, not cart items: verify the staged dish meets it there.
    item = items[0]
    menu = client.get(f"/api/restaurants/{item['restaurant_id']}/menu", headers=h).json()
    dish = next(d for d in menu["dishes"] if d["id"] == item["id"])
    assert dish["eta_minutes"] <= 30


def test_hinglish_quantity_and_yes_words(client, no_llm):
    h = _user(client, diet="veg")
    staged = _chat(client, h, "teen dosa lao")
    assert staged["cart"]["items"][0]["quantity"] == 3
    placed = _chat(client, h, "haan", thread_id=staged["thread_id"])
    assert placed["order"]["status"] == "PLACED" and placed["order"]["total"] > 0


# =========================================================================== tracking (SSE + simulator)
def test_order_status_progression_by_age(client):
    h = _user(client)
    order = _place_order(client, h, "D0001")  # veg dosa, nonveg user so no guardrail friction
    oid = order["id"]
    assert order["status"] == "PLACED"

    _age_order(oid, 12)  # PLACED->ACCEPTED after 10s
    r = client.get(f"/api/orders/{oid}", headers=h)
    assert r.json()["status"] == "ACCEPTED"

    _age_order(oid, 80)  # past 10+15+25+20=70s total
    r = client.get(f"/api/orders/{oid}", headers=h)
    assert r.json()["status"] == "DELIVERED"


def test_order_events_sse_delivers_terminal_status_and_ends(client):
    tok = _new_token(client)
    h = _h(tok)
    order = _place_order(client, h, "D0001")
    _age_order(order["id"], 100)

    with client.stream("GET", f"/api/orders/{order['id']}/events",
                       params={"access_token": tok}, headers=h) as r:
        assert r.status_code == 200 and "text/event-stream" in r.headers["content-type"]
        body = "".join(r.iter_text())
    assert "event: status" in body and '"DELIVERED"' in body


def test_order_events_sse_unknown_order_emits_error(client):
    tok = _new_token(client)
    with client.stream("GET", "/api/orders/no-such-order/events",
                       params={"access_token": tok}, headers=_h(tok)) as r:
        body = "".join(r.iter_text())
    assert "event: error" in body and "ORDER_NOT_FOUND" in body


# =========================================================================== preference memory
def test_usual_from_aged_delivered_order_without_prior_view(client, no_llm):
    h = _user(client, diet="veg")
    order = _place_order(client, h, "D0001")
    _age_order(order["id"], 100)  # delivered by the clock, but never viewed/tracked

    sugg = client.get("/api/suggestions", headers=h).json()
    assert sugg["usual"] is not None
    assert sugg["usual"]["dish"]["id"] == "D0001"

    res = _chat(client, h, "wahi jo pehle")
    assert res["needs_confirmation"] is True
    assert res["cart"]["items"][0]["id"] == "D0001"
    assert any(t["tool"] == "preference_memory" for t in res["trace"])

    placed = _chat(client, h, "yes", thread_id=res["thread_id"])
    assert placed["order"]["status"] == "PLACED"


def test_usual_none_when_favourite_now_unsafe(client, no_llm):
    h = _user(client, diet="nonveg")
    order = _place_order(client, h, "D0002")  # Chettinad Chicken
    _age_order(order["id"], 100)
    assert client.put("/api/profile", json={"diet": "veg"}, headers=h).status_code == 200

    sugg = client.get("/api/suggestions", headers=h).json()
    assert sugg["usual"] is None, "a usual that violates the current profile must not be offered"

    res = _chat(client, h, "usual")
    assert "don't have a usual" in res["reply"] and res["cart"]["items"] == []


def test_usual_most_frequent_wins(client):
    h = _user(client, diet="veg")
    _place_order(client, h, "D0001")
    o2 = _place_order(client, h, "D0001", quantity=2)
    o3 = _place_order(client, h, "D0005")
    for oid, age in ((o2["id"], 100), (o3["id"], 100)):
        _age_order(oid, age)
    # o1 untouched (PLACED, young) — usual counts delivered only: D0001 x2 vs D0005 x1.
    sugg = client.get("/api/suggestions", headers=h).json()
    assert sugg["usual"]["dish"]["id"] == "D0001"


# =========================================================================== voice wiring (browser APIs)
def test_voice_input_and_tts_wiring_in_ui():
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert 'id="micBtn"' in html and 'id="ttsBtn"' in html
    for needle in ("SpeechRecognition", "webkitSpeechRecognition", "rec.lang = 'en-IN'",
                   "e.results[0][0].transcript", "speechSynthesis", "SpeechSynthesisUtterance",
                   "toggleMic", "toggleTts", "speakAloud"):
        assert needle in js, needle
    assert "$('micBtn').onclick = toggleMic" in js
    assert "$('ttsBtn').onclick = toggleTts" in js


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_app_js_syntax_valid():
    app_js = STATIC / "app.js"
    r = subprocess.run(["node", "--check", str(app_js)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
