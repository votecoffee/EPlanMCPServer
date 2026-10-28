"""One separate work lane; only verified job demotion returns its reservation."""

from __future__ import annotations

import ctypes
import json
import threading
import traceback
import uuid
from pathlib import Path

from .admission import METADATA_FRONTDOORS, METADATA_PROCESS_BYTES, OWNER_TREE_BYTES
from .coordination import ResourceBusy
from .json_state import atomic_json

HEADROOM_RESERVE = 1024**3


def available_memory():
    class Memory(ctypes.Structure):
        _fields_ = [
            ("length", ctypes.c_ulong),
            ("load", ctypes.c_ulong),
            *[
                (n, ctypes.c_ulonglong)
                for n in (
                    "physical",
                    "available_physical",
                    "commit",
                    "available_commit",
                    "virtual",
                    "available_virtual",
                    "extended",
                )
            ],
        ]

    value = Memory()
    value.length = ctypes.sizeof(value)
    if not ctypes.WinDLL("kernel32", use_last_error=True).GlobalMemoryStatusEx(ctypes.byref(value)):
        raise ctypes.WinError(ctypes.get_last_error())
    return min(value.available_physical, value.available_commit)


def require_headroom(available, *, metadata=METADATA_FRONTDOORS, work=True):
    # Conservative full reservation: never subtract estimated legacy usage or
    # assume stale idle receipts prove free memory. Existing usage is in available.
    reservation = metadata * METADATA_PROCESS_BYTES + (
        OWNER_TREE_BYTES - METADATA_PROCESS_BYTES if work else 0
    )
    if available < reservation + HEADROOM_RESERVE:
        raise ResourceBusy("EPLAN capacity headroom is insufficient; no work dispatched")
    return reservation


class WorkLane:
    def __init__(self, state, coordinator, budget, *, memory=available_memory):
        self.path = Path(state) / "new-work-capacity.json"
        self.coordinator, self.budget, self.memory = coordinator, budget, memory
        self.guard = threading.RLock()
        self.retained = None
        self.record = None

    def status(self):
        return {
            "new_work_limit": 1,
            "reservation_retained": self.retained is not None,
            "record": self.record,
            "legacy": "Four classic lifetime endpoint leases remain independent",
        }

    def run(self, operation, callback):
        with self.guard:
            if self.retained is not None:
                raise ResourceBusy("Prior work reservation retained; inspect receipt, no replay")
            with self.coordinator.lock("new-work-capacity-policy"):
                if self.path.exists():
                    previous = json.loads(self.path.read_bytes())
                    if previous.get("state") != "drained-demoted":
                        raise ResourceBusy(
                            "Prior new-work generation is unresolved; preserve receipt, no replay"
                        )
                require_headroom(self.memory())
                context = self.coordinator.analysis(1)
                context.__enter__()
                self.retained = context
                self.record = {
                    "generation": uuid.uuid4().hex,
                    "operation": operation,
                    "owner": self.budget.root_identity,
                    "state": "prepared",
                    "authority": "OS new-work lease plus durable pre-effect barrier",
                }
                # If persistence fails, retain the actual OS lease until EOF.
                atomic_json(self.path, self.record)
            from .owned_processes import cancel_requested

            parent_cancel = cancel_requested.get()
            cancel = threading.Event()
            stopped = threading.Event()
            failures = []

            def monitor():
                while not stopped.wait(0.025):
                    try:
                        if parent_cancel is not None and parent_cancel.is_set():
                            cancel.set()
                        self.budget.observe_work()
                        if self.memory() < HEADROOM_RESERVE:
                            raise ResourceBusy("EPLAN work headroom fell below reserve")
                    except BaseException:
                        failures.append(traceback.format_exc())
                        cancel.set()  # Owned worker reaches its existing cancellation/drain path.
                        return

            thread = None
            token = cancel_requested.set(cancel)
            try:
                self.budget.promote()
                self.record["state"] = "running"
                atomic_json(self.path, self.record)
                thread = threading.Thread(target=monitor, name="eplan-work-budget", daemon=True)
                thread.start()
                return callback()
            finally:
                stopped.set()
                if thread is not None:
                    thread.join(1)
                cancel_requested.reset(token)
                try:
                    if failures or thread is not None and thread.is_alive():
                        raise ResourceBusy("Unknown work accounting/headroom; reservation remains retained")
                    # This proves ORIGINAL ROOT ONLY, not an empty owner job.
                    receipt = self.budget.demote()
                    self.record.update(state="drained-demoted", demotion=receipt)
                    atomic_json(self.path, self.record)
                    self.retained.__exit__(None, None, None)
                    self.retained = None
                except BaseException as error:
                    self.record.update(
                        state="retained-undemoted",
                        error=str(error),
                        failure=traceback.format_exc(),
                        monitor_failures=failures,
                    )
                    atomic_json(self.path, self.record)
                    raise ResourceBusy(
                        "Work reservation retained until original drain/demotion or EOF; inspect request outcome, no retry"
                    ) from error
