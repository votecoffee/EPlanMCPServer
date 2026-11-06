"""One separate work lane; only verified job demotion returns its reservation."""

from __future__ import annotations

import ctypes
import json
import threading
import traceback
import uuid
from pathlib import Path

from .admission import METADATA_FRONTDOORS, METADATA_PROCESS_BYTES, OWNER_TREE_BYTES, OWNER_TREE_PROCESSES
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
    return {"physical": value.available_physical, "commit": value.available_commit}


def memory_values(value):
    # Integer injection is useful for pure controls; production observes both axes.
    result = {"physical": value, "commit": value} if type(value) is int else value
    if not isinstance(result, dict) or any(
        type(result.get(k)) is not int or result[k] < 0 for k in ("physical", "commit")
    ):
        raise ResourceBusy("Unknown available physical/commit memory")
    return result


def identity_key(identity):
    if not isinstance(identity, dict) or not all(
        identity.get(k) for k in ("host_id", "pid", "created", "executable")
    ):
        raise ResourceBusy("Unknown full metadata owner identity")
    return json.dumps(identity, sort_keys=True)


def observe_original_memory(identity, *, _snapshot=None, _driver=None):
    """Read-only original-generation memory; never adopt, control or open a job."""
    from ctypes import wintypes as w

    from universal_tools.windows_resources import ProcessDriver

    identity_key(identity)
    driver = ProcessDriver() if _driver is None else _driver
    if identity["host_id"] != driver.host_id:
        raise ResourceBusy("Unknown metadata owner host")
    from .process_generations import original_generation_present

    present = (
        original_generation_present(identity, driver.host_id)
        if _snapshot is None
        else original_generation_present(identity, driver.host_id, _snapshot=_snapshot)
    )
    if not present:
        return None  # Proven departed generation only; retain its receipt without memory credit.
    try:
        with driver._open(identity["pid"]) as handle:
            captured = handle.identity
            if captured["created"] != identity["created"]:
                raise ResourceBusy("Metadata generation changed after snapshot; admission refused")
            if captured != identity:
                raise ResourceBusy("Changed metadata owner image/identity")
            if not handle.alive():
                return None

            class Counters(ctypes.Structure):
                _fields_ = [
                    ("cb", w.DWORD),
                    ("faults", w.DWORD),
                    *[
                        (name, ctypes.c_size_t)
                        for name in (
                            "peak_ws",
                            "ws",
                            "peak_paged",
                            "paged",
                            "peak_nonpaged",
                            "nonpaged",
                            "pagefile",
                            "peak_pagefile",
                            "private",
                            "private_ws",
                        )
                    ],
                    ("shared_commit", ctypes.c_ulonglong),
                ]

            counters = Counters()
            counters.cb = ctypes.sizeof(counters)
            query = driver.kernel.K32GetProcessMemoryInfo
            query.argtypes = [w.HANDLE, ctypes.c_void_p, w.DWORD]
            query.restype = w.BOOL
            if query(handle.handle, ctypes.byref(counters), ctypes.sizeof(counters)):
                commit, resident = counters.private, counters.private_ws
                method = "PROCESS_MEMORY_COUNTERS_EX2 private working set"
                if resident > commit or resident > counters.ws:
                    raise ResourceBusy("Unknown private resident memory observation")
            else:
                # Older Windows can report committed bytes but not private residency.
                # Zero residency credit is conservative; never substitute shared WS.
                import win32process

                commit = win32process.GetProcessMemoryInfo(handle.handle)["PagefileUsage"]
                resident, method = 0, "Zero residency credit; EX2 unavailable"
            if not handle.alive():
                return None
            if handle.identity != captured:
                raise ResourceBusy("Original metadata generation changed during memory observation")
            return {"private_commit": commit, "private_resident": resident, "resident_method": method}
    except (OSError, ValueError, KeyError) as error:
        raise ResourceBusy("Unknown original metadata memory; admission refused") from error


