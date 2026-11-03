import json
from types import SimpleNamespace

import pytest

from eplan_mcp.work_recovery import RELEASED, recover_xml_reader


def fixture(tmp_path, monkeypatch):
    def identity(pid):
        return {"host_id": "a" * 64, "pid": pid, "created": str(pid), "executable": "c:\\fixture\\python.exe"}

    owner, child, member = [identity(pid) for pid in (100, 101, 102)]

    def model(value):
        return SimpleNamespace(model_dump=lambda **kwargs: value)

    row = {
        "capacity_contract": 2,
        "state": "running",
        "generation": "a" * 32,
        "operation": "eplan_read_xml",
        "owner": owner,
        "members": [owner],
    }
    path = tmp_path / "new-work-capacity.json"
    path.write_text(json.dumps(row, indent=3))
    raw = path.read_bytes()
    evidence = tmp_path / "owned-resources"
    evidence.mkdir()
    proof = {
        "owner_identity": owner,
        "owner_id": "b" * 32,
        "owner_job_contract": 1,
        "owner_job": "Local\\EPlanMCP-owner-" + "b" * 32,
        "state": "running",
        "process_identity": child,
        "framework_resource_id": "c" * 32,
    }
    proof_path = evidence / "worker.json"
    proof_path.write_text(json.dumps(proof))
    claim = SimpleNamespace(
        app_id="eplan",
        kind="offline-worker",
        ownership="private",
        cleanup_mode="terminate",
        recovery_barrier=None,
        owner=model(owner),
        process=model(child),
        members=[model(member)],
        resource_id="c" * 32,
        revision="r1",
    )
    ledger = SimpleNamespace(driver=SimpleNamespace(host_id="a" * 64), get=lambda rid: claim)
    monkeypatch.setattr("eplan_mcp.process_generations.original_generation_present", lambda *args: False)
    return path, raw, row, proof_path, proof, claim, ledger


def test_departed_readonly_owner_releases_resource_but_keeps_exact_unknown_result(tmp_path, monkeypatch):
    path, raw, _, _, _, _, ledger = fixture(tmp_path, monkeypatch)
    assert recover_xml_reader(path, ledger=ledger, job_absent=lambda name: True)
    recovered = json.loads(path.read_bytes())
    assert recovered["state"] == RELEASED
    assert recovered["operation_outcome"] == "unknown; no success or replay asserted"
    from pathlib import Path

    assert Path(recovered["resource_release"]["archive"]).read_bytes() == raw
    assert len(recovered["resource_release"]["departed_identities"]) == 3


def test_metadata_headroom_recovers_departed_reader_before_requiring_live_work_owner(tmp_path, monkeypatch):
    from eplan_mcp.work_capacity import require_headroom

    path, _, _, _, _, _, ledger = fixture(tmp_path, monkeypatch)
    original = recover_xml_reader
    monkeypatch.setattr(
        "eplan_mcp.work_recovery.recover_xml_reader",
        lambda p: original(p, ledger=ledger, job_absent=lambda name: True),
    )
    new_owner = {"host_id": "a" * 64, "pid": 200, "created": "200", "executable": "c:\\fixture\\python.exe"}
    result = require_headroom(
        tmp_path,
        lambda: 8 * 1024**3,
        observe=lambda identity: {"private_commit": 0, "private_resident": 0},
        metadata_owner=new_owner,
        metadata_slot=0,
    )
    assert result["metadata_admitted"] == 1 and result["work_admitted"] == 0
    assert json.loads(path.read_bytes())["state"] == RELEASED


@pytest.mark.parametrize("mode", ["live-member", "owner-live", "job-present", "barrier", "native", "unknown"])
def test_live_private_members_native_and_unknown_barriers_are_preserved(tmp_path, monkeypatch, mode):
    path, raw, row, _, _, claim, ledger = fixture(tmp_path, monkeypatch)
    if mode in {"live-member", "owner-live"}:
        live_pid = 102 if mode == "live-member" else 100
        monkeypatch.setattr(
            "eplan_mcp.process_generations.original_generation_present",
            lambda identity, host: identity["pid"] == live_pid,
        )
    elif mode == "barrier":
        claim.recovery_barrier = "unknown native outcome"
    elif mode == "native":
        row["operation"] = "eplan_import_reports"
        path.write_text(json.dumps(row))
        raw = path.read_bytes()
    elif mode == "unknown":

        def unknown(*args):
            raise ValueError("Unknown original generation")

        monkeypatch.setattr("eplan_mcp.process_generations.original_generation_present", unknown)
        with pytest.raises(ValueError):
            recover_xml_reader(path, ledger=ledger, job_absent=lambda name: True)
        assert path.read_bytes() == raw
        return
    assert not recover_xml_reader(path, ledger=ledger, job_absent=lambda name: mode != "job-present")
    assert path.read_bytes() == raw
    assert not (tmp_path / "work-history").exists()
