# Governor Queue artifact — definition

The queue dashboard artifact. Primarily numbers as visualizations;
prose only as short labels, captions, and footnotes. All values
live-derived from governor state + `limits.yaml` on every render —
never hardcoded capacities, never a second queue: writes go only
through `governor.py`.

## Budget header and bars (the contract)

Labels, exactly:

- `Build remote {remoteUsed}/{remoteCapacity} | local {localUsed}/{localCapacity}`
  — e.g. `Build remote 10/10 | local 0/3`.
- `Light {lightUsed}/{lightCapacity}` — e.g. `Light 7/25`.
- `Total {totalUsed}/{totalCapacity}` — e.g. `Total 7/25`.
- `Urgent {urgentUsed}/{urgentCapacity}` separate.

Rules:

- Remote and local are separate bars with separate denominators.
  **Never combine a remote numerator with a local denominator or vice
  versa** (the `Build 10/3` bug: remote used over local capacity).
- Agent sessions count against Light/Total only. Remote build
  execution counts against Build remote only — never local build,
  never Total. Local build execution counts against Build local and
  Total.
- Capacities parse from `limits.yaml` (`budgets.build_slots`,
  `budgets.light_slots`, `budgets.total_workers`,
  `budgets.urgent_slots`, `remote_build.capacity`,
  `remote_build.placement_policy`, host/available). Used counts derive
  from admitted/running items by placement: remote-placed or
  remote-leased execution is remote; everything else local.
- Load guard and breaker shown as numbers (`light guard / breaker`),
  not prose.

## Item rendering

- Direct-build items carry a `direct:<kind>` badge
  (compile|build|test|ota|flash|deploy|remote-ssh|other) only when
  `direct_build` is true; no badge otherwise. Local direct counts
  against Local; remote direct against Remote only.
- A light session holding a transient remote lease shows a lease chip;
  the session itself stays Light/Total. Releasing the lease removes
  the chip and frees the remote slot; the session keeps running.
- Item detail (click): placement, remote slot/host, worktree,
  artifact dir, log path, checkpoint state/age, owner chat, class,
  age. Remote slot grid: slot #, state, title, direct/lease badge,
  host; click for the same detail.
- Placement policy selector writes through
  `governor.py set-placement-policy`; per-job override is
  `enqueue --placement-policy`.

## Verification (every artifact edit)

Legibility is not verification. Before reporting done, check each
bar numerically against live `governor.py status` +
`governor.py remote-status` taken at the same moment: used/capacity,
percentage, and fill width against its own track, with a screenshot
of the header/bars as evidence. Any misplaced value = failed build.
