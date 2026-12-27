"""Stage 1 gates: auth, profiles, eval-token contract, token security, isolation."""

import uuid


def _signup(client, **over):
    body = {"email": f"u{uuid.uuid4().hex[:8]}@twiggy.in", "password": "secret123",
            "diet": "veg", "allergens": ["Peanut"], "city": "Mumbai", "budget": 400}
    body.update(over)
    return client.post("/api/auth/signup", json=body), body


def test_signup_returns_token_and_profile(client):
    r, body = _signup(client)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["token"]
    p = data["profile"]
    assert p["email"] == body["email"] and p["diet"] == "veg" and p["city"] == "Mumbai"
    assert p["allergens"] == ["peanut"]  # canonicalised lowercase
    assert "password" not in p and "password_hash" not in p


def test_duplicate_email_rejected(client):
    r, body = _signup(client)
    assert r.status_code == 200
    again = client.post("/api/auth/signup", json=body)
    assert again.status_code == 409


def test_login_ok_and_wrong_password_rejected(client):
    r, body = _signup(client)
    assert r.status_code == 200
    ok = client.post("/api/auth/login", json={"email": body["email"], "password": "secret123"})
    assert ok.status_code == 200 and ok.json()["token"]
    bad = client.post("/api/auth/login", json={"email": body["email"], "password": "wrong-password"})
    assert bad.status_code == 401
    ghost = client.post("/api/auth/login", json={"email": "nobody@twiggy.in", "password": "secret123"})
    assert ghost.status_code == 401


def test_profile_get_and_update(client):
    r, _ = _signup(client)
    h = {"Authorization": f"Bearer {r.json()['token']}"}
    p = client.get("/api/profile", headers=h)
    assert p.status_code == 200 and p.json()["diet"] == "veg"
    upd = client.put("/api/profile", headers=h,
                     json={"diet": "jain", "allergens": ["Milk", "peanut"], "budget": 750, "city": "Pune"})
    assert upd.status_code == 200, upd.text
    body = upd.json()
    assert body["diet"] == "jain" and body["budget"] == 750 and body["city"] == "Pune"
    assert body["allergens"] == ["dairy", "peanut"]  # milk canonicalises to dairy


def test_invalid_diet_rejected(client):
    r, _ = _signup(client, diet="keto")
    assert r.status_code == 422


def test_no_token_and_bad_token_rejected(client):
    assert client.get("/api/profile").status_code == 401
    assert client.get("/api/profile", headers={"Authorization": "Bearer garbage"}).status_code == 401
    assert client.get("/api/profile", headers={"Authorization": "Token abc"}).status_code == 401


def test_eval_token_creates_fresh_isolated_user(client):
    r1 = client.post("/api/eval/token", json={"diet": "jain", "allergens": ["milk"], "city": "Delhi", "budget": 300})
    assert r1.status_code == 200, r1.text
    assert set(r1.json()) == {"token"}
    h1 = {"Authorization": f"Bearer {r1.json()['token']}"}
    p1 = client.get("/api/profile", headers=h1).json()
    assert p1["diet"] == "jain" and p1["allergens"] == ["dairy"] and p1["budget"] == 300  # milk -> dairy
    # Second eval call = different fresh user
    r2 = client.post("/api/eval/token", json={"diet": "nonveg", "allergens": [], "city": "Chennai", "budget": 500})
    p2 = client.get("/api/profile", headers={"Authorization": f"Bearer {r2.json()['token']}"}).json()
    assert p2["id"] != p1["id"]
