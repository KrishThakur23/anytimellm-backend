"""Run python -m tests.load_chats with an empty disposable test DB. No external HTTP."""
import os
from math import ceil
from statistics import median
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter
from uuid import uuid4

from tests.support import app, TestClient, SessionLocal, Business, Conversation, Customer, User, Message, create_access_token


def run():
    messages = int(os.environ.get("MESSAGES_PER_CHAT", "20"))
    with TestClient(app) as client, SessionLocal() as db:
        business = Business(name="Load test")
        db.add(business)
        db.flush()
        user = User(business_id=business.id, email=f"{uuid4()}@example.com", hashed_password="unused")
        db.add(user)
        for number in range(50):
            customer = Customer(business_id=business.id, phone_number=str(number))
            chat = Conversation(business_id=business.id, customer=customer, channel="whatsapp")
            chat.messages = [Message(sender="customer", content="Sample message") for _ in range(messages)]
            db.add(chat)
        db.flush()
        path = f"/api/businesses/{business.id}/chats"
        token = create_access_token({"user_id":str(user.id), "business_id":str(business.id)})
        db.commit()

        def fetch(i):
            start = perf_counter()
            r = client.get(path, params={"page":i % 5 + 1}, headers={"Authorization":f"Bearer {token}"})
            r.raise_for_status()
            items = r.json()["items"]
            assert len(items) == 10 and all(len(c["messages"]) == min(messages, 30) for c in items)
            return (perf_counter()-start)*1000

        reads = int(os.environ.get("READS", "120"))
        for workers in map(int, os.environ.get("CONCURRENCY", "1,12,32").split(",")):
            if not 1 <= workers <= reads:
                raise ValueError("Concurrency must be between 1 and READS")
            fetch(0)  # warm the app and database before measuring
            start = perf_counter()
            with ThreadPoolExecutor(max_workers=workers) as pool:
                times = sorted(pool.map(fetch, range(reads)))
            elapsed = perf_counter() - start
            print(f"Load {messages} messages/chat, {reads} reads, {workers} concurrent, "
                  f"{reads/elapsed:.1f} req/s, p50 {median(times):.1f} ms, "
                  f"p95 {times[ceil(.95*reads)-1]:.1f} ms, max {times[-1]:.1f} ms", flush=True)


if __name__ == "__main__":
    run()
