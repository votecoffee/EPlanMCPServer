"""Resource-only recovery for departed XML readers; never asserts a domain result."""

from __future__ import annotations

import hashlib
import json
import os
import re

from .coordination import ResourceBusy
from .json_state import atomic_json

RELEASED = "resource-released-departed-xml-reader"


def recover_xml_reader(path, *, ledger=None, job_absent=None):
    """Caller holds the work-policy mutex. Keep the unknown read outcome verbatim."""
    raw = path.read_bytes()
    row = json.loads(raw)
    if (
        row.get("capacity_contract") != 2
        or row.get("state") not in {"prepared", "running"}
        or row.get("operation") != "eplan_read_xml"
        or not re.fullmatch(r"[a-f0-9]{32}", row.get("generation", ""))
        or not isinstance(row.get("members"), list)
        or not 1 <= len(row["members"]) <= 12
    ):
        return False
    proof = _departed_proof(path, row, ledger, job_absent)
    if not proof:
        return False
    _release(path, raw, row, proof)
    return True


def _departed_proof(path, row, ledger, job_absent, *, require_closed=False):
    from .process_generations import original_generation_present
    from .resource_claims import owner_job_absent

    if ledger is None:
        from universal_tools.resources import ResourceLedger

        ledger = ResourceLedger(os.environ.get("EPLAN_MANAGEMENT_REGISTRY"), max_active_per_app=32)
    driver = ledger.driver
    owner = row["owner"]
    if original_generation_present(owner, driver.host_id):
        return False
    paths = list((path.parent / "owned-resources").glob("*.json"))
    if len(paths) > 4096:
        raise ResourceBusy("Owned recovery evidence exceeds budget")
    proofs = []
    for source in paths:
        if source.is_symlink() or getattr(source.stat(), "st_file_attributes", 0) & 0x400:
            raise ResourceBusy("Linked recovery evidence is refused")
        if source.stat().st_size > 65536:
            raise ResourceBusy("Owned recovery evidence exceeds record budget")
        proof_bytes = source.read_bytes()
        proof = json.loads(proof_bytes)
        if proof.get("owner_identity") == owner:
            proofs.append((source, proof, hashlib.sha256(proof_bytes).hexdigest()))
    if not proofs:
        return False
    identities = list(row["members"])
    observations = []
    for source, proof, proof_sha in proofs:
        owner_id = proof.get("owner_id", "")
        job = "Local\\EPlanMCP-owner-" + owner_id
        if (
            not re.fullmatch(r"[a-f0-9]{32}", owner_id)
            or proof.get("owner_job_contract") != 1
            or proof.get("owner_job") != job
            or proof.get("state") == "cleanup_unverified"
            or not (job_absent or owner_job_absent)(job)
        ):
            return False
        claim = ledger.get(proof["framework_resource_id"])
        if (
            claim.app_id != "eplan"
            or claim.kind != "offline-worker"
            or claim.ownership != "private"
            or claim.cleanup_mode != "terminate"
            or claim.recovery_barrier
            or claim.owner.model_dump(mode="json") != owner
            or claim.process is None
            or claim.process.model_dump(mode="json") != proof.get("process_identity")
        ):
            return False
        if require_closed and (
            proof.get("state") != "closed"
            or proof.get("terminal_exit_code") != 0
            or not proof.get("terminal_observations")
            or proof["terminal_observations"][-1].get("raw") != 0
            or claim.state != "released"
        ):
            return False
        identities += [claim.process.model_dump(mode="json")]
        identities += [member.model_dump(mode="json") for member in claim.members]
        observations.append(
            {
                "path": str(source),
                "sha256": proof_sha,
                "resource_id": claim.resource_id,
                "revision": claim.revision,
                "job_absent": job,
            }
        )
    if any(original_generation_present(identity, driver.host_id) for identity in [owner, *identities]):
        return False
    return {"departed_identities": identities, "proofs": observations}


def _release(path, raw, row, proof):
    # Keep the exact original bytes, not a rewritten success receipt.
    digest = hashlib.sha256(raw).hexdigest()
    history = path.parent / "work-history"
    history.mkdir(exist_ok=True)
    if history.is_symlink() or getattr(history.stat(), "st_file_attributes", 0) & 0x400:
        raise ResourceBusy("Linked work history is refused")
    archive = history / (row["generation"] + "-" + digest + ".json")
    if archive.exists():
        if archive.read_bytes() != raw:
            raise ResourceBusy("Work history conflict")
    else:
        with archive.open("xb") as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
    if path.read_bytes() != raw:
        raise ResourceBusy("Work changed during recovery")
    atomic_json(
        path,
        {
            **row,
            "state": RELEASED,
            "operation_outcome": "unknown; no success or replay asserted",
            "resource_release": {
                "original_sha256": digest,
                "archive": str(archive),
                **proof,
            },
        },
    )


def _retained_xml_plan(path, generation, sha256, ledger):
    if path.is_symlink() or getattr(path.stat(), "st_file_attributes", 0) & 0x400:
        raise ResourceBusy("Linked retained work record is refused")
    if path.stat().st_size > 65536:
        raise ResourceBusy("Retained work record exceeds review budget")
    raw = path.read_bytes()
    row = json.loads(raw)
    if (
        hashlib.sha256(raw).hexdigest() != sha256
        or row.get("generation") != generation
        or not re.fullmatch(r"[a-f0-9]{32}", generation)
        or row.get("capacity_contract") != 2
        or row.get("state") != "retained-undemoted"
        or row.get("operation") != "eplan_read_xml"
        or row.get("error") != "Original worker not drained"
        or row.get("monitor_failures") != []
        or not isinstance(row.get("members"), list)
        or not 1 <= len(row["members"]) <= 12
    ):
        raise ResourceBusy("Retained XML generation or preimage differs")
    proof = _departed_proof(path, row, ledger, None, require_closed=True)
    if not proof:
        raise ResourceBusy("Original XML owner/job/claim departure is not fully verified")
    return (
        raw,
        row,
        {
            "operation": "release-retained-departed-xml-reader",
            "generation": generation,
            "original_sha256": sha256,
            "original_state": row["state"],
            "original_error": row["error"],
            "operation_outcome": "unknown; no success or replay asserted",
            **proof,
        },
    )


def plan_retained_xml_release(path, *, generation, sha256, ledger):
    """Read-only work-state plan for one explicitly selected failed demotion."""
    from .coordination import Coordinator

    with Coordinator(path.parent).lock("new-work-capacity-policy", timeout=5):
        return _retained_xml_plan(path, generation, sha256, ledger)[2]


def apply_retained_xml_release(path, plan, *, ledger):
    """Fresh proof and compare-and-swap, under the original app-owned policy lock."""
    from .coordination import Coordinator

    with Coordinator(path.parent).lock("new-work-capacity-policy", timeout=5):
        raw, row, current = _retained_xml_plan(path, plan["generation"], plan["original_sha256"], ledger)
        if current != plan:
            raise ResourceBusy("Retained XML plan changed; prepare a fresh plan")
        _release(
            path,
            raw,
            row,
            {
                "departed_identities": current["departed_identities"],
                "proofs": current["proofs"],
            },
        )
