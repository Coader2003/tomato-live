import os
import sqlite3
from contextlib import contextmanager
from math import asin, cos, radians, sin, sqrt
from uuid import uuid4


def uid():
    return uuid4().hex


def km(a, b, c, d):
    h = (
        sin(radians(c - a) / 2) ** 2
        + cos(radians(a)) * cos(radians(c)) * sin(radians(d - b) / 2) ** 2
    )
    return 12742 * asin(sqrt(min(1, h)))


def connect():
    db = sqlite3.connect(os.getenv("DB", "tomato.db"), isolation_level=None, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("pragma foreign_keys=on")
    db.create_function("km", 4, km)
    return db


@contextmanager
def write(db):
    with db:
        db.execute("begin immediate")
        yield


def init(db):
    db.executescript("""
    pragma journal_mode=wal;
    create table if not exists actors(
      n integer primary key, id text unique, role text, capacity integer,
      lat real, lng real, seen real);
    create virtual table if not exists geo using rtree(n,south,north,west,east);
    create trigger if not exists ping after update of seen on actors
    when new.role='rider' begin
      insert or replace into geo values(new.n,new.lat,new.lat,new.lng,new.lng);
    end;
    create table if not exists orders(
      id text primary key, customer_id text references actors(id),
      restaurant_id text references actors(id), rider_id text references actors(id),
      total integer, lat real, lng real, status text default 'PLACED',
      paid integer default 0, created real, changed real,
      ikey text, payload text, unique(customer_id,ikey));
    create index if not exists trips on orders(rider_id,status);
    create table if not exists payments(id text primary key, order_id text unique references orders(id));
    create table if not exists jobs(order_id text primary key references orders(id), due real);
    create index if not exists pending on jobs(due);
    create table if not exists offers(offer_id text primary key, order_id text references orders(id),
      rider_id text references actors(id), expires real, state text default 'OPEN');
    create unique index if not exists exclusive_offer on offers(order_id)
      where state in ('OPEN','ACTIVE');
    create index if not exists slots on offers(rider_id,state);
    create index if not exists history on offers(order_id,rider_id,expires);
    create index if not exists expiry on offers(expires) where state='OPEN';
    create trigger if not exists enforce_capacity before insert on offers
    when (select count(*) from offers where rider_id=new.rider_id and state in ('OPEN','ACTIVE'))
       >= (select capacity from actors where id=new.rider_id)
    begin select raise(abort,'capacity exceeded'); end;
    """)
