"""Only the worker creates reservations. All state changes use the same DB lock."""

import logging
from math import cos, radians
from time import time

from store import connect, uid, write

RADIUS = 5
TTL = 30
FRESH = 60


def nearest(db, job, now, radius=RADIUS):
    lat, lng = job["lat"], job["lng"]
    dy = radius / 110
    dx = dy / max(0.00001, cos(radians(min(90, abs(lat) + dy))))
    if abs(lng) + dx >= 180:
        dx = 360
    return db.execute(
        """
        select a.id, km(?,?,a.lat,a.lng) distance,
          coalesce((select max(expires) from offers where order_id=? and rider_id=a.id),0) last
        from geo g cross join actors a on a.n=g.n
        where north>=? and south<=? and east>=? and west<=?
          and a.seen>? and distance<=?
          and (select count(*) from offers where rider_id=a.id
               and state in ('OPEN','ACTIVE')) < a.capacity
          and last<=?
        order by last,distance,a.id limit 1
    """,
        (
            lat,
            lng,
            job["order_id"],
            lat - dy,
            lat + dy,
            lng - dx,
            lng + dx,
            now - FRESH,
            radius,
            now - 1,
        ),
    ).fetchone()


def dispatch(db, clock=time):
    with write(db):
        now = clock()
        db.execute(
            "update offers set state='EXPIRED' where state='OPEN' and expires<=?",
            (now,),
        )
        # A bounded index probe avoids counting the entire queue under load.
        surge = (
            db.execute(
                "select 1 from jobs where due<=? limit 1 offset 9", (now,)
            ).fetchone()
            is not None
        )
        jobs = db.execute(
            """select j.order_id,a.lat,a.lng,o.changed from jobs j
          join orders o on j.order_id=o.id join actors a on o.restaurant_id=a.id
          where j.due<=? order by j.due limit 12""",
            (now,),
        ).fetchall()
        for job in jobs:
            now = clock()
            rider = nearest(db, job, now)
            # Keep the local search first, including on retries.
            if not rider and surge and now - job["changed"] >= 2:
                rider = nearest(db, job, now, radius=8)
            due = now + 0.75
            if rider:
                due = now + TTL
                db.execute(
                    "insert into offers(offer_id,order_id,rider_id,expires) values(?,?,?,?)",
                    (uid(), job["order_id"], rider["id"], due),
                )
            db.execute("update jobs set due=? where order_id=?", (due, job["order_id"]))
        return len(jobs)


def run(stop):
    db = connect()
    try:
        while not stop.is_set():
            try:
                if not dispatch(db):
                    stop.wait(0.1)
                else:
                    stop.wait(0.002)
            except Exception:
                logging.exception("Dispatch transaction rolled back")
                stop.wait(0.5)
    finally:
        db.close()
