import asyncio
import json
import secrets
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import agent as agent_mod
from . import services, weather as weather_mod
from .db import get_db, init_db
from .models import ChatMessage, ChatThread, Diet, GroupCart, User
from .schemas import (
    AddItemRequest, ChatRequest, EvalTokenRequest, GroupCreateRequest,
    LoginRequest, PlaceOrderRequest, ProfileUpdate, SignupRequest, UpdateItemRequest,
)
from .security import create_token, decode_token, hash_password, verify_password
from .seed import seed

STATIC_DIR = Path(__file__).resolve().parent / "static"
_mcp_app = None
_mcp_lifespan = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    # Seed demo data on first boot if the catalogue is empty.
    from .db import SessionLocal
    from .models import Restaurant
    db = SessionLocal()
    try:
        if not db.scalar(select(Restaurant.id).limit(1)):
            seed(db)
    finally:
        db.close()
    # Mounted MCP app lifespan (session manager) if present.
    session_manager = None
    try:
        from . import mcp_server as _ms

        session_manager = _ms.SESSION_MANAGER
    except Exception:
        session_manager = None
    if session_manager is not None:
        async with session_manager.run():
            yield
    else:
        yield


app = FastAPI(title="Twiggy Genie", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def domain_error_to_http(e: services.DomainError) -> HTTPException:
    return HTTPException(status_code=e.status, detail={"code": e.code, "message": e.message})


def get_current_user(authorization: str | None = Header(None), db: Session = Depends(get_db)) -> User:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "missing bearer token")
    user_id = decode_token(authorization.split(" ", 1)[1].strip())
    user = db.get(User, user_id) if user_id else None
    if not user:
        raise HTTPException(401, "invalid or expired token")
    return user


# --------------------------------------------------------------------------- health / UI
@app.get("/health")
def health():
    return {"status": "ok", "service": "twiggy-genie"}


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204)


@app.get("/")
def index():
    page = STATIC_DIR / "index.html"
    if page.exists():
        return FileResponse(page)
    return JSONResponse({"service": "twiggy-genie", "docs": "/docs", "mcp": "/mcp"})


# --------------------------------------------------------------------------- auth / profile
@app.post("/api/auth/signup")
def signup(req: SignupRequest, db: Session = Depends(get_db)):
    if db.scalar(select(User).where(User.email == req.email)):
        raise HTTPException(409, "email already registered")
    try:
        user = services.create_user(db, email=req.email, password_hash=hash_password(req.password),
                                    diet=req.diet, allergens=req.allergens, city=req.city,
                                    address=req.address, budget=req.budget)
    except Exception as e:
        db.rollback()
        hint = (" (database schema is behind the code — run: alembic upgrade head)"
                if "NOT NULL" in str(e) or "budget" in str(e).lower() else "")
        raise HTTPException(500, {"code": "SIGNUP_FAILED",
                                  "message": f"Could not create account ({type(e).__name__}){hint}"})
    return {"token": create_token(user.id), "profile": services.user_profile(user)}


@app.post("/api/auth/login")
def login(req: LoginRequest, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == req.email))
    if not user or not verify_password(req.password, user.password_hash):
        raise HTTPException(401, "invalid email or password")
    return {"token": create_token(user.id), "profile": services.user_profile(user)}


@app.get("/api/profile")
def profile(user: User = Depends(get_current_user)):
    return services.user_profile(user)


