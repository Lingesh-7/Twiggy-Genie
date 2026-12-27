from typing import Literal

from pydantic import BaseModel, Field

Diet = Literal["veg", "jain", "eggetarian", "nonveg"]


class EvalTokenRequest(BaseModel):
    diet: Diet = "nonveg"
    allergens: list[str] = Field(default_factory=list)
    city: str = "Bengaluru"
    budget: int = 500


class SignupRequest(BaseModel):
    email: str
    password: str = Field(min_length=6)
    diet: Diet = "nonveg"
    allergens: list[str] = Field(default_factory=list)
    city: str = "Bengaluru"
    address: str = ""
    budget: int | None = None  # optional preference; budgets vary per order, not per account


class LoginRequest(BaseModel):
    email: str
    password: str


class ProfileUpdate(BaseModel):
    diet: Diet | None = None
    allergens: list[str] | None = None
    city: str | None = None
    address: str | None = None
    budget: int | None = None


class AddItemRequest(BaseModel):
    dish_id: str
    quantity: int = 1


class UpdateItemRequest(BaseModel):
    dish_id: str
    quantity: int


class PlaceOrderRequest(BaseModel):
    confirmation_id: str


class ChatRequest(BaseModel):
    message: str
    thread_id: str | None = None


class GroupCreateRequest(BaseModel):
    title: str = "Group order"
