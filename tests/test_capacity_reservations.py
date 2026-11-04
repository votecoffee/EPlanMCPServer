import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from queue import Queue
from types import SimpleNamespace

import pytest

from eplan_mcp.coordination import Coordinator, ResourceBusy
from eplan_mcp.work_capacity import HEADROOM_RESERVE, WorkLane, observe_original_memory, require_headroom

MIB = 1024**2


def owner(pid):
    return {"host_id": "fixture", "pid": pid, "created": str(pid), "executable": "pythonw.exe"}


def test_departed_history_uses_one_driver_per_admission_without_opening_processes(tmp_path, monkeypatch):
    from universal_tools import windows_resources

    folder = tmp_path / "frontdoor-leases"
    folder.mkdir()
    original = {}
    for index in range(32):
        path = folder / f"{index}.json"
        path.write_text(
            json.dumps(
                {
                    "capacity_contract": 2,
                    "slot": index % 19,
                    "state": "held",
                    "owner": {
                        "host_id": "a" * 64,
                        "pid": 1000 + index,
                        "created": str(1000 + index),
                        "executable": r"C:\fixture\pythonw.exe",
                    },
                }
            )
        )
        original[path] = path.read_bytes()
    created, snapshots = [], []

    class Driver:
        host_id = "a" * 64

        def __init__(self):
            created.append(self)

        def _open(self, pid):
            pytest.fail("Proven-departed generation must never be opened")

    def snapshot():
        snapshots.append(True)
        return {}

    monkeypatch.setattr(windows_resources, "ProcessDriver", Driver)
    monkeypatch.setattr("eplan_mcp.process_generations.system_generations", snapshot)
    for admission_number in (1, 2):
        result = require_headroom(tmp_path, lambda: 8 * 1024**3)
        assert result["metadata_admitted"] == result["work_admitted"] == 0
        assert len(created) == admission_number
        assert len(snapshots) == admission_number
        assert all(path.read_bytes() == data for path, data in original.items())


def test_historical_generation_snapshot_is_per_admission_and_new_owner_is_fresh(tmp_path, monkeypatch):
    admit_records(tmp_path, 10)
    snapshots, observations = [], []

    def snapshot():
        value = {"sequence": len(snapshots)}
        snapshots.append(value)
        return value

    def memory(identity, *, _snapshot=None, _driver=None):
        observations.append((identity["pid"], (_snapshot or snapshot)()))
        return measured()

    monkeypatch.setattr("eplan_mcp.process_generations.system_generations", snapshot)
    monkeypatch.setattr("eplan_mcp.work_capacity.observe_original_memory", memory)
    monkeypatch.setattr(
        "universal_tools.windows_resources.ProcessDriver", lambda: SimpleNamespace(host_id="fixture")
    )
    for _ in range(2):
        require_headroom(tmp_path, lambda: 8 * 1024**3, metadata_owner=owner(110), metadata_slot=10)
    assert len(snapshots) == 4  # One historical and one new-owner snapshot in each admission.
    assert all(value is snapshots[0] for _, value in observations[:10])
    assert observations[10] == (110, snapshots[1])
    assert all(value is snapshots[2] for _, value in observations[11:21])
    assert observations[21] == (110, snapshots[3])


def admit_records(state, count):
    folder = state / "frontdoor-leases"
    folder.mkdir()
    for slot in range(count):
        (folder / f"{slot}.json").write_text(
            json.dumps(
                {
                    "capacity_contract": 2,
                    "slot": slot,
                    "owner": owner(100 + slot),
                    "state": "held",
                }
            )
        )


def measured(commit=60 * MIB, resident=60 * MIB):
    return {"private_commit": commit, "private_resident": resident}


@pytest.mark.parametrize("count,unused_mib", [(9, 1252), (13, 1524)])
def test_normal_admitted_demand_credits_actual_usage_not_future_sixteen_slots(tmp_path, count, unused_mib):
    admit_records(tmp_path, count)
    # OS available already includes every admitted owner's 60 MiB actual usage.
    available = {
        "physical": int(4019.93 * MIB) - count * 60 * MIB,
        "commit": int(5425.36 * MIB) - count * 60 * MIB,
    }
    result = require_headroom(
        tmp_path, lambda: available, observe=lambda identity, **kwargs: measured(), work_owner=owner(100)
    )
    assert result["metadata_admitted"] == count and result["work_admitted"] == 1
    assert result["uncommitted_bytes"] == result["nonresident_allowance_bytes"] == unused_mib * MIB
    assert result["reserve_bytes"] == HEADROOM_RESERVE
    assert result["observed_private_commit_bytes"] == count * 60 * MIB


