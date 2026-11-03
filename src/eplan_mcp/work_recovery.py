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
    from .process_generations import original_generation_present
    from .resource_claims import owner_job_absent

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
        proof = json.loads(source.read_bytes())
        if proof.get("owner_identity") == owner:
            proofs.append((source, proof))
    if not proofs:
        return False
    identities = list(row["members"])
    observations = []
    for source, proof in proofs:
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
        identities += [claim.process.model_dump(mode="json")]
        identities += [member.model_dump(mode="json") for member in claim.members]
        observations.append(
            {
                "path": str(source),
                "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "resource_id": claim.resource_id,
                "revision": claim.revision,
                "job_absent": job,
            }
        )
    if any(original_generation_present(identity, driver.host_id) for identity in identities):
        return False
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
                "departed_identities": identities,
                "proofs": observations,
            },
        },
    )
    return True
