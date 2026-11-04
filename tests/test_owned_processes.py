"""Pure OS stubs: never starts a process, job, server, plugin or native application."""

import json
import os
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from eplan_mcp import owned_processes as owned
from eplan_mcp.operation_progress import OperationCancelled


def test_slow_cleanup_receipt_leaves_app_observation_available(monkeypatch):
    entered, release, observed = threading.Event(), threading.Event(), threading.Event()
    record = {"resource_id": "owned", "framework_resource_id": "claim", "state": "closed"}
    active = {"owned": (record, None)}
    saved, errors = [], []

    def completed(resource_id):
        assert resource_id == "claim"
        entered.set()
        assert release.wait(2)

    monkeypatch.setattr(owned, "_active", active)
    monkeypatch.setattr(owned, "_recent", [])
    monkeypatch.setattr(owned, "_claims", SimpleNamespace(completed=completed))
    monkeypatch.setattr(owned, "_persist", lambda value: saved.append(dict(value)))

    def publish():
        try:
            owned._publish_cleanup(record)
        except BaseException as error:
            errors.append(error)

    def inspect():
        with owned._guard:
            assert active["owned"][1] is None  # Closed job can no longer be terminated through a callback.
            observed.set()

    publisher = threading.Thread(target=publish)
    observer = threading.Thread(target=inspect)
    publisher.start()
    try:
        assert entered.wait(1)
        observer.start()
        assert observed.wait(1), "Ledger publication held the app observation lock"
        assert active  # Logical cleanup stays pending until publication returns.
    finally:
        release.set()
        publisher.join(2)
        if observer.ident is not None:
            observer.join(2)
    assert not publisher.is_alive() and not observer.is_alive()
    assert not errors and not active and saved[-1]["state"] == "closed"


def test_failed_cleanup_publication_stays_unknown_and_stops_new_launches(monkeypatch):
    record = {"resource_id": "owned", "framework_resource_id": "claim", "state": "closed"}
    saved = []

    def failed(resource_id):
        raise OSError("Uncertain shared receipt publication")

    monkeypatch.setattr(owned, "_active", {"owned": (record, None)})
    monkeypatch.setattr(owned, "_recent", [])
    monkeypatch.setattr(owned, "_closing", False)
    monkeypatch.setattr(owned, "_claims", SimpleNamespace(completed=failed))
    monkeypatch.setattr(owned, "_persist", lambda value: saved.append(dict(value)))
    with pytest.raises(ValueError, match="cleanup is unverified"):
        owned._publish_cleanup(record)
    assert owned._closing and saved[-1]["state"] == "cleanup_unverified"
    assert not owned._active  # Kernel drain already happened; unknown publication is retained separately.


def test_owner_close_publishes_after_releasing_app_lock(monkeypatch):
    observed = threading.Event()

    def close():
        def inspect():
            with owned._guard:
                observed.set()

        observer = threading.Thread(target=inspect)
        observer.start()
        try:
            assert observed.wait(1), "Owner-close ledger I/O held the app lock"
        finally:
            observer.join(2)

    monkeypatch.setattr(owned, "_active", {})
    monkeypatch.setattr(owned, "_closing", False)
    monkeypatch.setattr(owned, "_claims", SimpleNamespace(close=close))
    owned.close_owned()
    assert owned._closing and observed.is_set()


