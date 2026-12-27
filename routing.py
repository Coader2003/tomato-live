"""Bounded two-order planner. Only riders and admins see the full itinerary."""

from itertools import permutations
from math import ceil

from store import km


def plan(db, rider_id):
    jobs = db.execute(
        """
        select o.id,o.status,o.lat,o.lng,a.lat shop_lat,a.lng shop_lng
        from orders o join actors a on a.id=o.restaurant_id
        where rider_id=? and status in ('READY','PICKED_UP')
        order by o.created,o.id limit 3""",
        (rider_id,),
    ).fetchall()
    if not jobs or len(jobs) > 2:
        return []
    rider = db.execute("select lat,lng from actors where id=?", (rider_id,)).fetchone()
    stops = []
    for job in jobs:
        if job["status"] == "READY":
            stops.append(("pickup", job["id"], job["shop_lat"], job["shop_lng"]))
        stops.append(("drop", job["id"], job["lat"], job["lng"]))

    def evaluate(sequence):
        point = tuple(rider)
        pending = {s[1] for s in sequence if s[0] == "pickup"}
        elapsed = 0
        route = []
        previous = None
        for action, oid, lat, lng in sequence:
            if action == "drop" and oid in pending:
                return
            elapsed += 180 * km(*point, lat, lng)
            point = (lat, lng)
            if action == "pickup":
                pending.remove(oid)
                if previous != (action, point):
                    elapsed += 90
            previous = (action, point)
            route.append(
                dict(
                    action=action,
                    order_id=oid,
                    lat=lat,
                    lng=lng,
                    eta_seconds=ceil(elapsed),
                )
            )
            if action == "drop":
                elapsed += 45
        return route

    routes = (evaluate(seq) for seq in permutations(stops))
    return min(
        filter(None, routes),
        key=lambda r: (
            r[-1]["eta_seconds"],
            sum(s["eta_seconds"] for s in r if s["action"] == "drop"),
        ),
    )
