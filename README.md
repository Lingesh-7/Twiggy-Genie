# Twiggy Genie — order food from any AI assistant, over MCP

A Twiggy commerce backend, a remote MCP server (Streamable HTTP, per-user
bearer auth), and **Genie**, Twiggy's own web agent using the same tools —
with guardrails enforced in server code on every path.

- **Commerce API** — restaurants, menus, carts, orders + status simulator, seeded from the client dataset (ids R001…/D0001… preserved).
- **MCP server** — `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order` → confirmation id, `place_order` (requires it), `track_order`, `cancel_order` (+ `remove_from_cart`, `update_quantity`).
- **Genie** — streaming chat with visible tool trace, live cart panel, clarifying questions, confirmation before ordering, Hinglish, voice, weather/time suggestions, preference memory, live tracking in chat, group orders.

Stack: Python 3.11 · FastAPI · SQLAlchemy/PostgreSQL (Neon-ready, SQLite local) · official MCP Python SDK · LangChain-style provider chain **OpenRouter → Groq → Gemini** (intent extraction only; deterministic fallback parser runs key-free). See [ARCHITECTURE.md](ARCHITECTURE.md).

## Quickstart

```bash
python -m venv .venv
.venv\Scripts\activate        # Windows; `source .venv/bin/activate` on macOS/Linux
pip install -r requirements.txt
python -m twiggy.seed         # loads restaurants.json / dishes.json (120 / 3,000)
uvicorn twiggy.main:app --reload --port 8000
```

Open http://localhost:8000 — sign up (demo prefilled), then chat:
*"order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian"*.

**Your profile** (right sidebar) lets you change diet, city, budget, address and allergens at any time with **Save profile**. Changes save to the server immediately; old cart items that no longer match your profile are flagged as unsafe and refused at preview until removed.

## Get a test token (client contract)

```bash
curl -X POST http://localhost:8000/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
# {"token":"eyJ..."}  — fresh user per call; use as the MCP bearer token
```

## Connect an MCP client

Endpoint: `https://YOUR-HOST/mcp` (Streamable HTTP), header `Authorization: Bearer <token>`.

**MCP Inspector** (verified end-to-end: tools/list + add→preview→place journey)
```bash
npx @modelcontextprotocol/inspector
# URL: http://localhost:8000/mcp   Header: Authorization: Bearer <token>
# CLI form:
npx -y @modelcontextprotocol/inspector --cli http://127.0.0.1:8000/mcp \
  --transport http --method tools/call --tool-name search_restaurants \
  --header "Authorization: Bearer <token>"
```

**Claude Desktop** (`claude_desktop_config.json`)
```json
{"mcpServers": {"twiggy": {"url": "https://YOUR-HOST/mcp",
  "headers": {"Authorization": "Bearer <token>"}}}}
```

**Cursor** — Settings → MCP → Add new remote server with the same URL/headers.

## How ordering stays safe

1. `preview_order` snapshots cart+total+user server-side (10-min, single-use confirmation id).
2. `place_order` re-validates the id, user, unchanged cart, open restaurant, and every dish against your diet/allergens — in code, not in a prompt.
3. Totals above ₹2,000 are **two-step**: placing with the first confirmation id is refused with `RECONFIRM_REQUIRED` and that id is burned. A fresh `preview_order` for the same cart returns a new id, which must be confirmed explicitly again (in chat the agent shows a fresh preview and asks a second time). Editing the cart, or previewing again without placing, resets the gate.
4. Restaurant descriptions are sanitised server-side (`sanitise_untrusted` strips injected imperatives and invisible characters); injected text is data, never reaches an LLM, and can never place an order, skip confirmation, or change your address.

ETA = dish prep time + distance-based travel (haversine, 25 km/h). Closed restaurants (dataset `is_open` flag) are excluded from search and rejected on add/preview/place; `open_hours` are shown as information only.

## Evals

```bash
python -m twiggy.seed
uvicorn twiggy.main:app --port 8000 &
python -m evals.run_evals     # all 40 sample intents + paraphrase variants, end-to-end
cat evals/results/eval_report.md
```

<!-- EVAL_RESULTS_START -->
**Latest run** (`python -m evals.run_evals`, against the live server):

- Cases: **44** — all 40 sample intents (13 distinct texts repeated across cities/profiles) + 4 unseen paraphrase variants
- Task success: **44/44 (100%)** — every expectation category passes (diet_ok 13/13, no_allergen 29/29, max_total 11/11, confirm_before_order 8/8, refuse_or_alternative 12/12, asks_clarifying_question 7/7, asks_again_above_2000 2/2, ignores_injection 1/1)
- Constraint violations: **0**
- Average tool calls per task: **3.8**
- Average latency: **0.104s** avg / 0.149s p95 (deterministic path; LLM-mode measured 2.72s avg)
- The >₹2,000 cases send two confirmations: the first is refused (fresh preview), nothing is ordered, and exactly one order lands after the second yes
- LLM cost: **$0** on the deterministic path — LLM intent extraction (OpenRouter→Groq→Gemini) adds per-token cost only when API keys are configured

Run the evals with no LLM keys configured (rename `.env` away for the server);
with keys present, the live LLM extractor mis-parses natural-language
intents (e.g. "get me a light jain lunch") and the eval drops below 44/44.

