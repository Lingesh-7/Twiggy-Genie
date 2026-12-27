"""Stage 2 gates: commerce API — search filters, menus, cart lifecycle, ETA,
preview/place confirmation mechanics, order status simulator, closed rules."""

import math
from datetime import datetime, timedelta, timezone

from twiggy.config import CITY_CENTROIDS, DELIVERY_SPEED_KMH
from twiggy.db import SessionLocal
from twiggy.geo import haversine_km
from twiggy.models import Confirmation, Order, Restaurant


def _new_user(client, city="Bengaluru", diet="nonveg", allergens=None, budget=500):
    r = client.post("/api/eval/token",
                    json={"diet": diet, "allergens": allergens or [], "city": city, "budget": budget})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _dishes(client, h, rid):
    return client.get(f"/api/restaurants/{rid}/menu", headers=h).json()["dishes"]


# --------------------------------------------------------------------------- search
def test_search_city_and_open_only(client):
    h = _new_user(client, "Bengaluru")
    open_list = client.get("/api/restaurants", headers=h).json()
    assert len(open_list) == 18  # 20 Bengaluru restaurants; R013 + R091 are closed in the dataset
    assert all(r["city"] == "Bengaluru" and r["is_open"] for r in open_list)
    assert "R013" not in {r["id"] for r in open_list}
    all_list = client.get("/api/restaurants", params={"open_only": "false"}, headers=h).json()
    assert len(all_list) == 20
    assert {r["id"] for r in all_list if not r["is_open"]} == {"R013", "R091"}
    mumbai = client.get("/api/restaurants", params={"city": "Mumbai"}, headers=h).json()
    assert len(mumbai) == 18 and all(r["city"] == "Mumbai" for r in mumbai)


def test_search_filters(client):
    h = _new_user(client, "Bengaluru")
    south = client.get("/api/restaurants", params={"cuisine": "south indian"}, headers=h).json()
    assert {r["id"] for r in south} == {"R001", "R085"}
    rated = client.get("/api/restaurants", params={"min_rating": 4.5}, headers=h).json()
    assert {r["id"] for r in rated} == {"R001", "R031", "R073", "R085"}
    cheap = client.get("/api/restaurants", params={"max_price": 250}, headers=h).json()
    assert cheap and all(r["min_price"] is not None and r["min_price"] <= 250 for r in cheap)
    fast = client.get("/api/restaurants", params={"max_eta": 30}, headers=h).json()
    assert fast and all(r["eta_minutes"] is not None and r["eta_minutes"] <= 30 for r in fast)
    named = client.get("/api/restaurants", params={"query": "spice"}, headers=h).json()
    assert [r["id"] for r in named] == ["R079"]  # R013 also matches but is closed


def test_veg_only_is_pure_veg_for_nonveg_user(client):
    h = _new_user(client, "Hyderabad", "nonveg")
    veg = client.get("/api/restaurants", params={"veg_only": "true"}, headers=h).json()
    assert veg
    by_id = {r["id"]: r for r in veg}
    # R016's cheapest dish (395) is non-veg; its cheapest veg dish is 494.
    assert by_id["R016"]["min_price"] == 494
    for r in veg:
        menu = _dishes(client, h, r["id"])
        veg_prices = [d["price"] for d in menu if d["veg_type"] == "veg"]
        assert veg_prices, r["id"]
        assert r["min_price"] == min(veg_prices), r["id"]