def require_headroom(
    state, memory, *, observe=None, metadata_owner=None, metadata_slot=None, work_owner=None
):
    """Caller holds new-work-capacity-policy across this check AND publication.

    Reserve unused admitted caps only. OS available already charges actual usage;
    only original observed private commit/private resident bytes receive credit.
    Unpublished descendants get no credit, so a changing work tree is conservative.
    This is a sampled headroom gate, not a host-wide physical-memory guarantee.
    """
    if observe is None:
        # One complete fresh snapshot for this admission's historical owners.
        # It never escapes this call, and the proposed new owner gets its own
        # fresh snapshot. Matching generations still use retained memory handles.
        from .process_generations import system_generations

        snapshot = []
        drivers = []

        def observation_driver():
            if not drivers:
                from universal_tools.windows_resources import ProcessDriver

                drivers.append(ProcessDriver())
            return drivers[0]

        def historical_snapshot():
            if not snapshot:
                snapshot.append(system_generations())
            return snapshot[0]

        def observe(identity):
            if identity == metadata_owner:
                return observe_original_memory(identity, _driver=observation_driver())
            return observe_original_memory(
                identity, _snapshot=historical_snapshot, _driver=observation_driver()
            )

    state = Path(state)
    before = memory_values(memory())
    observations, owners, slots = {}, {}, set()
    records = list((state / "frontdoor-leases").glob("*.json"))
    if len(records) > 4096:
        raise ResourceBusy("Metadata reservation inventory exceeds review budget")

    def measured(identity):
        key = identity_key(identity)
        if key not in observations:
            observations[key] = observe(identity)
        value = observations[key]
        if value is not None and (
            not isinstance(value, dict)
            or any(
                type(value.get(k)) is not int or value[k] < 0 for k in ("private_commit", "private_resident")
            )
        ):
            raise ResourceBusy("Unknown original private-memory accounting")
        return value

    for path in records:
        row = json.loads(path.read_bytes())
        if row.get("state") == "closed":
            continue
        if row.get("state") != "held":
            raise ResourceBusy("Unknown metadata reservation state; preserve receipt")
        owner = row.get("owner")
        value = measured(owner)
        if value is None:
            continue  # No record is pruned, repaired, adopted or replayed.
        key = identity_key(owner)
        if (
            row.get("capacity_contract") != 2
            or type(row.get("slot")) is not int
            or row.get("slot") not in range(METADATA_FRONTDOORS)
            or key in owners
            or row["slot"] in slots
        ):
            raise ResourceBusy("Unknown/duplicate live metadata reservation; preserve peer")
        owners[key] = owner
        slots.add(row["slot"])
    if metadata_owner is not None:
        key = identity_key(metadata_owner)
        if (
            key in owners
            or type(metadata_slot) is not int
            or metadata_slot not in range(METADATA_FRONTDOORS)
            or metadata_slot in slots
            or measured(metadata_owner) is None
        ):
            raise ResourceBusy("Proposed metadata owner is duplicated or departed")
        owners[key] = metadata_owner
    if len(owners) > METADATA_FRONTDOORS:
        raise ResourceBusy("Metadata frontdoor capacity is full")

    work = None
    work_path = state / "new-work-capacity.json"
    if work_path.exists():
        prior = json.loads(work_path.read_bytes())
        if prior.get("state") in {"prepared", "running"} and prior.get("operation") == "eplan_read_xml":
            from .work_recovery import recover_xml_reader

            if recover_xml_reader(work_path):
                prior = json.loads(work_path.read_bytes())
        if prior.get("state") not in {"drained-demoted", "resource-released-departed-xml-reader"}:
            if prior.get("capacity_contract") != 2 or prior.get("state") not in {"prepared", "running"}:
                raise ResourceBusy("Unresolved work reservation; preserve uncertainty")
            work = prior
    if work_owner is not None:
        if work is not None:
            raise ResourceBusy("Prior work reservation remains active")
        work = {"owner": work_owner, "members": [work_owner]}
    work_key = identity_key(work["owner"]) if work else None
    if work and work_key not in owners:
        raise ResourceBusy("Work owner lacks a live admitted metadata reservation")

    commit_growth = physical_growth = observed_commit = observed_resident = 0
    for key, owner in owners.items():
        limit = OWNER_TREE_BYTES if key == work_key else METADATA_PROCESS_BYTES
        members = work["members"] if key == work_key else [owner]
        if not isinstance(members, list) or not 1 <= len(members) <= OWNER_TREE_PROCESSES:
            raise ResourceBusy("Unknown owner work membership receipt")
        keys = [identity_key(m) for m in members]
        if len(set(keys)) != len(keys) or key not in keys or (set(keys) & set(owners)) - {key}:
            raise ResourceBusy("Unknown/duplicate work member generation")
        commit = resident = 0
        for member in members:
            value = measured(member)
            if value is not None:
                commit += value["private_commit"]
                resident += value["private_resident"]
        if commit > limit or resident > commit:
            raise ResourceBusy("Observed original memory exceeds its admitted hard budget")
        observed_commit += commit
        observed_resident += resident
        commit_growth += limit - commit
        physical_growth += limit - resident
    after = memory_values(memory())
    available = {k: min(before[k], after[k]) for k in ("physical", "commit")}
    if (
        available["physical"] < physical_growth + HEADROOM_RESERVE
        or available["commit"] < commit_growth + HEADROOM_RESERVE
    ):
        raise ResourceBusy("EPLAN admitted capacity headroom is insufficient; no work dispatched")
    return {
        "metadata_admitted": len(owners),
        "work_admitted": int(work is not None),
        "uncommitted_bytes": commit_growth,
        "nonresident_allowance_bytes": physical_growth,
        "observed_private_commit_bytes": observed_commit,
        "observed_private_resident_bytes": observed_resident,
        "available_bytes": available,
        "reserve_bytes": HEADROOM_RESERVE,
        "observed_generations": [
            {"identity": json.loads(key), **value} for key, value in observations.items() if value is not None
        ],
        "scope": "Only admitted new-owner caps; no future slots or legacy ownership/usage credited",
    }


