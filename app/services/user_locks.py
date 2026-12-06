"""Serialize user mutations in the supported single-worker deployment.

Lock order: a user's execution lock, then their Monzo refresh lock, then an
account's webhook lock. Never acquire a user or refresh lock while holding an
account webhook lock.
"""

import asyncio
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from threading import Event, Lock
from weakref import WeakValueDictionary


class _AsyncWaiter:
    __slots__ = ("loop", "future", "cancelled", "granted")

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.future: asyncio.Future[None] = loop.create_future()
        self.cancelled = False
        self.granted = False


class HybridLock:
    """Fair lock usable from both synchronous threads and asyncio coroutines.

    Async callers await an event-loop future instead of parking worker threads,
    so waiting coroutines never exhaust the default thread pool.
    """

    def __init__(self) -> None:
        self._mu = Lock()
        self._locked = False
        self._waiters: deque[Event | _AsyncWaiter] = deque()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        with self._mu:
            if not self._locked:
                self._locked = True
                return True
            if not blocking:
                return False
            event = Event()
            self._waiters.append(event)
        if timeout < 0:
            event.wait()
            return True
        if event.wait(timeout):
            return True
        with self._mu:
            try:
                self._waiters.remove(event)
                return False
            except ValueError:
                pass
        # Granted concurrently right as timeout expired; hand off cleanly.
        self.release()
        return False

    def release(self) -> None:
        with self._mu:
            if not self._locked:
                raise RuntimeError("release unlocked lock")
            while self._waiters:
                waiter = self._waiters.popleft()
                if isinstance(waiter, Event):
                    waiter.set()
                    return
                if waiter.cancelled or waiter.future.cancelled():
                    continue
                waiter.granted = True
                try:
                    waiter.loop.call_soon_threadsafe(_resolve_future, waiter.future)
                    return
                except RuntimeError:
                    # Event loop closed while waiter was queued; pass lock on.
                    continue
            self._locked = False

    def locked(self) -> bool:
        with self._mu:
            return self._locked

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *exc_info: object) -> None:
        self.release()

    async def acquire_async(self) -> None:
        loop = asyncio.get_running_loop()
        with self._mu:
            if not self._locked:
                self._locked = True
                return
            waiter = _AsyncWaiter(loop)
            self._waiters.append(waiter)
        try:
            await waiter.future
        except asyncio.CancelledError:
            release_needed = False
            with self._mu:
                if waiter.granted:
                    release_needed = True
                else:
                    waiter.cancelled = True
                    try:
                        self._waiters.remove(waiter)
                    except ValueError:
                        pass
            if release_needed:
                self.release()
            raise


def _resolve_future(future: asyncio.Future[None]) -> None:
    if not future.done():
        future.set_result(None)


_locks: WeakValueDictionary[str, HybridLock] = WeakValueDictionary()
_account_webhook_locks: WeakValueDictionary[str, HybridLock] = WeakValueDictionary()
_guard = Lock()


def user_execution_lock(user_id: str) -> HybridLock:
    with _guard:
        return _locks.setdefault(user_id, HybridLock())


def account_webhook_lock(account_id: str) -> HybridLock:
    """Serialize Monzo webhook list, cleanup, registration, and removal per account.

    Joint-account holders share an account, so this lock spans users.
    """
    with _guard:
        return _account_webhook_locks.setdefault(account_id, HybridLock())


@asynccontextmanager
async def hold_lock(lock: HybridLock | Lock) -> AsyncIterator[None]:
    """Hold a lock from async code without blocking the event loop."""
    if isinstance(lock, HybridLock):
        await lock.acquire_async()
        try:
            yield
        finally:
            lock.release()
        return
    if lock.acquire(blocking=False):
        try:
            yield
        finally:
            lock.release()
        return
    acquiring = asyncio.ensure_future(asyncio.to_thread(lock.acquire))
    try:
        await asyncio.shield(acquiring)
    except asyncio.CancelledError:
        # The worker thread still acquires the lock; release it once it does.
        acquiring.add_done_callback(
            lambda done: lock.release()
            if not done.cancelled() and done.exception() is None
            else None
        )
        raise
    try:
        yield
    finally:
        lock.release()
