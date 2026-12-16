# Changelog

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
