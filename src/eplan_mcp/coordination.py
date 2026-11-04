"""Bounded request scheduling and crash-releasing, cross-process resource locks."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import os
import threading
import time
from functools import partial
from pathlib import Path

import anyio

from .admission import ANALYSIS_OPERATIONS, METADATA_FRONTDOORS


class ResourceBusy(ValueError):
    pass


class Coordinator:
    def __init__(self, state: Path, timeout: float = 180, workers: int = 4, oda_workers: int = 1):
        self.folder = state / "locks"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.timeout, self.workers, self.oda_workers = timeout, workers, oda_workers

    def _try(self, resource):
        path = self.folder / (hashlib.sha256(resource.encode()).hexdigest() + ".lock")
        stream = path.open("a+b")
        if path.stat().st_size == 0:
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            stream.close()
            if error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK, errno.EBUSY}:
                raise
            return None
        return stream

    @staticmethod
    def _release(stream):
        try:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        finally:
            stream.close()

    @contextlib.contextmanager
    def lock(self, resource: str, timeout: float | None = None):
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while (stream := self._try(resource)) is None:
            if time.monotonic() >= deadline:
                raise ResourceBusy("Resource is busy; lock wait budget expired")
            time.sleep(0.025)
        try:
            yield
        finally:
            self._release(stream)

    @contextlib.contextmanager
    def pool(self, name: str, count: int):
        deadline = time.monotonic() + self.timeout
        stream = None
        while stream is None:
            for index in range(count):
                stream = self._try(f"pool:{name}:{index}")
                if stream is not None:
                    break
            if stream is None:
                if time.monotonic() >= deadline:
                    raise ResourceBusy("Worker capacity is busy; wait budget expired")
                time.sleep(0.025)
        try:
            yield
        finally:
            self._release(stream)

    @contextlib.contextmanager
    def instance(self):
        """Admit at most four analysis endpoints per selected app state, without waiting."""
        stream = None
        for index in range(4):
            stream = self._try(f"endpoint-instance:{index}")
            if stream is not None:
                break
        if stream is None:
            raise ResourceBusy("EPLAN endpoint instance limit reached for this app state; no server started")
        try:
            yield
        finally:
            self._release(stream)

    @contextlib.contextmanager
    def frontdoor(self, identity=None):
        """Metadata and work share one atomic admitted-budget policy mutex."""
        import uuid

        from .json_state import atomic_json
        from .work_capacity import available_memory, require_headroom

        stream = record = None
        try:
            with self.lock("new-work-capacity-policy"):
                for slot in range(METADATA_FRONTDOORS):
                    stream = self._try(f"metadata-frontdoor:{slot}")
                    if stream is not None:
                        break
                if stream is None:
                    raise ResourceBusy(
                        f"Metadata frontdoor capacity is full ({METADATA_FRONTDOORS}); existing peers are preserved"
                    )
                if identity is None and os.name == "nt":
                    from universal_tools.windows_resources import ProcessDriver

                    identity = ProcessDriver().capture(os.getpid())
                accounting = require_headroom(
                    self.folder.parent, available_memory, metadata_owner=identity, metadata_slot=slot
                )
                record = self.folder.parent / "frontdoor-leases" / (uuid.uuid4().hex + ".json")
                body = {
                    "schema_version": 1,
                    "capacity_contract": 2,
                    "slot": slot,
                    "owner": identity,
                    "state": "held",
                    "admission_accounting": accounting,
                    "authority": "Retained OS byte-range lock plus admitted-only memory reservation",
                }
                atomic_json(record, body)
            yield
        finally:
            if stream is not None:
                try:
                    with self.lock("new-work-capacity-policy"):
                        if record is not None and record.exists():
                            atomic_json(record, {**body, "state": "closed"})
                        self._release(stream)
                        stream = None
                finally:
                    if stream is not None:
                        self._release(stream)

    @contextlib.contextmanager
    def analysis(self, count):
        """Scarce operation admission is immediate and independent of idle frontdoors."""
        stream = None
        for slot in range(min(ANALYSIS_OPERATIONS, count)):
            stream = self._try(f"analysis-operation:{slot}")
            if stream is not None:
                break
        if stream is None:
            raise ResourceBusy(
                f"Analysis capacity is busy ({min(ANALYSIS_OPERATIONS, count)}/{min(ANALYSIS_OPERATIONS, count)} OS slots held when checked); metadata/guidance remain available. No work was dispatched; inspect any previous request_id before retrying"
            )
        try:
            yield
        finally:
            self._release(stream)

    @contextlib.contextmanager
    def worker(self, native=False):
        # Always acquire the backend before a general slot, so queued native work does not occupy all slots.
        with self.pool("oda", self.oda_workers) if native else contextlib.nullcontext():
            with self.pool("workers", self.workers):
                yield


class RequestScheduler:
    def __init__(self, workers=4, queued=32):
        self.workers, self.queued = workers, queued
        self.limiter = anyio.CapacityLimiter(workers)
        self.controls = anyio.CapacityLimiter(2)
        self.guard = threading.Lock()
        self.pending = self.active = self.pending_controls = self.completed = self.rejected = 0

    def status(self):
        with self.guard:
            return {
                "max_active_requests_per_process": self.workers,
                "max_queued_requests_per_process": self.queued,
                "active": self.active,
                "queued": self.pending - self.active,
                "control_requests": self.pending_controls,
                "completed": self.completed,
                "rejected": self.rejected,
                "scope": "Per server process; extraction worker slots and resource locks are shared by state directory",
            }

    async def run(self, fn, *args, control=False, **kwargs):
        with self.guard:
            count = self.pending_controls if control else self.pending
            if count >= (8 if control else self.workers + self.queued):
                self.rejected += 1
                raise ResourceBusy("Request queue is full; retry after checking any write request ID")
            if control:
                self.pending_controls += 1
            else:
                self.pending += 1

        def invoke():
            # A cancelled queued request has not started any effects. Do not
            # acquire its XML/work/transaction resources after the caller left.
            if cancellation.is_set():
                from .operation_progress import OperationCancelled

                raise OperationCancelled()
            if not control:
                with self.guard:
                    self.active += 1
            try:
                return fn(*args, **kwargs)
            finally:
                if not control:
                    with self.guard:
                        self.active -= 1

        from .owned_processes import cancel_requested

        cancellation = threading.Event()
        cancellation_token = cancel_requested.set(cancellation)
        try:
            # A disconnected caller does not abandon a running state mutation. Its durable receipt remains queryable.
            work = asyncio.create_task(
                anyio.to_thread.run_sync(
                    partial(invoke),
                    abandon_on_cancel=False,
                    limiter=self.controls if control else self.limiter,
                )
            )
            try:
                return await asyncio.shield(work)
            except asyncio.CancelledError:
                cancellation.set()
                from .operation_progress import current

                if hook := current.get():
                    hook.request_cancel()
                # Raw SDK asyncio cancellation must not orphan a thread or release admission early.
                # Non-cooperative work drains normally; cooperative work stops at its next checkpoint.
                with anyio.CancelScope(shield=True):
                    while not work.done():
                        try:
                            await asyncio.shield(work)
                        except asyncio.CancelledError:
                            continue
                        except BaseException:
                            break
                try:
                    work.result()
                except BaseException:
                    pass
                raise
        finally:
            cancel_requested.reset(cancellation_token)
            with self.guard:
                if control:
                    self.pending_controls -= 1
                else:
                    self.pending -= 1
                self.completed += 1
