import json
import threading
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from eplan_mcp.admission import METADATA_PROCESS_BYTES, OWNER_TREE_BYTES, OWNER_TREE_PROCESSES
from eplan_mcp.coordination import Coordinator, ResourceBusy
from eplan_mcp.owner_budget import MARGIN, NativeOwnerBackend, OriginalWorkerNotDrained, OwnerBudget
from eplan_mcp.work_capacity import HEADROOM_RESERVE, WorkLane


class Backend:
    root_identity = {"pid": 100, "created": "123", "executable": "pythonw.exe", "host_id": "fixture"}

    def __init__(self):
        self.members = [self.root_identity]
        self.commit = 32 * 1024**2
        self.active = 0
        self.unknown = False
        self.limits = None
        self.reject_readback = False
        self.events = []

    def sample(self):
        self.events.append("sample")
        return {
            "members": list(self.members),
            "private_commit": self.commit,
            "active_trees": self.active,
            "cleanup_unknown": self.unknown,
        }

    def set_limits(self, actors, memory):
        self.events.append(("set", actors, memory))
        self.limits = actors, memory

    def require_limits(self, actors, memory):
        self.events.append(("read", actors, memory))
        if self.reject_readback or self.limits != (actors, memory):
            raise ValueError("fixture exact job readback failure")

    def finish_workers(self):
        self.events.append("workers-signalled-original-handles")
        return [
            {
                "identity": {"pid": 101, "created": "124"},
                "terminal": [{"timeout_ms": 0, "raw": 0}],
                "exit_code": 0,
            }
        ]


def lane(tmp_path):
    backend = Backend()
    budget = OwnerBudget(backend)
    budget.demote()
    coordinator = Coordinator(tmp_path, timeout=0)
    folder = tmp_path / "frontdoor-leases"
    folder.mkdir()
    (folder / "fixture.json").write_text(
        json.dumps(
            {
                "capacity_contract": 2,
                "slot": 0,
                "state": "held",
                "owner": backend.root_identity,
            }
        )
    )
    return WorkLane(
        tmp_path,
        coordinator,
        budget,
        memory=lambda: 8 * 1024**3,
        observe=lambda identity: {"private_commit": backend.commit, "private_resident": backend.commit},
    ), backend


def test_original_root_alive_demotes_before_returning_new_reservation(tmp_path):
    work, backend = lane(tmp_path)
    # Four occupied classic lifetime locks cannot block the separate work body.
    with ExitStack() as stack:
        for _ in range(4):
            stack.enter_context(work.coordinator.instance())

        def effect():
            assert backend.limits == (OWNER_TREE_PROCESSES, OWNER_TREE_BYTES)
            assert json.loads(work.path.read_bytes())["state"] == "running"
            with pytest.raises(ResourceBusy, match="Analysis capacity"):
                with work.coordinator.analysis(1):
                    pass
            return "domain-result"

        assert work.run("synthetic", effect) == "domain-result"
    assert backend.members == [backend.root_identity]  # Root remains alive, job is not empty.
    assert backend.limits == (1, METADATA_PROCESS_BYTES)
    assert work.retained is None
    record = json.loads(work.path.read_bytes())
    assert record["state"] == "drained-demoted"
    assert record["demotion"]["original_worker_exits"][0]["exit_code"] == 0
    with work.coordinator.analysis(1):
        pass
    assert work.run("next", lambda: "next-result") == "next-result"


@pytest.mark.parametrize("failure", ["worker", "empty", "memory", "unknown", "readback", "active"])
def test_failed_drain_or_demotion_retains_real_lock_and_durable_barrier(tmp_path, failure):
    work, backend = lane(tmp_path)

    def effect():
        if failure == "worker":
            backend.members.append({"pid": 101})
        elif failure == "empty":
            backend.members.clear()
        elif failure == "memory":
            backend.commit = METADATA_PROCESS_BYTES - MARGIN + 1
        elif failure == "unknown":
            backend.unknown = True
        elif failure == "readback":
            backend.reject_readback = True
        else:
            backend.active = 1

    with pytest.raises(ResourceBusy, match="reservation retained"):
        work.run("effect", effect)
    assert work.retained is not None
    assert json.loads(work.path.read_bytes())["state"] == "retained-undemoted"
    with pytest.raises(ResourceBusy, match="Analysis capacity"):
        with work.coordinator.analysis(1):
            pass
    with pytest.raises(ResourceBusy, match="Prior work reservation"):
        work.run("forbidden-retry", lambda: pytest.fail("retried"))
    other = WorkLane(tmp_path, Coordinator(tmp_path), OwnerBudget(Backend()), memory=lambda: 8 * 1024**3)
    with pytest.raises(ResourceBusy, match="unresolved"):
        other.run("other-generation", lambda: pytest.fail("barrier bypass"))
    # Explicit fixture teardown only; production keeps this reservation until owner EOF.
    work.retained.__exit__(None, None, None)


