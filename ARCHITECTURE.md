# Tomato Live architecture

[Run the service](README.md) · [Live API contract](https://tomato-live-dispatch-4emj.onrender.com/docs) · [Integration tests](test_live.py)

The service separates the order lifecycle from the rider reservation. A restaurant can mark an order ready before a rider is available. The customer sees `READY` with a null `rider_id` until a rider claims the offer. This distinction lets dispatch retry without moving the order backwards.

## Runtime and data flow

```mermaid
flowchart TD
    C[Customer] -->|Orders and support| A[FastAPI]
    R[Restaurant] -->|Status| A
    P[Mock payment provider] -->|Signed event| A
    D[Rider] -->|Location, offers and claims| A
    A -->|Transactions| S[(SQLite WAL)]
    S -->|Due jobs and location index| W[Dispatch thread]
    W -->|Reserve slot and reschedule job| S
    A -->|After commit| E[SSE subscriber queues]
    E -->|Snapshot and ETA| C
```

[main.py](main.py) starts one ASGI process and a background thread with a separate SQLite connection. The request that changes an order to READY inserts a job in the same transaction. It never searches for riders. The worker polls the indexed queue, sleeps 100 ms when idle and processes up to 12 due jobs per transaction. A dispatch exception rolls back the batch and the worker retries after 500 ms.

| Storage | Purpose | Constraint or lifetime |
| --- | --- | --- |
| actors and geo | Roles, capacity, latest location and server receipt time | One R-tree point per rider, maintained by a trigger |
| orders | Customer, restaurant, destination, assigned rider, payment and state | Unique customer and idempotency key |
| payments | Successful provider events | Unique event ID and unique order ID |
| jobs | Next dispatch attempt or offer deadline | One row per waiting order, indexed by due time |
| offers | Reservation history and expiration | One OPEN or ACTIVE row per order |
| Process memory | SSE queues and rate-limit buckets | Reset on restart |

## Who can change an order?

[auth.py](auth.py) verifies HS256 JWTs with required subject, role and expiry. Tokens issued by the demo last 24 hours. Role checks also compare the subject with the resource owner. Evaluation seeding creates customers, restaurants and riders. Operators mint admin tokens separately with the same signing key. [models.py](models.py) rejects extra input fields and validates coordinates, totals and supported status names.

| From | To | Required action |
| --- | --- | --- |
| New | PLACED | Customer supplies a valid restaurant, total and Idempotency-Key |
| PLACED | ACCEPTED | Restaurant or admin after verified payment |
| ACCEPTED | READY | Restaurant or admin queues dispatch |
| READY | PICKED_UP | Assigned rider or admin, with an assignment present |
| PICKED_UP | DELIVERED | Assigned rider or admin releases the slot |
| PLACED | CANCELLED | Customer, restaurant or admin |
| ACCEPTED or READY | CANCELLED | Restaurant or admin |

Cancellation removes the job and closes any live offer. The mock does not issue refunds. A retried create request with the same customer, key and normalized payload returns the existing order in its current state. Reusing the key with a changed payload returns HTTP 409.

## Payment boundary

The webhook verifies HMAC-SHA256 over the ASCII Unix timestamp, a dot and the original body bytes. The handler checks a five-minute clock window and uses constant-time signature comparison. A valid event must name an unpaid PLACED order and match its integer total. Recording the event and marking the order paid happen in one transaction. Replays return 409 without applying payment twice. A payment success alone never changes the order to ACCEPTED.

The evaluation key is public by design. The demo also trusts customer-supplied totals. A commercial deployment would need private provider credentials, trusted menu prices, account provisioning and refund reconciliation.

## Dispatch and concurrency

[dispatch.py](dispatch.py) selects candidates and creates offers. [store.py](store.py) enforces the database invariants.

1. **Find candidates.** A bounding box around the restaurant narrows the R-tree search. Exact Haversine distance filters the results to 5 km. Exclude riders with no fresh ping or no remaining slot. Prefer untried riders by distance, with rider ID as a stable tie-breaker.
2. **Reserve before notifying.** An OPEN offer uses a slot immediately. The worker sets the job due time to the offer deadline. Riders poll their own offers. With no candidate the job retries after 750 ms.
3. **Claim atomically.** The handler takes a write lock before reading the time, checks rider ownership, freshness, OPEN state and deadline, then conditionally assigns an unassigned READY order. It changes OPEN to ACTIVE and removes the job in the same commit.
4. **Release.** Delivery or cancellation closes the reservation. The worker marks overdue OPEN offers EXPIRED. ACTIVE offers do not expire automatically.

**Why two claims cannot win.** SQLite `BEGIN IMMEDIATE` serializes writers. A partial unique index prevents two live offers for an order. A trigger rejects inserts when the rider's OPEN plus ACTIVE count already equals capacity. Two simultaneous claims on a valid offer produce one success and one conflict. Capacity two allows two reservations in total, including pending offers.

**At the 30-second boundary.** The claim must arrive at the locked check strictly before expiry. A delayed cleanup cannot make an expired claim valid. Late acceptance returns 409. Once the job runs again, the next eligible untried rider gets priority. After exhausting untried candidates the worker considers the oldest previous attempt first, with at least one second since its expiry.

**Surge policy.** At least ten jobs due at the start of a batch trigger wider matching. An order waiting at least two seconds with no eligible rider within 5 km can search to 8 km. This uses citywide queue pressure. Freshness and capacity checks remain in force.

## Location, tracking and routes

Each ping replaces a single rider position and updates its spatial index entry. At a five-second interval, 100 moving riders average 20 writes per second. At 60 seconds without a ping the rider is excluded from matching and cannot accept. An existing assignment stays in place and its stale location and ETA become null. Recovery of a permanently disconnected assigned rider requires operational intervention.

The customer or admin opens a bearer-authenticated SSE stream. Each message contains a complete snapshot. A location update or lifecycle change can trigger a new snapshot. On a five-second idle timeout the server rechecks freshness. Each subscriber retains at most 32 queued snapshots and drops the oldest on overflow. Reconnection reads current state without replaying history. Delivery, cancellation or JWT expiry ends the stream.

[routing.py](routing.py) builds an advisory itinerary after assignment. For two READY orders there are at most 24 permutations of four stops. The planner discards drops before their own pickups, minimizes finish time and breaks ties by summed drop times. It assumes 20 km/h straight-line travel, 90 seconds per pickup with consecutive co-located pickups sharing the delay, and 45 seconds after each drop before further travel. The planner does not select rider pairs or enforce stop order. Above two active orders, tracking estimates each trip independently.

Only the assigned rider or admin can retrieve the complete route. A buyer sees their own ETA. Delivered orders show zero ETA and hide the location. No road network or traffic data is used.

## Support and operations

[support.py](support.py) uses a small offline multinomial naïve Bayes classifier to choose tracking or delay intent. After authorization, the tracking tool reads the current order and rider data. The delay tool classifies the observed stage. The response contains the order snapshot, intent, tool names and delay reason. A delay answer can include seconds in the current state. The system has no promised arrival deadline and cannot establish a traffic or kitchen cause.

| Observed condition | Reason |
| --- | --- |
| Delivered or cancelled | CLOSED |
| Payment missing | PAYMENT_PENDING |
| Paid and waiting for acceptance | AWAITING_RESTAURANT |
| Accepted and awaiting readiness | PREPARATION |
| Ready without assignment | DISPATCH |
| Assigned with no fresh ping | STALE_LOCATION |
| Assigned and awaiting pickup | PICKUP_PENDING |
| Picked up with a fresh location | IN_TRANSIT |

[limits.py](limits.py) uses in-memory token buckets. Location updates allow two requests per second per rider with burst 12. Support allows one per second per subject with burst 10. Seeding allows one per second per client IP with burst 10. Exhausted buckets return HTTP 429. The admin dispatch endpoint exposes aggregate supply, reservations and expiry counts.

## Failure modes and verification

- **Restart with retained storage.** Jobs and reservations survive in the database. Clients reconnect for a snapshot. A stable JWT key preserves unexpired tokens.
- **Free hosting.** The Render instance has ephemeral local storage. A restart, redeploy or spin-down can erase the database. Seed new actors before an evaluation. Docker Compose uses a named volume for local persistence.
- **Scaling.** SQLite permits one writer. Synchronous database calls can stall the API under contention. Multiple API processes would also split SSE subscriptions. Before scaling out, measure lock waits, queue age and subscriber lag. A shared transactional database with spatial indexing and a shared event channel would let instances coordinate.
- **Evidence.** Run `python -m unittest -v` for concurrent claims, payment races, access control, stale data, routing and SSE. Run `python smoke.py --expire` against a fresh running instance for real-time expiry. Run `python benchmark.py` for the isolated 300-order audit. The [README](README.md) reports measured local results. A 50,000-order day and sustained production traffic have not been tested.
