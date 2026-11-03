# Multi-chat connection readiness

Follow the shared [connection-readiness contract](https://github.com/votecoffee/CodexMCPBroker/blob/main/docs/server-development/connection-readiness.md).
The framework and optional Windows manager are separate products; this design
keeps the standalone SDK 2.3.0 server/plugin and framework 26.1103.174507 pins. It does not
select an optional shared host or TDQS feature.

## Independent budgets

The finite new-only budget is nineteen lightweight metadata leases. Four classic
positions remain separately reserved during legacy overlap; they never substitute
for new-only capacity. New discovery and
work do not acquire those four classic lifetime locks. More new connections are
refused explicitly. Each metadata lease is an OS byte-range lock with a native
host/PID/creation-time/image receipt; historical receipts never replace the lock.
The prepared launcher selects the existing engine's `pythonw.exe` for headless
redirected stdio. An unchanged-engine byte-echo/EOF fixture establishes that
helper shape only; it does not establish application startup or containment.

Idle metadata processes do not import NumPy, ezdxf or PyMuPDF, hold analysis leases,
or launch a persistent analysis process. Metadata, current generation guidance,
schemas, capabilities and durable receipt lookup remain available when analysis
is busy. Guidance snapshots are version-specific; old peers keep their guidance.
Operational state, request journals, worker locks and registry remain shared.

Analysis admission is lazy, immediate and limited to one separate work lane per
operational state. Busy returns an expected tool
error before dispatch. Each accepted call runs in a disposable owned process.
Each frontdoor dispatches one costly call at a time, within the configured upper
bound, so its nested owned tree stays within budget. Parallel chats share the
separate global analysis pool. The existing parser-worker and ODA pools are unchanged and remain shared with old
generations. Per-frontdoor request and queue limits also remain configured.
No legacy endpoint lease or uncertain request is deleted, stolen or replayed.

The serving frontdoor is the surviving owner of the analysis job. All descendants
inherit its kill-on-close job, bounded to twelve processes and 768 MiB job commit.
An inner job limits the metadata process to 128 MiB and one actor. Child creation
silently leaves only this inner job and stops at the non-breakaway outer owner
job. Analysis descendants remain in that outer full-tree job; no child escapes
containment. See Microsoft's [nested-job inheritance rules](https://learn.microsoft.com/en-us/windows/win32/procthread/nested-jobs).
Retain actual process/job membership proof when changing this topology.

An idle outer owner job is demoted to one actor and 128 MiB job commit. A work
reservation is persisted before effects and promotes that same original job to
twelve actors/768 MiB with exact readback. A monitor retains original generation
handles and checks full-job accounting. An unseen process generation, changed
handle, unknown membership or exhausted headroom cancels owned work and retains
the reservation. It never assumes an expired or idle-looking receipt is free.

After a call returns, every original worker must signal on its retained handle;
exit codes are read before handle close. Only the original metadata root may
remain. Its measured private commit plus an 8 MiB margin must fit 128 MiB, and
the same nonzero job must read back at one actor/128 MiB before the work lock is
returned. The owner job need not be empty while its metadata root is alive.
High/unknown memory, missing drain or failed demotion holds the reservation until
owner EOF; it does not dispatch another operation. Domain failures can return
capacity only when that independent drain/demotion proof succeeds.

For `M` new metadata owners and `A <= 1` admitted work trees, new app-owned kernel
ceilings are `M + 11*A` actors and `(M-A)*128 + A*768` MiB private commit. Nine
owners plus work yield 20 actors/1792 MiB; nineteen plus work yield 30 actors/3072
MiB. Idle nineteen-owner capacity is nineteen actors/2432 MiB. These are new
app-owned bounds only. SDK helpers must be measured separately; the accepted
headless one-read fixture accounted for all seven SDK generations within its
app owner tree, including two console helpers from nested Python workers. This
one-run result does not establish a helper-free bound for other launches. Legacy
actors/uncapped memory remain separately observed, not a retroactive hard limit. Metadata admission and work promotion share one policy mutex and persist
admitted-only reservations before effects. For each admitted metadata owner use
128 MiB, or 768 MiB for the one admitted work tree. Subtract observed original
private commit from each cap for remaining commit allowance, and original private
resident bytes for remaining physical allowance. OS available memory already
includes actual usage; future unadmitted slots and legacy usage receive no extra
charge or credit. The independent 1 GiB physical/commit reserve is unchanged.

Before opening a recorded metadata PID for memory queries, Windows x64 admission
obtains a fresh complete `NtQuerySystemInformation(SystemProcessInformation)`
snapshot. It validates the entire linked buffer, allocation/record/thread/name
bounds, unique PIDs, and the caller's exact creation time. Creation times use
integer 100 ns values, matching `GetProcessTimes`; names and rounded timestamps
are never generation evidence. The x64 layout follows the primary
[phnt structure definition](https://github.com/winsiderss/systeminformer/blob/a7d46637ced3668dae4a3e83f336714afc24e728/phnt/include/ntexapi.h#L3314)
and Microsoft's [API contract](https://learn.microsoft.com/en-us/windows/win32/api/winternl/nf-winternl-ntquerysysteminformation).
Other architectures or changed/unavailable layouts refuse admission.

Only a validated same-host original identity proven absent or replaced in that
snapshot receives the existing departed-generation result, with no memory credit.
The lease stays on disk. A matching generation still requires the original query
handle's full identity, memory observation, terminal checks and identity recheck.
A race between snapshot and handle acquisition, inaccessible matching process,
partial query or unknown observation refuses admission. Historical owners share
one complete snapshot scoped to that admission; the
proposed new owner gets a separate fresh snapshot. No persistent cache is used. This
does not close native effects, reconcile request journals, adopt a process, or
establish current lock ownership from historical records.

A departed `eplan_read_xml` owner may release only its resource reservation after
all recorded private generations are proven departed and the attested full owner
job is absent. Native barriers and unverified cleanup are excluded. The exact old
work record is archived, the read outcome remains unknown, and no operation is
replayed. Other unresolved operations remain fenced.

For nine admitted owners each using 60 MiB private commit/residency, one work
promotion needs 1252 MiB unused allowance plus the reserve; thirteen need 1524
MiB plus reserve. These are accounting examples, not live acceptance results.
Existing work publishes member identities from its original owner-job observer;
only verified original generations receive memory credit. Newly created members
not yet published receive zero credit, so changing work trees are conservative.
Unknown identities, unknown memory, incompatible live reservations and uncertain
work records fence admission without pruning, adopting or repairing peers.

Private resident credit uses Microsoft's
[PROCESS_MEMORY_COUNTERS_EX2](https://learn.microsoft.com/en-us/windows/win32/api/psapi/ns-psapi-process_memory_counters_ex2).
Shared working-set pages are never credited. If EX2 is unavailable, retain the
committed-byte observation and use zero resident credit. This is a sampled gate,
not a host-wide reservation or guarantee against unrelated memory activity;
active-work monitoring retains the reserve and unknown-accounting fences.
Parser and ODA pools are unchanged.

Count SDK helpers separately if a selected interpreter creates them before the
app job. Existing legacy generations retain their original limits; observation
cannot impose a new hard bound on their memory. These new-generation ceilings
are conditional source contracts, not host-wide or native acceptance results.
Actual changed-app startup, worker inheritance, demotion, normal-load/reconnect
behavior and the final selected route require separate released validation.
Never terminate peers to make a budget pass or repeat a failed probe silently.

Parser units retain their configured timeout. A whole ephemeral analysis call is
bounded to five parser-unit budgets plus thirty seconds. Writes still use the
original durable request journal. EOF/cancellation can leave an unknown write
receipt: inspect its request_id, never infer rollback or resend it. Backend stage
observations are returned on completion; live per-stage progress streaming is not
advertised by the lightweight frontdoor.

## Regression and deployment gates

1. Inventory the exact exhausted pool with kernel file owners and native creation
   identities. Inspect live management activity without acquiring another endpoint.
   A live idle lease is legitimate occupancy, not stale cleanup permission.
2. Compare frontend schemas with the actual pinned backend-generated catalog.
   Check integer bounds, defaults, meaningful busy/validation errors and masking
   of unexpected failures. Regenerate `scripts/generate_tool_catalog.py` after
   choosing the fixed release stamp, then run it with `--check` against the same
   pinned build environment. Catalog generation belongs in source release checks.
3. Exercise the real installed route with six overlapping metadata clients, shared
   analysis pressure, synthetic reads and peer-preserving close/reconnect. Prove
   idle, active and transport-queued EOF without cancelling the tested workload
   before closing its transport. Retain exact owner and child handles through the
   fault and prove descendants gone before outer SDK safety cleanup.
4. Test failed initialization, startup limits, original Unicode wire handles,
   parent loss with a held writer, and exact dead-generation reconciliation.
   Protect unrelated peers, shared/attached software and uncertain journals.
5. Install reviewed immutable bytes and pin the actual saved command/args/cwd/env.
   Windows Store/MSIX can redirect logical AppData into a different physical
   installation. Inspect both views and native image paths. Prefer an explicit
   app-owned installation outside redirected AppData; do not assume updating one
   pointer updates another filesystem view. Never edit a versioned plugin cache.
6. Have the single authorized settings publisher parse the complete proposed TOML
   with production types, preserve unrelated settings/newlines/BOM, perform CAS
   publication and validate readback. A ready binding proposal is not publication.
   Then verify cold saved-route readiness and actual discovery in a reloaded chat.

## Observing the tests

Keep observation jobs separate from the application's owning job. Retain exact
process handles before a deliberate owner fault, observe the entire outer job
empty before its safety handle closes, and record any safety escalation as a
failed acceptance. A Python venv launcher can create a second interpreter process:
the actual transport writer and parent identity must come from native handles,
not an assumption that the initial launcher PID survives as the interpreter.

Close the original stdin pipe to exercise EOF. Closing an SDK memory-stream writer
alone can leave the process pipe open; cancelling the workload first tests a
different event. A retained duplicate writer must not hide exact parent death.

Bound observer overhead and keep its failures fatal. Share expensive system-wide
thread snapshots across simultaneous observers. Measure current aggregate private
commit at the same observation boundary; do not add independent historical job
peaks and label the result a simultaneous peak. Retain per-job peaks separately.
Windows documents the distinction in its
[job memory accounting](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_extended_limit_information).
Keep failed observer/writer attempts alongside corrected proofs instead of
rewriting them into successful observations.

Retain source/package, installed selection, fresh protocol, concurrent workload,
host activation and native workflow evidence separately. Offline XML or a tool
declaration does not reaccept native ODA lifecycle, native EPLAN editing, a GUI,
Access/ACE or a controller. Unchanged domain-reader acceptance remains scoped to
its retained artifacts; propose any genuinely needed new heavy native case
separately instead of starting engineering applications during connection repair.