@app.put("/api/profile")
def update_profile(req: ProfileUpdate, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    data = req.model_dump(exclude_none=True)
    if "allergens" in data:
        from .guardrails import canonical_allergens
        data["allergens"] = canonical_allergens(data["allergens"])
    for k, v in data.items():
        setattr(user, k, v)
    db.commit()
    return services.user_profile(user)


@app.post("/api/eval/token")
def eval_token(req: EvalTokenRequest, db: Session = Depends(get_db)):
    """Client contract: fresh user from the given profile; token works as MCP bearer."""
    user = services.create_user(db, password_hash=hash_password(secrets.token_urlsafe(24)),
                                diet=req.diet, allergens=req.allergens, city=req.city,
                                address=f"{req.city} (eval user)", budget=req.budget)
    return {"token": create_token(user.id)}


# --------------------------------------------------------------------------- commerce REST
@app.get("/api/restaurants")
def list_restaurants(city: str | None = None, cuisine: str | None = None, query: str | None = None,
                     veg_only: bool = False, min_rating: float | None = None, max_price: int | None = None,
                     max_eta: int | None = None, open_only: bool = True,
                     user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return services.search_restaurants(db, user, city=city, cuisine=cuisine, query=query, veg_only=veg_only,
                                       min_rating=min_rating, max_price=max_price, max_eta=max_eta, open_only=open_only)


@app.get("/api/restaurants/{restaurant_id}/menu")
def menu(restaurant_id: str, only_safe: bool = False, user: User = Depends(get_current_user),
         db: Session = Depends(get_db)):
    try:
        return services.get_menu(db, user, restaurant_id, only_safe=only_safe)
    except services.DomainError as e:
        raise domain_error_to_http(e)


@app.get("/api/cart")
def cart(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return services.user_cart(db, user)


@app.post("/api/cart/items")
def add_item(req: AddItemRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return services.add_to_cart(db, user, req.dish_id, req.quantity)
    except services.DomainError as e:
        raise domain_error_to_http(e)


@app.patch("/api/cart/items")
def update_item(req: UpdateItemRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return services.update_quantity(db, user, req.dish_id, req.quantity)
    except services.DomainError as e:
        raise domain_error_to_http(e)


@app.delete("/api/cart/items/{dish_id}")
def remove_item(dish_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return services.remove_from_cart(db, user, dish_id)
    except services.DomainError as e:
        raise domain_error_to_http(e)


@app.delete("/api/cart")
def clear_cart(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return services.clear_cart(db, user)


@app.post("/api/cart/preview")
def preview(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return services.preview_order(db, user)
    except services.DomainError as e:
        raise domain_error_to_http(e)


@app.post("/api/orders")
def place(req: PlaceOrderRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return services.place_order(db, user, req.confirmation_id)
    except services.DomainError as e:
        raise domain_error_to_http(e)


@app.get("/api/orders")
def orders(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return services.list_orders(db, user)


@app.get("/api/orders/{order_id}")
def order_detail(order_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return services.track_order(db, user, order_id)
    except services.DomainError as e:
        raise domain_error_to_http(e)


@app.post("/api/orders/{order_id}/cancel")
def cancel(order_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return services.cancel_order(db, user, order_id)
    except services.DomainError as e:
        raise domain_error_to_http(e)


def get_current_user_flexible(request: Request, db: Session = Depends(get_db)) -> User:
    """Auth for SSE endpoints: Bearer header, or ?access_token= (EventSource can't set headers)."""
    token = request.query_params.get("access_token")
    auth = request.headers.get("authorization")
    if auth and auth.lower().startswith("bearer "):
        token = auth.split(" ", 1)[1].strip()
    user_id = decode_token(token) if token else None
    user = db.get(User, user_id) if user_id else None
    if not user:
        raise HTTPException(401, "invalid or expired token")
    return user


@app.get("/api/orders/{order_id}/events")
async def order_events(order_id: str, request: Request, user: User = Depends(get_current_user_flexible),
                       db: Session = Depends(get_db)):
    """G3: live order tracking pushed over SSE."""
    async def gen():
        last = None
        while not await request.is_disconnected():
            try:
                status = services.track_order(db, user, order_id)["status"]
            except services.DomainError as e:
                yield f"event: error\ndata: {json.dumps({'code': e.code, 'message': e.message})}\n\n"
                return
            if status != last:
                yield f"event: status\ndata: {json.dumps({'order_id': order_id, 'status': status})}\n\n"
                last = status
            if status in ("DELIVERED", "CANCELLED"):
                return
            await asyncio.sleep(2)
    return StreamingResponse(gen(), media_type="text/event-stream")


# --------------------------------------------------------------------------- Genie chat
def _get_thread(db: Session, user: User, thread_id: str | None) -> ChatThread:
    thread = db.get(ChatThread, thread_id) if thread_id else None
    if not thread or thread.user_id != user.id:
        thread = ChatThread(user_id=user.id, state={})
        db.add(thread)
        db.commit()
        db.refresh(thread)
    return thread


def _save_turn(db: Session, thread: ChatThread, user: User, user_text: str,
               reply_text: str, trace: list, needs_confirmation: bool = False) -> None:
    """Persist both sides of a chat turn so history survives a page refresh."""
    db.add(ChatMessage(thread_id=thread.id, user_id=user.id, role="user", text=user_text))
    db.add(ChatMessage(thread_id=thread.id, user_id=user.id, role="assistant", text=reply_text,
                       trace=trace or [], needs_confirmation=bool(needs_confirmation)))
    db.commit()


@app.get("/api/chat/history")
def chat_history(thread_id: str | None = None, user: User = Depends(get_current_user),
                 db: Session = Depends(get_db)):
    """Persisted conversation for a thread (latest thread of the user if unspecified)."""
    thread = db.get(ChatThread, thread_id) if thread_id else None
    if (not thread or thread.user_id != user.id) and thread_id:
        return {"thread_id": None, "messages": []}
    if not thread or thread.user_id != user.id:
        thread = db.scalar(select(ChatThread).where(ChatThread.user_id == user.id)
                           .order_by(ChatThread.created_at.desc()))
    if not thread:
        return {"thread_id": None, "messages": []}
    rows = db.scalars(select(ChatMessage).where(ChatMessage.thread_id == thread.id)
                      .order_by(ChatMessage.seq)).all()
    return {"thread_id": thread.id, "messages": [
        {"role": m.role, "text": m.text, "trace": m.trace or [],
         "needs_confirmation": bool(m.needs_confirmation),
         "created_at": m.created_at.isoformat() if m.created_at else None} for m in rows]}


@app.post("/api/chat")
def chat(req: ChatRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    thread = _get_thread(db, user, req.thread_id)
    try:
        result = agent_mod.handle(db, user, req.message, thread.state or {})
    except services.DomainError as e:
        _save_turn(db, thread, user, req.message, f"Error: {e.message}", [])
        raise domain_error_to_http(e)
    thread.state = result.get("state", {})
    db.commit()
    _save_turn(db, thread, user, req.message, result.get("reply", ""), result.get("trace", []),
               result.get("needs_confirmation", False))
    return {**result, "thread_id": thread.id}


@app.post("/api/chat/stream")
async def chat_stream(req: ChatRequest, request: Request, user: User = Depends(get_current_user),
                      db: Session = Depends(get_db)):
    """SSE streaming (G1): trace events first, then reply chunks."""
    async def gen():
        thread = _get_thread(db, user, req.thread_id)
        try:
            result = agent_mod.handle(db, user, req.message, thread.state or {})
        except services.DomainError as e:
            _save_turn(db, thread, user, req.message, f"Error: {e.message}", [])
            yield f"event: error\ndata: {json.dumps({'code': e.code, 'message': e.message})}\n\n"
            return
        thread.state = result.get("state", {})
        db.commit()
        _save_turn(db, thread, user, req.message, result.get("reply", ""), result.get("trace", []),
                   result.get("needs_confirmation", False))
        for entry in result.get("trace", []):
            yield f"event: trace\ndata: {json.dumps(entry)}\n\n"
        for word in result.get("reply", "").split(" "):
            yield f"event: token\ndata: {json.dumps({'text': word + ' '})}\n\n"
            await asyncio.sleep(0.01)
        yield f"event: done\ndata: {json.dumps({k: result.get(k) for k in ('cart', 'state', 'needs_confirmation', 'confirmation_id', 'order')})}\n\n"
        yield f"event: thread\ndata: {json.dumps({'thread_id': thread.id})}\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream")


# --------------------------------------------------------------------------- bonus: suggestions, groups
@app.get("/api/suggestions")
def suggestions(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    w = weather_mod.get_weather(user.city)
    hour = weather_mod.ist_hour()
    weather_tip = weather_mod.suggest_for_weather(w, hour)
    if 5 <= hour < 11:
        tod = "Good morning! Breakfast ideas: idli, dosa or upma?"
    elif 11 <= hour < 16:
        tod = "Lunch time! Biryani or a thali?"
    elif 16 <= hour < 19:
        tod = "Evening snack time — chaat or pakode?"
    else:
        tod = "Dinner time — what sounds good tonight?"
    return {"time_of_day": tod, "weather": w, "weather_suggestion": weather_tip,
            "usual": services.user_usual(db, user)}


@app.get("/api/weather")
def weather(city: str | None = None, user: User = Depends(get_current_user)):
    return weather_mod.get_weather(city or user.city) or {"error": "weather unavailable"}


@app.post("/api/groups")
def create_group(req: GroupCreateRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return services.create_group_cart(db, user, req.title)


@app.get("/api/groups/{share_token}")
def get_group(share_token: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        gc = services.group_cart_by_token(db, share_token)
        return services.group_view(db, gc, user)
    except services.DomainError as e:
        raise domain_error_to_http(e)


@app.post("/api/groups/{share_token}/items")
def add_group_item(share_token: str, req: AddItemRequest, user: User = Depends(get_current_user),
                   db: Session = Depends(get_db)):
    try:
        gc = services.group_cart_by_token(db, share_token)
        return services.add_to_group_cart(db, user, gc, req.dish_id, req.quantity)
    except services.DomainError as e:
        raise domain_error_to_http(e)


@app.post("/api/groups/{group_id}/preview")
def preview_group(group_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    gc = db.get(GroupCart, group_id)
    if not gc or gc.host_user_id != user.id:
        raise HTTPException(403, "only the host can preview/place a group order")
    try:
        return services.preview_order(db, user, group_cart_id=gc.id)
    except services.DomainError as e:
        raise domain_error_to_http(e)


@app.post("/api/groups/{group_id}/orders")
def place_group(group_id: str, req: PlaceOrderRequest, user: User = Depends(get_current_user),
                db: Session = Depends(get_db)):
    gc = db.get(GroupCart, group_id)
    if not gc or gc.host_user_id != user.id:
        raise HTTPException(403, "only the host can preview/place a group order")
    try:
        return services.place_order(db, user, req.confirmation_id)
    except services.DomainError as e:
        raise domain_error_to_http(e)


# --------------------------------------------------------------------------- MCP mount (set in mcp_server.register)
def mount_mcp(mcp_app, lifespan_ctx=None):
    global _mcp_app
    _mcp_app = mcp_app
    app.mount("/mcp", mcp_app)


try:
    from .mcp_server import register_mcp

    register_mcp(app)
except Exception as exc:  # pragma: no cover - MCP optional at import; REST stays up
    import logging

    logging.getLogger("twiggy").warning("MCP mount deferred: %s", exc)