@pytest.fixture
def fake_windows(tmp_path, monkeypatch):
    events = []
    values = SimpleNamespace(code=0, waits=[], fail_assign=False, fail_create=False, fail_stop=False)
    handles = []

    class Handle:
        def __init__(self, kind, fd=None):
            self.kind, self.fd = kind, fd
            self.value = 3000 + len(handles)
            handles.append(self)

        def __int__(self):
            return self.value

        def Close(self):
            events.append(("close", self.kind, self.value))

        def Detach(self):
            return self.value

    def job_info(handle, kind):
        return {"BasicLimitInformation": {}} if kind == 1 else {"ActiveProcesses": 0}

    def assign(job, process):
        events.append(("assign", job.value, process))
        if values.fail_assign and process != -1:
            raise OSError("synthetic assignment refusal")

    def create_job(security, name):
        assert name in ("", owned._job_name, "Local\\EPlanMCP-metadata-" + owned._owner)
        return Handle("job")

    def terminate(job, code):
        events.append(("stop_tree", job.value))
        if values.fail_stop:
            raise OSError("synthetic termination failure")

    def create(*args):
        events.append(("create", args[5], args[6]))
        if values.fail_create:
            raise OSError("synthetic startup failure")
        for handle in handles:
            if handle.kind == "stdio" and handle.value == args[8].hStdOutput:
                os.write(handle.fd, b"synthetic output")
        return 101, 102, 777, 888

    def wait(process, timeout):
        return values.waits.pop(0) if values.waits else 0

    fake_job = SimpleNamespace(
        CreateJobObject=create_job,
        QueryInformationJobObject=job_info,
        SetInformationJobObject=lambda handle, kind, limits: events.append(("limits", handle.value, limits)),
        AssignProcessToJobObject=assign,
        TerminateJobObject=terminate,
        JobObjectExtendedLimitInformation=1,
        JobObjectBasicAccountingInformation=2,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE=0x2000,
        JOB_OBJECT_LIMIT_ACTIVE_PROCESS=8,
        JOB_OBJECT_LIMIT_JOB_MEMORY=0x200,
        JOB_OBJECT_LIMIT_PROCESS_MEMORY=0x100,
        JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK=0x1000,
    )
    modules = {
        "_winapi": SimpleNamespace(
            CreateProcess=create,
            CloseHandle=lambda h: events.append(("close_process_handle", h)),
            TerminateProcess=lambda h, code: events.append(("stop_process_handle", h)),
        ),
        "msvcrt": SimpleNamespace(get_osfhandle=lambda fd: fd),
        "win32api": SimpleNamespace(
            GetCurrentProcess=lambda: -1, DuplicateHandle=lambda owner, fd, *args: Handle("stdio", fd)
        ),
        "win32con": SimpleNamespace(DUPLICATE_SAME_ACCESS=2, CREATE_SUSPENDED=4),
        "win32event": SimpleNamespace(WaitForSingleObject=wait, WAIT_TIMEOUT=258),
        "win32job": fake_job,
        "win32process": SimpleNamespace(
            GetProcessTimes=lambda h: {"CreationTime": f"creation-{h}"},
            ResumeThread=lambda h: events.append(("resume", h)),
            GetExitCodeProcess=lambda h: values.code,
        ),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    claims = SimpleNamespace(
        owner=SimpleNamespace(identity=SimpleNamespace(model_dump=lambda **kw: {"pid": os.getpid()})),
        begin=lambda label: "f" * 32,
        bind=lambda *args: events.append(("ledger_bind",)),
        barrier=lambda *args: events.append(("ledger_barrier",)),
        completed=lambda *args: events.append(("ledger_reconciled",)),
        close=lambda: events.append(("ledger_owner_closed",)),
        snapshot=lambda: {"initialized": True, "unresolved_claims": 0},
    )
    for name, value in {
        "_active": {},
        "_recent": [],
        "_closing": False,
        "_owner_job": None,
        "_metadata_job": None,
        "_owner_limits": (64, None),
        "_evidence": None,
        "_exclusive_owner": True,
        "_claims": claims,
    }.items():
        monkeypatch.setattr(owned, name, value)
    owned.bind_evidence(tmp_path)
    return values, events, handles, tmp_path / "owned-resources"


def test_metadata_limit_does_not_allow_escape_from_outer_owner(fake_windows):
    _, events, handles, _ = fake_windows
    owned.contain_frontdoor()
    limits = [e[2] for e in events if e[0] == "limits"]
    assert len(limits) == 2
    outer, metadata = limits
    assert outer["BasicLimitInformation"]["ActiveProcessLimit"] == 12
    assert outer["JobMemoryLimit"] == 768 * 1024 * 1024
    assert not outer["BasicLimitInformation"]["LimitFlags"] & 0x1800
    assert metadata["BasicLimitInformation"]["ActiveProcessLimit"] == 1
    assert metadata["ProcessMemoryLimit"] == 128 * 1024 * 1024
    assert metadata["BasicLimitInformation"]["LimitFlags"] & 0x1000
    assert len([e for e in events if e[0] == "assign"]) == 2
    assert not any(e[0] == "close" for e in events)
    assert owned._owner_job == handles[0].value and owned._metadata_job == handles[1].value


def test_containment_precedes_creation_and_resume_with_persistent_identity(fake_windows):
    _, events, handles, folder = fake_windows
    result = owned.run(["parser.exe", "literal argument"], timeout=1, encoding="utf-8")
    assert result.stdout == "synthetic output"
    names = [event[0] for event in events]
    assert names.index("assign") < names.index("create") < names.index("resume") < names.index("stop_tree")
    assert names.index("create") < names.index("ledger_bind") < names.index("resume")
    record = json.loads(next(folder.glob("*.json")).read_bytes())
    assert record["state"] == "closed" and record["creation_time"] == "creation-101"
    assert record["owner_creation_time"] == "creation--1"
    assert record["exclusive"] and record["pid"] == 777
    assert owned.snapshot()["active_trees"] == 0
    jobs = [h for h in handles if h.kind == "job"]
    assert ("close", "job", jobs[0].value) not in events  # Owner job lives until OS process exit.
    assert ("close", "job", jobs[1].value) in events
    assert all(event[1] != 777 for event in events if event[0] == "stop_process_handle")


@pytest.mark.parametrize("failure", ["fail_assign", "fail_create"])
def test_startup_failure_never_resumes_child_and_closes_handles(fake_windows, failure):
    values, events, _, folder = fake_windows
    setattr(values, failure, True)
    with pytest.raises(OSError, match="synthetic"):
        owned.run(["parser.exe"], timeout=1)
    assert not any(e[0] == "resume" for e in events)
    assert owned.snapshot()["active_trees"] == 0
    assert json.loads(next(folder.glob("*.json")).read_bytes())["state"] == "interrupted_or_failed"


def test_cancellation_before_launch_and_after_resume(fake_windows):
    values, events, _, folder = fake_windows
    cancellation = threading.Event()
    token = owned.cancel_requested.set(cancellation)
    try:
        cancellation.set()
        with pytest.raises(OperationCancelled):
            owned.run(["parser.exe"], timeout=1)
        assert not any(e[0] == "create" for e in events)
        cancellation.clear()
        values.waits = [258]
        # Emulate caller cancellation arriving after the exclusively owned child is resumed.
        sys.modules["win32process"].ResumeThread = lambda h: cancellation.set()
        with pytest.raises(OperationCancelled):
            owned.run(["parser.exe"], timeout=1)
        assert any(e[0] == "stop_tree" for e in events)
        assert owned.snapshot()["active_trees"] == 0
        assert len(list(folder.glob("*.json"))) == 2
    finally:
        owned.cancel_requested.reset(token)


def test_timeout_and_cleanup_failure_are_not_success(fake_windows, monkeypatch):
    values, events, _, folder = fake_windows
    values.waits = [258]
    ticks = iter([0, 10])
    monkeypatch.setattr(owned.time, "monotonic", lambda: next(ticks, 10))
    with pytest.raises(subprocess.TimeoutExpired):
        owned.run(["parser.exe"], timeout=1)
    assert any(e[0] == "stop_tree" for e in events)


def test_failed_cleanup_retains_unverified_record(fake_windows):
    values, _, _, folder = fake_windows
    values.fail_stop = True
    with pytest.raises(ValueError, match="cleanup is unverified"):
        owned.run(["parser.exe"], timeout=1)
    assert json.loads(next(folder.glob("*.json")).read_bytes())["state"] == "cleanup_unverified"
    assert owned._closing
    with pytest.raises(ValueError, match="owner is closing"):
        owned.run(["parser.exe"], timeout=1)


def test_evidence_failure_before_launch_never_creates_process(fake_windows, monkeypatch):
    _, events, _, _ = fake_windows

    def fail(record):
        raise OSError("synthetic private evidence unavailable")

    monkeypatch.setattr(owned, "_persist", fail)
    with pytest.raises(OSError, match="evidence unavailable"):
        owned.run(["parser.exe"], timeout=1)
    assert not events
    assert owned.snapshot()["active_trees"] == 0


def test_pre_resume_evidence_failure_cleans_suspended_child(fake_windows, monkeypatch):
    _, events, _, folder = fake_windows
    persist = owned._persist

    def fail(record):
        if record["state"] == "contained_suspended":
            raise OSError("synthetic identity persistence failure")
        persist(record)

    monkeypatch.setattr(owned, "_persist", fail)
    with pytest.raises(OSError, match="identity persistence"):
        owned.run(["parser.exe"], timeout=1)
    assert not any(e[0] == "resume" for e in events)
    assert any(e[0] == "stop_tree" for e in events)
    assert json.loads(next(folder.glob("*.json")).read_bytes())["state"] == "interrupted_or_failed"


def test_close_capacity_and_borrowed_host_refuse_without_creation(fake_windows, monkeypatch):
    _, events, _, _ = fake_windows
    monkeypatch.setattr(owned, "_exclusive_owner", False)
    with pytest.raises(ValueError, match="exclusive process"):
        owned.run(["parser.exe"], timeout=1)
    monkeypatch.setattr(owned, "_exclusive_owner", True)
    monkeypatch.setattr(owned, "_active", {str(i): ({}, lambda: None) for i in range(16)})
    with pytest.raises(ValueError, match="capacity"):
        owned.run(["parser.exe"], timeout=1)
    assert not any(e[0] == "create" for e in events)


def test_owner_close_attempts_every_owned_tree_despite_one_failure(fake_windows):
    _, events, _, _ = fake_windows

    def fail():
        raise OSError("synthetic first resource refusal")

    for key, stop in [("first", fail), ("second", lambda: events.append(("second_stopped",)))]:
        owned._active[key] = ({"resource_id": key, "state": "running"}, stop)
    with pytest.raises(RuntimeError, match="cleanup/persistence"):
        owned.close_owned()
    assert ("second_stopped",) in events
    assert owned._closing


@pytest.mark.parametrize("failure", ["wait", "terminate", "duplicate_close"])
def test_cleanup_failure_does_not_skip_independent_owned_cleanup(fake_windows, monkeypatch, failure):
    import pywintypes

    values, events, handles, folder = fake_windows
    # A suspended child whose assignment failed is still ours by creation handle.
    # All OS objects here are fixture stubs; no native process/job is created.
    monkeypatch.setattr(owned, "_contain_owner", lambda *args: None)
    values.fail_assign = True
    event_api = sys.modules["win32event"]
    monkeypatch.setattr(event_api, "WAIT_OBJECT_0", 0, raising=False)
    original_wait = event_api.WaitForSingleObject

    if failure == "wait":

        def fail_wait(process, timeout):
            if timeout == 0:
                raise OSError("fixture initial wait failure")
            return original_wait(process, timeout)

        monkeypatch.setattr(event_api, "WaitForSingleObject", fail_wait)
    elif failure == "terminate":
        monkeypatch.setattr(
            event_api, "WaitForSingleObject", lambda process, timeout: 258 if timeout == 0 else 0
        )

        def fail_terminate(process, code):
            events.append(("stop_process_handle", process))
            raise OSError("fixture process termination failure")

        monkeypatch.setattr(sys.modules["_winapi"], "TerminateProcess", fail_terminate)
    else:
        # PyHANDLE.Close raises pywintypes.error, which is not an OSError.
        original_duplicate = sys.modules["win32api"].DuplicateHandle
        first = True

        def duplicate(*args):
            nonlocal first
            handle = original_duplicate(*args)
            if first:
                first = False

                def fail_close():
                    events.append(("failed_duplicate_close", int(handle)))
                    raise pywintypes.error(6, "CloseHandle", "fixture duplicate close failure")

                handle.Close = fail_close
            return handle

        monkeypatch.setattr(sys.modules["win32api"], "DuplicateHandle", duplicate)

    with pytest.raises(ValueError, match="cleanup is unverified") as caught:
        owned.run(["parser.exe"], timeout=1)
    if failure in {"wait", "terminate"}:
        assert any(e[0] == "stop_process_handle" for e in events)
    assert any(e[0] == "stop_tree" for e in events)
    assert {e[1] for e in events if e[0] == "close_process_handle"} == {101, 102}
    closed = {e[2] for e in events if e[0] == "close"}
    expected = {int(h) for h in handles}
    failed = {e[1] for e in events if e[0] == "failed_duplicate_close"}
    assert closed == expected - failed
    assert ("ledger_barrier",) in events and ("ledger_reconciled",) not in events
    assert not owned._active and owned._closing
    record = json.loads(next(folder.glob("*.json")).read_bytes())
    assert record["state"] == "cleanup_unverified" and record["cleanup_errors"]
    assert caught.value.__cause__ is not None
    # The original assignment error remains in the cause/context graph.
    stack, seen, messages = [caught.value], set(), []
    while stack:
        error = stack.pop()
        if id(error) in seen:
            continue
        seen.add(id(error))
        messages.append(str(error))
        stack.extend(e for e in (error.__cause__, error.__context__) if e is not None)
    assert "synthetic assignment refusal" in messages
    creations = sum(e[0] == "create" for e in events)
    with pytest.raises(ValueError, match="owner is closing"):
        owned.run(["no-replay.exe"], timeout=1)
    assert sum(e[0] == "create" for e in events) == creations


def test_verified_assignment_failure_cleanup_admits_next_owned_operation(fake_windows, monkeypatch):
    values, events, _, folder = fake_windows
    monkeypatch.setattr(owned, "_contain_owner", lambda *args: None)
    monkeypatch.setattr(sys.modules["win32event"], "WAIT_OBJECT_0", 0, raising=False)
    values.fail_assign = True
    with pytest.raises(OSError, match="synthetic assignment refusal"):
        owned.run(["first-parser.exe"], timeout=1)
    assert not owned._active and not owned._closing
    assert ("ledger_reconciled",) in events and ("ledger_barrier",) not in events
    assert json.loads(next(folder.glob("*.json")).read_bytes())["state"] == "interrupted_or_failed"
    values.fail_assign = False
    monkeypatch.setattr(
        owned._claims,
        "ledger",
        SimpleNamespace(driver=SimpleNamespace(capture_handle=lambda handle, pid: {"pid": pid})),
        raising=False,
    )
    result = owned.run(["next-parser.exe"], timeout=1)
    assert result.returncode == 0 and result.stdout == b"synthetic output"
    assert not owned._active and not owned._closing
    assert sum(e[0] == "ledger_reconciled" for e in events) == 2
