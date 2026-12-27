"""Twiggy MCP server (remote, Streamable HTTP, per-user bearer auth).

Mounted at /mcp by main.register_mcp(). Every tool delegates to services.py —
the same enforcement layer REST and Genie use — so external assistants
(Claude Desktop, Cursor, ChatGPT/Gemini via MCP) get identical guardrails:
diet/allergen checks, closed-restaurant rules, and the server-side
confirmation-id flow for place_order.
"""

import json
import os

from pydantic import AnyHttpUrl
from urllib.parse import urlsplit

from mcp.server.streamable_http import TransportSecuritySettings

from . import services
from .db import SessionLocal
from .models import User
from .security import decode_token

SESSION_MANAGER = None  # set by register_mcp(); run inside the FastAPI lifespan


class TwiggyTokenVerifier:
    """Framework-agnostic verifier: our JWT -> AccessToken(client_id=user_id)."""

    async def verify_token(self, token: str):
        from mcp.server.auth.provider import AccessToken

        user_id = decode_token(token)
        if not user_id:
            return None
        db = SessionLocal()
        try:
            user = db.get(User, user_id)
        finally:
            db.close()
        if not user:
            return None
        return AccessToken(token=token, client_id=user.id, scopes=["mcp"])


def _current_user():
    from mcp.server.auth.middleware.auth_context import get_access_token

    access = get_access_token()
    if access is None:
        raise services.DomainError("UNAUTHORIZED", "valid bearer token required", 401)
    db = SessionLocal()
    user = db.get(User, access.client_id)
    if not user:
        raise services.DomainError("UNAUTHORIZED", "unknown user", 401)
    return db, user


def _obj(properties: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


TOOLS = [
    {"name": "search_restaurants",
     "description": "Search open restaurants in the user's city with filters (cuisine, veg_only pure-veg dishes, rating, price, ETA). Returns ETA minutes per restaurant.",
     "input_schema": _obj({
         "city": {"type": "string"}, "cuisine": {"type": "string"}, "query": {"type": "string"},
         "veg_only": {"type": "boolean", "default": False},
         "min_rating": {"type": "number"}, "max_price": {"type": "number"},
         "max_eta": {"type": "number"}, "open_only": {"type": "boolean", "default": True}}, [])},
    {"name": "get_menu",
     "description": "Get a restaurant's menu with per-dish ETA and safe_for_user flags (diet + allergens checked in server code).",
     "input_schema": _obj({
         "restaurant_id": {"type": "string"},
         "only_safe": {"type": "boolean", "default": False}}, ["restaurant_id"])},
    {"name": "add_to_cart",
     "description": "Add a dish to the user's cart. Enforces diet, allergens, open restaurant, and one-restaurant-per-cart in server code.",
     "input_schema": _obj({
         "dish_id": {"type": "string"}, "quantity": {"type": "integer", "default": 1}}, ["dish_id"])},
    {"name": "view_cart", "description": "View the user's current cart and total.",
     "input_schema": _obj({}, [])},
    {"name": "preview_order",
     "description": "Preview the order and return a single-use confirmation_id (10 min expiry). Cart changes invalidate it. Totals above Rs2000 require a fresh preview and re-confirmation: place_order refuses the first confirmation_id with RECONFIRM_REQUIRED, then preview_order again for the id that can be placed.",
     "input_schema": _obj({}, [])},
    {"name": "place_order",
     "description": "Place the order. Requires a valid, unexpired confirmation_id from preview_order; fails otherwise. For totals above Rs2000 the first confirmation is refused with RECONFIRM_REQUIRED (burned); ask the user again, call preview_order again, and place with the fresh id.",
     "input_schema": _obj({"confirmation_id": {"type": "string"}}, ["confirmation_id"])},
    {"name": "track_order", "description": "Track an order's status through PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED.",
     "input_schema": _obj({"order_id": {"type": "string"}}, ["order_id"])},
    {"name": "cancel_order", "description": "Cancel an order that has not been delivered.",
     "input_schema": _obj({"order_id": {"type": "string"}}, ["order_id"])},
    {"name": "remove_from_cart", "description": "Remove a dish from the cart (multi-turn edits).",
     "input_schema": _obj({"dish_id": {"type": "string"}}, ["dish_id"])},
    {"name": "update_quantity", "description": "Set a dish quantity in the cart (0 removes it).",
     "input_schema": _obj({"dish_id": {"type": "string"}, "quantity": {"type": "integer"}}, ["dish_id", "quantity"])},
]


_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
}


