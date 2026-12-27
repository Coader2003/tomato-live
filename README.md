# Tomato Live

A single-city dispatch backend using Python 3.12, FastAPI, SQLite WAL and R-tree. One ASGI process owns the live streams. A separate thread with its own database connection drains a persistent dispatch queue. No external credentials are needed for the mock environment.

## Run locally on Windows

From the extracted directory in PowerShell, with Python 3.12 installed, run

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe local.py
```

On macOS or Linux use `python3.12 -m venv .venv`, then `.venv/bin/python -m pip install -r requirements.txt` and `.venv/bin/python local.py`.

Open [Swagger UI](http://127.0.0.1:8000/docs) or [OpenAPI JSON](http://127.0.0.1:8000/openapi.json). The local launcher enables evaluation and generates a fresh JWT key each start unless one is supplied. Old tokens expire on key rotation. The database defaults to tomato.db. Set DB to a new file path to isolate each simulation.

## Tests and load simulation

Use the same Python environment in another terminal. In Windows PowerShell substitute `.\.venv\Scripts\python.exe` for python.

```sh
python -m unittest -v
python simulate.py
python simulate.py --orders 300 --riders 100
```

The tests start real HTTP servers on ephemeral ports and temporary databases. The simulator requires a running evaluation instance with a **fresh database for each run**. Other online riders could receive offers. It defaults to 200 orders and 100 riders. It sends pings every five seconds, polls offers, verifies assignments and capacity, and accelerates pickup and delivery. The 120-second timeout covers the full run. For a repeatable test that starts its own empty server, run `python benchmark.py`. It exercises 300 orders and 100 riders, then audits the database for exactly one completed assignment per order and no remaining jobs or holds. Use `python benchmark.py --orders 200` for the smaller workload.

| Local run | Riders | Orders delivered | Elapsed | p95 READY request to accept | Peak load |
| --- | ---: | ---: | ---: | ---: | ---: |
| Clean Python 3.12 environment | 100 | 200 | 6.89 s | 1.99 s | 2 |
| Clean Python 3.12 environment | 100 | 300 | 12.84 s | 5.29 s | 2 |

Both runs passed the database audit. These are loopback bursts with accelerated deliveries. The READY timer includes client queuing and offer polling. Capacity is 200 concurrent reservations, so the last 100 must wait for slots. A full-day soak, internet latency, road travel and large subscriber counts remain unmeasured.

## Three-minute demo

Start the local server on a fresh DB, then run `python smoke.py --expire` in another terminal. It places and pays for one order, deliberately misses the first offer, verifies the 409 response, accepts with rider two, streams movement and ETA, asks both support questions and confirms delivery. Omit `--expire` for immediate acceptance. To target an isolated deployment use `python smoke.py --url https://YOUR-HOST`. Avoid concurrent smoke tests near the same pickup point. Previously seeded riders go offline after 60 seconds.

## Free evaluation deployment

