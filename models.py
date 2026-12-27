from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Point(Input):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


Count = Annotated[int, Field(ge=0, le=500)]
Identifier = Annotated[str, Field(min_length=1, max_length=128)]
Money = Annotated[int, Field(gt=0, le=10**12)]


class Actors(Input):
    riders: Count
    customers: Count
    restaurants: Count
    near: Point
    rider_capacity: int = Field(default=2, ge=1, le=10)


class Create(Input):
    restaurant_id: Identifier
    total: Money
    delivery_location: Point | None = None


class Change(Input):
    status: Literal["ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


class Payment(Input):
    order_id: Identifier
    amount: Money


class Event(Input):
    id: Identifier
    type: Literal["payment.succeeded"]
    data: Payment


class Question(Input):
    order_id: Identifier
    question: str = Field(min_length=1, max_length=500)


class Order(BaseModel):
    id: str
    status: str
    total: int
    paid: bool
    restaurant_id: str
    rider_id: str | None
    location: dict | None
    eta_seconds: int | None


class Actor(BaseModel):
    id: str
    token: str


class Rider(Actor):
    capacity: int


class SeedResult(BaseModel):
    riders: list[Rider]
    restaurants: list[Actor]
    customers: list[Actor]


class Offer(BaseModel):
    offer_id: str
    order_id: str


class Offers(BaseModel):
    offers: list[Offer]


class SupportResult(BaseModel):
    answer: str
    intent: Literal["track", "delay"]
    delay_reason: str
    tools: list[str]
    order: Order


class ErrorDetail(BaseModel):
    code: int
    message: str


class Failure(BaseModel):
    error: ErrorDetail
