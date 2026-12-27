"""Small offline intent model. Only read tools can provide customer-facing facts."""

import re
from collections import Counter
from math import ceil, log
from time import time

from dispatch import FRESH
from routing import plan
from store import km


def words(text):
    return re.findall("[a-z]+", text.lower())


training = {
    "track": "where is my order track location status rider delivery when will it arrive eta how long",
    "delay": "why is it late why delayed delay taking so long slow reason overdue still waiting",
}
counts = {k: Counter(words(v)) for k, v in training.items()}
vocabulary = set().union(*counts.values())


def intent(text):
    tokens = [w for w in words(text) if w in vocabulary]

    def score(label):
        c = counts[label]
        return sum(log((1 + c[w]) / (c.total() + len(vocabulary))) for w in tokens)

    return max(counts, key=score)


def tracking(db, order):
    data = {k: order[k] for k in ("id", "status", "total", "rider_id", "restaurant_id")}
    data.update(paid=bool(order["paid"]), location=None, eta_seconds=None)
    if order["status"] == "DELIVERED":
        data["eta_seconds"] = 0
    if not order["rider_id"] or order["status"] in ("DELIVERED", "CANCELLED"):
        return data
    rider = db.execute(
        "select lat,lng,seen from actors where id=?", (order["rider_id"],)
    ).fetchone()
    if rider["seen"] <= time() - FRESH:
        return data
    data["location"] = dict(rider)
    route = plan(db, order["rider_id"])
    for stop in route:
        if stop["action"] == "drop" and stop["order_id"] == order["id"]:
            data["eta_seconds"] = stop["eta_seconds"]
            return data
    # Above two concurrent jobs, provide an independent straight-line estimate.
    src = rider
    seconds = 0
    if order["status"] == "READY":
        src = db.execute(
            "select lat,lng from actors where id=?", (order["restaurant_id"],)
        ).fetchone()
        seconds = 90 + 180 * km(rider["lat"], rider["lng"], src["lat"], src["lng"])
    data["eta_seconds"] = ceil(
        seconds + 180 * km(src["lat"], src["lng"], order["lat"], order["lng"])
    )
    return data


def diagnose(data, age):
    status = data["status"]
    if status in ("CANCELLED", "DELIVERED"):
        return "CLOSED", "This order is closed."
    if not data["paid"]:
        return "PAYMENT_PENDING", "Payment has not been confirmed."
    if status == "PLACED":
        return "AWAITING_RESTAURANT", "The restaurant has not accepted yet."
    if status == "ACCEPTED":
        return "PREPARATION", "The restaurant has not marked it ready."
    if not data["rider_id"]:
        return "DISPATCH", "No rider has accepted yet."
    if not data["location"]:
        return "STALE_LOCATION", "No rider ping in the past minute."
    if status == "READY":
        return "PICKUP_PENDING", "Pickup has not been confirmed."
    return "IN_TRANSIT", "Delivery is in progress."


def ask(db, order, question):
    tools = {"get_tracking": lambda: tracking(db, order), "classify_delay": diagnose}
    label = intent(question)
    facts = tools["get_tracking"]()
    age = int(time() - order["changed"])
    reason, detail = tools["classify_delay"](facts, age)
    answer = f"Order {facts['id']} is {facts['status']}. {detail}"
    if label == "track" and facts["location"]:
        point = facts["location"]
        answer += f" Last rider position ({point['lat']:.5f}, {point['lng']:.5f})."
    if label == "delay" and reason != "CLOSED":
        answer += f" It has been in this state for {age} seconds. No confirmed cause of lateness is recorded."
    if facts["eta_seconds"] is not None and reason != "CLOSED":
        answer += f" Estimated arrival in {ceil(facts['eta_seconds'] / 60)} min."
    return dict(
        answer=answer, intent=label, delay_reason=reason, tools=list(tools), order=facts
    )
