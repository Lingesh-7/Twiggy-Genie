"""Core contract tests: auth isolation, commerce, confirmation flow, guardrails."""

import pytest


def test_eval_token_shape(client):
    r = client.post("/api/eval/token", json={"diet": "jain", "allergens": [], "city": "Pune", "budget": 500})
    assert r.status_code == 200
    assert set(r.json()) == {"token"}


def test_menu_preserves_dataset_candidate(client, headers):
    r = client.get("/api/restaurants/R001/menu", headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert body["restaurant"]["id"] == "R001"
    assert any(d["id"] == "D0001" for d in body["dishes"])


def test_closed_restaurant_rejects_add(client, headers):
    # R013 is closed in the dataset; find one of its dishes via menu (menu still readable)
    r = client.get("/api/restaurants/R013/menu", headers=headers)
    assert r.status_code == 200
    dish_id = r.json()["dishes"][0]["id"]
    resp = client.post("/api/cart/items", json={"dish_id": dish_id, "quantity": 1}, headers=headers)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "RESTAURANT_CLOSED"


def test_allergen_guardrail_blocks_peanut(client, headers):
    # Veg+peanut user (fixture). Find a Bengaluru peanut dish via safe search on menu of R001.
    menu = client.get("/api/restaurants/R001/menu", headers=headers).json()
    peanut = [d for d in menu["dishes"] if "peanut" in d["allergens"]]
    if not peanut:
        pytest.skip("no peanut dish at R001")
    resp = client.post("/api/cart/items", json={"dish_id": peanut[0]["id"]}, headers=headers)
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "GUARDRAIL_VIOLATION"


def test_diet_guardrail_blocks_nonveg_for_veg_user(client, headers):
    rests = client.get("/api/restaurants", params={"city": "Bengaluru"}, headers=headers).json()
    for rest in rests:
        menu = client.get(f"/api/restaurants/{rest['id']}/menu", headers=headers).json()
        nonveg = [d for d in menu["dishes"] if d["veg_type"] == "nonveg"]
        if nonveg:
            resp = client.post("/api/cart/items", json={"dish_id": nonveg[0]["id"]}, headers=headers)
            assert resp.status_code == 422
            return
    raise AssertionError("no nonveg dish found in Bengaluru menus")


def test_place_requires_confirmation_and_single_use(client, headers):
    menu = client.get("/api/restaurants/R001/menu", headers=headers).json()
    safe = [d for d in menu["dishes"] if d["safe_for_user"]]
    assert safe
    client.post("/api/cart/items", json={"dish_id": safe[0]["id"]}, headers=headers)
    # No confirmation id at all -> rejected
    bad = client.post("/api/orders", json={"confirmation_id": "bogus"}, headers=headers)
    assert bad.status_code in (404, 409)
    preview = client.post("/api/cart/preview", headers=headers).json()
    conf = preview["confirmation_id"]
    placed = client.post("/api/orders", json={"confirmation_id": conf}, headers=headers)
    assert placed.status_code == 200, placed.text
    assert placed.json()["status"] == "PLACED"
    # Replay of the same confirmation must fail
    replay = client.post("/api/orders", json={"confirmation_id": conf}, headers=headers)
    assert replay.status_code == 409


def test_cart_change_invalidates_confirmation(client, headers):
    menu = client.get("/api/restaurants/R001/menu", headers=headers).json()
    safe = [d for d in menu["dishes"] if d["safe_for_user"]]
    client.post("/api/cart/items", json={"dish_id": safe[0]["id"]}, headers=headers)
    conf = client.post("/api/cart/preview", headers=headers).json()["confirmation_id"]
    # Mutate cart after preview
    client.patch("/api/cart/items", json={"dish_id": safe[0]["id"], "quantity": 2}, headers=headers)
    resp = client.post("/api/orders", json={"confirmation_id": conf}, headers=headers)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "CART_CHANGED"


def test_cross_user_isolation(client):
    t1 = client.post("/api/eval/token", json={"diet": "nonveg", "city": "Delhi"}).json()["token"]
    t2 = client.post("/api/eval/token", json={"diet": "nonveg", "city": "Delhi"}).json()["token"]
    h1, h2 = {"Authorization": f"Bearer {t1}"}, {"Authorization": f"Bearer {t2}"}
    rests = client.get("/api/restaurants", params={"city": "Delhi"}, headers=h1).json()
    menu = client.get(f"/api/restaurants/{rests[0]['id']}/menu", headers=h1).json()
    dish = menu["dishes"][0]["id"]
    client.post("/api/cart/items", json={"dish_id": dish}, headers=h1)
    conf = client.post("/api/cart/preview", headers=h1).json()["confirmation_id"]
    # User 2 cannot use user 1's confirmation or see their cart
    assert client.post("/api/orders", json={"confirmation_id": conf}, headers=h2).status_code == 403
    assert client.get("/api/cart", headers=h2).json()["items"] == []


def test_agent_clarifies_when_vague(client, headers):
    r = client.post("/api/chat", json={"message": "something nice"}, headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("clarifying") is True
    assert not body.get("order")


def test_agent_confirms_before_ordering(client, headers):
    r = client.post("/api/chat", json={"message": "order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian"}, headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("needs_confirmation") is True
    assert body["cart"]["total"] <= 300
    assert all("peanut" not in i["allergens"] and i["veg_type"] == "veg" for i in body["cart"]["items"])
    thread_id = body["thread_id"]
    yes = client.post("/api/chat", json={"message": "yes", "thread_id": thread_id}, headers=headers).json()
    assert yes.get("order"), yes
