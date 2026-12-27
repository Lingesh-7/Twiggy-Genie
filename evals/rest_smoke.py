"""Live REST + auth gate for Stages 0-3 (one pass, prints PASS/FAIL)."""
import sys
import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
fails = []


def check(label, cond, extra=""):
    print(f"{'PASS' if cond else 'FAIL'}  {label} {extra}")
    if not cond:
        fails.append(label)


c = httpx.Client(base_url=BASE, timeout=30)
r = c.get("/health")
check("health", r.status_code == 200 and r.json().get("status") == "ok")
r = c.get("/favicon.ico")
check("favicon 204", r.status_code == 204)
r = c.get("/")
check("UI index served", r.status_code == 200 and "Twiggy" in r.text)
check("auth required", c.get("/api/profile").status_code == 401)

r = c.post("/api/eval/token", json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500})
check("eval token shape", r.status_code == 200 and set(r.json()) == {"token"})
h = {"Authorization": f"Bearer {r.json()['token']}"}
prof = c.get("/api/profile", headers=h).json()
check("profile from eval token", prof["diet"] == "veg" and prof["allergens"] == ["peanut"] and prof["city"] == "Bengaluru")

upd = c.put("/api/profile", headers=h, json={"diet": "nonveg", "allergens": []}).json()
check("profile update works", upd["diet"] == "nonveg" and upd["allergens"] == [])

rests = c.get("/api/restaurants", headers=h).json()
check("search open Bengaluru", len(rests) == 18 and all(x["is_open"] for x in rests))
veg = c.get("/api/restaurants", params={"city": "Hyderabad", "veg_only": "true"}, headers=h).json()
r016 = next((x for x in veg if x["id"] == "R016"), {})
check("veg_only pure veg", r016.get("min_price") == 494)

menu = c.get("/api/restaurants/R001/menu", headers=h).json()
dishes = menu["dishes"]
check("menu R001 25 dishes", len(dishes) == 25 and menu["restaurant"]["id"] == "R001")
check("menu ETA formula", all(d["eta_minutes"] == d["prep_minutes"] + 20 for d in dishes))
safe = [d for d in dishes if d["safe_for_user"]]
d0, d1 = safe[0], safe[1]
r = c.post("/api/cart/items", headers=h, json={"dish_id": d0["id"], "quantity": 2})
check("cart add", r.status_code == 200 and r.json()["total"] == d0["price"] * 2)
r = c.patch("/api/cart/items", headers=h, json={"dish_id": d0["id"], "quantity": 3})
check("cart patch", r.status_code == 200 and r.json()["items"][0]["quantity"] == 3)
r = c.delete("/api/cart", headers=h)
check("cart clear", r.status_code == 200 and r.json()["items"] == [])
c.post("/api/cart/items", headers=h, json={"dish_id": d0["id"]})
other = c.get("/api/restaurants/R002/menu", headers=h).json()["dishes"][0]
r = c.post("/api/cart/items", headers=h, json={"dish_id": other["id"]})
check("cart restaurant mismatch", r.status_code == 409 and r.json()["detail"]["code"] == "CART_RESTAURANT_MISMATCH")
c.delete("/api/cart", headers=h)
closed = c.get("/api/restaurants/R013/menu", headers=h).json()["dishes"][0]
r = c.post("/api/cart/items", headers=h, json={"dish_id": closed["id"]})
check("closed restaurant blocked", r.status_code == 409 and r.json()["detail"]["code"] == "RESTAURANT_CLOSED")

c.post("/api/cart/items", headers=h, json={"dish_id": d0["id"]})
prev = c.post("/api/cart/preview", headers=h).json()
check("preview returns confirmation", bool(prev.get("confirmation_id")) and prev["total"] == d0["price"])
placed = c.post("/api/orders", headers=h, json={"confirmation_id": prev["confirmation_id"]})
check("place order", placed.status_code == 200 and placed.json()["status"] == "PLACED")
oid = placed.json()["id"]
replay = c.post("/api/orders", headers=h, json={"confirmation_id": prev["confirmation_id"]})
check("confirmation replay blocked", replay.status_code == 409 and replay.json()["detail"]["code"] == "CONFIRMATION_USED")
tracked = c.get(f"/api/orders/{oid}", headers=h)
check("track order", tracked.status_code == 200 and tracked.json()["status"] == "PLACED")
cancelled = c.post(f"/api/orders/{oid}/cancel", headers=h)
check("cancel order", cancelled.status_code == 200 and cancelled.json()["status"] == "CANCELLED")

print(f"\nREST FAILURES: {fails if fails else 'none'}")
raise SystemExit(1 if fails else 0)
