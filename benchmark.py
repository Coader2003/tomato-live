"""Start an isolated evaluation server and verify a complete burst over HTTP."""

import argparse
import asyncio
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

import httpx

from simulate import simulate


def run(orders, riders):
    with tempfile.TemporaryDirectory() as directory:
        database = os.path.join(directory, "burst.db")
        env = dict(
            os.environ,
            DB=database,
            ENABLE_EVAL="1",
            JWT_SECRET=secrets.token_hex(32),
            WEBHOOK_SECRET="whsec_aiopen_r2_test",
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "main:app",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            env=env,
        )
        try:
            with httpx.Client(trust_env=False) as client:
                for _ in range(200):
                    if process.poll() is not None:
                        raise RuntimeError("Server exited")
                    try:
                        client.get(url + "/healthz").raise_for_status()
                        break
                    except httpx.ConnectError:
                        time.sleep(0.05)
                else:
                    raise RuntimeError("Service failed to start")
            asyncio.run(asyncio.wait_for(simulate(url, orders, riders), 120))
            db = sqlite3.connect(database)
            try:
                assert (
                    db.execute(
                        "select count(*) from orders where status='DELIVERED'"
                    ).fetchone()[0]
                    == orders
                )
                assert db.execute("select count(*) from jobs").fetchone()[0] == 0
                assert (
                    db.execute(
                        "select count(*) from offers where state in ('OPEN','ACTIVE')"
                    ).fetchone()[0]
                    == 0
                )
                assert (
                    db.execute("""select count(*) from (select order_id from offers
                                    where state='CLOSED' group by order_id having count(*)=1)""").fetchone()[
                        0
                    ]
                    == orders
                )
                print(
                    "Audit passed. One completed assignment per order, zero outstanding jobs or reservations."
                )
            finally:
                db.close()
        finally:
            process.terminate()
            process.wait(timeout=10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--orders", type=int, default=300)
    parser.add_argument("--riders", type=int, default=100)
    args = parser.parse_args()
    run(args.orders, args.riders)
