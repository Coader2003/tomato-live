"""Verify a deployed instance with synthetic data. Use an isolated location."""

import argparse
import json
import time
import uuid

import httpx

from simulate import auth, signed


def smoke(url, expire=False):
    point = {"lat": 18.523, "lng": 73.856}
    with httpx.Client(
        base_url=url.rstrip("/") + "/", timeout=100, trust_env=False
    ) as c:
        c.get("healthz").raise_for_status()
        c.get("docs").raise_for_status()

        def post(path, actor=None, **kw):
            if actor:
                kw.setdefault("headers", {}).update(auth(actor))
            return c.post("api/" + path, **kw).raise_for_status().json()

        actors = post(
            "eval/actors",
            json=dict(
                riders=2, restaurants=1, customers=1, near=point, rider_capacity=2
            ),
        )
        buyer, shop = actors["customers"][0], actors["restaurants"][0]
        near, far = actors["riders"]
        post(f"riders/{far['id']}/location", far, json=dict(point, lat=18.531))
        order = post(
            "orders",
            buyer,
            json=dict(
                restaurant_id=shop["id"],
                total=6500,
                delivery_location=dict(point, lat=18.538),
            ),
            headers={"Idempotency-Key": uuid.uuid4().hex},
        )
        oid = order["id"]
        post(
            "payments/webhook",
            **signed(
                dict(
                    id=uuid.uuid4().hex,
                    type="payment.succeeded",
                    data=dict(order_id=oid, amount=6500),
                )
            ),
        )

        def change(status, actor):
            return post(f"orders/{oid}/status", actor, json=dict(status=status))

        change("ACCEPTED", shop)
        change("READY", shop)

        def claim_path(actor, timeout):
            until = time.monotonic() + timeout
            prefix = f"riders/{actor['id']}/offers"
            while time.monotonic() < until:
                offers = (
                    c.get("api/" + prefix, headers=auth(actor))
                    .raise_for_status()
                    .json()["offers"]
                )
                for offer in offers:
                    if offer["order_id"] == oid:
                        return f"{prefix}/{offer['offer_id']}/accept"
                time.sleep(0.15)
            raise TimeoutError(
                "No offer. Use an isolated database or wait for previous riders to go offline."
            )

        rider = near
        path = claim_path(near, 6)
        if expire:
            start = time.monotonic()
            next_path = claim_path(far, 36)
            elapsed = time.monotonic() - start
            assert 28 <= elapsed <= 36, elapsed
            assert c.post("api/" + path, headers=auth(near)).status_code == 409
            print(f"Reoffered after {elapsed:.2f}s. Late claim rejected.")
            rider, path = far, next_path
        with c.stream("GET", f"api/orders/{oid}/track", headers=auth(buyer)) as stream:
            stream.raise_for_status()
            frames = (
                json.loads(line[6:])
                for line in stream.iter_lines()
                if line.startswith("data: ")
            )

            def observe(test):
                for frame in frames:
                    if test(frame):
                        print(frame["status"], "ETA seconds", frame["eta_seconds"])
                        return frame
                raise AssertionError("Stream closed early")

            observe(lambda f: f["status"] == "READY")
            post(path, rider)
            observe(lambda f: f["rider_id"] == rider["id"])
            change("PICKED_UP", rider)
            initial = observe(lambda f: f["status"] == "PICKED_UP")
            post(f"riders/{rider['id']}/location", rider, json=dict(point, lat=18.536))
            observe(lambda f: f["eta_seconds"] < initial["eta_seconds"])
            for question in ["Where is my order?", "Why is it late?"]:
                reply = post(
                    "support/ask", buyer, json=dict(order_id=oid, question=question)
                )
                assert reply["order"]["status"] == "PICKED_UP"
                print(reply["intent"], reply["delay_reason"])
            change("DELIVERED", rider)
            observe(lambda f: f["status"] == "DELIVERED" and f["eta_seconds"] == 0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--expire", action="store_true")
    args = parser.parse_args()
    smoke(args.url, args.expire)
