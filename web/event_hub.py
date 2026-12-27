"""进程内事件总线：供 SSE 广播 Job / Auto 实时事件。"""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from dataclasses import dataclass
from typing import Any

from src.app_logging import get_logger

logger = get_logger("events")

QUEUE_MAXSIZE = 256
MAX_SUBSCRIBERS = 32
_PROTECTED_EVENTS = frozenset({"job.terminal"})


def _is_protected(event: str, data: dict[str, Any]) -> bool:
    if event in _PROTECTED_EVENTS:
        return True
    if event == "auto.snapshot":
        state = str(data.get("state") or "")
        if state in {"fatal", "stopped"}:
            return True
        if data.get("fatal_error"):
            return True
    return False


def _is_droppable(event: str) -> bool:
    return event in {
        "job.progress",
        "job.log",
        "job.created",
        "job.snapshot",
        "auto.snapshot",
        "auto.log",
    }


@dataclass
class HubEvent:
    seq: int
    event: str
    data: dict[str, Any]


class Subscriber:
    def __init__(self, maxsize: int = QUEUE_MAXSIZE) -> None:
        self.queue: queue.Queue[HubEvent | None] = queue.Queue(maxsize=maxsize)
        self.closed = False
        self._lock = threading.Lock()
        self._waiter: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = None

    async def receive(self) -> HubEvent | None:
        """空闲时只注册一次唤醒，避免每个 SSE 连接常驻一个工作线程。"""
        with self._lock:
            if self.closed:
                return None
            if not self.queue.empty():
                return self.queue.get_nowait()
            ready = asyncio.Event()
            self._waiter = asyncio.get_running_loop(), ready
        try:
            await ready.wait()
            with self._lock:
                return None if self.closed else self.queue.get_nowait()
        finally:
            with self._lock:
                self._waiter = None

    def _wake_locked(self) -> None:
        if self._waiter is not None:
            loop, ready = self._waiter
            self._waiter = None
            try:
                loop.call_soon_threadsafe(ready.set)
            except RuntimeError:
                self.closed = True

    def close(self) -> None:
        with self._lock:
            self.closed = True
            self._wake_locked()
            try:
                self.queue.put_nowait(None)
            except queue.Full:
                # 队列满时毒丸放不进；消费者以 closed 标志退出
                pass


class EventHub:
    def __init__(
        self,
        *,
        queue_maxsize: int = QUEUE_MAXSIZE,
        max_subscribers: int = MAX_SUBSCRIBERS,
    ) -> None:
        self._lock = threading.Lock()
        self._subs: list[Subscriber] = []
        self._seq = 0
        self._queue_maxsize = max(1, int(queue_maxsize))
        self._max_subscribers = max(1, int(max_subscribers))

    def reset_for_tests(self) -> None:
        with self._lock:
            for sub in self._subs:
                sub.close()
            self._subs.clear()
            self._seq = 0

    def subscribe(self) -> Subscriber:
        sub = Subscriber(maxsize=self._queue_maxsize)
        with self._lock:
            # 多标签页无限订阅会撑内存：踢掉最旧连接
            while len(self._subs) >= self._max_subscribers:
                oldest = self._subs.pop(0)
                oldest.close()
                logger.warning("SSE 订阅数达上限 %s，已关闭最旧连接", self._max_subscribers)
            self._subs.append(sub)
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        sub.close()
        with self._lock:
            self._subs = [item for item in self._subs if item is not sub]

    def publish(self, event: str, data: dict[str, Any] | None = None) -> int:
        payload = dict(data or {})
        with self._lock:
            self._seq += 1
            seq = self._seq
            payload.setdefault("ts", int(time.time()))
            payload["seq"] = seq
            hub_event = HubEvent(seq=seq, event=event, data=payload)
            # 序号分配与入队保持同一顺序，多线程发布也不会反转。
            for sub in self._subs:
                self._enqueue(sub, hub_event)
        return seq

    def _enqueue(self, sub: Subscriber, incoming: HubEvent) -> None:
        with sub._lock:
            if sub.closed:
                return
            try:
                sub.queue.put_nowait(incoming)
            except queue.Full:
                self._replace_oldest_locked(sub, incoming)
            sub._wake_locked()

    def _replace_oldest_locked(self, sub: Subscriber, incoming: HubEvent) -> None:
        items = [sub.queue.get_nowait() for _ in range(self._queue_maxsize)]
        items.append(incoming)
        latest_log = next((item for item in reversed(items) if item.event == "auto.log"), None)
        # 连同新事件一起比较，只删除一项，保留原顺序和最近一次调度日志。
        drop = next((i for i, item in enumerate(items)
                     if item is not latest_log and _is_droppable(item.event)
                     and not _is_protected(item.event, item.data)), None)
        if drop is None:
            if latest_log is not None:
                drop = items.index(latest_log)
            else:
                drop = 0
                logger.warning("SSE 队列已全是关键事件，淘汰最旧项 seq=%s", items[0].seq)
        del items[drop]
        for item in items:
            sub.queue.put_nowait(item)


event_hub = EventHub()
