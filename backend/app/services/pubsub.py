"""Single-worker chat invalidations. Each subscriber needs at most one pending refresh."""
import asyncio
from threading import Lock


class ChatPubSub:
    def __init__(self):
        self._listeners = {}
        self._pending = set()
        self._lock = Lock()

    def subscribe(self, business_id: str) -> asyncio.Queue:
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue(maxsize=1)
        with self._lock:
            self._listeners.setdefault(business_id, {})[queue] = loop
        return queue

    def unsubscribe(self, business_id: str, queue: asyncio.Queue):
        with self._lock:
            listeners = self._listeners.get(business_id)
            if listeners:
                listeners.pop(queue, None)
                if not listeners:
                    del self._listeners[business_id]
            self._pending.discard(queue)

    def _deliver(self, queue, message):
        with self._lock:
            self._pending.discard(queue)
        if not queue.full():
            queue.put_nowait(message)

    def publish(self, business_id: str, message: str = "refresh"):
        # Sync endpoints can publish from worker threads. Only the owning loop touches its queue.
        with self._lock:
            for queue, loop in self._listeners.get(business_id, {}).items():
                if queue in self._pending:
                    continue
                self._pending.add(queue)
                try:
                    loop.call_soon_threadsafe(self._deliver, queue, message)
                except RuntimeError:
                    self._pending.discard(queue)


chat_pubsub = ChatPubSub()