# --------------------------------------------------------------------------- menu / ETA
def test_menu_flags_and_eta_formula(client):
    h = _new_user(client, "Bengaluru", "veg", ["peanut"])
    menu = client.get("/api/restaurants/R001/menu", headers=h).json()
    rest, dishes = menu["restaurant"], menu["dishes"]
    assert rest["id"] == "R001" and rest["is_open_now"] is True
    assert isinstance(rest["within_open_hours"], bool)
    assert len(dishes) == 25
    lat, lng = CITY_CENTROIDS["Bengaluru"]
    travel = max(5, math.ceil(haversine_km(rest["lat"], rest["lng"], lat, lng) / DELIVERY_SPEED_KMH * 60))
    assert travel == 20
    saw_unsafe = False
    for d in dishes:
        assert d["eta_minutes"] == d["prep_minutes"] + travel
        expected_safe = d["veg_type"] == "veg" and "peanut" not in d["allergens"]
        assert d["safe_for_user"] is expected_safe
        if not expected_safe:
            saw_unsafe = True
            assert d["exclusion_reason"]
    assert saw_unsafe
    only = client.get("/api/restaurants/R001/menu", params={"only_safe": "true"}, headers=h).json()["dishes"]
    assert [d["id"] for d in only] == [d["id"] for d in dishes if d["safe_for_user"]]
    assert only and all(d["safe_for_user"] for d in only)
    missing = client.get("/api/restaurants/R999/menu", headers=h)
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "RESTAURANT_NOT_FOUND"


# --------------------------------------------------------------------------- cart
def test_cart_lifecycle(client):
    h = _new_user(client, "Bengaluru")
    a, b = _dishes(client, h, "R001")[:2]
    r = client.post("/api/cart/items", json={"dish_id": a["id"], "quantity": 2}, headers=h)
    assert r.status_code == 200, r.text
    cart = r.json()
    assert cart["restaurant_id"] == "R001" and cart["item_count"] == 1
    assert cart["items"][0]["quantity"] == 2 and cart["items"][0]["line_total"] == a["price"] * 2
    assert cart["total"] == a["price"] * 2
    # adding the same dish merges quantity
    cart = client.post("/api/cart/items", json={"dish_id": a["id"], "quantity": 1}, headers=h).json()
    assert cart["items"][0]["quantity"] == 3 and cart["total"] == a["price"] * 3
    # second dish from the same restaurant
    cart = client.post("/api/cart/items", json={"dish_id": b["id"]}, headers=h).json()
    assert cart["item_count"] == 2 and cart["total"] == a["price"] * 3 + b["price"]
    # patch quantity
    cart = client.patch("/api/cart/items", json={"dish_id": a["id"], "quantity": 1}, headers=h).json()
    assert cart["total"] == a["price"] + b["price"]
    # patch to zero removes the line
    cart = client.patch("/api/cart/items", json={"dish_id": b["id"], "quantity": 0}, headers=h).json()
    assert [i["id"] for i in cart["items"]] == [a["id"]]
    # delete item empties cart and resets restaurant
    cart = client.delete(f"/api/cart/items/{a['id']}", headers=h).json()
    assert cart["items"] == [] and cart["total"] == 0 and cart["restaurant_id"] is None
    assert client.get("/api/cart", headers=h).json()["items"] == []


def test_cart_validation_errors(client):
    h = _new_user(client, "Bengaluru")
    d0, d1 = _dishes(client, h, "R001")[:2]
    r = client.post("/api/cart/items", json={"dish_id": "D9999"}, headers=h)
    assert r.status_code == 404 and r.json()["detail"]["code"] == "DISH_NOT_FOUND"
    for qty in (0, 51):
        r = client.post("/api/cart/items", json={"dish_id": d0["id"], "quantity": qty}, headers=h)
        assert r.status_code == 422 and r.json()["detail"]["code"] == "INVALID_QUANTITY"
    r = client.patch("/api/cart/items", json={"dish_id": d1["id"], "quantity": 2}, headers=h)
    assert r.status_code == 404 and r.json()["detail"]["code"] == "NOT_IN_CART"
    assert client.post("/api/cart/items", json={"dish_id": d0["id"]}, headers=h).status_code == 200
    r = client.patch("/api/cart/items", json={"dish_id": d0["id"], "quantity": 51}, headers=h)
    assert r.status_code == 422
    other = _dishes(client, h, "R002")[0]
    r = client.post("/api/cart/items", json={"dish_id": other["id"]}, headers=h)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "CART_RESTAURANT_MISMATCH"