def test_single_metadata_admission_reserves_only_its_uncommitted_part(tmp_path):
    result = require_headroom(
        tmp_path,
        lambda: HEADROOM_RESERVE + 68 * MIB,
        observe=lambda identity, **kwargs: measured(),
        metadata_owner=owner(100),
        metadata_slot=0,
    )
    assert result["metadata_admitted"] == 1 and result["uncommitted_bytes"] == 68 * MIB
    with pytest.raises(ResourceBusy, match="headroom"):
        require_headroom(
            tmp_path,
            lambda: HEADROOM_RESERVE + 68 * MIB - 1,
            observe=lambda identity, **kwargs: measured(),
            metadata_owner=owner(100),
            metadata_slot=0,
        )


def test_physical_and_commit_growth_are_distinct_no_shared_residency_credit(tmp_path):
    admit_records(tmp_path, 1)
    # 60 MiB committed, only 20 MiB private resident; physical growth needs108MiB.
    with pytest.raises(ResourceBusy, match="headroom"):
        require_headroom(
            tmp_path,
            lambda: {"physical": HEADROOM_RESERVE + 100 * MIB, "commit": 8 * 1024**3},
            observe=lambda identity, **kwargs: measured(resident=20 * MIB),
        )
    result = require_headroom(
        tmp_path,
        lambda: {"physical": HEADROOM_RESERVE + 108 * MIB, "commit": HEADROOM_RESERVE + 68 * MIB},
        observe=lambda identity, **kwargs: measured(resident=20 * MIB),
    )
    assert result["uncommitted_bytes"] == 68 * MIB
    assert result["nonresident_allowance_bytes"] == 108 * MIB


def test_no_private_residency_measurement_gives_zero_credit_without_requiring_new_os(tmp_path):
    admit_records(tmp_path, 1)
    result = require_headroom(
        tmp_path, lambda: 8 * 1024**3, observe=lambda identity, **kwargs: measured(resident=0)
    )
    assert result["uncommitted_bytes"] == 68 * MIB
    assert result["nonresident_allowance_bytes"] == 128 * MIB


@pytest.mark.parametrize(
    "failure",
    ["unknown", "wrong-contract", "duplicate-owner", "duplicate-slot", "over-limit", "invalid-memory"],
)
def test_unknown_live_peers_or_reservations_refuse_without_repair(tmp_path, failure):
    admit_records(tmp_path, 1)
    path = tmp_path / "frontdoor-leases/0.json"
    row = json.loads(path.read_bytes())
    if failure == "wrong-contract":
        row["capacity_contract"] = 1
        path.write_text(json.dumps(row))
    if failure.startswith("duplicate"):
        if failure == "duplicate-slot":
            row["owner"] = owner(101)
        (path.parent / "duplicate.json").write_text(json.dumps(row))
    before = {p.name: p.read_bytes() for p in path.parent.iterdir()}

    def observe(identity):
        if failure == "unknown":
            raise ResourceBusy("unknown peer identity")
        if failure == "invalid-memory":
            return {"private_commit": None, "private_resident": 0}
        return measured(commit=129 * MIB, resident=60 * MIB) if failure == "over-limit" else measured()

    with pytest.raises(ResourceBusy):
        require_headroom(
            tmp_path, lambda: 8 * 1024**3, observe=observe, metadata_owner=owner(102), metadata_slot=1
        )
    assert before == {p.name: p.read_bytes() for p in path.parent.iterdir()}


def test_departed_original_is_not_repaired_or_charged_and_unknown_work_stays_fenced(tmp_path):
    admit_records(tmp_path, 1)
    result = require_headroom(tmp_path, lambda: HEADROOM_RESERVE, observe=lambda identity: None)
    assert result["metadata_admitted"] == 0 and result["uncommitted_bytes"] == 0
    assert (tmp_path / "frontdoor-leases/0.json").exists()
    work = tmp_path / "new-work-capacity.json"
    work.write_text(json.dumps({"state": "retained-undemoted", "owner": owner(100)}))
    with pytest.raises(ResourceBusy, match="Unresolved"):
        require_headroom(tmp_path, lambda: 8 * 1024**3, observe=lambda identity: None)
    assert json.loads(work.read_bytes())["state"] == "retained-undemoted"