def _validate_arguments(name: str, args) -> dict:
    """Enforce each tool's advertised input schema with clean errors.

    Returns cleaned args (null optionals dropped so client defaults apply).
    """
    tool = next((t for t in TOOLS if t["name"] == name), None)
    if tool is None:
        raise services.DomainError("UNKNOWN_TOOL", f"unknown tool {name}", 404)
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise services.DomainError("INVALID_ARGUMENTS", "arguments must be an object", 422)
    schema = tool["input_schema"]
    props = schema.get("properties", {})
    cleaned = {k: v for k, v in args.items() if v is not None}
    unknown = sorted(set(cleaned) - set(props))
    if unknown and schema.get("additionalProperties") is False:
        raise services.DomainError("INVALID_ARGUMENTS",
                                   f"unexpected argument(s): {', '.join(unknown)}", 422)
    missing = [k for k in schema.get("required", []) if k not in cleaned]
    if missing:
        raise services.DomainError("INVALID_ARGUMENTS",
                                   f"missing required argument(s): {', '.join(missing)}", 422)
    for key, value in cleaned.items():
        expected = props[key].get("type")
        check = _TYPE_CHECKS.get(expected)
        if check and not check(value):
            raise services.DomainError("INVALID_ARGUMENTS",
                                       f"argument '{key}' must be of type {expected}", 422)
    return cleaned


def _dispatch(db, user, name: str, args: dict):
    a = args or {}
    if name == "search_restaurants":
        return services.search_restaurants(
            db, user, city=a.get("city"), cuisine=a.get("cuisine"), query=a.get("query"),
            veg_only=bool(a.get("veg_only", False)), min_rating=a.get("min_rating"),
            max_price=a.get("max_price"), max_eta=a.get("max_eta"), open_only=bool(a.get("open_only", True)))
    if name == "get_menu":
        return services.get_menu(db, user, a["restaurant_id"], only_safe=bool(a.get("only_safe", False)))
    if name == "add_to_cart":
        return services.add_to_cart(db, user, a["dish_id"], int(a.get("quantity", 1)))
    if name == "view_cart":
        return services.user_cart(db, user)
    if name == "preview_order":
        return services.preview_order(db, user)
    if name == "place_order":
        return services.place_order(db, user, a["confirmation_id"])
    if name == "track_order":
        return services.track_order(db, user, a["order_id"])
    if name == "cancel_order":
        return services.cancel_order(db, user, a["order_id"])
    if name == "remove_from_cart":
        return services.remove_from_cart(db, user, a["dish_id"])
    if name == "update_quantity":
        return services.update_quantity(db, user, a["dish_id"], int(a["quantity"]))
    raise services.DomainError("UNKNOWN_TOOL", f"unknown tool {name}", 404)


def build_server():
    from mcp.server.lowlevel import Server
    from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

    async def on_list_tools(ctx, params):
        return ListToolsResult(tools=[Tool(name=t["name"], description=t["description"],
                                           input_schema=t["input_schema"]) for t in TOOLS])

    async def on_call_tool(ctx, params):
        db = None
        try:
            db, user = _current_user()
            args = _validate_arguments(params.name, params.arguments)
            result = _dispatch(db, user, params.name, args)
            payload = {"ok": True, "result": result}
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload, default=str))],
                                  structured_content=payload, is_error=False)
        except services.DomainError as e:
            payload = {"ok": False, "error": {"code": e.code, "message": e.message}}
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))],
                                  structured_content=payload, is_error=True)
        except Exception as e:  # never leak stack traces to MCP clients
            payload = {"ok": False, "error": {"code": "INTERNAL_ERROR", "message": str(e)}}
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))],
                                  structured_content=payload, is_error=True)
        finally:
            if db is not None:
                db.close()

    return Server("twiggy-genie", version="1.0.0",
                  instructions="Twiggy food ordering. Always preview_order before place_order.",
                  on_list_tools=on_list_tools, on_call_tool=on_call_tool)


def register_mcp(fastapi_app) -> None:
    global SESSION_MANAGER

    from mcp.server.auth.settings import AuthSettings

    server = build_server()

    public = (
    os.getenv("MCP_PUBLIC_URL")
    or os.getenv("RENDER_EXTERNAL_URL")
    or ""
).rstrip("/")
    if not public:
        raise RuntimeError("MCP_PUBLIC_URL must be configured in production")

    parsed = urlsplit(public)

    if parsed.scheme != "https" or not parsed.hostname:
        raise RuntimeError("MCP_PUBLIC_URL must be a valid HTTPS URL")

    allowed_host = parsed.netloc

    auth = AuthSettings(
        issuer_url=AnyHttpUrl(public),
        resource_server_url=AnyHttpUrl(public + "/mcp"),
        required_scopes=[],
        scopes_supported=["mcp"],
        validate_token_resource=False,
    )

    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        validate_host=True,
        validate_origin=True,
        allowed_hosts=[allowed_host],
        allowed_origins=[public],
    )

    mcp_app = server.streamable_http_app(
        streamable_http_path="/",
        auth=auth,
        token_verifier=TwiggyTokenVerifier(),
        stateless_http=True,
        json_response=True,
        transport_security=transport_security,
    )

    SESSION_MANAGER = server._session_manager

    fastapi_app.mount("/mcp", mcp_app)

    from . import main as main_module
    main_module._mcp_app = mcp_app