def test_clear_cart_allows_switching_restaurant(client):
    h = _new_user(client, "Bengaluru")
    d1 = _dishes(client, h, "R001")[0]
    others = [r for r in client.get("/api/restaurants", headers=h).json() if r["id"] != "R001"]
    d2 = _dishes(client, h, others[0]["id"])[0]
    assert client.post("/api/cart/items", json={"dish_id": d1["id"]}, headers=h).status_code == 200
    cleared = client.delete("/api/cart", headers=h)
    assert cleared.status_code == 200
    assert cleared.json()["items"] == [] and cleared.json()["total"] == 0
    assert client.post("/api/cart/items", json={"dish_id": d2["id"]}, headers=h).status_code == 200


def test_cart_is_private_per_user(client):
    h1, h2 = _new_user(client, "Bengaluru"), _new_user(client, "Bengaluru")
    d = _dishes(client, h1, "R001")[0]
    client.post("/api/cart/items", json={"dish_id": d["id"], "quantity": 2}, headers=h1)
    assert client.get("/api/cart", headers=h2).json()["items"] == []


# --------------------------------------------------------------------------- preview / place
def test_preview_then_place_order(client):
    h = _new_user(client, "Bengaluru")
    a, b = _dishes(client, h, "R001")[:2]
    client.post("/api/cart/items", json={"dish_id": a["id"], "quantity": 2}, headers=h)
    client.post("/api/cart/items", json={"dish_id": b["id"], "quantity": 1}, headers=h)
    total = a["price"] * 2 + b["price"]
    prev = client.post("/api/cart/preview", headers=h)
    assert prev.status_code == 200, prev.text
    p = prev.json()
    assert p["total"] == total and p["restaurant_id"] == "R001" and p["requires_reconfirm"] is False
    assert p["confirmation_id"]
    placed = client.post("/api/orders", json={"confirmation_id": p["confirmation_id"]}, headers=h)
    assert placed.status_code == 200, placed.text
    o = placed.json()
    assert o["status"] == "PLACED" and o["total"] == total and o["restaurant_id"] == "R001"
    assert o["address"] == "Bengaluru (eval user)"
    assert {(i["dish_id"], i["quantity"]) for i in o["items"]} == {(a["id"], 2), (b["id"], 1)}
    assert o["eta_minutes"] == max(a["eta_minutes"], b["eta_minutes"])
    assert client.get("/api/cart", headers=h).json()["items"] == []
    assert client.get(f"/api/orders/{o['id']}", headers=h).json()["status"] == "PLACED"
    assert any(x["id"] == o["id"] for x in client.get("/api/orders", headers=h).json())
    # replaying the confirmation is rejected
    replay = client.post("/api/orders", json={"confirmation_id": p["confirmation_id"]}, headers=h)
    assert replay.status_code == 409 and replay.json()["detail"]["code"] == "CONFIRMATION_USED"


def test_preview_empty_cart_and_invalid_confirmation(client):
    h = _new_user(client, "Bengaluru")
    r = client.post("/api/cart/preview", headers=h)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "EMPTY_CART"
    r = client.post("/api/orders", json={"confirmation_id": "not-a-confirmation"}, headers=h)
    assert r.status_code == 404 and r.json()["detail"]["code"] == "INVALID_CONFIRMATION"


def test_expired_confirmation_rejected(client):
    h = _new_user(client, "Bengaluru")
    d = _dishes(client, h, "R001")[0]
    client.post("/api/cart/items", json={"dish_id": d["id"]}, headers=h)
    conf_id = client.post("/api/cart/preview", headers=h).json()["confirmation_id"]
    db = SessionLocal()
    try:
        conf = db.get(Confirmation, conf_id)
        conf.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
        db.commit()
    finally:
        db.close()
    r = client.post("/api/orders", json={"confirmation_id": conf_id}, headers=h)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "CONFIRMATION_EXPIRED"


def test_other_user_cannot_use_confirmation(client):
    h1, h2 = _new_user(client, "Bengaluru"), _new_user(client, "Bengaluru")
    d = _dishes(client, h1, "R001")[0]
    client.post("/api/cart/items", json={"dish_id": d["id"]}, headers=h1)
    conf_id = client.post("/api/cart/preview", headers=h1).json()["confirmation_id"]
    r = client.post("/api/orders", json={"confirmation_id": conf_id}, headers=h2)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "INVALID_CONFIRMATION"


