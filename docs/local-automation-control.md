# Local automation control with Codex Desktop

Decision recorded 2026-12-26 for Desktop 26.1218.6710.0.

## Why this exists

Commit 1c16102 treated the presence of a SQLite file as evidence that Desktop
owned every definition remotely. That disabled pause, restore and staggered
release even for local jobs. The earlier guard protected unknown schemas, but
a test covering only a minimal schema missed the loss of local control.

Desktop's local update path writes the definition and synchronizes its
scheduler. When listing local definitions it can reconcile status and compute
the next run. Account-bound jobs follow another persistence path. This is
observed behavior of the inspected build, not a public API guarantee.

## Invariants for future changes

* Keep the positive mixed-profile test. The mere presence of codex.db or
  .codex-global-state.sqlite must never disable verified local controls.
* For an SQLite profile require a readable scheduler, a matching ID and status,
  and empty (SQL NULL) account, user, installation, legacy ID and remote host
  fields. A migrated row may also shadow another local ID. Reject unknown
  schemas, duplicate IDs and ambiguous targets. Recheck before each edit.
* Write only the existing local TOML status and update timestamp through the
  atomic writer. Never edit scheduler rows, invent next-run dates, copy account
  credentials or call private network endpoints. TOML-only profiles still work.
* Pause saves the IDs actually changed by CareCenter. Restore uses that set.
  Explicit Activate All also includes manually paused eligible definitions.
  Safe Start uses its own snapshot and must match the local file path.
* When Desktop is stopped the maintenance loop writes pauses first. It checks
  the scheduler after launch, before staggered release. Recheck after the batch
  for up to five seconds. ACTIVE needs a next run and PAUSED needs none.
  A timeout reports incomplete synchronization, retains unresolved restore
  IDs and prevents a successful loop reset. It does not undo a user's edits.
* If a future Desktop changes storage, add a fixture for that specific format
  and keep the supported local round trip passing. Never solve a failed
  readback by writing SQLite directly or by disabling the local feature.

## Reproduction and verification

Run `python -m pytest tests/test_local_scheduler.py tests/test_desktop_261215.py`.
The disposable profile simulates Desktop importing changes, including delayed
and absent acknowledgments. Only the test double writes the scheduler.
Tests cover the real maintenance orchestration with a fake launcher and clock.
They do not launch the user's Desktop or execute scheduled work.

For a new Desktop version use an isolated test profile with disposable jobs.
Confirm the two local jobs resume in order, the manually paused job stays
paused, and a foreign job is untouched. Check both file status and scheduler
state after restart. A green file write alone is insufficient evidence.
