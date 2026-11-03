import struct
from types import SimpleNamespace

import pytest

from eplan_mcp import process_generations as pg
from eplan_mcp.coordination import ResourceBusy
from eplan_mcp.work_capacity import observe_original_memory

BASE = 0x100000
SELF, BIRTH = 100, 134000000000000000
HOST = "a" * 64
OWNER = {"host_id": HOST, "pid": 120, "created": str(BIRTH), "executable": r"c:\app\pythonw.exe"}


def snapshot(rows=None):
    rows = [(0, 0), (4, 1), (SELF, BIRTH), (120, BIRTH)] if rows is None else rows
    data = bytearray(len(rows) * 256)
    for index, (pid, created) in enumerate(rows):
        start = index * 256
        struct.pack_into("<II", data, start, 256 if index < len(rows) - 1 else 0, 0)
        struct.pack_into("<q", data, start + 32, created)
        struct.pack_into("<Q", data, start + 80, pid)
    return bytes(data)


def test_complete_snapshot_classifies_exact_filetime_without_rounding():
    data = snapshot([(0, 0), (4, 1), (SELF, BIRTH), (120, BIRTH + 1)])
    result = pg.complete_snapshot(lambda size: (0, len(data), data, BASE), SELF, BIRTH)
    assert result[120] == BIRTH + 1


def test_x64_thread_stride_and_image_region_are_validated():
    data = bytearray(snapshot())
    data.extend(bytes(88))
    struct.pack_into("<I", data, 3 * 256 + 4, 1)
    struct.pack_into("<HH", data, 3 * 256 + 56, 4, 8)
    struct.pack_into("<Q", data, 3 * 256 + 64, BASE + 4 * 256 + 80)
    assert pg.parse_snapshot(bytes(data), BASE, SELF, BIRTH)[120] == BIRTH
    struct.pack_into("<I", data, 3 * 256 + 4, 2)
    with pytest.raises(ValueError):
        pg.parse_snapshot(bytes(data), BASE, SELF, BIRTH)


def test_process_count_and_architecture_bounds(monkeypatch):
    monkeypatch.setattr(pg, "MAX_PROCESSES", 2)
    with pytest.raises(ValueError):
        pg.parse_snapshot(snapshot(), BASE, SELF, BIRTH)
    monkeypatch.setattr(pg.platform, "machine", lambda: "ARM64")
    with pytest.raises(ValueError, match="Windows x64"):
        pg.system_generations()


@pytest.mark.parametrize(
    "mode",
    [
        "truncated",
        "threads",
        "unaligned",
        "past-end",
        "duplicate",
        "no-self",
        "self-race",
        "negative-time",
        "zero-time",
        "pid-width",
        "image-pointer",
        "image-length",
        "missing-system",
        "missing-idle",
        "early-final",
    ],
)
def test_partial_malformed_or_ambiguous_snapshot_never_classifies_absence(mode):
    data = bytearray(snapshot())
    if mode == "truncated":
        data = data[:-1]
    elif mode == "threads":
        struct.pack_into("<I", data, 4, 1)
    elif mode == "unaligned":
        struct.pack_into("<I", data, 0, 257)
    elif mode == "past-end":
        struct.pack_into("<I", data, 0, 8192)
    elif mode == "duplicate":
        struct.pack_into("<Q", data, 3 * 256 + 80, SELF)
    elif mode in {"no-self", "missing-system", "missing-idle"}:
        slot = {"no-self": 2, "missing-system": 1, "missing-idle": 0}[mode]
        struct.pack_into("<Q", data, slot * 256 + 80, 999)
    elif mode == "self-race":
        struct.pack_into("<q", data, 2 * 256 + 32, BIRTH + 1)
    elif mode in {"negative-time", "zero-time"}:
        struct.pack_into("<q", data, 3 * 256 + 32, -1 if mode == "negative-time" else 0)
    elif mode == "pid-width":
        struct.pack_into("<Q", data, 3 * 256 + 80, 2**32)
    elif mode in {"image-pointer", "image-length"}:
        struct.pack_into("<HH", data, 56, 2 if mode == "image-pointer" else 3, 2)
        struct.pack_into("<Q", data, 64, BASE - 2)
    else:
        struct.pack_into("<I", data, 0, 0)
    with pytest.raises(ValueError):
        pg.parse_snapshot(bytes(data), BASE, SELF, BIRTH)