def test_insufficient_headroom_refuses_before_effect_or_work_reservation(tmp_path):
    work, backend = lane(tmp_path)
    before = list(backend.events)
    work.memory = lambda: HEADROOM_RESERVE
    with pytest.raises(ResourceBusy, match="headroom"):
        work.run("no-effect", lambda: pytest.fail("dispatched"))
    assert work.retained is None and not work.path.exists()
    assert backend.events == before
    with work.coordinator.analysis(1):
        pass


def test_operation_failure_can_release_only_after_verified_demotion(tmp_path):
    work, backend = lane(tmp_path)
    with pytest.raises(LookupError, match="domain failure"):
        work.run("failed", lambda: (_ for _ in ()).throw(LookupError("domain failure")))
    assert work.retained is None and backend.limits == (1, METADATA_PROCESS_BYTES)
    assert json.loads(work.path.read_bytes())["state"] == "drained-demoted"


def test_monitor_start_failure_restores_context_and_releases_verified_capacity(tmp_path, monkeypatch):
    from eplan_mcp.owned_processes import cancel_requested

    work, backend = lane(tmp_path)
    parent = threading.Event()
    token = cancel_requested.set(parent)
    original_start = threading.Thread.start
    effects = []

    def fail_monitor_start(thread):
        if thread.name == "eplan-work-budget":
            raise RuntimeError("fixture monitor start failure")
        return original_start(thread)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(threading.Thread, "start", fail_monitor_start)
            with pytest.raises(RuntimeError, match="fixture monitor start failure"):
                work.run("failed-monitor-start", lambda: effects.append("unexpected"))
        assert effects == []
        assert cancel_requested.get() is parent
        assert work.retained is None
        assert backend.limits == (1, METADATA_PROCESS_BYTES)
        assert json.loads(work.path.read_bytes())["state"] == "drained-demoted"
        with work.coordinator.analysis(1):
            pass
        assert work.run("next", lambda: "next-useful-result") == "next-useful-result"
    finally:
        cancel_requested.reset(token)
        # Only this fixture's private OS lock, including when testing old code.
        if work.retained is not None:
            work.retained.__exit__(None, None, None)


def test_monitor_unknown_cancels_but_keeps_work_reservation(tmp_path):
    from eplan_mcp.owned_processes import cancel_requested

    work, _ = lane(tmp_path)
    work.budget.observe_work = lambda: (_ for _ in ()).throw(ValueError("unknown generation"))

    def effect():
        assert cancel_requested.get().wait(2)

    with pytest.raises(ResourceBusy, match="reservation retained"):
        work.run("unknown", effect)
    assert work.retained is not None
    assert json.loads(work.path.read_bytes())["monitor_failures"]
    work.retained.__exit__(None, None, None)


def test_parent_cancellation_reaches_existing_owned_child_context(tmp_path):
    from eplan_mcp.owned_processes import cancel_requested

    work, _ = lane(tmp_path)
    parent = threading.Event()
    token = cancel_requested.set(parent)
    try:

        def effect():
            parent.set()
            assert cancel_requested.get().wait(2)

        work.run("cancelled", effect)
        assert cancel_requested.get() is parent
    finally:
        cancel_requested.reset(token)
    assert work.retained is None


def test_missing_persistence_never_returns_reserved_capacity(tmp_path, monkeypatch):
    import eplan_mcp.work_capacity as module

    work, backend = lane(tmp_path)

    def fail(*args):
        raise OSError("disk failure")

    monkeypatch.setattr(module, "atomic_json", fail)
    with pytest.raises(OSError, match="disk failure"):
        work.run("no-effect", lambda: pytest.fail("dispatched"))
    assert work.retained is not None
    assert backend.limits == (1, METADATA_PROCESS_BYTES)
    work.retained.__exit__(None, None, None)