def test_active_work_reserves_remaining_whole_tree_and_counts_each_original_once(tmp_path):
    admit_records(tmp_path, 1)
    (tmp_path / "new-work-capacity.json").write_text(
        json.dumps(
            {
                "capacity_contract": 2,
                "state": "running",
                "owner": owner(100),
                "members": [owner(100), owner(200)],
            }
        )
    )
    values = {100: measured(), 200: measured(commit=100 * MIB, resident=80 * MIB), 101: measured()}
    result = require_headroom(
        tmp_path,
        lambda: 8 * 1024**3,
        observe=lambda identity: values[identity["pid"]],
        metadata_owner=owner(101),
        metadata_slot=1,
    )
    assert result["work_admitted"] == 1 and result["metadata_admitted"] == 2
    assert result["uncommitted_bytes"] == (768 - 60 - 100 + 128 - 60) * MIB
    assert result["nonresident_allowance_bytes"] == (768 - 60 - 80 + 128 - 60) * MIB


def test_available_memory_decline_during_observation_is_not_ignored(tmp_path):
    admit_records(tmp_path, 1)
    available = iter([8 * 1024**3, HEADROOM_RESERVE])
    with pytest.raises(ResourceBusy, match="headroom"):
        require_headroom(tmp_path, lambda: next(available), observe=lambda identity, **kwargs: measured())


def test_concurrent_metadata_admission_cannot_spend_same_headroom_twice(tmp_path, monkeypatch):
    monkeypatch.setattr("eplan_mcp.work_capacity.available_memory", lambda: HEADROOM_RESERVE + 140 * MIB)
    monkeypatch.setattr(
        "eplan_mcp.work_capacity.observe_original_memory", lambda identity, **kwargs: measured(0, 0)
    )
    start = threading.Barrier(2)
    close = threading.Event()
    outcomes = Queue()

    def connect(pid):
        start.wait()
        try:
            with Coordinator(tmp_path, timeout=2).frontdoor(identity=owner(pid)):
                outcomes.put("admitted")
                assert close.wait(3)
        except ResourceBusy:
            outcomes.put("refused")

    with ThreadPoolExecutor(max_workers=2) as threads:
        futures = [threads.submit(connect, pid) for pid in (100, 101)]
        try:
            assert sorted([outcomes.get(timeout=3), outcomes.get(timeout=3)]) == ["admitted", "refused"]
            held = [json.loads(p.read_bytes()) for p in (tmp_path / "frontdoor-leases").glob("*.json")]
            assert len(held) == 1 and held[0]["state"] == "held"
        finally:
            close.set()
        for future in futures:
            future.result()


@pytest.mark.parametrize("count", [9, 13])
def test_normal_admitted_demand_dispatches_new_body_with_all_classic_positions_held(tmp_path, count):
    admit_records(tmp_path, count)
    coordinator = Coordinator(tmp_path, timeout=0)

    class Budget:
        root_identity = owner(100)

        def promote(self):
            assert json.loads((tmp_path / "new-work-capacity.json").read_bytes())["state"] == "prepared"

        def observe_work(self):
            return {"members": [self.root_identity]}

        def demote(self):
            return {"actors_readback": 1, "commit_readback": 128 * MIB}

    work = WorkLane(
        tmp_path,
        coordinator,
        Budget(),
        memory=lambda: {
            "physical": int(4019.93 * MIB) - count * 60 * MIB,
            "commit": int(5425.36 * MIB) - count * 60 * MIB,
        },
        observe=lambda identity, **kwargs: measured(),
    )
    with ExitStack() as stack:
        for _ in range(4):
            stack.enter_context(coordinator.instance())
        assert work.run("body", lambda: "body reached") == "body reached"
    assert work.retained is None
    assert json.loads(work.path.read_bytes())["state"] == "drained-demoted"


def test_new_metadata_sees_active_work_reservation_then_demoted_capacity(tmp_path, monkeypatch):
    available = HEADROOM_RESERVE + 766 * MIB
    monkeypatch.setattr("eplan_mcp.work_capacity.available_memory", lambda: available)
    monkeypatch.setattr(
        "eplan_mcp.work_capacity.observe_original_memory", lambda identity, **kwargs: measured()
    )
    coordinator = Coordinator(tmp_path, timeout=0)

    class Budget:
        root_identity = owner(100)

        def promote(self):
            pass

        def observe_work(self):
            return {"members": [self.root_identity]}

        def demote(self):
            return {"actors_readback": 1, "commit_readback": 128 * MIB}

    work = WorkLane(tmp_path, coordinator, Budget(), memory=lambda: available)

    def effect():
        # Existing work needs708MiB growth; proposed metadata adds68MiB.
        with pytest.raises(ResourceBusy, match="headroom"):
            with coordinator.frontdoor(identity=owner(101)):
                pytest.fail("Work reservation ignored by metadata admission")

    with coordinator.frontdoor(identity=owner(100)):
        work.run("active", effect)
        with coordinator.frontdoor(identity=owner(101)):
            pass


