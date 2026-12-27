# Tomato Live

Tomato Live matches ready food orders to nearby riders and streams progress to customers.

A background worker reserves capacity and retries expired offers. A route planner sequences up to two deliveries per rider.

Customers get live ETAs and support answers grounded in the same order and location data.

[Live Swagger UI](https://tomato-live-dispatch-4emj.onrender.com/docs) · [Health check](https://tomato-live-dispatch-4emj.onrender.com/healthz) · [OpenAPI JSON](https://tomato-live-dispatch-4emj.onrender.com/openapi.json) · [Architecture](ARCHITECTURE.md) · [CI runs](https://github.com/Coader2003/tomato-live/actions)

## Evaluate the service

The API uses Python 3.12, FastAPI, SQLite WAL and an R-tree spatial index. Open Swagger to inspect the contract. The public demo accepts synthetic data only. The free service may take time to wake up. Check for `{"status":"ok"}` at `/healthz` before starting.

To reproduce the full flow locally, clone the repository and follow the setup below. No external database, payment account or AI key is required.

```sh
git clone https://github.com/Coader2003/tomato-live.git
cd tomato-live
```

| What to verify | Where to look |
| --- | --- |
| JWT roles, request validation and error format | [auth.py](auth.py), [models.py](models.py), [main.py](main.py) |
| Paid order transitions, cancellation and duplicate requests | [API walkthrough](#api-walkthrough) |
| Location freshness, dispatch retries and capacity | [dispatch.py](dispatch.py), [store.py](store.py) |
| Customer SSE, ETA and grounded support | [support.py](support.py), [smoke.py](smoke.py) |
| Two-order routes, surge and throttling | [routing.py](routing.py), [dispatch.py](dispatch.py), [limits.py](limits.py) |
| Concurrency and load | [test_live.py](test_live.py), [simulate.py](simulate.py), [benchmark.py](benchmark.py) |

## Feature status

| Requirement | Status | How to verify |
| --- | --- | --- |
| M1 · JWT roles, validation and errors | Implemented | Seed actors below and try an order with a different customer's token |
| M2 · Order lifecycle and idempotency | Implemented | Repeat a create request with the same key, then change the total |
| M3 · Rider positions | Implemented | R-tree index with a 60-second freshness cutoff |
| M4 · Async dispatch | Implemented | Run `python smoke.py --expire` for a 30-second handoff and rejected late claim |
| M5 · Live tracking | Implemented | The smoke test reads SSE updates through delivery |
| M6 · Signed payments | Implemented for the mock provider | Integration tests exercise bad signatures, amount mismatch and replay |
| M7 · Support | Implemented for two intents | `get_tracking` and `classify_delay` return current data and an observable delay stage |
| G1 and G2 · Race tests and simulation | Implemented | Run `python -m unittest -v` and `python benchmark.py --orders 200` |
| Bonuses · Route batching, surge and rate limits | Implemented | Two-order advisory routes, 5–8 km matching and per-client token buckets |

The [architecture notes](ARCHITECTURE.md) describe trade-offs. The free deployment can sleep and lose local data. Continuous availability and the 50,000-order daily target have not been verified.

## Run locally on Windows

From the project directory in PowerShell, with Python 3.12 installed, run

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe local.py
```

On macOS or Linux use `python3.12 -m venv .venv`, then `.venv/bin/python -m pip install -r requirements.txt` and `.venv/bin/python local.py`.

Open [Swagger UI](http://127.0.0.1:8000/docs) or [OpenAPI JSON](http://127.0.0.1:8000/openapi.json). The local launcher enables evaluation and generates a fresh JWT key each start unless one is supplied. Old tokens expire on key rotation. The database defaults to tomato.db. Set DB to a new file path to isolate each simulation.

## Environment setup

[.env.example](.env.example) documents every application setting. For Docker Compose, copy the template to `.env` with `Copy-Item .env.example .env` on Windows or `cp .env.example .env` on Linux and macOS. Generate a key with `python -c "import secrets; print(secrets.token_hex(32))"` and paste only its output after `JWT_SECRET=` in the private copy. Start with `docker compose up --build`.

| Variable | Purpose |
| --- | --- |
| `JWT_SECRET` | Private signing key. Use at least 32 random bytes. Never use the mock webhook key here. |
| `ENABLE_EVAL` | Set to `1` to enable synthetic actor creation. Leave disabled outside evaluation. |
| `WEBHOOK_SECRET` | The competition's published test value is for mock payments only. |
| `DB` | SQLite file path. Native default is `tomato.db`. Docker uses `/data/tomato.db`. |

The native launcher `local.py` reads the process environment and supplies demo defaults. It does not load a .env file. Compose reads the signing key from .env and sets the remaining demo settings through the container configuration.

## Test logins

There are no shared passwords or permanent test tokens. Open [Swagger UI](https://tomato-live-dispatch-4emj.onrender.com/docs), select **POST /api/eval/actors**, click **Try it out**, paste this body and click **Execute**.

```json
{
  "riders": 2,
  "restaurants": 1,
  "customers": 2,
  "near": {"lat": 21.1458, "lng": 79.0882},
  "rider_capacity": 2
}
```

Copy one token into **Authorize** without the Bearer prefix. Log out in Swagger before switching roles. For command-line clients send the header `Authorization: Bearer <token>`. Tokens expire after 24 hours and become invalid after key rotation. Reseed after a database reset.

| Role | Credential source | Suggested check |
| --- | --- | --- |
| Customer | `customers[0].token` | Create an order using `restaurants[0].id`, then read and track it |
| Second customer | `customers[1].token` | Reading the first customer's order should return 403 |
| Restaurant | `restaurants[0].token` | Accept the paid order and mark it READY |
| Rider | `riders[i].token` with the same entry's ID | Ping every five seconds, poll offers, accept, pick up and deliver |
| Admin | Local operator runs `docker compose exec tomato python auth.py` | Read `GET /api/admin/dispatch` on that local server |

Admin tokens are intentionally excluded from public seeding. For a complete demo including the signed webhook, run the smoke script below against a fresh local server.

## Tests and load simulation

Use the same Python environment in another terminal. In Windows PowerShell substitute `.\.venv\Scripts\python.exe` for python.

```sh
python -m unittest -v
python benchmark.py --orders 200
python benchmark.py --orders 300 --riders 100
```

The tests start real HTTP servers on ephemeral ports and temporary databases. The standalone simulator (`python simulate.py`) requires a running evaluation instance with a **fresh database for each run**. Other online riders could receive offers. It defaults to 200 orders and 100 riders. It sends pings every five seconds, polls offers, verifies assignments and capacity, and accelerates pickup and delivery. The 120-second timeout covers the full run. For a repeatable test that starts its own empty server, run `python benchmark.py`. It exercises 300 orders and 100 riders, then audits the database for exactly one completed assignment per order and no remaining jobs or holds. Use `python benchmark.py --orders 200` for the smaller workload.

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

## Route and operations endpoints

| Method and path | Access | Response |
| --- | --- | --- |
| `GET /api/riders/{id}/route` | Matching rider or admin | Ordered pickup and drop stops with coordinates and ETA for up to two active orders. Returns 409 for offline riders or more than two active orders. |
| `GET /api/admin/dispatch` | Admin | Online riders, due jobs, pending offers, active orders and expired offers |
| `GET /healthz` | Public | Worker thread liveness and a database read |

See [ARCHITECTURE.md](ARCHITECTURE.md) for the transaction boundaries, retry policy, ETA assumptions and known failure modes.

## Deployment notes

Compose binds to loopback and uses a named volume. For a native server with exported environment settings, run `python -m uvicorn main:app --workers 1`. Keep a single instance for in-memory SSE delivery. A real payment service would need trusted pricing, private credentials and refund handling.

## AI usage log

| Stage | Assistance used | Verification or limitation |
| --- | --- | --- |
| Development | ChatGPT Codex worked from the competition brief and an existing project archive. It inspected the implementation and wrote code for routing, surge handling, operations endpoints and API schemas. | See [source and history](https://github.com/Coader2003/tomato-live/commits/main/). |
| Testing | Codex expanded the integration tests, wrote the benchmark audit and smoke script, and ran local tests and a live synthetic order. | See the measurements above and [GitHub Actions](https://github.com/Coader2003/tomato-live/actions). |
| Delivery | Codex prepared the Docker and Render setup, published the repository, deployed the service and drafted these documents. | The hosted environment is a temporary evaluation instance. |
| Runtime support | The service uses an offline two-intent classifier and two read-only tools. | No external generative model is called. Answers describe recorded facts and cannot establish unobserved causes. |