@pytest.mark.parametrize("mode", ["status", "informational", "partial", "zero-length", "huge", "retries"])
def test_native_query_failure_and_allocation_bounds(mode):
    data = snapshot()
    calls = []

    def query(size):
        calls.append(size)
        return {
            "status": (0xC0000022, len(data), data, BASE),
            "informational": (1, len(data), data, BASE),
            "partial": (0, len(data) + 1, data, BASE),
            "zero-length": (0, 0, b"", BASE),
            "huge": (pg.LENGTH_MISMATCH, pg.MAX_BYTES + 1, b"", BASE),
            "retries": (pg.LENGTH_MISMATCH, size, b"", BASE),
        }[mode]

    with pytest.raises(ValueError):
        pg.complete_snapshot(query, SELF, BIRTH)
    assert len(calls) <= pg.MAX_ATTEMPTS and max(calls) <= pg.MAX_BYTES


def test_buffer_growth_discards_partial_data_then_validates_complete_result():
    data = snapshot()
    calls = []

    def query(size):
        calls.append(size)
        return (pg.LENGTH_MISMATCH, size + 1, b"bad", BASE) if len(calls) == 1 else (0, len(data), data, BASE)

    assert pg.complete_snapshot(query, SELF, BIRTH)[SELF] == BIRTH
    assert len(calls) == 2 and calls[1] > calls[0]


@pytest.mark.parametrize("value", [None, BIRTH + 1, BIRTH])
def test_generation_proof_precedes_any_protected_process_open(monkeypatch, value):
    from universal_tools import windows_resources

    calls = []

    def denied(pid):
        calls.append(pid)
        raise PermissionError(5, "protected process")

    driver = SimpleNamespace(host_id=HOST, _open=denied)
    monkeypatch.setattr(windows_resources, "ProcessDriver", lambda: driver)
    monkeypatch.setattr(pg, "system_generations", lambda: {} if value is None else {120: value})
    if value != BIRTH:
        assert observe_original_memory(OWNER) is None
        assert not calls
    else:
        with pytest.raises(ResourceBusy, match="Unknown original metadata memory"):
            observe_original_memory(OWNER)
        assert calls == [120]


@pytest.mark.parametrize(
    "field,value",
    [
        ("host_id", "b" * 64),
        ("created", "1.0"),
        ("created", "01"),
        ("created", str(2**63)),
        ("pid", True),
        ("pid", 4),
        ("executable", "pythonw.exe"),
    ],
)
def test_invalid_or_foreign_identity_cannot_use_absence_proof(monkeypatch, field, value):
    monkeypatch.setattr(pg, "system_generations", lambda: pytest.fail("invalid identity queried"))
    with pytest.raises(ResourceBusy):
        pg.original_generation_present({**OWNER, field: value}, HOST)


def test_snapshot_unavailable_is_not_departure_and_each_observation_is_fresh(monkeypatch):
    answers = iter([{120: BIRTH + 1}, {120: BIRTH}, OSError("unavailable")])

    def query():
        value = next(answers)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(pg, "system_generations", query)
    assert pg.original_generation_present(OWNER, HOST) is False
    assert pg.original_generation_present(OWNER, HOST) is True
    with pytest.raises(ResourceBusy, match="generation"):
        pg.original_generation_present(OWNER, HOST)


@pytest.mark.parametrize("mode", ["reuse-after-snapshot", "disappeared-after-snapshot", "post-query-change"])
def test_matching_snapshot_does_not_override_retained_handle_races(monkeypatch, mode):
    from universal_tools import windows_resources

    class Handle:
        handle = 123
        reads = 0

        @property
        def identity(self):
            self.reads += 1
            return (
                {**OWNER, "created": str(BIRTH + 1)}
                if (mode == "reuse-after-snapshot" or self.reads > 1)
                else OWNER
            )

        def alive(self):
            return True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    def open_process(pid):
        if mode == "disappeared-after-snapshot":
            raise ProcessLookupError("race")
        return Handle()

    def memory(handle, output, size):
        output._obj.private = output._obj.ws = output._obj.private_ws = 1
        return True

    monkeypatch.setattr(
        windows_resources,
        "ProcessDriver",
        lambda: SimpleNamespace(
            host_id=HOST, _open=open_process, kernel=SimpleNamespace(K32GetProcessMemoryInfo=memory)
        ),
    )
    monkeypatch.setattr(pg, "system_generations", lambda: {120: BIRTH})
    with pytest.raises(ResourceBusy):
        observe_original_memory(OWNER)
