# Changelog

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
