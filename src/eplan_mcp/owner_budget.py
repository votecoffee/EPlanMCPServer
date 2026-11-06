"""Exact app-owned job promotion/demotion; no foreign job opens or adoption."""

from __future__ import annotations

import ctypes
import math
import os
import threading
import time
from ctypes import wintypes as w

from .admission import METADATA_PROCESS_BYTES, OWNER_TREE_BYTES, OWNER_TREE_PROCESSES

MARGIN = 8 * 1024**2
WORKER_SIGNAL_GRACE_SECONDS = 0.5


class OriginalWorkerNotDrained(ValueError):
    def __init__(self, observations):
        super().__init__("Original worker not drained")
        self.observations = observations


class OwnerBudget:
    def __init__(self, backend):
        self.backend = backend
        self.root_identity = backend.root_identity
        self.lock = threading.RLock()
        self.frozen = None
        self.role = "bootstrap"

    def _alone(self):
        sample = self.backend.sample()
        if sample["members"] != [self.root_identity] or sample["active_trees"] or sample["cleanup_unknown"]:
            raise ValueError("Original metadata root must be the only remaining owner actor")
        if sample["private_commit"] + MARGIN > METADATA_PROCESS_BYTES:
            raise ValueError("Original metadata memory does not fit demotion with margin")
        return sample

    def promote(self):
        with self.lock:
            try:
                if self.frozen:
                    raise ValueError(self.frozen)
                self._alone()
                self.backend.set_limits(OWNER_TREE_PROCESSES, OWNER_TREE_BYTES)
                self.backend.require_limits(OWNER_TREE_PROCESSES, OWNER_TREE_BYTES)
                self.role = "work"
            except BaseException as error:
                self.frozen = str(error)
                raise

    def observe_work(self):
        with self.lock:
            try:
                sample = self.backend.sample()
                self.backend.require_limits(OWNER_TREE_PROCESSES, OWNER_TREE_BYTES)
                return sample
            except BaseException as error:
                self.frozen = str(error)
                raise

    def demote(self):
        with self.lock:
            try:
                if self.frozen:
                    raise ValueError(self.frozen)
                before = self._alone()
                exits = self.backend.finish_workers()
                self.backend.set_limits(1, METADATA_PROCESS_BYTES)
                self.backend.require_limits(1, METADATA_PROCESS_BYTES)
                after = self._alone()
                self.role = "metadata"
                return {
                    "owner": self.root_identity,
                    "before": before,
                    "after": after,
                    "original_worker_exits": exits,
                    "actors_readback": 1,
                    "commit_readback": METADATA_PROCESS_BYTES,
                    "margin": MARGIN,
                }
            except BaseException as error:
                self.frozen = str(error)
                raise


