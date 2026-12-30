"""Concurrent dashboard reads. Run against an empty, disposable PostgreSQL DB only."""
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from time import perf_counter
from uuid import uuid4

from tests.support import app, TestClient, SessionLocal, Business, User, create_access_token, engine


def run():
    if engine.dialect.name != "postgresql":
        raise RuntimeError("Set TEST_DATABASE_URL to an empty disposable PostgreSQL database.")
    workers = int(os.environ.get("CONCURRENCY", 64))
    reads = int(os.environ.get("READS", 192))
    with TestClient(app) as client:
        with SessionLocal() as db:
            biz = Business(name="Test workspace")
            db.add(biz)
            db.flush()
            user = User(business_id=biz.id, email=f"{uuid4()}@example.com", hashed_password="unused")
            db.add(user)
            db.flush()
            base = f"/api/businesses/{biz.id}"
            token = create_access_token({"user_id": str(user.id), "business_id": str(biz.id)})
            db.commit()
        paths = [base + suffix for suffix in ("/catalog", "/orders", "/stats", "/analytics", "/chats")]
        paths += ["/api/leads", "/api/calendar/settings", "/api/integrations/whatsapp"]
        headers = {"Authorization": f"Bearer {token}"}
        for path in paths:
            client.get(path, headers=headers).raise_for_status()

        def fetch(i):
            start = perf_counter()
            response = client.get(paths[i % len(paths)], headers=headers)
            return response.status_code, (perf_counter() - start) * 1000

        start = perf_counter()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(fetch, range(reads)))
        elapsed = perf_counter() - start
        times = sorted(ms for _, ms in results)
        codes = Counter(code for code, _ in results)
        print(f"{workers} concurrent, {dict(codes)}, {reads/elapsed:.1f} req/s, "
              f"p95 {times[ceil(.95*reads)-1]:.1f} ms, checked out {engine.pool.checkedout()}")
        assert codes[200] == reads and not engine.pool.checkedout()


if __name__ == "__main__":
    run()