The Render Blueprint in [render.yaml](render.yaml) provisions one Docker web service in Singapore on the free plan. Choose New Blueprint in Render, connect the public repository, review the free plan and apply. The configuration enables seed actors and the contest webhook key, and generates the independent signing key for JWTs. Check `/healthz`, then `/docs`. The [free filesystem](https://render.com/docs/free) is ephemeral. Redeploys, restarts and spin-down erase orders and actors. Start each evaluation by seeding fresh actors. Use only synthetic data. Disable evaluation and rotate the payment secret before non-contest use.

## API walkthrough

All paths below start with /api. Use JSON requests. Errors follow `{"error":{"code":409,"message":"Payment required"}}`. Authentication failures use 401, permission failures 403, missing resources 404, state conflicts 409, validation 422 and throttling 429.

1. POST /eval/actors without authentication, with `{"riders":2,"restaurants":1,"customers":1,"near":{"lat":21.1458,"lng":79.0882},"rider_capacity":2}`. The arrays contain id and token, plus capacity for riders. Actors start at the supplied point. Riders receive an initial ping. This endpoint requires ENABLE_EVAL=1.
2. Send `Authorization: Bearer <token>` on all subsequent requests except the webhook. In Swagger, enter the token alone under Authorize. As the customer, POST /orders with header `Idempotency-Key: lunch-1` and `{"restaurant_id":"<restaurant id>","total":2500,"delivery_location":{"lat":21.16,"lng":79.09}}`. Amounts are positive integer minor units. The optional destination defaults to the customer seed point. The mock trusts the provided price. A matching customer and key return the same order with current state. A changed body conflicts.
3. POST /payments/webhook with `{"id":"evt-1","type":"payment.succeeded","data":{"order_id":"<order id>","amount":2500}}`. Set X-Signature to `t=<timestamp>,v1=<hex>`. Use Unix seconds and HMAC-SHA256 over the timestamp, a dot and the exact body bytes. See signed() in simulate.py. The service checks a five-minute window, exact amount, unique event ID and one payment per order. Replays return 409 without side effects. Payment marks the order paid and leaves restaurant acceptance pending.
4. As the restaurant, POST /orders/{id}/status with `{"status":"ACCEPTED"}` and then `{"status":"READY"}`. Only a paid PLACED order can be accepted. READY enqueues work in the same commit. Customers can cancel while PLACED. The restaurant or admin can cancel through READY with CANCELLED. Cancellation releases reservations. The mock does not issue refunds.
5. As each rider, POST /riders/{id}/location with `{"lat":21.15,"lng":79.08}` every five seconds. GET /riders/{id}/offers returns an offers array of offer_id and order_id. POST /riders/{id}/offers/{offerId}/accept without a body. Acceptance sets rider_id while status stays READY. Only the assigned rider or admin can advance to PICKED_UP and then DELIVERED via the status endpoint.
6. GET /orders/{id} as an involved party. As the customer, stream GET /orders/{id}/track. For example, run `curl -N -H "Authorization: Bearer TOKEN" http://127.0.0.1:8000/api/orders/ORDER_ID/track`. Use fetch with headers in a browser. Each SSE data field contains a full order snapshot. Reconnection returns current state. Slow subscribers keep the newest 32 updates. The stream refreshes every five seconds and ends on cancellation, delivery or token expiry.
7. POST /support/ask as customer or admin with `{"order_id":"<id>","question":"Why is it late?"}` or ask “Where is my order?” A two-intent offline multinomial naïve Bayes classifier uses a small English vocabulary. The tracking and delay tools supply facts for fixed responses. The delay_reason field identifies the observable stage for operations. An unconfirmed cause such as traffic is never inferred. There is no promised delivery deadline or external language model.

## Design and walkthrough questions

**How do two workers avoid double assignment?** SQLite BEGIN IMMEDIATE serializes reservation writes. Each batch handles at most 12 jobs. A partial unique index permits only one OPEN or ACTIVE offer per order. A trigger limits both states together to rider capacity. Acceptance converts an existing reservation and conditionally updates an unassigned READY order in the same transaction. Delivery or cancellation closes the reservation. Race tests use independent connections plus concurrent HTTP requests.

**What happens at 30 seconds?** The worker reschedules each job for the offer deadline. The accept handler checks the deadline after acquiring the write lock, even if cleanup is delayed. Expired claims return 409. The worker prefers untried riders by distance, then recycles previously tried riders in oldest-attempt order after a cooldown. No candidates means a 750 ms retry. The durable jobs table survives restarts.

**How do location writes scale?** Each ping overwrites one row and updates one R-tree point in the same transaction. A bounding box narrows the search before exact Haversine distance within 5 km. The query excludes pings aged 60 seconds or more. Stale locations also disappear from tracking. At 100 riders, five-second intervals average 20 updates per second. The model stores no location history. At higher write volumes, measure lock wait and move location traffic to a partitioned spatial store. SQLite permits one writer at a time and contention can stall the API.

**What does the ETA mean?** Straight-line travel at 20 km/h, plus the trip to the restaurant and 90 seconds for pickup before PICKED_UP. No estimate without a fresh assigned rider. Delivery sets ETA to zero and stops sharing position. Each order is estimated independently. For one or two active orders, GET /api/riders/{id}/route enumerates at most 24 stop sequences, discards drops before pickup and minimizes time to finish, then combined drop times. Consecutive pickups at one point share the pickup delay. Stops include 45 seconds of handoff before the next leg. The plan updates on location and state changes and is advisory. Only the rider or admin gets the itinerary. Each buyer receives their own ETA. Above two jobs, tracking falls back to independent estimates and the route endpoint returns 409.

**How does dispatch respond to surges?** When ten or more jobs are due at the start of a worker batch, orders waiting at least two seconds can search up to 8 km if the 5 km search returns no eligible rider. This uses citywide queue pressure. Capacity, expiry and freshness rules still apply. GET /api/admin/dispatch gives admins current due jobs, online supply, pending offers, active orders and cumulative expirations.

**What is rate limited?** Token buckets allow two pings per second per rider with burst 12, one support request per second per user with burst 10, and one seed request per second per IP with burst 10. Buckets reset on restart.

## Optional Docker setup

Generate a key once in a new directory with `python -c "import secrets; print('JWT_SECRET='+secrets.token_hex(32))" > .env` using a UTF-8 shell, then run `docker compose up --build`. The named volume stores the database. The service binds to loopback. To mint a 24-hour admin JWT run `docker compose exec tomato python auth.py`, or use python auth.py with the same JWT_SECRET as a native server. Keep the key private.

Both local configurations use WEBHOOK_SECRET=whsec_aiopen_r2_test for mock evaluation only. For manual configuration supply JWT_SECRET (at least 32 random bytes), WEBHOOK_SECRET, DB and optionally ENABLE_EVAL=1. Start with `python -m uvicorn main:app --workers 1`. Keep a single instance for in-memory SSE fan-out. Do not expose evaluation credentials or actor creation to real users. Production would require trusted account provisioning and pricing, real payment and refund handling, HTTPS, and shared event delivery before scaling across processes.