def test_concurrent_metadata_and_work_share_atomic_uncommitted_reservation(tmp_path, monkeypatch):
    available = HEADROOM_RESERVE + 766 * MIB
    monkeypatch.setattr("eplan_mcp.work_capacity.available_memory", lambda: available)
    monkeypatch.setattr(
        "eplan_mcp.work_capacity.observe_original_memory", lambda identity, **kwargs: measured()
    )
    coordinator = Coordinator(tmp_path, timeout=2)
    start, close, outcomes = threading.Barrier(2), threading.Event(), Queue()

    class Budget:
        root_identity = owner(100)

        def promote(self):
            pass

        def observe_work(self):
            return {"members": [self.root_identity]}

        def demote(self):
            return {"actors_readback": 1, "commit_readback": 128 * MIB}

    work = WorkLane(tmp_path, coordinator, Budget(), memory=lambda: available)

    def hold(kind):
        outcomes.put(kind)
        assert close.wait(3)

    def dispatch():
        start.wait()
        try:
            work.run("competing", lambda: hold("work"))
        except ResourceBusy:
            outcomes.put("refused")

    def connect():
        start.wait()
        try:
            with coordinator.frontdoor(identity=owner(101)):
                hold("metadata")
        except ResourceBusy:
            outcomes.put("refused")

    with coordinator.frontdoor(identity=owner(100)), ThreadPoolExecutor(max_workers=2) as threads:
        futures = [threads.submit(dispatch), threads.submit(connect)]
        try:
            values = [outcomes.get(timeout=3), outcomes.get(timeout=3)]
            assert values.count("refused") == 1
            assert sum(value in {"work", "metadata"} for value in values) == 1
        finally:
            close.set()
        for future in futures:
            future.result()
    assert work.retained is None


@pytest.mark.parametrize(
    "mode", ["ex2", "older-os", "unknown-memory", "reused", "changed-image", "unknown-host"]
)
def test_native_memory_credit_uses_original_generation_and_private_residency_only(monkeypatch, mode):
    from universal_tools import windows_resources

    calls = []
    original = owner(100)

    class Handle:
        handle = 123
        identity = {**original, **({"created": "replacement"} if mode == "reused" else {})}
        if mode == "changed-image":
            identity = {**original, "executable": "different.exe"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            calls.append("close-original-query-handle")

        def alive(self):
            return True

    def query(handle, output, length):
        assert handle == 123
        calls.append("read-original-memory")
        value = output._obj
        assert value.cb == length
        value.private, value.ws = 60 * MIB, 90 * MIB  # Shared WS must never become credit.
        value.private_ws = 61 * MIB if mode == "unknown-memory" else 20 * MIB
        return mode != "older-os"

    driver = SimpleNamespace(
        host_id="other" if mode == "unknown-host" else "fixture",
        _open=lambda pid: Handle(),
        kernel=SimpleNamespace(K32GetProcessMemoryInfo=query),
    )
    monkeypatch.setattr(windows_resources, "ProcessDriver", lambda: driver)
    monkeypatch.setattr(
        "eplan_mcp.process_generations.original_generation_present", lambda *args: mode != "reused"
    )
    monkeypatch.setitem(
        sys.modules,
        "win32process",
        SimpleNamespace(GetProcessMemoryInfo=lambda handle: {"PagefileUsage": 60 * MIB}),
    )
    if mode in {"unknown-memory", "changed-image", "unknown-host"}:
        with pytest.raises(ResourceBusy):
            observe_original_memory(original)
    elif mode == "reused":
        assert observe_original_memory(original) is None
        assert "read-original-memory" not in calls
    else:
        result = observe_original_memory(original)
        assert result["private_commit"] == 60 * MIB
        assert result["private_resident"] == (0 if mode == "older-os" else 20 * MIB)
    if mode not in {"unknown-host", "reused"}:
        assert calls[-1] == "close-original-query-handle"


def test_nineteen_admitted_owners_preserve_unused_budget_and_work_limit(tmp_path):
    admit_records(tmp_path, 19)
    unused = (19 * (128 - 60) + 640) * MIB
    result = require_headroom(
        tmp_path,
        lambda: HEADROOM_RESERVE + unused,
        observe=lambda identity, **kwargs: measured(),
        work_owner=owner(100),
    )
    assert result["metadata_admitted"] == 19 and result["work_admitted"] == 1
    assert result["uncommitted_bytes"] == result["nonresident_allowance_bytes"] == unused
    assert result["reserve_bytes"] == HEADROOM_RESERVE
    with pytest.raises(ResourceBusy):
        require_headroom(
            tmp_path,
            lambda: 8 * 1024**3,
            observe=lambda identity, **kwargs: measured(),
            metadata_owner=owner(119),
            metadata_slot=19,
        )
