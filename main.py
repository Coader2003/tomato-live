import asyncio
import hmac
import json
import os
import re
import threading
from collections import defaultdict
from contextlib import asynccontextmanager
from time import time

from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException

import dispatch
from auth import identity, permit, require, token
from limits import consume
from models import (
    Actors,
    Change,
    Create,
    Event,
    Failure,
    Offers,
    Order,
    Point,
    Question,
    SeedResult,
    SupportResult,
)
from routing import plan
from store import connect, init, uid, write
from support import ask, tracking

webhook_key = os.environ["WEBHOOK_SECRET"].encode()
if not webhook_key:
    raise RuntimeError("Empty webhook secret")
listeners = defaultdict(set)


@asynccontextmanager
async def lifespan(app):
    global db
    db = connect()
    init(db)
    stop = threading.Event()
    worker = threading.Thread(target=dispatch.run, args=(stop,), daemon=True)
    app.state.worker = worker
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()
        db.close()


app = FastAPI(
    title="Tomato Live",
    version="2.0",
    lifespan=lifespan,
    description="Seed actors in evaluation mode. Authorize with one returned JWT per role. Totals use integer minor units.",
    responses={n: {"model": Failure} for n in (401, 403, 404, 409, 422, 429, 500)},
)


@app.exception_handler(HTTPException)
@app.exception_handler(RequestValidationError)
@app.exception_handler(Exception)
async def error(request, exc):
    code, message = 500, "Internal server error"
    if isinstance(exc, HTTPException):
        code, message = exc.status_code, exc.detail
    elif isinstance(exc, RequestValidationError):
        code = 422
        message = " | ".join(
            ".".join(map(str, e["loc"])) + " " + e["msg"] for e in exc.errors()
        )
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=code)


@app.get("/healthz")
async def health():
    require(app.state.worker.is_alive(), 503, "Worker unavailable")
    db.execute("select 1 from jobs limit 1")
    return {"status": "ok"}


@app.get("/api/riders/{id}/route")
async def route(id: str, user=Depends(identity)):
    """Recommended pickup and drop sequence for one or two active orders."""
    permit(user, "rider", id)
    rider = db.execute(
        "select seen from actors where id=? and role='rider'", (id,)
    ).fetchone()
    require(rider, 404, "Unknown rider")
    require(rider["seen"] > time() - dispatch.FRESH, 409, "Rider offline")
    count = db.execute(
        "select count(*) from orders where rider_id=? and status in ('READY','PICKED_UP')",
        (id,),
    ).fetchone()[0]
    require(count <= 2, 409, "Planner supports up to two active orders")
    return {"stops": plan(db, id)}


@app.get("/api/admin/dispatch")
async def metrics(user=Depends(identity)):
    """Current reservations and queue pressure. No customer coordinates."""
    permit(user, "admin")
    now = time()
    return dict(
        db.execute(
            """
        select (select count(*) from actors where seen>?) online_riders,
               (select count(*) from jobs where due<=?) due_jobs,
               (select count(*) from offers where state='OPEN' and expires>?) pending_offers,
               (select count(*) from offers where state='ACTIVE') active_orders,
               (select count(*) from offers where state='EXPIRED') expired_offers
        """,
            (now - dispatch.FRESH, now, now),
        ).fetchone()
    )


def lookup(id):
    row = db.execute("select * from orders where id=?", (id,)).fetchone()
    require(row, 404, "Order not found")
    return row


def notify(id):
    snapshot = tracking(db, lookup(id))
    for q in listeners.get(id, ()):
        if q.full():
            q.get_nowait()
        q.put_nowait(snapshot)
    return snapshot


def notify_route(id):
    snapshot = notify(id)
    if snapshot["rider_id"] and listeners:
        for row in db.execute(
            """select id from orders where rider_id=? and id<>?
                              and status in ('READY','PICKED_UP')""",
            (snapshot["rider_id"], id),
        ):
            if row["id"] in listeners:
                notify(row["id"])
    return snapshot


