"""Stage 3 gates: MCP server over Streamable HTTP — auth, tool schemas, all 8
required tools, confirmation flow, guardrails, user isolation, argument validation."""

import json

MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "Host": "127.0.0.1:8000",
}
REQUIRED_TOOLS = {"search_restaurants", "get_menu", "add_to_cart", "view_cart",
                  "preview_order", "place_order", "track_order", "cancel_order"}


def _new_token(client, **profile):
    body = {"diet": "nonveg", "allergens": [], "city": "Bengaluru", "budget": 500}
    body.update(profile)
    r = client.post("/api/eval/token", json=body)
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _rpc(client, token, method, params=None, _id=1):
    headers = dict(MCP_HEADERS)
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    body = {"jsonrpc": "2.0", "id": _id, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp/", json=body, headers=headers)


def _call(client, token, name, args=None, expect_ok=None):
    r = _rpc(client, token, "tools/call", {"name": name, "arguments": {} if args is None else args})
    assert r.status_code == 200, r.text
    body = r.json()["result"]
    payload = json.loads(body["content"][0]["text"])
    if expect_ok is True:
        assert payload.get("ok") is True and body.get("isError") is False, payload
    elif expect_ok is False:
        assert payload.get("ok") is False and body.get("isError") is True, payload
    return payload


def test_mcp_requires_valid_bearer(client):
    init = {"protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "0"}}
    r = _rpc(client, None, "initialize", init)
    assert r.status_code == 401 and "www-authenticate" in r.headers
    for bad in ("not-a-jwt", "eyJhbGciOiJIUzI1NiJ9.bogus.sig"):
        r = _rpc(client, bad, "initialize", init)
        assert r.status_code == 401, bad
    tok = _new_token(client)
    ok = _rpc(client, tok, "initialize", init)
    assert ok.status_code == 200 and ok.json()["result"]["serverInfo"]["name"] == "twiggy-genie"


def test_tools_list_matches_contract(client):
    tok = _new_token(client)
    init = {"protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "0"}}
    assert _rpc(client, tok, "initialize", init).status_code == 200
    r = _rpc(client, tok, "tools/list")
    assert r.status_code == 200
    tools = {t["name"]: t for t in r.json()["result"]["tools"]}
    assert REQUIRED_TOOLS.issubset(set(tools))
    assert tools["get_menu"]["inputSchema"]["required"] == ["restaurant_id"]
    assert tools["place_order"]["inputSchema"]["required"] == ["confirmation_id"]
    assert tools["add_to_cart"]["inputSchema"]["required"] == ["dish_id"]
    assert tools["track_order"]["inputSchema"]["required"] == ["order_id"]
    assert tools["cancel_order"]["inputSchema"]["required"] == ["order_id"]
    assert tools["search_restaurants"]["inputSchema"]["additionalProperties"] is False


def test_full_mcp_ordering_journey(client):
    tok = _new_token(client, diet="veg", allergens=["peanut"], city="Bengaluru")

    found = _call(client, tok, "search_restaurants", {"cuisine": "South Indian"}, expect_ok=True)
    assert {r["id"] for r in found["result"]} == {"R001", "R085"}
    assert all(r["is_open"] for r in found["result"])
    veg = _call(client, tok, "search_restaurants", {"veg_only": True}, expect_ok=True)["result"]
    assert veg and all(r["city"] == "Bengaluru" for r in veg)

    menu = _call(client, tok, "get_menu", {"restaurant_id": "R001"}, expect_ok=True)["result"]
    dishes = menu["dishes"]
    assert len(dishes) == 25
    safe = [d for d in dishes if d["safe_for_user"]]
    peanut = next(d for d in dishes if "peanut" in d["allergens"])
    nonveg = next(d for d in dishes if d["veg_type"] == "nonveg")

    # Guardrails enforced on the MCP path in code
    blocked = _call(client, tok, "add_to_cart", {"dish_id": peanut["id"]}, expect_ok=False)
    assert blocked["error"]["code"] == "GUARDRAIL_VIOLATION"
    blocked = _call(client, tok, "add_to_cart", {"dish_id": nonveg["id"]}, expect_ok=False)
    assert blocked["error"]["code"] == "GUARDRAIL_VIOLATION"

    # Closed restaurant rejected at add
    closed_menu = _call(client, tok, "get_menu", {"restaurant_id": "R013"}, expect_ok=True)["result"]
    assert closed_menu["restaurant"]["is_open_now"] is False
    closed = _call(client, tok, "add_to_cart", {"dish_id": closed_menu["dishes"][0]["id"]}, expect_ok=False)
    assert closed["error"]["code"] == "RESTAURANT_CLOSED"

    # Cart tools: add, view_cart, update_quantity, remove_from_cart
    a, b = safe[0], safe[1]
    cart = _call(client, tok, "add_to_cart", {"dish_id": a["id"], "quantity": 2}, expect_ok=True)["result"]
    assert cart["total"] == a["price"] * 2 and cart["restaurant_id"] == "R001"
    viewed = _call(client, tok, "view_cart", {}, expect_ok=True)["result"]
    assert viewed["items"][0]["id"] == a["id"] and viewed["items"][0]["quantity"] == 2
    updated = _call(client, tok, "update_quantity", {"dish_id": a["id"], "quantity": 3}, expect_ok=True)["result"]
    assert updated["total"] == a["price"] * 3
    removed = _call(client, tok, "remove_from_cart", {"dish_id": a["id"]}, expect_ok=True)["result"]
    assert removed["items"] == []

    # Preview -> place -> track -> cancel (single-use confirmation)
    _call(client, tok, "add_to_cart", {"dish_id": a["id"]}, expect_ok=True)
    _call(client, tok, "add_to_cart", {"dish_id": b["id"]}, expect_ok=True)
    bogus = _call(client, tok, "place_order", {"confirmation_id": "bogus"}, expect_ok=False)
    assert bogus["error"]["code"] == "INVALID_CONFIRMATION"
    preview = _call(client, tok, "preview_order", {}, expect_ok=True)["result"]
    assert preview["confirmation_id"] and preview["total"] == a["price"] + b["price"]
    placed = _call(client, tok, "place_order", {"confirmation_id": preview["confirmation_id"]}, expect_ok=True)["result"]
    assert placed["status"] == "PLACED" and placed["total"] == preview["total"]
    replay = _call(client, tok, "place_order", {"confirmation_id": preview["confirmation_id"]}, expect_ok=False)
    assert replay["error"]["code"] == "CONFIRMATION_USED"
    tracked = _call(client, tok, "track_order", {"order_id": placed["id"]}, expect_ok=True)["result"]
    assert tracked["status"] == "PLACED" and tracked["id"] == placed["id"]
    assert _call(client, tok, "track_order", {"order_id": "nope"}, expect_ok=False)["error"]["code"] == "ORDER_NOT_FOUND"

    # Second order gets cancelled through the cancel tool
    _call(client, tok, "add_to_cart", {"dish_id": a["id"]}, expect_ok=True)
    conf2 = _call(client, tok, "preview_order", {}, expect_ok=True)["result"]["confirmation_id"]
    order2 = _call(client, tok, "place_order", {"confirmation_id": conf2}, expect_ok=True)["result"]
    cancelled = _call(client, tok, "cancel_order", {"order_id": order2["id"]}, expect_ok=True)["result"]
    assert cancelled["status"] == "CANCELLED"
    again = _call(client, tok, "cancel_order", {"order_id": order2["id"]}, expect_ok=False)
    assert again["error"]["code"] == "CANNOT_CANCEL"


def test_cart_change_invalidates_mcp_confirmation(client):
    tok = _new_token(client)
    dishes = _call(client, tok, "get_menu", {"restaurant_id": "R001"}, expect_ok=True)["result"]["dishes"]
    a, b = dishes[0], dishes[1]
    _call(client, tok, "add_to_cart", {"dish_id": a["id"]}, expect_ok=True)
    conf = _call(client, tok, "preview_order", {}, expect_ok=True)["result"]["confirmation_id"]
    _call(client, tok, "add_to_cart", {"dish_id": b["id"]}, expect_ok=True)
    changed = _call(client, tok, "place_order", {"confirmation_id": conf}, expect_ok=False)
    assert changed["error"]["code"] == "CART_CHANGED"


def test_mcp_users_are_isolated(client):
    t1, t2 = _new_token(client, city="Delhi"), _new_token(client, city="Delhi")
    dishes = _call(client, t1, "get_menu", {"restaurant_id": "R003"}, expect_ok=True)["result"]["dishes"]
    _call(client, t1, "add_to_cart", {"dish_id": dishes[0]["id"]}, expect_ok=True)
    assert _call(client, t2, "view_cart", {}, expect_ok=True)["result"]["items"] == []
    conf = _call(client, t1, "preview_order", {}, expect_ok=True)["result"]["confirmation_id"]
    stolen = _call(client, t2, "place_order", {"confirmation_id": conf}, expect_ok=False)
    assert stolen["error"]["code"] == "INVALID_CONFIRMATION"
    order = _call(client, t1, "place_order", {"confirmation_id": conf}, expect_ok=True)["result"]
    assert _call(client, t2, "track_order", {"order_id": order["id"]}, expect_ok=False)["error"]["code"] == "ORDER_NOT_FOUND"
    assert _call(client, t2, "cancel_order", {"order_id": order["id"]}, expect_ok=False)["error"]["code"] == "ORDER_NOT_FOUND"


def test_mcp_argument_validation_gives_clean_errors(client):
    tok = _new_token(client)
    r = _call(client, tok, "get_menu", {}, expect_ok=False)
    assert r["error"]["code"] == "INVALID_ARGUMENTS" and "restaurant_id" in r["error"]["message"]
    r = _call(client, tok, "add_to_cart", {"dish_id": "D0001", "quantity": "abc"}, expect_ok=False)
    assert r["error"]["code"] == "INVALID_ARGUMENTS"
    r = _call(client, tok, "add_to_cart", {"dish_id": 123}, expect_ok=False)
    assert r["error"]["code"] == "INVALID_ARGUMENTS"
    r = _call(client, tok, "get_menu", {"restaurant_id": "R001", "unexpected": 1}, expect_ok=False)
    assert r["error"]["code"] == "INVALID_ARGUMENTS" and "unexpected" in r["error"]["message"]
    r = _call(client, tok, "no_such_tool", {}, expect_ok=False)
    assert r["error"]["code"] == "UNKNOWN_TOOL"
    # null optional values are dropped so defaults apply
    dishes = _call(client, tok, "get_menu", {"restaurant_id": "R001"}, expect_ok=True)["result"]["dishes"]
    safe = next(d for d in dishes if d["safe_for_user"])
    cart = _call(client, tok, "add_to_cart", {"dish_id": safe["id"], "quantity": None}, expect_ok=True)["result"]
    assert cart["items"][0]["quantity"] == 1
