import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_uuid() -> str:
    return str(uuid.uuid4())


class Diet(str, enum.Enum):
    VEG = "veg"
    JAIN = "jain"
    EGGETARIAN = "eggetarian"
    NONVEG = "nonveg"


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_uuid)
    email: Mapped[str | None] = mapped_column(String, unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String, default="")
    diet: Mapped[str] = mapped_column(String, default="nonveg")
    allergens: Mapped[list] = mapped_column(JSON, default=list)
    city: Mapped[str] = mapped_column(String, default="Bengaluru")
    address: Mapped[str] = mapped_column(Text, default="")
    budget: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)  # optional preference
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    carts: Mapped[list["Cart"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    orders: Mapped[list["Order"]] = relationship(back_populates="user", cascade="all, delete-orphan")


class Restaurant(Base):
    __tablename__ = "restaurants"
    id: Mapped[str] = mapped_column(String, primary_key=True)  # R001..R120 (dataset ids preserved)
    name: Mapped[str] = mapped_column(String, index=True)
    city: Mapped[str] = mapped_column(String, index=True)
    cuisine: Mapped[str] = mapped_column(String, index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    lat: Mapped[float] = mapped_column(Float)
    lng: Mapped[float] = mapped_column(Float)
    rating: Mapped[float] = mapped_column(Float)
    open_hours: Mapped[str] = mapped_column(String, default="10:00-23:00")
    is_open: Mapped[bool] = mapped_column(Boolean, default=True)
    price_band: Mapped[int] = mapped_column(Integer, default=2)

    dishes: Mapped[list["Dish"]] = relationship(back_populates="restaurant", cascade="all, delete-orphan")


class Dish(Base):
    __tablename__ = "dishes"
    id: Mapped[str] = mapped_column(String, primary_key=True)  # D0001..D3000
    restaurant_id: Mapped[str] = mapped_column(String, ForeignKey("restaurants.id"), index=True)
    name: Mapped[str] = mapped_column(String, index=True)
    veg_type: Mapped[str] = mapped_column(String, index=True)  # veg | egg | nonveg
    jain_friendly: Mapped[bool] = mapped_column(Boolean, default=False)
    spice_level: Mapped[int] = mapped_column(Integer, default=0)
    allergens: Mapped[list] = mapped_column(JSON, default=list)
    price: Mapped[int] = mapped_column(Integer)
    prep_minutes: Mapped[int] = mapped_column(Integer)
    rating: Mapped[float] = mapped_column(Float)

    restaurant: Mapped[Restaurant] = relationship(back_populates="dishes")


class Cart(Base):
    __tablename__ = "carts"
    __table_args__ = (UniqueConstraint("user_id", "group_cart_id", name="uq_user_cart"),)
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(String, ForeignKey("users.id"), index=True)
    group_cart_id: Mapped[str | None] = mapped_column(String, ForeignKey("group_carts.id"), nullable=True, index=True)
    restaurant_id: Mapped[str | None] = mapped_column(String, ForeignKey("restaurants.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    user: Mapped[User] = relationship(back_populates="carts")
    items: Mapped[list["CartItem"]] = relationship(back_populates="cart", cascade="all, delete-orphan")


class CartItem(Base):
    __tablename__ = "cart_items"
    __table_args__ = (UniqueConstraint("cart_id", "dish_id", name="uq_cart_dish"),)
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_uuid)
    cart_id: Mapped[str] = mapped_column(String, ForeignKey("carts.id"), index=True)
    dish_id: Mapped[str] = mapped_column(String, ForeignKey("dishes.id"))
    quantity: Mapped[int] = mapped_column(Integer, default=1)

    cart: Mapped[Cart] = relationship(back_populates="items")


class OrderStatus(str, enum.Enum):
    PLACED = "PLACED"
    ACCEPTED = "ACCEPTED"
    PREPARING = "PREPARING"
    OUT_FOR_DELIVERY = "OUT_FOR_DELIVERY"
    DELIVERED = "DELIVERED"
    CANCELLED = "CANCELLED"


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(String, ForeignKey("users.id"), index=True)
    restaurant_id: Mapped[str] = mapped_column(String, ForeignKey("restaurants.id"))
    status: Mapped[str] = mapped_column(String, default=OrderStatus.PLACED.value, index=True)
    address: Mapped[str] = mapped_column(Text, default="")  # always from the user's profile, never tool input
    total: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    status_changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    eta_minutes: Mapped[int] = mapped_column(Integer, default=30)

    user: Mapped[User] = relationship(back_populates="orders")
    items: Mapped[list["OrderItem"]] = relationship(back_populates="order", cascade="all, delete-orphan")


class OrderItem(Base):
    __tablename__ = "order_items"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_uuid)
    order_id: Mapped[str] = mapped_column(String, ForeignKey("orders.id"), index=True)
    dish_id: Mapped[str] = mapped_column(String, ForeignKey("dishes.id"))
    name: Mapped[str] = mapped_column(String)
    price: Mapped[int] = mapped_column(Integer)
    quantity: Mapped[int] = mapped_column(Integer)

    order: Mapped[Order] = relationship(back_populates="items")


class Confirmation(Base):
    """Server-side order confirmation. Lives in code/DB — an LLM cannot bypass it."""

    __tablename__ = "confirmations"
    id: Mapped[str] = mapped_column(String, primary_key=True)  # opaque random id returned by preview_order
    user_id: Mapped[str] = mapped_column(String, ForeignKey("users.id"), index=True)
    cart_id: Mapped[str] = mapped_column(String, ForeignKey("carts.id"), index=True)
    cart_hash: Mapped[str] = mapped_column(String)  # hash of items+total at preview time
    total: Mapped[int] = mapped_column(Integer)
    requires_reconfirm: Mapped[bool] = mapped_column(Boolean, default=False)  # total > 2000
    reconfirm_ack: Mapped[bool] = mapped_column(Boolean, default=False)  # fresh preview after REFUSED first confirmation
    reconfirm_refused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class GroupCart(Base):
    """Bonus: shared cart. Guests add items; only the host can preview/place."""

    __tablename__ = "group_carts"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_uuid)
    host_user_id: Mapped[str] = mapped_column(String, ForeignKey("users.id"), index=True)
    share_token: Mapped[str] = mapped_column(String, unique=True, index=True, default=new_uuid)
    title: Mapped[str] = mapped_column(String, default="Group order")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ChatThread(Base):
    __tablename__ = "chat_threads"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_uuid)
    user_id: Mapped[str] = mapped_column(String, ForeignKey("users.id"), index=True)
    state: Mapped[dict] = mapped_column(JSON, default=dict)  # pending confirmation, last search, etc.
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    messages: Mapped[list["ChatMessage"]] = relationship(back_populates="thread", cascade="all, delete-orphan")


class ChatMessage(Base):
    """One persisted chat turn, so the conversation survives a page refresh.

    `seq` is an autoincrement ordering key (uuids don't sort); `trace` keeps
    the step list for re-rendering; `needs_confirmation` lets the UI restore
    the confirm bar after a reload.
    """

    __tablename__ = "chat_messages"
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    thread_id: Mapped[str] = mapped_column(String, ForeignKey("chat_threads.id"), index=True)
    user_id: Mapped[str] = mapped_column(String, ForeignKey("users.id"), index=True)
    role: Mapped[str] = mapped_column(String)  # user | assistant
    text: Mapped[str] = mapped_column(Text, default="")
    trace: Mapped[list] = mapped_column(JSON, default=list)
    needs_confirmation: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    thread: Mapped[ChatThread] = relationship(back_populates="messages")