class NativeOwnerBackend:
    def __init__(self, raw_job, current_job, ownership):
        import win32api
        import win32job
        import win32process
        from universal_tools.windows_resources import ProcessDriver

        self.api, self.jobs, self.processes = win32api, win32job, win32process
        self.driver = ProcessDriver()
        self.job, self.current_job, self.ownership = int(raw_job), current_job, ownership
        if self.job in (0, -1):
            raise ValueError("Nonzero exact owner job required")
        self.root = self.driver._open(os.getpid())
        self.root_identity = self.root.identity
        if not self.root_identity["executable"].lower().endswith("pythonw.exe"):
            self.root.close()
            raise ValueError("Capacity frontdoor requires the reviewed headless pythonw engine")
        self.handles = {self.root_identity["pid"]: (self.root, self.root_identity)}
        self.pins = {self.root_identity["pid"]: int(self.root.handle)}
        self.edges = set()
        self.retired = 0
        self.driver.kernel.IsProcessInJob.argtypes = [w.HANDLE, w.HANDLE, ctypes.POINTER(w.BOOL)]
        self.driver.kernel.IsProcessInJob.restype = w.BOOL
        self.nt = ctypes.WinDLL("ntdll").NtQueryInformationProcess
        self.nt.argtypes = [w.HANDLE, w.ULONG, ctypes.c_void_p, w.ULONG, ctypes.c_void_p]
        self.nt.restype = w.LONG

    def _valid(self):
        if self.job in (0, -1) or int(self.current_job() or 0) != self.job:
            raise ValueError("Owner job pin changed/closed")
        self.api.GetHandleInformation(self.job)
        if not self.root.alive() or self.root.identity != self.root_identity:
            raise ValueError("Original metadata generation changed")
        inside = w.BOOL()
        if (
            not self.driver.kernel.IsProcessInJob(self.root.handle, self.job, ctypes.byref(inside))
            or not inside
        ):
            raise ValueError("Original root outside original owner job")

    def sample(self):
        self._valid()

        class IDs(ctypes.Structure):
            _fields_ = [("assigned", w.DWORD), ("count", w.DWORD), ("pids", ctypes.c_size_t * 12)]

        class Parent(ctypes.Structure):
            _fields_ = [
                ("reserved", ctypes.c_void_p),
                ("peb", ctypes.c_void_p),
                ("unused", ctypes.c_void_p * 2),
                ("pid", ctypes.c_size_t),
                ("parent", ctypes.c_size_t),
            ]

        ids = IDs()
        if (
            not self.driver.kernel.QueryInformationJobObject(
                self.job, 3, ctypes.byref(ids), ctypes.sizeof(ids), None
            )
            or ids.count > 12
            or ids.assigned != ids.count
        ):
            raise ValueError("Unknown owner job membership")
        members = []
        for pid in ids.pids[: ids.count]:
            if pid not in self.handles:
                handle = self.driver._open(pid)
                identity = handle.identity
                self.handles[pid] = handle, identity
                self.pins[pid] = int(handle.handle)
        for pid in ids.pids[: ids.count]:
            handle, identity = self.handles[pid]
            if not handle.alive() or int(handle.handle) != self.pins[pid] or handle.identity != identity:
                raise ValueError("Unknown/exited/reused live job member")
            inside = w.BOOL()
            if (
                not self.driver.kernel.IsProcessInJob(handle.handle, self.job, ctypes.byref(inside))
                or not inside
            ):
                raise ValueError("Listed member outside original job")
            parent = Parent()
            if self.nt(handle.handle, 0, ctypes.byref(parent), ctypes.sizeof(parent), None) != 0:
                raise ValueError("Unknown original member ancestry")
            if pid != self.root_identity["pid"]:
                prior = self.handles.get(parent.parent)
                edge = (identity["created"], int(pid), int(parent.parent))
                if prior is None or int(prior[1]["created"]) > int(identity["created"]):
                    raise ValueError("Unknown owner ancestry")
                if prior[0].alive():
                    if prior[0].identity != prior[1]:
                        raise ValueError("Changed parent generation")
                    self.edges.add(edge)
                elif edge not in self.edges:
                    raise ValueError("Unwitnessed original parent exit")
            members.append(identity)
        accounting = self.jobs.QueryInformationJobObject(
            self.job, self.jobs.JobObjectBasicAccountingInformation
        )
        if accounting["TotalProcesses"] != len(self.handles) + self.retired or len(self.handles) > 64:
            raise ValueError("Unobserved/reused generation gap in owner job accounting")
        state = self.ownership()
        memory = self.processes.GetProcessMemoryInfo(self.root.handle)
        return {
            "members": members,
            "active_trees": state["active_trees"],
            "cleanup_unknown": state["cleanup_unknown"],
            "private_commit": memory["PagefileUsage"],
        }

    def set_limits(self, actors, memory):
        self._valid()
        info = self.jobs.QueryInformationJobObject(self.job, self.jobs.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] = (
            self.jobs.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | self.jobs.JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            | self.jobs.JOB_OBJECT_LIMIT_JOB_MEMORY
        )
        info["BasicLimitInformation"]["ActiveProcessLimit"] = actors
        info["JobMemoryLimit"] = memory
        self.jobs.SetInformationJobObject(self.job, self.jobs.JobObjectExtendedLimitInformation, info)

    def require_limits(self, actors, memory):
        self._valid()
        info = self.jobs.QueryInformationJobObject(self.job, self.jobs.JobObjectExtendedLimitInformation)
        expected = (
            self.jobs.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | self.jobs.JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            | self.jobs.JOB_OBJECT_LIMIT_JOB_MEMORY
        )
        if (
            info["BasicLimitInformation"]["LimitFlags"] != expected
            or info["BasicLimitInformation"]["ActiveProcessLimit"] != actors
            or info["JobMemoryLimit"] != memory
        ):
            raise ValueError("Exact owner demotion/promotion readback failed")

    def finish_workers(self):
        rows = []
        ready = []
        deadline = time.monotonic() + WORKER_SIGNAL_GRACE_SECONDS
        wait = self.driver.kernel.WaitForSingleObject
        for pid, (handle, identity) in self.handles.items():
            if pid == self.root_identity["pid"]:
                continue
            if int(handle.handle) != self.pins[pid]:
                raise ValueError("Original worker handle changed")
            results = []
            raw = wait(handle.handle, 0)
            results.append({"timeout_ms": 0, "raw": raw})
            if raw == 258:
                remaining_ms = max(0, math.ceil((deadline - time.monotonic()) * 1000))
                if remaining_ms:
                    raw = wait(handle.handle, remaining_ms)
                    results.append({"timeout_ms": remaining_ms, "raw": raw})
            row = {"identity": identity, "terminal": results}
            rows.append(row)
            if raw == 258:
                # Retain the entire original handle set if the shared deadline
                # expired, even when earlier members already signalled.
                raise OriginalWorkerNotDrained(rows)
            if raw != 0:
                raise ValueError("Invalid original worker terminal observation")
            row["exit_code"] = self.processes.GetExitCodeProcess(handle.handle)
            ready.append((pid, handle))
        for pid, handle in ready:
            handle.close()
            del self.handles[pid]
            del self.pins[pid]
            self.retired += 1
        self.edges.clear()
        return rows
