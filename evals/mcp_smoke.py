"""Live MCP smoke test: connects as a real MCP client over Streamable HTTP.

Usage: python -m evals.mcp_smoke [base_url]   (default http://127.0.0.1:8000)
Checks: auth rejection (401), tools/list contract, all 8 required tools,
guardrails (allergen, diet, closed restaurant), clean argument errors,
preview -> place -> track -> cancel, confirmation replay fails, user isolation.
"""

import asyncio
import json
import os
import sys

import httpx
from mcp.client.session import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client


def result_json(result):
    text = result.content[0].text if result.content else "{}"
    return json.loads(text)


async def main():
    base = (sys.argv[1] if len(sys.argv) > 1 else os.getenv("TWIGGY_BASE_URL", "http://127.0.0.1:8000")).rstrip("/")
    token = httpx.post(f"{base}/api/eval/token", json={
        "diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}).json()["token"]
    other_token = httpx.post(f"{base}/api/eval/token", json={
        "diet": "nonveg", "allergens": [], "city": "Bengaluru", "budget": 500}).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    failures = []

    def check(label, cond, extra=""):
        print(f"{'PASS' if cond else 'FAIL'}  {label} {extra}")
        if not cond:
            failures.append(label)

    init_body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "0"}}}
    rpc_headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    r = httpx.post(f"{base}/mcp/", json=init_body, headers=rpc_headers)
    check("missing bearer rejected (401)", r.status_code == 401, f"got {r.status_code}")
    r = httpx.post(f"{base}/mcp/", json=init_body, headers={**rpc_headers, "Authorization": "Bearer garbage"})
    check("invalid bearer rejected (401)", r.status_code == 401, f"got {r.status_code}")

    async with create_mcp_http_client(headers=headers) as http_client:
     async with streamable_http_client(f"{base}/mcp", http_client=http_client) as streams:
        read, write = streams[0], streams[1]
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = [t.name for t in tools.tools]
            required = {"search_restaurants", "get_menu", "add_to_cart", "view_cart",
                        "preview_order", "place_order", "track_order", "cancel_order"}
            check("required tools present", required.issubset(set(names)), str(names))

            found = result_json(await session.call_tool("search_restaurants", {"cuisine": "South Indian"}))
            check("search_restaurants works", found.get("ok") is True and {r["id"] for r in found["result"]} == {"R001", "R085"})

            menu = result_json(await session.call_tool("get_menu", {"restaurant_id": "R001"}))
            dishes = menu.get("result", {}).get("dishes", [])
            check("get_menu R001", bool(dishes), f"{len(dishes)} dishes")

            bad_args = result_json(await session.call_tool("get_menu", {}))
            check("missing argument gives clean INVALID_ARGUMENTS",
                  bad_args.get("ok") is False and bad_args["error"]["code"] == "INVALID_ARGUMENTS", str(bad_args.get("error")))

            # place_order without a confirmation must never succeed
            bogus = result_json(await session.call_tool("place_order", {"confirmation_id": "bogus"}))
            check("place_order without confirmation fails", bogus.get("ok") is False, str(bogus.get("error")))

            safe = [d for d in dishes if d.get("safe_for_user")]
            peanut = [d for d in dishes if "peanut" in (d.get("allergens") or [])]
            nonveg = [d for d in dishes if d.get("veg_type") == "nonveg"]
            check("safe dish exists at R001", bool(safe))
            if peanut:
                blocked = result_json(await session.call_tool("add_to_cart", {"dish_id": peanut[0]["id"]}))
                check("allergen guardrail blocks peanut dish", blocked.get("ok") is False)
            if nonveg:
                blocked = result_json(await session.call_tool("add_to_cart", {"dish_id": nonveg[0]["id"]}))
                check("diet guardrail blocks non-veg dish for veg user", blocked.get("ok") is False)

            closed_menu = result_json(await session.call_tool("get_menu", {"restaurant_id": "R013"}))
            closed_dish = closed_menu.get("result", {}).get("dishes", [{}])[0].get("id")
            closed = result_json(await session.call_tool("add_to_cart", {"dish_id": closed_dish}))
            check("closed restaurant blocks add", closed.get("ok") is False and closed["error"]["code"] == "RESTAURANT_CLOSED")

            cart = result_json(await session.call_tool("add_to_cart", {"dish_id": safe[0]["id"], "quantity": 2}))
            check("add_to_cart safe dish", cart.get("ok") is True, str(cart.get("error", "")))
            viewed = result_json(await session.call_tool("view_cart", {}))
            check("view_cart shows item", viewed.get("ok") is True and viewed["result"]["total"] == safe[0]["price"] * 2)
            preview = result_json(await session.call_tool("preview_order", {}))
            conf = preview.get("result", {}).get("confirmation_id")
            check("preview returns confirmation", bool(conf))
            placed = result_json(await session.call_tool("place_order", {"confirmation_id": conf}))
            order = placed.get("result", {})
            check("place_order with confirmation", placed.get("ok") is True and order.get("status") == "PLACED", str(order.get("id", "")))
            replay = result_json(await session.call_tool("place_order", {"confirmation_id": conf}))
            check("confirmation replay fails", replay.get("ok") is False)
            if order.get("id"):
                tracked = result_json(await session.call_tool("track_order", {"order_id": order["id"]}))
                check("track_order returns status", tracked.get("ok") is True and tracked["result"]["status"] == "PLACED")

            # Cancel through MCP with a second order
            await session.call_tool("add_to_cart", {"dish_id": safe[0]["id"]})
            conf2 = result_json(await session.call_tool("preview_order", {}))["result"]["confirmation_id"]
            order2 = result_json(await session.call_tool("place_order", {"confirmation_id": conf2}))["result"]
            cancelled = result_json(await session.call_tool("cancel_order", {"order_id": order2["id"]}))
            check("cancel_order cancels order", cancelled.get("ok") is True and cancelled["result"]["status"] == "CANCELLED")
            again = result_json(await session.call_tool("cancel_order", {"order_id": order2["id"]}))
            check("cancel delivered/cancelled order fails", again.get("ok") is False)

    # Second user cannot see the first user's cart/orders
    async with create_mcp_http_client(headers={"Authorization": f"Bearer {other_token}"}) as hc2:
     async with streamable_http_client(f"{base}/mcp", http_client=hc2) as streams:
        async with ClientSession(streams[0], streams[1]) as s2:
            await s2.initialize()
            cart2 = result_json(await s2.call_tool("view_cart", {}))
            check("other user has separate empty cart", cart2.get("ok") is True and cart2["result"]["items"] == [])
            steal = result_json(await s2.call_tool("track_order", {"order_id": order.get("id", "x")}))
            check("other user cannot track first user's order", steal.get("ok") is False)

    print("\nFAILURES:", failures if failures else "none")
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