def native_fixture():
    """Pure fake original handles/job; no Win32 process or job creation."""

    class Handle:
        def __init__(self, pid, created):
            self.handle = pid
            self.identity = {
                "pid": pid,
                "created": str(created),
                "executable": "pythonw.exe",
                "host_id": "fixture",
            }
            self.closed = False

        def alive(self):
            return not self.closed

        def close(self):
            self.closed = True

    root, parent, child = Handle(100, 1), Handle(101, 2), Handle(102, 3)
    opened = {h.handle: h for h in (root, parent, child)}
    events = []
    total = [3]

    def query(job, kind, output, size, returned):
        assert job == 5 and kind == 3
        events.append("query-original-job")
        ids = output._obj
        ids.assigned = ids.count = 3
        ids.pids[:3] = [102, 100, 101]  # Child before parent must not invent an ancestry failure.
        return True

    def inside(handle, job, output):
        assert job == 5
        output._obj.value = True
        return True

    def ancestry(handle, kind, output, size, returned):
        output._obj.parent = {100: 99, 101: 100, 102: 101}[handle]
        return 0

    backend = NativeOwnerBackend.__new__(NativeOwnerBackend)
    backend.job, backend.current_job = 5, lambda: 5
    backend.root, backend.root_identity = root, root.identity
    backend.handles = {100: (root, root.identity)}
    backend.pins, backend.edges, backend.retired = {100: 100}, set(), 0
    backend.api = SimpleNamespace(GetHandleInformation=lambda job: events.append(("validate", job)))
    backend.driver = SimpleNamespace(
        _open=lambda pid: opened[pid],
        kernel=SimpleNamespace(IsProcessInJob=inside, QueryInformationJobObject=query),
    )
    backend.jobs = SimpleNamespace(
        JobObjectBasicAccountingInformation=1,
        QueryInformationJobObject=lambda *args: {"TotalProcesses": total[0]},
    )
    backend.processes = SimpleNamespace(GetProcessMemoryInfo=lambda handle: {"PagefileUsage": 32 * 1024**2})
    backend.nt = ancestry
    backend.ownership = lambda: {"active_trees": 0, "cleanup_unknown": False}
    return backend, opened, events, total


def test_native_accounting_opens_original_generations_before_unordered_ancestry_check():
    backend, _, _, _ = native_fixture()
    sample = backend.sample()
    assert {row["pid"] for row in sample["members"]} == {100, 101, 102}
    assert len(backend.edges) == 2


def test_native_accounting_gap_and_closed_job_are_never_treated_as_idle():
    backend, _, events, total = native_fixture()
    total[0] = 4
    with pytest.raises(ValueError, match="generation gap"):
        backend.sample()
    backend.current_job = lambda: None
    before = len(events)
    with pytest.raises(ValueError, match="pin changed/closed"):
        backend.sample()
    assert len(events) == before  # Never query NULL or a replacement job.


@pytest.mark.parametrize(
    "waits,passes", [([0], True), ([258, 0], True), ([258, 258], False), ([0xFFFFFFFF], False)]
)
def test_original_worker_terminal_waits_and_exit_code_precede_handle_close(waits, passes, monkeypatch):
    monkeypatch.setattr("eplan_mcp.owner_budget.time.monotonic", lambda: 0.0)
    backend, opened, events, _ = native_fixture()
    worker = opened[101]
    backend.handles[101], backend.pins[101] = (worker, worker.identity), worker.handle
    results = iter(waits)

    def wait(handle, timeout):
        assert not worker.closed
        events.append(("wait", timeout))
        observed = next(results)
        # A worker can leave the job's member list before its original handle
        # signals. This control would still time out under the former 25 ms wait.
        if timeout and observed == 0 and timeout < 90:
            return 258
        return observed

    def exit_code(handle):
        assert not worker.closed
        events.append("exit-code-before-close")
        return 7

    backend.driver.kernel.WaitForSingleObject = wait
    backend.processes.GetExitCodeProcess = exit_code
    if passes:
        receipt = backend.finish_workers()
        assert receipt[0]["exit_code"] == 7 and worker.closed
        assert backend.retired == 1 and backend.root.alive()
        assert events[-1] == "exit-code-before-close"
    else:
        with pytest.raises(ValueError):
            backend.finish_workers()
        assert not worker.closed and backend.retired == 0
    assert ("wait", 0) in events
    assert (("wait", 500) in events) == (len(waits) > 1)


def test_worker_signalling_uses_one_shared_deadline_and_keeps_original_handles(monkeypatch):
    backend, opened, _, _ = native_fixture()
    for pid in (101, 102):
        backend.handles[pid] = (opened[pid], opened[pid].identity)
        backend.pins[pid] = opened[pid].handle
    clock = [0.0]
    waits = []

    def wait(handle, timeout):
        waits.append((handle, timeout))
        if handle == 101 and timeout:
            clock[0] = 0.5  # Terminal at the shared grace boundary.
            return 0
        return 258

    monkeypatch.setattr("eplan_mcp.owner_budget.time.monotonic", lambda: clock[0])
    backend.driver.kernel.WaitForSingleObject = wait
    backend.processes.GetExitCodeProcess = lambda handle: 0
    with pytest.raises(OriginalWorkerNotDrained) as failed:
        backend.finish_workers()
    assert waits == [(101, 0), (101, 500), (102, 0)]
    assert [row["identity"]["pid"] for row in failed.value.observations] == [101, 102]
    assert backend.retired == 0 and not any(opened[pid].closed for pid in (101, 102))