class WorkLane:
    def __init__(self, state, coordinator, budget, *, memory=available_memory, observe=None):
        self.path = Path(state) / "new-work-capacity.json"
        self.coordinator, self.budget, self.memory = coordinator, budget, memory
        self.observe = observe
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
                    if previous.get("state") not in {
                        "drained-demoted",
                        "resource-released-departed-xml-reader",
                    }:
                        from .work_recovery import recover_xml_reader

                        if not recover_xml_reader(self.path):
                            raise ResourceBusy(
                                "Prior new-work generation is unresolved; preserve receipt, no replay"
                            )
                context = self.coordinator.analysis(1)
                context.__enter__()
                try:
                    accounting = require_headroom(
                        self.path.parent,
                        self.memory,
                        observe=self.observe,
                        work_owner=self.budget.root_identity,
                    )
                except BaseException:
                    context.__exit__(None, None, None)  # No effect or durable work reservation yet.
                    raise
                self.retained = context
                self.record = {
                    "capacity_contract": 2,
                    "members": [self.budget.root_identity],
                    "admission_accounting": accounting,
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
                        sample = self.budget.observe_work()
                        members = sorted(sample["members"], key=identity_key)
                        if members != sorted(self.record["members"], key=identity_key):
                            with self.coordinator.lock("new-work-capacity-policy"):
                                self.record["members"] = members
                                atomic_json(self.path, self.record)
                        if min(memory_values(self.memory()).values()) < HEADROOM_RESERVE:
                            raise ResourceBusy("EPLAN work headroom fell below reserve")
                    except BaseException:
                        failures.append(traceback.format_exc())
                        cancel.set()  # Owned worker reaches its existing cancellation/drain path.
                        return

            thread = None
            token = cancel_requested.set(cancel)
            try:
                self.budget.promote()
                with self.coordinator.lock("new-work-capacity-policy"):
                    self.record["state"] = "running"
                    atomic_json(self.path, self.record)
                thread = threading.Thread(target=monitor, name="eplan-work-budget", daemon=True)
                thread.start()
                return callback()
            finally:
                stopped.set()
                # start() can fail before a monitor exists. Joining that object
                # would skip context restoration and verified drain/demotion.
                if thread is not None and thread.ident is not None:
                    thread.join(1)
                cancel_requested.reset(token)
                try:
                    if failures or thread is not None and thread.is_alive():
                        raise ResourceBusy("Unknown work accounting/headroom; reservation remains retained")
                    # This proves ORIGINAL ROOT ONLY, not an empty owner job.
                    with self.coordinator.lock("new-work-capacity-policy"):
                        receipt = self.budget.demote()
                        self.record.update(state="drained-demoted", demotion=receipt)
                        atomic_json(self.path, self.record)
                        self.retained.__exit__(None, None, None)
                        self.retained = None
                except BaseException as error:
                    from .owner_budget import OriginalWorkerNotDrained

                    if isinstance(error, OriginalWorkerNotDrained):
                        self.record["original_worker_observations"] = error.observations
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