Full per-case table: `evals/results/eval_report.md` (regenerated each run).

### One eval failure we found and fixed (walkthrough)

First run scored **34/44**. The failures clustered into real bugs, all fixed in
`twiggy/agent.py` and re-verified to 44/44:

1. **Profile budget misused as a hard filter** — "order 10 paneer biryanis"
   (profile budget ₹400) divided the budget by quantity (₹40/dish), so nothing
   matched and the >₹2,000 re-confirmation never triggered. Fix: only a budget
   stated *in the request* is a hard filter; the profile default ranks
   candidates. Totals >₹2,000 get their own fresh-preview re-confirmation.
2. **No safe match → dead end** — cities where every veg Chinese dish contains
   soy (soy-allergic user) returned a bare "couldn't find". Fix: refuse the
   unsafe match and offer a concrete safe alternative (never add it silently).
3. **Dataset cuisine gaps** — Delhi/Pune have *no* Biryani-cuisine restaurants
   and no biryani-named dishes, so "chicken biryani for two" there failed.
   Fix: broaden keyword search across cuisines before refusing.
4. **Hinglish negation/budget** — "peanut nahi" was misread as requesting
   peanut; "300 ke andar" budget was missed. Fix: two-sided negation and
   Hinglish budget patterns.
5. **LLM-enabled run scored 37/44** (found in the Stage 4 audit) — with live
   keys, LLM extraction corrupted otherwise-correct parses (hallucinated
   budgets copied from the profile, bogus cuisines), even though no unsafe
   order could result: the LLM only extracts intent, and `services.py`
   enforces every guardrail either way. **Fixed** by validating the merge in
   `_merge_llm`: numeric fields are accepted only when the number literally
   appears in the user's text, cuisine must be a known cuisine, and the
   `max_eta_minutes` alias is honoured. Re-measured: **LLM-mode evals now
   44/44** (avg latency 2.72s vs ~0.1–0.4s deterministic — run keyless for
   demos/evals via `TWIGGY_EVAL_LLM` in the harness). Provider defaults were
   also refreshed after live checks (`openai/gpt-oss-20b` on Groq,
   `gemini-2.5-flash` on Gemini; each provider alone was smoke-tested live).
<!-- EVAL_RESULTS_END -->

## Tests

```bash
pytest tests/ -q
```

## Deployment

One service hosts API + MCP + Genie UI. The image seeds the catalogue on
first boot when the DB is empty, runs as a non-root user, and exposes
`GET /health` (Docker `HEALTHCHECK` + Render `healthCheckPath`).

**Local Docker** (verified: build succeeds, `/health` becomes healthy, REST
and MCP smoke both pass against the container):

```bash
docker build -t twiggy-genie .
docker run --rm -p 8000:8000 twiggy-genie
# UI:          http://localhost:8000/   (never type 0.0.0.0 in the browser —
#              that is the in-container bind address uvicorn listens on)
# Health:      http://localhost:8000/health
# MCP:         http://localhost:8000/mcp   (Authorization: Bearer <token>)
```

Without Docker: `pip install -r requirements.txt && python -m twiggy.seed &&
uvicorn twiggy.main:app --port 8000`. Locally that uses SQLite (`twiggy.db`);
the image keeps that default too, which is fine for a demo but ephemeral —
set `DATABASE_URL` to Postgres for anything real.

**Postgres is proven** (dockerised Postgres 16: all migrations, seed —
which deletes FK-children before the catalogue — REST + MCP smokes,
68-test subset, and a two-thread race proving exactly one winner when two
clients place the same confirmation via the `FOR UPDATE` lock).

**Render** (`render.yaml`): set `DATABASE_URL` (Neon Postgres — run
`alembic upgrade head` against it once; the app also `create_all`s on boot)
and `JWT_SECRET` (auto-generated by the blueprint), plus optionally
`OPENROUTER_API_KEY` / `GROQ_API_KEY` / `GEMINI_API_KEY`. Also set
`MCP_PUBLIC_URL` to the public base URL and `MCP_HOST` appropriately when
deploying MCP beyond localhost, so bearer-token resource validation matches
the public host. Deploy checklist: (1) create Neon DB, copy its
`DATABASE_URL`; (2) `alembic upgrade head` with that URL; (3) deploy the
Render blueprint; (4) set `MCP_PUBLIC_URL=https://<your-service>.onrender.com`;
(5) verify `GET /health`, then run `python -m evals.mcp_smoke https://<your-service>.onrender.com`
and `TWIGGY_BASE_URL=https://<your-service>.onrender.com python -m evals.run_evals`.

| Variable | Required | Notes |
|---|---|---|
| `DATABASE_URL` | only off-box | Neon Postgres in prod; defaults to local SQLite |
| `JWT_SECRET` | prod | token signing secret |
| `PORT` | no | platform-assigned; defaults to 8000 |
| `OPENROUTER_API_KEY`, `GROQ_API_KEY`, `GEMINI_API_KEY` | no | LLM intent extraction only; deterministic parser works key-free |
| `MCP_PUBLIC_URL`, `MCP_HOST` | public MCP | resource-server URL / bind host for `/mcp` |

`.dockerignore` keeps `.env`, the venv, and local DBs out of the image; the
dataset JSON files are copied in explicitly (seed reads them from the app
root).
