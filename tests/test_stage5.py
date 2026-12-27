"""Stage 5 gates: Genie agent — SSE streaming trace, clarifying questions and
their follow-ups, multi-turn cart edits, and the confirmation state machine."""

import json

import pytest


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
    r = client.get("/api/orders", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def _parse_sse(text):
    events = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        evt, data_str = None, ""
        for line in block.splitlines():
            if line.startswith("event:"):
                evt = line[6:].strip()
            elif line.startswith("data:"):
                data_str += line[5:].strip()
        events.append((evt, json.loads(data_str) if data_str else None))
    return events


@pytest.fixture()
def no_llm(monkeypatch):
    """Deterministic rule parser only (same as the Stage 4 chat tests)."""
    monkeypatch.setattr("twiggy.llm.extract_intent", lambda text, profile: None)
    monkeypatch.setattr("twiggy.llm.word_reply", lambda context: None)


# =========================================================================== SSE contract
def test_sse_stream_event_order_trace_tokens_done_thread(client, no_llm):
    h = _user(client)
    with client.stream("POST", "/api/chat/stream", json={"message": "dosa"}, headers=h) as r:
        assert r.status_code == 200
        assert "text/event-stream" in r.headers["content-type"]
        events = _parse_sse("".join(r.iter_text()))

    kinds = [e for e, _ in events]
    assert kinds[0] == "trace"
    assert kinds[-2:] == ["done", "thread"]
    assert kinds.count("done") == 1 and kinds.count("thread") == 1
    token_idx = [i for i, k in enumerate(kinds) if k == "token"]
    trace_idx = [i for i, k in enumerate(kinds) if k == "trace"]
    assert token_idx and max(trace_idx) < min(token_idx), "all traces stream before reply tokens"
    assert all(k in ("trace", "token", "done", "thread") for k in kinds)

    trace = [d for e, d in events if e == "trace"]
    assert trace and all("tool" in t and "summary" in t for t in trace)
    assert any(t["tool"] == "search_restaurants" for t in trace)
    assert any(t["tool"] == "add_to_cart" for t in trace)
    assert any(t["tool"] == "preview_order" for t in trace)

    reply = "".join(d["text"] for e, d in events if e == "token")
    assert "cart preview" in reply and 'Reply "yes"' in reply

    done = next(d for e, d in events if e == "done")
    assert {"cart", "state", "needs_confirmation", "confirmation_id", "order"} <= set(done)
    assert done["needs_confirmation"] is True and done["order"] is None
    assert done["confirmation_id"]
    assert done["state"]["pending_confirmation_id"] == done["confirmation_id"]
    assert done["cart"]["items"] and done["cart"]["items"][0]["safe_for_user"] is True

    thread_id = next(d for e, d in events if e == "thread")["thread_id"]
    assert thread_id
    # The streamed thread is the same server-side conversation the REST chat uses.
    placed = _chat(client, h, "yes", thread_id=thread_id)
    assert placed["order"]["status"] == "PLACED"
    assert len(_orders(client, h)) == 1


def test_sse_clarifying_turn_done_payload(client, no_llm):
    h = _user(client)
    with client.stream("POST", "/api/chat/stream", json={"message": "something nice"}, headers=h) as r:
        events = _parse_sse("".join(r.iter_text()))
    kinds = [e for e, _ in events]
    assert kinds[-2:] == ["done", "thread"] and "token" in kinds
    done = next(d for e, d in events if e == "done")
    assert done["needs_confirmation"] is False
    assert done["confirmation_id"] is None and done["order"] is None
    assert done["cart"]["items"] == []
    assert done["state"]["awaiting"] == "preference"


def test_sse_domain_error_emits_error_event_and_no_done(client, no_llm):
    # Nonveg dish in cart, profile switched to veg, edit forces a preview that
    # the guardrail refuses -> handle() raises DomainError -> SSE error event.
    h = _user(client, diet="nonveg")
    assert client.post("/api/cart/items", json={"dish_id": "D0002"}, headers=h).status_code == 200
    assert client.put("/api/profile", json={"diet": "veg"}, headers=h).status_code == 200

    with client.stream("POST", "/api/chat/stream", json={"message": "make it two"}, headers=h) as r:
        assert r.status_code == 200
        events = _parse_sse("".join(r.iter_text()))
    assert [e for e, _ in events] == ["error"]
    assert events[0][1]["code"] == "GUARDRAIL_VIOLATION"
    assert "Chettinad Chicken" in events[0][1]["message"]
    assert _orders(client, h) == []


# =========================================================================== clarifying questions + follow-ups
def test_vague_request_asks_once_then_followup_stages_dish(client, no_llm):
    h = _user(client)
    first = _chat(client, h, "something nice")
    assert first["clarifying"] is True and first["needs_confirmation"] is False
    assert first["cart"]["items"] == [] and _orders(client, h) == []
    assert first["state"]["awaiting"] == "preference"
    assert "What are you in the mood for" in first["reply"]

    follow = _chat(client, h, "dosa", thread_id=first["thread_id"])
    assert follow["needs_confirmation"] is True
    assert "awaiting" not in follow["state"], "the parked question must be consumed"
    items = follow["cart"]["items"]
    assert items and items[0]["quantity"] == 1
    assert all(i["veg_type"] == "veg" and i["safe_for_user"] for i in items)
    assert _orders(client, h) == []

    placed = _chat(client, h, "yes", thread_id=follow["thread_id"])
    assert placed["order"]["status"] == "PLACED"


def test_make_it_two_on_empty_cart_followup_uses_quantity_two(client, no_llm):
    h = _user(client)
    first = _chat(client, h, "make it two")
    assert first["clarifying"] is True and first["cart"]["items"] == []
    assert first["state"]["awaiting"] == "what_qty"
    assert first["state"]["pending_qty"] == 2
    assert "Two of what?" in first["reply"]

    follow = _chat(client, h, "dosa", thread_id=first["thread_id"])
    assert follow["needs_confirmation"] is True
    item = follow["cart"]["items"][0]
    assert item["quantity"] == 2
    assert item["line_total"] == 2 * item["price"]
    assert "awaiting" not in follow["state"] and "pending_qty" not in follow["state"]

    placed = _chat(client, h, "yes", thread_id=follow["thread_id"])
    assert placed["order"]["total"] == 2 * item["price"]


def test_make_it_two_still_vague_followup_keeps_pending_quantity(client, no_llm):
    h = _user(client)
    first = _chat(client, h, "make it two")
    vague_again = _chat(client, h, "something nice", thread_id=first["thread_id"])
    assert vague_again["clarifying"] is True
    assert vague_again["state"]["awaiting"] == "what_qty"
    assert vague_again["state"]["pending_qty"] == 2
    assert _orders(client, h) == []

    dish = _chat(client, h, "dosa", thread_id=vague_again["thread_id"])
    assert dish["cart"]["items"][0]["quantity"] == 2


# =========================================================================== multi-turn edits
def test_edit_invalidates_stale_confirmation_and_cart_stays_in_sync(client, no_llm):
    h = _user(client)
    staged = _chat(client, h, "dosa")
    c1 = staged["confirmation_id"]
    assert staged["state"]["pending_confirmation_id"] == c1
    # Cart panel source of truth matches what the agent reported.
    assert client.get("/api/cart", headers=h).json()["total"] == staged["cart"]["total"]

    edited = _chat(client, h, "make it two", thread_id=staged["thread_id"])
    assert edited["needs_confirmation"] is True
    c2 = edited["confirmation_id"]
    assert c2 != c1
    assert edited["cart"]["items"][0]["quantity"] == 2
    assert any(t["tool"] == "update_quantity" for t in edited["trace"])
    cart_now = client.get("/api/cart", headers=h).json()
    assert cart_now["total"] == edited["cart"]["total"] and cart_now["items"][0]["quantity"] == 2

    # The pre-edit confirmation id is dead: REST place must refuse it, nothing ordered.
    stale = client.post("/api/orders", json={"confirmation_id": c1}, headers=h)
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "CONFIRMATION_USED"
    assert _orders(client, h) == []

    placed = _chat(client, h, "yes", thread_id=edited["thread_id"])
    assert placed["order"]["status"] == "PLACED"
    assert placed["order"]["total"] == edited["cart"]["total"]
    # The id the chat just consumed cannot be replayed through REST either.
    replay = client.post("/api/orders", json={"confirmation_id": c2}, headers=h)
    assert replay.status_code == 409 and replay.json()["detail"]["code"] == "CONFIRMATION_USED"
    assert len(_orders(client, h)) == 1


def test_remove_edit_empties_cart_and_kills_pending_confirmation(client, no_llm):
    h = _user(client)
    staged = _chat(client, h, "dosa")
    c1 = staged["confirmation_id"]
    name = staged["cart"]["items"][0]["name"]

    removed = _chat(client, h, f"remove {name}", thread_id=staged["thread_id"])
    assert removed["reply"].startswith("Removed")
    assert removed["cart"]["items"] == [] and removed["needs_confirmation"] is False
    assert not removed["state"].get("pending_confirmation_id")
    assert any(t["tool"] == "remove_from_cart" for t in removed["trace"])

    dead = client.post("/api/orders", json={"confirmation_id": c1}, headers=h)
    assert dead.status_code == 409
    assert dead.json()["detail"]["code"] in ("CART_CHANGED", "CONFIRMATION_USED")

    # A bare "yes" afterwards must not resurrect the removed order.
    after = _chat(client, h, "yes", thread_id=removed["thread_id"])
    assert after["needs_confirmation"] is False and "order" not in after
    assert _orders(client, h) == []


def test_swap_edit_replaces_dish_and_repreviews(client, no_llm):
    h = _user(client)
    assert client.post("/api/cart/items", json={"dish_id": "D0008"}, headers=h).status_code == 200

    swapped = _chat(client, h, "swap it")
    assert swapped["needs_confirmation"] is True
    items = swapped["cart"]["items"]
    assert items and items[0]["id"] != "D0008"
    assert items[0]["safe_for_user"] is True
    assert any(t["tool"] == "swap" for t in swapped["trace"])
    # Server cart agrees with the agent's reported cart.
    assert client.get("/api/cart", headers=h).json()["items"][0]["id"] == items[0]["id"]

    placed = _chat(client, h, "yes", thread_id=swapped["thread_id"])
    assert placed["order"]["status"] == "PLACED" and placed["order"]["items"][0]["dish_id"] != "D0008"


# =========================================================================== confirmation flow
def test_no_declines_and_keeps_cart_then_fresh_stage_places_with_yeah(client, no_llm):
    h = _user(client)
    staged = _chat(client, h, "dosa")
    item_before = staged["cart"]["items"][0]

    declined = _chat(client, h, "no", thread_id=staged["thread_id"])
    assert declined["needs_confirmation"] is False and "order" not in declined
    assert declined["state"].get("pending_confirmation_id") is None
    assert declined["cart"]["items"][0]["id"] == item_before["id"]  # cart untouched
    assert _orders(client, h) == []

    restaged = _chat(client, h, "dosa", thread_id=declined["thread_id"])
    assert restaged["needs_confirmation"] is True
    assert restaged["confirmation_id"] != staged["confirmation_id"]

    placed = _chat(client, h, "yeah", thread_id=restaged["thread_id"])
    assert placed["order"]["status"] == "PLACED"
    assert len(_orders(client, h)) == 1


def test_placed_order_clears_cart_and_pending_state(client, no_llm):
    h = _user(client)
    staged = _chat(client, h, "dosa")
    placed = _chat(client, h, "yes", thread_id=staged["thread_id"])
    assert placed["cart"]["items"] == []
    assert placed["state"].get("pending_confirmation_id") is None
    assert placed["state"].get("last_order_id") == placed["order"]["id"]
    assert client.get("/api/cart", headers=h).json()["items"] == []
