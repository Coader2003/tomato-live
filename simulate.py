"""HTTP-only simulator. Run against an empty, isolated evaluation database."""

import argparse
import asyncio
import hmac
import json
import math
import os
import time
import uuid
from collections import Counter

import httpx

CENTER = {"lat": 21.1458, "lng": 79.0882}


def signed(event, timestamp=None):
    raw = json.dumps(event).encode()
    t = str(int(time.time()) if timestamp is None else timestamp)
    key = os.getenv("WEBHOOK_SECRET", "whsec_aiopen_r2_test").encode()
    mac = hmac.digest(key, t.encode() + b"." + raw, "sha256").hex()
    return dict(
        content=raw,
        headers={"Content-Type": "application/json", "X-Signature": f"t={t},v1={mac}"},
    )


def auth(actor):
    return {"Authorization": "Bearer " + actor["token"]}


async def simulate(url, orders, riders):
    start = time.monotonic()
    limit = asyncio.Semaphore(24)
    assigned, ready, finished = {}, {}, set()
    loads = Counter()
    peak = 0
    pings = 0
    async with httpx.AsyncClient(
        base_url=url + "/api/", timeout=30, trust_env=False
    ) as client:

        async def call(path, actor=None, method="POST", **kw):
            if actor:
                kw.setdefault("headers", {}).update(auth(actor))
            async with limit:
                response = await client.request(method, path, **kw)
                response.raise_for_status()
                return response.json()

        actors = await call(
            "eval/actors",
            json=dict(
                riders=riders,
                restaurants=5,
                customers=50,
                near=CENTER,
                rider_capacity=2,
            ),
        )

        async def move():
            nonlocal pings
            while True:
                t = time.monotonic() - start
                await asyncio.gather(
                    *(
                        call(
                            f"riders/{r['id']}/location",
                            r,
                            json={
                                "lat": CENTER["lat"] + 0.008 * math.sin(i + t / 10),
                                "lng": CENTER["lng"] + 0.012 * math.cos(i * 3 + t / 10),
                            },
                        )
                        for i, r in enumerate(actors["riders"])
                    )
                )
                pings += riders
                await asyncio.sleep(max(0.01, 5 - (time.monotonic() - start - t)))

        async def place(i):
            shop = actors["restaurants"][i % 5]
            result = await call(
                "orders",
                actors["customers"][i % 50],
                headers={"Idempotency-Key": uuid.uuid4().hex},
                json=dict(
                    restaurant_id=shop["id"],
                    total=2500,
                    delivery_location={"lat": 21.16, "lng": 79.09},
                ),
            )
            oid = result["id"]
            await call(
                "payments/webhook",
                **signed(
                    dict(
                        id=uuid.uuid4().hex,
                        type="payment.succeeded",
                        data=dict(order_id=oid, amount=result["total"]),
                    )
                ),
            )
            for status in ("ACCEPTED", "READY"):
                if status == "READY":
                    ready[oid] = time.monotonic()
                await call(f"orders/{oid}/status", shop, json=dict(status=status))

        async def deliver(r, offer):
            nonlocal peak
            rid, oid = r["id"], offer["order_id"]
            result = await call(f"riders/{rid}/offers/{offer['offer_id']}/accept", r)
            assert (
                result["rider_id"] == rid
                and result["id"] == oid
                and oid not in assigned
            )
            assigned[oid] = time.monotonic() - ready[oid]
            loads[rid] += 1
            peak = max(peak, loads[rid])
            assert loads[rid] <= r["capacity"]
            for status in ("PICKED_UP", "DELIVERED"):
                await asyncio.sleep(0.6)
                result = await call(f"orders/{oid}/status", r, json=dict(status=status))
                assert result["status"] == status and result["rider_id"] == rid
            loads[rid] -= 1
            finished.add(oid)

        async def drive(r):
            while len(finished) < orders:
                batch = await call(f"riders/{r['id']}/offers", r, "GET")
                await asyncio.gather(*(deliver(r, o) for o in batch["offers"]))
                await asyncio.sleep(0.35)

        movement = asyncio.create_task(move())
        try:
            await asyncio.gather(
                *(place(i) for i in range(orders)),
                *(drive(r) for r in actors["riders"]),
            )
        finally:
            movement.cancel()
            try:
                await movement
            except asyncio.CancelledError:
                pass
        assert len(finished) == len(assigned) == len(ready) == orders and not any(
            loads.values()
        )
        print(
            dict(
                delivered=len(finished),
                riders=riders,
                pings=pings,
                peak_load=peak,
                elapsed_s=round(time.monotonic() - start, 2),
                p95_ready_request_to_accept_s=round(
                    sorted(assigned.values())[math.ceil(0.95 * orders) - 1], 2
                ),
            )
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--riders", type=int, default=100)
    args = parser.parse_args()
    asyncio.run(asyncio.wait_for(simulate(args.url, args.orders, args.riders), 120))