@app.post("/api/eval/actors", response_model=SeedResult)
async def actors(body: Actors, request: Request):
    require(os.getenv("ENABLE_EVAL") == "1", 404, "Disabled")
    consume(("eval", request.client.host), 1, 10)
    result = {}
    with write(db):
        for role in ("rider", "customer", "restaurant"):
            key = role + "s"
            result[key] = []
            for _ in range(getattr(body, key)):
                id = uid()
                item = dict(id=id, token=token(id, role))
                if role == "rider":
                    item["capacity"] = body.rider_capacity
                db.execute(
                    "insert into actors(id,role,capacity,lat,lng) values(?,?,?,?,?)",
                    (id, role, item.get("capacity"), body.near.lat, body.near.lng),
                )
                if role == "rider":
                    db.execute("update actors set seen=? where id=?", (time(), id))
                result[key].append(item)
    return result


@app.post("/api/orders", response_model=Order, status_code=201)
async def create(
    body: Create,
    user=Depends(identity),
    key: str = Header(alias="Idempotency-Key", min_length=1, max_length=128),
):
    require(user["role"] == "customer", 403, "Customer required")
    require(key.strip(), 422, "Empty key")
    customer = user["sub"]
    payload = body.model_dump_json()
    with write(db):
        previous = db.execute(
            "select * from orders where customer_id=? and ikey=?", (customer, key)
        ).fetchone()
        if previous:
            require(
                previous["payload"] == payload, 409, "Key reused with different body"
            )
            return tracking(db, previous)
        dest = db.execute(
            "select lat,lng from actors where id=? and role='customer'", (customer,)
        ).fetchone()
        require(dest, 403, "Unknown customer")
        require(
            db.execute(
                "select 1 from actors where id=? and role='restaurant'",
                (body.restaurant_id,),
            ).fetchone(),
            404,
            "Restaurant not found",
        )
        if body.delivery_location:
            dest = body.delivery_location.model_dump()
        id, now = uid(), time()
        db.execute(
            """insert into orders(id,customer_id,restaurant_id,total,lat,lng,created,changed,ikey,payload)
                    values(?,?,?,?,?,?,?,?,?,?)""",
            (
                id,
                customer,
                body.restaurant_id,
                body.total,
                dest["lat"],
                dest["lng"],
                now,
                now,
                key,
                payload,
            ),
        )
    return tracking(db, lookup(id))


@app.get("/api/orders/{id}", response_model=Order)
async def read(id: str, user=Depends(identity)):
    row = lookup(id)
    role = user["role"]
    require(
        role == "admin"
        or (
            role in ("customer", "rider", "restaurant")
            and user["sub"] == row[role + "_id"]
        ),
        403,
        "Forbidden",
    )
    return tracking(db, row)


@app.post("/api/payments/webhook")
async def payment(
    request: Request, body: Event, signature: str = Header(alias="X-Signature")
):
    """Sign the exact request bytes prefixed by the Unix timestamp and a dot."""
    match = re.fullmatch(r"t=([0-9]{1,12}),v1=([0-9a-f]{64})", signature)
    require(
        match and abs(time() - int(match[1])) <= 300,
        401,
        "Invalid timestamp or signature",
    )
    expected = hmac.digest(
        webhook_key, match[1].encode() + b"." + await request.body(), "sha256"
    ).hex()
    require(hmac.compare_digest(expected, match[2]), 401, "Bad signature")
    id = body.data.order_id
    with write(db):
        row = lookup(id)
        require(
            row["status"] == "PLACED" and not row["paid"],
            409,
            "Payment already processed or closed",
        )
        require(body.data.amount == row["total"], 409, "Amount mismatch")
        require(
            db.execute(
                "insert or ignore into payments values(?,?)", (body.id, id)
            ).rowcount,
            409,
            "Duplicate event",
        )
        db.execute("update orders set paid=1 where id=?", (id,))
    notify(id)
    return {"received": True}


STEPS = {
    "ACCEPTED": ("PLACED", "restaurant"),
    "READY": ("ACCEPTED", "restaurant"),
    "PICKED_UP": ("READY", "rider"),
    "DELIVERED": ("PICKED_UP", "rider"),
}


