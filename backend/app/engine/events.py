"""Live per-run subscriptions. All operations run on the coordinator's event loop."""

import asyncio


type Event = tuple[str, dict]
type Subscription = asyncio.Queue[Event | None]


class EventBroker:
    def __init__(self):
        self._queues: dict[str, set[Subscription]] = {}

    def subscribe(self, run_id: str) -> Subscription:
        queue = asyncio.Queue()
        self._queues.setdefault(run_id, set()).add(queue)
        return queue

    def unsubscribe(self, run_id: str, queue: Subscription) -> None:
        queues = self._queues.get(run_id)
        if queues is not None:
            queues.discard(queue)
            if not queues:
                del self._queues[run_id]

    def publish(self, run_id: str, event_name: str, payload: dict) -> None:
        for queue in self._queues.get(run_id, ()):
            queue.put_nowait((event_name, payload))

    def close_run(self, run_id: str) -> None:
        for queue in self._queues.get(run_id, ()):
            queue.put_nowait(None)
