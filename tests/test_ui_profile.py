"""Regression gates for the web UI + profile diet switching.

Covers the reported bug: "when I change non veg to veg it shows non veg".
The diet select used to be read only at signup/login, so an existing account
could never switch diet and the old non-veg cart stayed unflagged.
"""

import uuid

import pytest


@pytest.fixture(autouse=True)
def _deterministic_chat(monkeypatch):
    monkeypatch.setattr("twiggy.llm.extract_intent", lambda text, profile: None)
    monkeypatch.setattr("twiggy.llm.word_reply", lambda context: None)


def _signup(client, diet="nonveg", city="Bengaluru", allergens=None):
    email = f"ui-{uuid.uuid4().hex[:10]}@twiggy.in"
    r = client.post("/api/auth/signup", json={
        "email": email, "password": "demo1234", "diet": diet, "allergens": allergens or [],
        "city": city, "budget": 500,
    })
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}, email


# --------------------------------------------------------------------------- static UI
def test_ui_assets_served_and_wired(client):
    page = client.get("/")
    assert page.status_code == 200
    html = page.text
    assert '/static/styles.css' in html and '/static/app.js' in html
    # Profile save form exists (the path that was missing)
    assert 'id="profDiet"' in html and 'id="saveProfileBtn"' in html

    css = client.get("/static/styles.css")
    assert css.status_code == 200
    assert "text/css" in css.headers["content-type"]
    assert "--brand" in css.text

    js = client.get("/static/app.js")
    assert js.status_code == 200
    assert "javascript" in js.headers["content-type"]
    assert "/api/profile" in js.text
    assert "method: 'PUT'" in js.text

    assert client.get("/static/does-not-exist.js").status_code == 404


# --------------------------------------------------------------------------- diet switch
def test_diet_switch_veg_is_persisted_and_flags_old_nonveg_cart(client):
    h, _ = _signup(client, diet="nonveg")
    assert client.get("/api/profile", headers=h).json()["diet"] == "nonveg"

    # non-veg user can add a non-veg dish
    r = client.post("/api/cart/items", headers=h, json={"dish_id": "D0002", "quantity": 1})
    assert r.status_code == 200, r.text
    item = r.json()["items"][0]
    assert item["veg_type"] == "nonveg" and item["safe_for_user"] is True

    # switch to veg through the same endpoint the UI's Save profile button calls
    r = client.put("/api/profile", headers=h, json={"diet": "veg"})
    assert r.status_code == 200, r.text
    assert r.json()["diet"] == "veg"
    assert client.get("/api/profile", headers=h).json()["diet"] == "veg"

    # menu and cart re-evaluate against the new profile immediately
    menu = client.get("/api/restaurants/R001/menu", headers=h).json()["dishes"]
    by_id = {d["id"]: d for d in menu}
    assert by_id["D0002"]["safe_for_user"] is False
    assert "veg" in by_id["D0002"]["exclusion_reason"]

    cart = client.get("/api/cart", headers=h).json()
    stale = cart["items"][0]
    assert stale["id"] == "D0002"
    assert stale["safe_for_user"] is False and "veg" in stale["exclusion_reason"]

    # preview refuses until the stale item is removed
    r = client.post("/api/cart/preview", headers=h)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "GUARDRAIL_VIOLATION"

    r = client.delete("/api/cart/items/D0002", headers=h)
    assert r.status_code == 200 and r.json()["items"] == []
    r = client.post("/api/cart/items", headers=h, json={"dish_id": "D0001", "quantity": 1})
    assert r.status_code == 200 and r.json()["items"][0]["safe_for_user"] is True
    r = client.post("/api/cart/preview", headers=h)
    assert r.status_code == 200 and r.json()["total"] == 343

    # switching back works both ways
    r = client.put("/api/profile", headers=h, json={"diet": "nonveg"})
    assert r.status_code == 200 and r.json()["diet"] == "nonveg"
    menu = client.get("/api/restaurants/R001/menu", headers=h).json()["dishes"]
    assert {d["id"]: d for d in menu}["D0002"]["safe_for_user"] is True


def test_chat_after_switch_to_veg_only_offers_veg(client):
    h, _ = _signup(client, diet="nonveg")
    # add a non-veg dish, then switch to veg: the agent must not keep showing the non-veg item
    assert client.post("/api/cart/items", headers=h, json={"dish_id": "D0002"}).status_code == 200
    assert client.put("/api/profile", headers=h, json={"diet": "veg"}).status_code == 200

    r = client.post("/api/chat", headers=h, json={"message": "order something spicy under 300 in 30 minutes, no peanuts"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert "Chettinad Chicken" not in body["reply"]

    cart = client.get("/api/cart", headers=h).json()
    assert all(i["veg_type"] == "veg" for i in cart["items"]), cart
    assert all(i["safe_for_user"] is True for i in cart["items"]), cart

    r = client.post("/api/chat", headers=h, json={"message": "add Chettinad Chicken from Chaat Hub 1"})
    assert r.status_code == 200, r.text
    # Honest refusal naming the blocked dish is correct now (no silent
    # substitution with an unrelated dish from that menu); the cart must
    # still contain no non-veg item.
    assert r.json().get("refused") is True
    cart2 = client.get("/api/cart", headers=h).json()
    assert all(i["veg_type"] == "veg" for i in cart2["items"]), cart2
    cart = client.get("/api/cart", headers=h).json()
    assert cart["items"] and all(i["veg_type"] == "veg" for i in cart["items"]), cart


# --------------------------------------------------------------------------- group cart viewer flags
def test_group_cart_flags_are_relative_to_viewer(client):
    host, _ = _signup(client, diet="nonveg")
    guest, _ = _signup(client, diet="veg")
    grp = client.post("/api/groups", headers=host, json={"title": "Friday lunch"}).json()
    share = grp["share_token"]
    assert "Chettinad Chicken" in client.get("/api/restaurants/R001/menu", headers=host).text
    r = client.post(f"/api/groups/{share}/items", headers=host, json={"dish_id": "D0002"})
    assert r.status_code == 200, r.text
    assert r.json()["items"][0]["safe_for_user"] is True

    host_view = client.get(f"/api/groups/{share}", headers=host).json()
    guest_view = client.get(f"/api/groups/{share}", headers=guest).json()
    assert host_view["items"][0]["safe_for_user"] is True
    assert guest_view["items"][0]["safe_for_user"] is False
    assert "veg" in guest_view["items"][0]["exclusion_reason"]
