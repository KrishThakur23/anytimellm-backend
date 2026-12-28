"""Run python -m tests.load_chats with an empty disposable test DB. No external HTTP."""
import os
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

        start = perf_counter()
        with ThreadPoolExecutor(max_workers=12) as pool:
            times = sorted(pool.map(fetch, range(120)))
        print(f"Load {messages} messages/chat, 120 reads, 12 concurrent, {120/(perf_counter()-start):.1f} req/s, p50 {times[59]:.1f} ms, p95 {times[113]:.1f} ms")


if __name__ == "__main__":
    run()
