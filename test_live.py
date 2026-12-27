"""Real HTTP and SSE against a temporary SQLite file. No external services."""

import json
import os
import secrets
import socket
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

import httpx
import uvicorn

import dispatch
from simulate import CENTER, auth, signed
from store import connect, uid, write


class Live(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(
            os.environ,
            DB=temp.name + "/test.db",
            ENABLE_EVAL="1",
            JWT_SECRET=secrets.token_hex(32),
            WEBHOOK_SECRET="whsec_aiopen_r2_test",
        )
        env.start()
        self.addCleanup(env.stop)
        from main import app

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(
            target=server.run, kwargs=dict(sockets=[sock]), daemon=True
        )
        thread.start()

        def shutdown():
            server.should_exit = True
            thread.join(5)
            sock.close()

        self.addCleanup(shutdown)
        for _ in range(300):
            if server.started:
                break
            time.sleep(0.01)
        self.assertTrue(server.started)
        self.c = httpx.Client(base_url=f"http://127.0.0.1:{port}/api/", trust_env=False)
        self.addCleanup(self.c.close)
        self.db = connect()
        self.addCleanup(self.db.close)
        actors = self.c.post(
            "eval/actors",
            json=dict(
                near=CENTER, riders=2, customers=2, restaurants=1, rider_capacity=1
            ),
        ).json()
        self.buyer, self.other = actors["customers"]
        self.shop = actors["restaurants"][0]
        self.r, self.far = actors["riders"]
        self.ping(self.far, 21.16)

    def ping(self, r, lat):
        return self.c.post(
            f"riders/{r['id']}/location",
            headers=auth(r),
            json=dict(lat=lat, lng=CENTER["lng"]),
        ).raise_for_status()

    def create(self, key, total=300):
        return self.c.post(
            "orders",
            headers={**auth(self.buyer), "Idempotency-Key": key},
            json=dict(restaurant_id=self.shop["id"], total=total),
        )

    def change(self, id, status, actor=None):
        return self.c.post(
            f"orders/{id}/status",
            headers=auth(actor or self.shop),
            json=dict(status=status),
        )

    def event(self, id):
        return dict(
            id=uid(), type="payment.succeeded", data=dict(order_id=id, amount=300)
        )

    def ready(self):
        id = self.create(uid()).raise_for_status().json()["id"]
        self.c.post("payments/webhook", **signed(self.event(id))).raise_for_status()
        for status in ("ACCEPTED", "READY"):
            self.change(id, status).raise_for_status()
        return id

    def offer(self, r):
        for _ in range(100):
            batch = self.c.get(f"riders/{r['id']}/offers", headers=auth(r)).json()[
                "offers"
            ]
            if batch:
                return batch[0]["offer_id"]
            time.sleep(0.02)
        self.fail("Missing offer")

    def accept(self, r, offer):
        return self.c.post(f"riders/{r['id']}/offers/{offer}/accept", headers=auth(r))

    def test_limits_docs_admin_validation(self):
        from auth import token

        id = self.create(uid()).json()["id"]
        admin = {"Authorization": "Bearer " + token("ops", "admin")}
        self.c.get(f"orders/{id}", headers=admin).raise_for_status()
        self.c.get("/../docs").raise_for_status()
        paths = self.c.get("/../openapi.json").json()["paths"]
        self.assertIn("/api/orders/{id}/track", paths)
        invalid = self.c.post(
            f"riders/{self.r['id']}/location",
            headers=auth(self.r),
            json={"lat": 91, "lng": 1},
        )
        self.assertEqual(invalid.json()["error"]["code"], 422)
        for _ in range(15):
            response = self.c.post(
                "support/ask",
                headers=admin,
                json=dict(order_id=id, question="why is it late?"),
            )
        self.assertEqual(response.status_code, 429)

    def test_payments_auth_idempotency(self):
        with ThreadPoolExecutor(8) as pool:
            ids = {
                resp.raise_for_status().json()["id"]
                for resp in pool.map(self.create, ["same"] * 12)
            }
        self.assertEqual(len(ids), 1)
        id = ids.pop()
        self.assertEqual(self.create("same", 400).status_code, 409)
        self.assertEqual(self.c.get(f"orders/{id}").status_code, 401)
        self.assertEqual(
            self.c.get(f"orders/{id}", headers=auth(self.other)).status_code, 403
        )
        self.assertEqual(self.change(id, "ACCEPTED").status_code, 409)
        self.assertEqual(self.change(id, "READY").status_code, 409)
        event = self.event(id)

        def pay(kw):
            return self.c.post("payments/webhook", **kw).status_code

        forged = signed(event)
        forged["content"] += b" "
        self.assertEqual(pay(forged), 401)
        self.assertEqual(pay(signed(event, 1)), 401)
        event["data"]["amount"] = 301
        self.assertEqual(pay(signed(event)), 409)
        event["data"]["amount"] = 300
        self.assertEqual(pay(signed(event)), 200)
        self.assertEqual(pay(signed(event)), 409)
        self.assertEqual(self.change(id, "ACCEPTED", self.other).status_code, 403)
        self.change(id, "ACCEPTED").raise_for_status()
        self.assertEqual(self.change(id, "CANCELLED", self.buyer).status_code, 409)
        self.change(id, "CANCELLED").raise_for_status()
        self.assertEqual(self.change(id, "READY").status_code, 409)

    def test_concurrent_workers_and_claims(self):
        def compete(_):
            with closing(connect()) as db:
                for _ in range(15):
                    dispatch.dispatch(db)
                    time.sleep(0.01)

        with ThreadPoolExecutor(12) as pool:
            tasks = [pool.submit(compete, i) for i in range(4)]
            ids = list(pool.map(lambda _: self.ready(), range(6)))
            for task in tasks:
                task.result()
            offer = self.offer(self.r)
            self.offer(self.far)
            rows = self.db.execute("select * from offers where state='OPEN'").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(len({o["order_id"] for o in rows}), 2)
            self.assertEqual(len({o["rider_id"] for o in rows}), 2)
            self.assertEqual(self.accept(self.far, offer).status_code, 404)
            results = list(
                pool.map(lambda _: self.accept(self.r, offer).status_code, ids * 2)
            )
            self.assertCountEqual(results, [200] + [409] * 11)

    def test_expire_and_reoffer(self):
        oid = self.ready()
        offer = self.offer(self.r)
        with write(self.db):
            self.db.execute("update offers set expires=0.5 where offer_id=?", (offer,))
        self.assertEqual(self.accept(self.r, offer).status_code, 409)
        self.db.execute("update jobs set due=0")
        new = self.offer(self.far)
        self.assertEqual(self.accept(self.far, new).json()["id"], oid)
        self.assertEqual(self.accept(self.r, offer).status_code, 409)

    def test_offline_radius_and_cancel(self):
        self.db.execute(
            "update actors set seen=? where id=?", (time.time() - 61, self.r["id"])
        )
        self.ping(self.far, 22)
        oid = self.ready()
        time.sleep(0.25)
        self.assertEqual(
            self.db.execute("select count(*) from offers").fetchone()[0], 0
        )
        self.ping(self.r, 21.1458)
        offer = self.offer(self.r)
        self.change(oid, "CANCELLED").raise_for_status()
        self.assertEqual(self.accept(self.r, offer).status_code, 409)

    def test_tracking_support_and_completion(self):
        id = self.ready()
        path = f"orders/{id}/track"
        self.assertEqual(self.c.get(path, headers=auth(self.other)).status_code, 403)
        with self.c.stream("GET", path, headers=auth(self.buyer)) as stream:
            events = (
                json.loads(s[6:]) for s in stream.iter_lines() if s.startswith("data: ")
            )
            self.assertIsNone(next(events)["rider_id"])
            self.accept(self.r, self.offer(self.r)).raise_for_status()
            self.assertEqual(next(events)["rider_id"], self.r["id"])
            self.change(id, "PICKED_UP", self.r).raise_for_status()
            before = next(events)
            self.ping(self.r, 21.155)
            after = next(events)
            self.assertGreater(after["eta_seconds"], before["eta_seconds"])
            for q, label in [
                ("where is my order?", "track"),
                ("why is it late?", "delay"),
            ]:
                reply = self.c.post(
                    "support/ask",
                    headers=auth(self.buyer),
                    json=dict(order_id=id, question=q),
                ).json()
                self.assertEqual(reply["intent"], label)
                self.assertEqual(reply["order"], after)
                self.assertIn("PICKED_UP", reply["answer"])
            self.change(id, "DELIVERED", self.r).raise_for_status()
            self.assertEqual(next(events)["status"], "DELIVERED")
            self.assertIsNone(next(events, None))

    def test_batch_route_and_privacy(self):
        self.db.execute("update actors set capacity=2 where id=?", (self.r["id"],))
        first = self.ready()
        self.accept(self.r, self.offer(self.r)).raise_for_status()
        second = self.ready()
        self.db.execute("update orders set lat=21.165 where id=?", (second,))
        self.accept(self.r, self.offer(self.r)).raise_for_status()
        path = f"riders/{self.r['id']}/route"
        self.assertEqual(self.c.get(path, headers=auth(self.buyer)).status_code, 403)
        route = (
            self.c.get(path, headers=auth(self.r)).raise_for_status().json()["stops"]
        )
        self.assertEqual(
            [x["action"] for x in route], ["pickup", "pickup", "drop", "drop"]
        )
        self.assertEqual([x["order_id"] for x in route[2:]], [first, second])
        self.assertEqual(route[1]["eta_seconds"], 90)
        self.assertGreater(route[3]["eta_seconds"], route[2]["eta_seconds"])
        result = self.c.get(f"orders/{second}", headers=auth(self.buyer)).json()
        self.assertEqual(result["eta_seconds"], route[3]["eta_seconds"])
        self.assertNotIn(first, json.dumps(result))
        self.change(first, "CANCELLED").raise_for_status()
        self.assertEqual(len(self.c.get(path, headers=auth(self.r)).json()["stops"]), 2)

    def test_surge_and_ops(self):
        from auth import token

        self.ping(self.r, 21.205)
        self.ping(self.far, 22)
        ids = [self.ready() for _ in range(10)]
        with write(self.db):
            self.db.execute("update orders set changed=changed-4")
            self.db.execute("update jobs set due=0")
        result = self.accept(self.r, self.offer(self.r)).raise_for_status().json()
        self.assertIn(result["id"], ids)
        path = "admin/dispatch"
        self.assertEqual(self.c.get(path, headers=auth(self.r)).status_code, 403)
        stats = self.c.get(
            path, headers={"Authorization": "Bearer " + token("ops", "admin")}
        ).json()
        self.assertEqual(stats["active_orders"], 1)

    def test_payment_race_and_cross_order_replay(self):
        oid = self.create(uid()).json()["id"]
        event = self.event(oid)

        def submit(_):
            return self.c.post("payments/webhook", **signed(event)).status_code

        with ThreadPoolExecutor(8) as pool:
            self.assertCountEqual(pool.map(submit, range(8)), [200] + [409] * 7)
        second = self.create(uid()).json()["id"]
        event["data"]["order_id"] = second
        self.assertEqual(submit(None), 409)
        self.assertEqual(self.change(second, "ACCEPTED").status_code, 409)

    def test_capacity_release_and_stale_tracking(self):
        oid = self.ready()
        self.accept(self.r, self.offer(self.r)).raise_for_status()
        self.db.execute(
            "update actors set seen=? where id=?", (time.time() - 61, self.r["id"])
        )
        result = self.c.post(
            "support/ask",
            headers=auth(self.buyer),
            json=dict(question="why is it late?", order_id=oid),
        ).json()
        self.assertEqual(result["delay_reason"], "STALE_LOCATION")
        self.assertIsNone(result["order"]["eta_seconds"])
        self.assertIsNone(result["order"]["location"])
        self.ping(self.r, 21.1458)
        self.change(oid, "PICKED_UP", self.r).raise_for_status()
        self.assertEqual(self.change(oid, "CANCELLED").status_code, 409)
        self.change(oid, "DELIVERED", self.r).raise_for_status()
        other = self.ready()
        self.assertEqual(self.accept(self.r, self.offer(self.r)).json()["id"], other)