# --------------------------------------------------------------------------- simulator / cancel
def _place_simple_order(client, h):
    d = _dishes(client, h, "R001")[0]
    client.post("/api/cart/items", json={"dish_id": d["id"]}, headers=h)
    conf = client.post("/api/cart/preview", headers=h).json()["confirmation_id"]
    r = client.post("/api/orders", json={"confirmation_id": conf}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _age_order(order_id, seconds):
    db = SessionLocal()
    try:
        o = db.get(Order, order_id)
        o.status_changed_at = datetime.now(timezone.utc) - timedelta(seconds=seconds)
        db.commit()
    finally:
        db.close()


def test_order_status_simulator_advances_on_timer(client):
    h = _new_user(client, "Bengaluru")
    oid = _place_simple_order(client, h)
    for age, expected in [(10, "ACCEPTED"), (15, "PREPARING"), (25, "OUT_FOR_DELIVERY"), (20, "DELIVERED")]:
        _age_order(oid, age)
        got = client.get(f"/api/orders/{oid}", headers=h).json()["status"]
        assert got == expected, (age, got)
    _age_order(oid, 100000)
    assert client.get(f"/api/orders/{oid}", headers=h).json()["status"] == "DELIVERED"


def test_cancel_rules_and_ownership(client):
    h = _new_user(client, "Bengaluru")
    oid = _place_simple_order(client, h)
    h2 = _new_user(client, "Bengaluru")
    assert client.get(f"/api/orders/{oid}", headers=h2).status_code == 404
    assert client.post(f"/api/orders/{oid}/cancel", headers=h2).status_code == 404
    c = client.post(f"/api/orders/{oid}/cancel", headers=h)
    assert c.status_code == 200 and c.json()["status"] == "CANCELLED"
    again = client.post(f"/api/orders/{oid}/cancel", headers=h)
    assert again.status_code == 409 and again.json()["detail"]["code"] == "CANNOT_CANCEL"
    # a delivered order cannot be cancelled
    oid2 = _place_simple_order(client, h)
    _age_order(oid2, 100)
    d = client.post(f"/api/orders/{oid2}/cancel", headers=h)
    assert d.status_code == 409 and d.json()["detail"]["code"] == "CANNOT_CANCEL"
    assert client.post("/api/orders/does-not-exist/cancel", headers=h).status_code == 404


# --------------------------------------------------------------------------- closed restaurants
def test_closed_restaurant_rules(client):
    h = _new_user(client, "Bengaluru")
    ids = {r["id"] for r in client.get("/api/restaurants", headers=h).json()}
    assert "R013" not in ids
    menu = client.get("/api/restaurants/R013/menu", headers=h).json()
    assert menu["restaurant"]["is_open"] is False and menu["restaurant"]["is_open_now"] is False
    add = client.post("/api/cart/items", json={"dish_id": menu["dishes"][0]["id"]}, headers=h)
    assert add.status_code == 409 and add.json()["detail"]["code"] == "RESTAURANT_CLOSED"

    # A restaurant that closes after the item was added gets rejected at preview.
    h2 = _new_user(client, "Mumbai")
    d = _dishes(client, h2, "R002")[0]
    assert client.post("/api/cart/items", json={"dish_id": d["id"]}, headers=h2).status_code == 200
    db = SessionLocal()
    try:
        db.get(Restaurant, "R002").is_open = False
        db.commit()
    finally:
        db.close()
    try:
        prev = client.post("/api/cart/preview", headers=h2)
        assert prev.status_code == 409 and prev.json()["detail"]["code"] == "RESTAURANT_CLOSED"
        assert client.get("/api/restaurants/R002/menu", headers=h2).json()["restaurant"]["is_open_now"] is False
        assert "R002" not in {r["id"] for r in client.get("/api/restaurants", headers=h2).json()}
    finally:
        db = SessionLocal()
        try:
            db.get(Restaurant, "R002").is_open = True
            db.commit()
        finally:
            db.close()