@app.post("/api/orders/{id}/status", response_model=Order)
async def change(id: str, body: Change, user=Depends(identity)):
    target = body.status
    with write(db):
        row = lookup(id)
        if target == "CANCELLED":
            role = user["role"]
            require(role in ("customer", "restaurant", "admin"), 403, "Forbidden")
            if role != "admin":
                permit(user, role, row[role + "_id"])
            allowed = (
                ("PLACED",) if role == "customer" else ("PLACED", "ACCEPTED", "READY")
            )
            require(row["status"] in allowed, 409, "Cancellation window closed")
        else:
            before, role = STEPS[target]
            require(row["status"] == before, 409, "Illegal transition")
            require(row["paid"], 409, "Payment required")
            require(row[role + "_id"], 409, "No assignment")
            permit(user, role, row[role + "_id"])
        now = time()
        db.execute("update orders set status=?,changed=? where id=?", (target, now, id))
        if target == "READY":
            db.execute("insert into jobs values(?,?)", (id, now))
        if target in ("CANCELLED", "DELIVERED"):
            db.execute("delete from jobs where order_id=?", (id,))
            db.execute(
                """update offers set state='CLOSED' where order_id=?
                          and state in ('ACTIVE','OPEN')""",
                (id,),
            )
    return notify_route(id)


@app.post("/api/riders/{id}/location")
async def ping(id: str, body: Point, user=Depends(identity)):
    permit(user, "rider", id)
    consume(("ping", id), 2, 12)
    now = time()
    require(
        db.execute(
            "update actors set lat=?,lng=?,seen=? where id=? and role='rider'",
            (body.lat, body.lng, now, id),
        ).rowcount,
        404,
        "Unknown rider",
    )
    if listeners:
        for row in db.execute(
            "select id from orders where rider_id=? and status in ('READY','PICKED_UP')",
            (id,),
        ):
            if row["id"] in listeners:
                notify(row["id"])
    return {"seen": now}


@app.get("/api/riders/{id}/offers", response_model=Offers)
async def offers(id: str, user=Depends(identity)):
    permit(user, "rider", id)
    return {
        "offers": [
            dict(r)
            for r in db.execute(
                """select offer_id,order_id from offers
        where rider_id=? and state='OPEN' and expires>?""",
                (id, time()),
            )
        ]
    }


@app.post("/api/riders/{id}/offers/{offerId}/accept", response_model=Order)
async def accept(id: str, offerId: str, user=Depends(identity)):
    permit(user, "rider", id)
    with write(db):
        now = time()
        offer = db.execute(
            "select * from offers where offer_id=? and rider_id=?", (offerId, id)
        ).fetchone()
        require(offer, 404, "Unknown offer")
        require(
            offer["state"] == "OPEN" and offer["expires"] > now,
            409,
            "Offer closed or expired",
        )
        require(
            db.execute(
                "select 1 from actors where id=? and seen>?", (id, now - dispatch.FRESH)
            ).fetchone(),
            409,
            "Rider offline",
        )
        order = offer["order_id"]
        require(
            db.execute(
                """update orders set rider_id=? where id=? and status='READY'
                           and rider_id is null""",
                (id, order),
            ).rowcount,
            409,
            "Order unavailable",
        )
        db.execute("update offers set state='ACTIVE' where offer_id=?", (offerId,))
        db.execute("delete from jobs where order_id=?", (order,))
    return notify_route(order)


@app.get(
    "/api/orders/{id}/track",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
)
async def stream(id: str, user=Depends(identity)):
    """Bearer-authenticated SSE. Each data message is a complete order snapshot."""
    permit(user, "customer", lookup(id)["customer_id"])

    async def events():
        q = asyncio.Queue(maxsize=32)
        listeners[id].add(q)
        try:
            current = tracking(db, lookup(id))
            while time() < user["exp"]:
                yield "data: " + json.dumps(current) + "\n\n"
                if current["status"] in ("DELIVERED", "CANCELLED"):
                    break
                try:
                    current = await asyncio.wait_for(q.get(), 5)
                except TimeoutError:
                    current = tracking(db, lookup(id))
        finally:
            listeners[id].discard(q)
            if not listeners[id]:
                del listeners[id]

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/support/ask", response_model=SupportResult)
async def support(body: Question, user=Depends(identity)):
    consume(("ask", user["sub"]), 1, 10)
    row = lookup(body.order_id)
    permit(user, "customer", row["customer_id"])
    return ask(db, row, body.question)
