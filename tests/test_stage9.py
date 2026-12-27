"""Stage 9 regression gates for the user-reported issues:

1. Signup must not ask for budget (it varies per order).
2. Weather must always suggest, and weather+food messages must not drop the food intent.
3. Chat history must survive a refresh (persisted server-side).
4. The agent must answer questions (staging nothing), tolerate typos, clarify
   ambiguous requests, and never silently substitute — instead of canned replies.
"""

import re
import uuid

import pytest

from twiggy import weather as weather_mod


def _new_token(client, **profile):
    body = {"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 500}
    body.update(profile)
    r = client.post("/api/eval/token", json=body)
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _user(client, **profile):
    return _h(_new_token(client, **profile))


def _chat(client, h, message, thread_id=None):
    body = {"message": message}
    if thread_id:
        body["thread_id"] = thread_id
    r = client.post("/api/chat", json=body, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def _orders(client, h):
    return client.get("/api/orders", headers=h).json()


@pytest.fixture()
def no_llm(monkeypatch):
    monkeypatch.setattr("twiggy.llm.extract_intent", lambda text, profile: None)
    monkeypatch.setattr("twiggy.llm.word_reply", lambda context: None)


# =========================================================================== 1) signup budget
def test_signup_without_budget_creates_account(client):
    email = f"nobudget-{uuid.uuid4().hex[:8]}@example.com"
    r = client.post("/api/auth/signup", json={"email": email, "password": "secret1",
                                              "diet": "veg", "city": "Bengaluru"})
    assert r.status_code == 200, r.text
    assert r.json()["profile"]["budget"] is None


def test_signup_form_has_no_budget_field(client):
    html = client.get("/").text
    assert "authBudget" not in html
    js = client.get("/static/app.js").text
    assert "authBudget" not in js


# =========================================================================== 2) weather
def test_weather_suggestion_never_none_for_real_weather():
    for code in (0, 1, 61, 95):
        for temp in (5, 19, 25, 34, 40):
            for hour in range(0, 24, 5):
                w = {"city": "Bengaluru", "temperature_c": temp, "weather_code": code, "condition": "x"}
                assert weather_mod.suggest_for_weather(w, hour), (code, temp, hour)


def test_weather_plus_food_question_answers_with_options(client, no_llm, monkeypatch):
    fake = {"city": "Bengaluru", "temperature_c": 19.1, "weather_code": 1,
            "condition": "mostly clear", "precipitation_mm": 0.0}
    monkeypatch.setattr(weather_mod, "get_weather", lambda city: dict(fake))
    h = _user(client)
    res = _chat(client, h, "what breakfast goes well for this weather under 300?")
    assert res.get("question") is True
    assert "mostly clear" in res["reply"]
    prices = [int(p) for p in re.findall(r"₹(\d+)", res["reply"])]
    assert prices and all(p <= 300 for p in prices)
    assert res["cart"]["items"] == [] and _orders(client, h) == []  # a question stages nothing


def test_weather_suggestion_chip_text_gets_suggestion(client, no_llm, monkeypatch):
    fake = {"city": "Bengaluru", "temperature_c": 19.1, "weather_code": 1,
            "condition": "mostly clear", "precipitation_mm": 0.0}
    monkeypatch.setattr(weather_mod, "get_weather", lambda city: dict(fake))
    h = _user(client)
    res = _chat(client, h, "show weather suggestion")
    assert "mostly clear" in res["reply"]
    # Not just temperatures: a concrete food suggestion follows.
    assert any(w in res["reply"].lower() for w in ("idli", "dosa", "upma", "chaat", "breakfast", "lunch", "dinner", "snack"))


# =========================================================================== 3) chat persistence
def test_chat_history_survives_and_restores_pending_confirmation(client, no_llm):
    h = _user(client)
    staged = _chat(client, h, "dosa")
    tid = staged["thread_id"]

    hist = client.get("/api/chat/history", params={"thread_id": tid}, headers=h).json()
    assert hist["thread_id"] == tid
    assert [m["role"] for m in hist["messages"]] == ["user", "assistant"]
    assert hist["messages"][0]["text"] == "dosa"
    assert "cart preview" in hist["messages"][1]["text"]
    assert hist["messages"][1]["needs_confirmation"] is True
    assert hist["messages"][1]["trace"], "trace steps persist for re-rendering"

    # Latest-thread lookup (what a refresh with a saved thread id effectively does)
    hist2 = client.get("/api/chat/history", headers=h).json()
    assert hist2["thread_id"] == tid and len(hist2["messages"]) == 2

    # The pending confirmation still works after the "refresh".
    placed = _chat(client, h, "yes", thread_id=tid)
    assert placed["order"]["status"] == "PLACED"
    hist3 = client.get("/api/chat/history", params={"thread_id": tid}, headers=h).json()
    assert [m["role"] for m in hist3["messages"]] == ["user", "assistant", "user", "assistant"]
    assert hist3["messages"][-1]["needs_confirmation"] is False


def test_chat_history_is_per_user(client, no_llm):
    h1 = _user(client)
    mine = _chat(client, h1, "dosa")
    other = _user(client)
    hist = client.get("/api/chat/history", params={"thread_id": mine["thread_id"]}, headers=other).json()
    assert hist["messages"] == []
    hist_latest = client.get("/api/chat/history", headers=other).json()
    assert hist_latest["messages"] == []


def test_chat_history_streamed_turns_persist_too(client, no_llm):
    h = _user(client)
    with client.stream("POST", "/api/chat/stream", json={"message": "dosa"}, headers=h) as r:
        body = "".join(r.iter_text())
    assert "event: thread" in body
    hist = client.get("/api/chat/history", headers=h).json()
    assert [m["role"] for m in hist["messages"]] == ["user", "assistant"]


# =========================================================================== 4) agent behaviour
def test_question_about_dish_answers_and_stages_nothing(client, no_llm):
    h = _user(client)
    res = _chat(client, h, "what dabeli?")
    assert res.get("question") is True and res["needs_confirmation"] is False
    assert "dabeli" in res["reply"].lower()
    assert re.search(r"₹\d+", res["reply"]), "answer should include the real price"
    assert res["cart"]["items"] == [] and _orders(client, h) == []


def test_question_with_typo_answers_about_biryani(client, no_llm):
    h = _user(client)  # veg, Bengaluru: biryani dishes exist but are nonveg there
    res = _chat(client, h, "what type of briyani you have?")
    assert res.get("question") is True
    assert res["cart"]["items"] == [] and _orders(client, h) == []
    low = res["reply"].lower()
    assert "briyani" in low and ("biryani" in low or "not safe" in low)


def test_cart_question_keeps_pending_confirmation_alive(client, no_llm):
    h = _user(client)
    staged = _chat(client, h, "dosa")
    dish_name = staged["cart"]["items"][0]["name"]
    res = _chat(client, h, "what is in my cart?", thread_id=staged["thread_id"])
    assert res.get("question") is True and dish_name in res["reply"]
    assert res["state"].get("pending_confirmation_id") == staged["confirmation_id"]
    placed = _chat(client, h, "yes", thread_id=staged["thread_id"])
    assert placed["order"]["status"] == "PLACED"


def test_ambiguous_hot_asks_instead_of_random_dish(client, no_llm):
    h = _user(client)
    res = _chat(client, h, "I want something hot to eat")
    assert res["clarifying"] is True and res["needs_confirmation"] is False
    assert "spicy" in res["reply"].lower() and "served hot" in res["reply"].lower()
    assert res["cart"]["items"] == [] and _orders(client, h) == []


def test_unrecognized_request_clarifies_instead_of_staging_random_dish(client, no_llm):
    h = _user(client)
    res = _chat(client, h, "feed me something surprising please")
    assert res["cart"]["items"] == [] and _orders(client, h) == []
    assert res["needs_confirmation"] is False


def test_llm_wording_used_when_valid_and_rejected_when_hallucinating(client, no_llm, monkeypatch):
    h = _user(client)
    monkeypatch.setattr("twiggy.llm.word_reply",
                        lambda ctx: "Of course! Here is what I found for you, fresh from the menu.")
    res = _chat(client, h, "what dabeli?")
    assert res["reply"].startswith("Of course!"), res["reply"]

    h2 = _user(client)
    monkeypatch.setattr("twiggy.llm.word_reply",
                        lambda ctx: "The Dabeli costs just ₹9999 and your order has been placed!")
    res2 = _chat(client, h2, "what dabeli?")
    assert "9999" not in res2["reply"] and "placed" not in res2["reply"].lower()
    assert "dabeli" in res2["reply"].lower()  # deterministic draft kept


def test_spicy_then_under_200_combines_via_partial_context(client, no_llm):
    h = _user(client)
    first = _chat(client, h, "spicy")
    assert first["clarifying"] is True and first["cart"]["items"] == []
    assert first["state"]["partial"] == {"spice_min": 3}
    second = _chat(client, h, "under 200", thread_id=first["thread_id"])
    assert second["needs_confirmation"] is True
    item = second["cart"]["items"][0]
    assert item["spice_level"] >= 3 and item["line_total"] <= 200


def test_hot_then_spicy_stages_spicy_dish(client, no_llm):
    h = _user(client)
    first = _chat(client, h, "I want something hot to eat")
    assert first["clarifying"] is True
    second = _chat(client, h, "spicy", thread_id=first["thread_id"])
    assert second["needs_confirmation"] is True
    assert second["cart"]["items"][0]["spice_level"] >= 3


def test_restaurant_question_lists_restaurants_not_dishes(client, no_llm):
    h = _user(client, city="Chennai")
    res = _chat(client, h, "what are hotel, restaurants is connected with you?")
    assert res.get("question") is True
    assert res["cart"]["items"] == [] and _orders(client, h) == []
    # Restaurant names from the Chennai catalogue appear; dish-list format does not.
    assert "—" in res["reply"] and "★" in res["reply"]
    assert "you can order from" in res["reply"]


def test_remove_by_partial_name_works_first_time(client, no_llm):
    h = _user(client)
    staged = _chat(client, h, "dosa")
    removed = _chat(client, h, "remove dosa", thread_id=staged["thread_id"])
    assert removed["reply"].startswith("Removed")
    assert removed["cart"]["items"] == []
    dead = _chat(client, h, "yes", thread_id=removed["thread_id"])
    assert "order" not in dead and _orders(client, h) == []


def test_remove_unknown_item_says_so_instead_of_repreview(client, no_llm):
    h = _user(client)
    staged = _chat(client, h, "dosa")
    res = _chat(client, h, "remove pizza", thread_id=staged["thread_id"])
    assert res["needs_confirmation"] is False
    assert "didn't find" in res["reply"].lower()
    assert res["cart"]["items"]  # unchanged, honestly reported


def test_cross_city_named_restaurant_stages_named_dish_with_disclosure(client, no_llm):
    h = _user(client, city="Chennai")  # veg, peanut allergen (file default)
    res = _chat(client, h, "order 21 fruit custards from Desi Cafe 55")
    assert res["needs_confirmation"] is True
    item = res["cart"]["items"][0]
    assert item["name"] == "Fruit Custard" and item["quantity"] == 21
    assert "Bengaluru" in res["reply"]  # cross-city disclosure


def test_llm_merge_rejects_hallucinated_constraints(monkeypatch):
    from twiggy.agent import _merge_llm, parse_intent

    def fake_extract(text, profile):
        return {"max_budget": 500, "cuisine": "Martian", "max_eta_minutes": 30,
                "quantity": 21, "dish_keywords": ["custard"], "is_vague": False}

    monkeypatch.setattr("twiggy.llm.extract_intent", fake_extract)
    intent = _merge_llm(parse_intent("order 21 fruit custards from Desi Cafe 55"),
                        "order 21 fruit custards from Desi Cafe 55", {})
    assert intent["max_budget"] is None, "500 was never stated by the user"
    assert intent["cuisine"] is None, "Martian is not a cuisine"
    assert intent["max_eta"] is None, "no minutes stated in the text"
    assert intent["quantity"] == 21, "21 IS stated in the text"
    assert "custard" in intent["keywords"]


def test_llm_merge_accepts_stated_numbers(monkeypatch):
    from twiggy.agent import _merge_llm, parse_intent

    def fake_extract(text, profile):
        return {"max_eta_minutes": 30, "cuisine": "south indian"}

    monkeypatch.setattr("twiggy.llm.extract_intent", fake_extract)
    intent = _merge_llm(parse_intent("dosa in 30 minutes"), "dosa in 30 minutes", {})
    assert intent["max_eta"] == 30
    assert intent["cuisine"] == "South Indian"


def test_substituted_dish_is_disclosed(client, no_llm):
    # Delhi has no biryani-named dishes in this dataset: an explicit order
    # stages a safe substitute, but the reply must say so (no silent swap).
    h = _user(client, diet="nonveg", city="Delhi")
    res = _chat(client, h, "order biryani for two")
    assert res["needs_confirmation"] is True
    assert "couldn't find" in res["reply"].lower() or "instead" in res["reply"].lower()
    assert res["cart"]["items"][0]["safe_for_user"] is True
