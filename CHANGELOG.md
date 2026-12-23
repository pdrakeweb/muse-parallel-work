# Changelog

## 0.3.6

- Lost writes: a process loaded `state.json` before taking the lock, so
  the later of two overlapping writers saved a stale copy and dropped
  the other's item. State is now re-read once the lock is held.
- Lock release after a steal: a holder that overran the steal threshold
  deleted the new holder's lock when it finished. Locks now carry a
  token, and release removes only its own. A steal also puts back a lock
  that another waiter has just retaken.
- Torn log line: a crash mid-append no longer swallows the next event,
  and `rebuild` skips a bad line instead of ignoring everything after it.
- `enqueue --fanout N --tracker-ref X` keeps the tracker ref on the
  bundle parent.
- 5 new tests; 184 in the suite. No migration: `state.json`,
  `queue.jsonl` and `limits.yaml` are unchanged.

## 0.3.5

- Dispatch-owner strictness: `enqueue` and `direct-build` fail fast —
  before any queue or brief write — without a valid owner:
  `--owner-chat-id` and/or `--owner-chat-name` for chat-owned work
  (Home Assistant work carries the HA chat's id and name), or the new
  `--system-owner <name>` for janitor/refill maintenance (stored as
  `system_owner` plus `owner_chat_name: system:<name>`). Brief
  frontmatter (`owner_chat_id:` / `owner_chat_name:` / `system_owner:`)
  may supply the owner instead of flags; flag/frontmatter disagreement
  and placeholder owners (`unknown`, `<id>`, blank) are refused.
  `brief_lint.py --require-owner` checks frontmatter standalone and
  `--fix` never invents an owner. Admission sanity now also flags
  invalid owners and brief/item owner mismatch; new `set-owner`
  retrofits a live legacy item. 17 new tests.

## 0.3.4

- Audit sync with the v0.3.2 work distribution across every surface:
  interim cap and budgets sections, README, AGENTS template, install
  checklist, and limits comments no longer state the retired
  4-build/8-light cap or 1/4/5 budgets; test counts corrected to the
  shipped suite (151 governor tests). Owner strict at admission
  documented (ownerless items fail the sanity check, never admitted).
  Governor Queue artifact rendering specified in
  `templates/governor-queue-artifact.md`: labels `Build remote x/10 |
  local y/3`, `Light a/25`, `Total b/25`, separate remote/local bars
  (numerators/denominators never combined), direct-build badge,
  transient lease chip, numeric verification. Limits template host
  values genericized. Scripts unchanged from v0.3.3 (identical to the
  live governor).

## 0.3.3

- Absent-worker reconciliation fix: snapshot omission no longer
  interrupts a running worker on its own. Reaping requires a
  completeness attestation (`complete: true` + fresh `generated_at`;
  janitor snapshots attest after evaluating every protection), the
  60-minute blanket enforced in reconcile itself, no fresh heartbeat
  (tracker checkpoint, new generic `worker-heartbeat`, or
  `remote-heartbeat`), and absence sustained past
  `running_absent_minutes` from first observation (`absent_since`).
  Direct-build workers are never reaped for absence; `unknown`
  status is absence, not failure; held reaps surface as
  `absent_held` with reasons. 12 new tests; suite green.

## 0.3.2
- Work distribution: 25 light/total agent sessions, load guard; transient remote lease for actual build execution only; migration and labels.

## 0.3.1

- Direct build/OTA rule: chat-agent-direct compile/build/test/OTA/
  flash/deploy/remote-SSH commands record a governor slot first via
  `governor.py direct-build` (enqueue+admit+started), heartbeat, and
  close done/fail. Remote placement consumes `remote_build` only,
  never local build/total; test proves 10 remote + 3 local concurrent
  admission. Status/remote-status show direct kind and separate
  local/remote budgets. Brief-lint fix block carries the rule.

## 0.3.0

- SSH remote build slots: `remote_build` budget separate from local
  build slots (example capacity 10), host registry in limits.yaml,
  worktree/artifact layout, slot assignment/release, stale-slot
  heartbeat reporting, and tiered placement policy
  (`remote_first`, `local_first`, `remote_only`, `local_only`) with
  global selector (`set-placement-policy`), per-job
  `--placement-policy` override, local fallback when remote is
  unavailable/full per policy, `remote-status` JSON, and
  `remote-heartbeat`. Governor Queue artifact exposes used/free,
  host health, policy selector, and clickable slot/job/host detail.

## 0.2.5

- Pre-approved local port pool: approval cards grant "Always allow" per
  host+port with no all-ports grant, so a small localhost range
  (example 45211-45220) is approved once and every local server,
  preview, and test harness stays inside it. New SKILL.md section
  covering why, how to build the pool, standing policy, and
  enforcement; `brief_lint.py --fix` appends the pool rule
  (`PORT_POOL` / `PORT_LINE`) to fixed briefs; AGENTS.md template and
  install checklist carry the rule. Memory alone does not enforce it.

## 0.2.4

- `brief_lint.py`: enqueue rejects an in-scope brief missing the
  user's standing artifact instruction; `--fix` appends it verbatim.


Work distribution (v0.3.2): agent sessions are light/local, Light/Total capacity 25 with VM load guard. Remote build capacity 10 is only actual compile/test/OTA/flash/deploy/remote-SSH execution; local build 3. Light session: `governor.py remote-lease --id <item> --kind <kind>` before execution, `remote-release` after. Labels: Build remote x/10 | local y/3, Light a/25, Total b/25.
