#!/usr/bin/env python3
"""Parallelism governor for this Muse VM (DESIGN.md, as modified by the
Oct 18, 2026 council verdict).

Stdlib only. The queue is files under this directory:
  queue.jsonl  append-only event log, source of truth
  state.json   materialized state, atomically rewritten, rebuildable
  briefs/      one self-contained brief file per item
  metrics.jsonl  admission-pass durations (drives the lock-steal threshold)
  limits.yaml  every number

The script cannot see live workers by itself: the calling agent obtains a
snapshot from subagent.list and passes it to `admit` as JSON:
  {"agents": [{"agent_id": "...", "status": "running|done|failed|..."}],
   "cron_active": ["email_triage", "camera_sweep"],
   "complete": true, "generated_at": <epoch seconds>}

Snapshot completeness (Dec 16, 2026 — the absent-worker incident): a
running worker was interrupted twice, ~10 minutes after starting, for
being "absent from snapshot" while it was in fact running; the same
shape hit five workers that day. Root cause: reconcile measured absence
from `started_at` (not from first observed absence), treated any
snapshot omission as proof the worker was gone, and ignored heartbeat
evidence already on the item. A snapshot is therefore only evidence of
absence when the caller attests `"complete": true` — the agents list
enumerates EVERY live worker that could own a running item (a global,
unfiltered, untruncated worker listing; a per-chat or partial listing
is NOT complete). Without that attestation (the default), omission
proves nothing and no worker is interrupted for absence. Even with it,
absence must be sustained: the first complete snapshot that omits a
worker only records `absent_since`; interruption requires the worker
still absent in a complete snapshot at least
`reservations.running_absent_minutes` later, the worker older than the
60-minute blanket (JANITOR_PROTECT_MINUTES, now enforced in reconcile
itself, not only in janitor snapshot construction), and no fresh
heartbeat (tracker checkpoint, `worker-heartbeat`, or
`remote-heartbeat`). Direct-build workers (`direct:*`) never appear in
a worker listing and are never reaped for absence. Held items are
reported in the admit result as `absent_held` with the reason, so a
held reap is visible instead of silent. Explicit `done`/`failed`
statuses are positive sightings and still close an item at any age.

Exception: the governor-janitor cron (self-contained mode, Oct 21, 2026)
cannot use subagent.list — cron-lineage sessions verifiably see zero
agents. It builds its snapshot from governor state + /proc evidence via
`janitor-snapshot` / build_janitor_snapshot below, and blocks build
admissions outright when compiler processes are alive that no running
build item explains (`admit --block-build`).

Workers on tracker-linked items (item field `tracker_ref`, the Work
Tracker entry id) also write GOVERNOR-CHECKPOINT heartbeats into that
entry's details at least every 5 minutes. Workers never hand-author
the line: `checkpoint-line` generates it (the item id and timestamp
are machine-derived — hand-written lines got all three wrong on
Oct 21, 2026). The janitor reads the tracker entries back, extracts
the checkpoints (`extract-checkpoints`), and passes them to the
snapshot: a checkpoint younger than 10 minutes protects its item
exactly like a live sighting. A linked entry that contains the marker
but yields no valid bound checkpoint is reported as malformed
(`checkpoint_malformed` in `janitor-snapshot` diagnostics) instead of
failing silently.

Janitor v2 (JANITOR-V2-DESIGN.md, Oct 22, 2026): one daily janitor run
stays alive all day, supervised by a 10-minute watchdog cron. The
janitor agent records its intent (run id, one-line state, hold flag,
worker count, run expiry, last scan) in janitor-heartbeat-state.json
via `heartbeat-write` on every turn; a shell refresher loops
`heartbeat-beat` every ~60s, which re-publishes that state as
janitor-heartbeat.json only while this run still owns the janitor
lease and its budget has not expired. The watchdog reads the heartbeat
with `heartbeat-read` (stale after 900s), and coordinates replacements
through the single-janitor lease (`janitor-lease`) and the takeover
record (`janitor-takeover`, 30-minute guard). All four files live in
the governor directory and are written atomically.

Urgent work (Pete, Oct 23, 2026): `enqueue --urgent <category>` marks
an item urgent in one of the four qualifying categories in
URGENT_CATEGORIES (fixes for broken builds, work the user specifies
as urgent or immediate, security-related work, work a human is
impacted by or waiting on). Urgent items admit against a dedicated
urgent slot pool (budgets.urgent_slots in limits.yaml), independent
of the build/light/total caps and the load circuit breaker, and
resolve before non-urgent items in every pass. Non-urgent items
never consume urgent slots; instead, urgent occupancy limits new
build admissions (capacity = build slots minus active urgent items,
grandfathering builds already running) and never limits light
admissions. Admissions still stop under the governor HOLD, urgent
items included: the HOLD check lives in the janitor/chat procedure,
not in do_admit, and this category grants no exemption from it.
State stays backward-compatible: items enqueued before the category
existed simply have no `urgent` field and are never urgent.

Circuit breaker, sanity check, and bundle reservations (Pete,
Oct 24, 2026 — the health-folder bundle incident): a `--fanout N`
enqueue creates ONE executable parent (the coordinator's item,
carrying the real brief) plus N bundle children that are pure slot
reservations: they are marked `reservation: True` / `executable:
False`, share the parent's brief file by reference (no brief file of
their own is ever written), are never admission candidates, and count
against the slot budgets exactly while their parent is admitted or
running. An enqueue with no brief at all is refused unless the caller
passes the explicit `--allow-no-brief` opt-in, which marks the item
`brief_placeholder` instead of silently writing the old
"(brief not supplied at enqueue)" placeholder as if it were a brief.
Before admission, do_admit sanity-checks every queued candidate
(brief exists / readable / not placeholder / minimally substantive,
owner present); a failure is recorded on the item
(`last_sanity_error`), reported in the admit result, and counts as a
no-progress strike. An item whose `no_progress_strikes` reaches
`circuit_breaker.no_progress_threshold` in limits.yaml (default 5) —
through sanity failures, stale admitted reservations that never
started, or repeated worker failures — is failed exactly once with a
`circuit_breaker` event and a `last_error` naming the cause, and is
never requeued or re-admitted. A worker starting resets the strike
count, and a fresh checkpoint protects a running item exactly as
before. When a bundle parent reaches a terminal state, its
never-started children close with it instead of orphaning.

Dispatch-owner strictness (Pete, Dec 16, 2026): an item must never be
created ownerless and only fail the admission sanity check later.
`enqueue` and `direct-build` resolve the owner BEFORE any queue or
brief write and refuse when none is valid: `--owner-chat-id` and/or
`--owner-chat-name` for work a chat owns (Home Assistant side-chat work
carries that chat's id and name), or `--system-owner <name>` (stored as
`system_owner: <name>` plus `owner_chat_name: system:<name>`) for
janitor/refill maintenance no chat owns. The brief's frontmatter may
declare the same fields (`owner_chat_id:` / `owner_chat_name:` /
`system_owner:`) instead of flags; flag/frontmatter disagreement is
refused. Placeholder owners ("unknown", "<id>", ...) are refused.
Admission sanity keeps checking (legacy/corrupt items) and also flags a
brief-frontmatter owner that disagrees with the item; `set-owner`
retrofits an owner onto a live legacy item.
"""
import argparse
import json
import math
import os
import re
import shutil
import sys
import time
import uuid
from datetime import datetime

# Brief lint (Nov 26, 2026): brief_lint.py lives beside this file.
# Fail-closed: if the module is missing, no enqueue proceeds unlinted.
try:
    from brief_lint import lint_text as _brief_lint_text
    from brief_lint import parse_owner_metadata as _brief_owner_metadata
except ImportError:
    _brief_lint_text = None
    _brief_owner_metadata = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CLASS_RANK = {"P1": 1, "P2": 2, "P3": 3, "P4": 4}
TERMINAL = ("done", "failed", "cancelled")
# Urgent work (Pete, Oct 23 2026): the only qualifying categories for
# the urgent slot pool. The dispatcher records one on the item at
# enqueue; anything else is never urgent. See DESIGN.md (urgent-work
# addendum).
URGENT_CATEGORIES = ("broken-build", "user-urgent", "security",
                     "human-waiting")
# SSH remote build slots (Pete, Dec 16, 2026): build placement is
# tiered by policy. remote_build is a separate budget from local
# build slots; Prometheus capacity is 10 in limits.yaml.
PLACEMENT_POLICIES = ("remote_first", "local_first", "remote_only",
                      "local_only")


class GovernorError(Exception):
    pass


class LockBusy(GovernorError):
    pass


# ---------- dispatch owner (Dec 16, 2026; see module docstring) ----------
# Keep in sync with brief_lint.PLACEHOLDER_OWNERS / SYSTEM_OWNER_RE.
PLACEHOLDER_OWNERS = {
    "", "?", "-", "unknown", "none", "null", "nil", "tbd", "n/a", "na",
    "<id>", "<chat-id>", "<chat_id>", "<owner>", "<owner-chat-id>",
    "chat-id", "chat_id", "system", "system:",
}
SYSTEM_OWNER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
OWNER_REMEDIATION = (
    "pass --owner-chat-id <chat id> and/or --owner-chat-name <chat name> "
    "for work a chat owns (e.g. Home Assistant work carries the HA "
    "chat's id and name), --system-owner <name> for janitor/refill "
    "maintenance no chat owns, or declare owner_chat_id:/"
    "owner_chat_name:/system_owner: in the brief frontmatter")


def resolve_owner(owner_chat_id=None, owner_chat_name=None,
                  system_owner=None, brief_meta=None):
    """Resolve + validate a dispatch owner from flags and/or brief
    frontmatter. Returns {owner_chat_id, owner_chat_name,
    system_owner} (system owners also get owner_chat_name
    "system:<name>" so every existing owner display/sanity path sees
    them). Raises GovernorError — before any write — when the owner is
    missing, a placeholder, malformed, or flag/frontmatter disagree."""
    brief_meta = brief_meta or {}
    merged = {}
    for field, flag in (("owner_chat_id", owner_chat_id),
                        ("owner_chat_name", owner_chat_name),
                        ("system_owner", system_owner)):
        vals = []
        for src, value in (("flag", flag),
                           ("brief frontmatter", brief_meta.get(field))):
            if value is None:
                continue
            if not isinstance(value, str):
                raise GovernorError(
                    "invalid owner: %s (%s) must be a string"
                    % (field, src))
            if value.strip():
                vals.append((src, value.strip()))
        if len(vals) == 2 and vals[0][1] != vals[1][1] and not (
                field == "system_owner"
                and vals[0][1].lower() == vals[1][1].lower()):
            raise GovernorError(
                "invalid owner: %s flag %r disagrees with brief "
                "frontmatter %r — fix one so the item has a single owner"
                % (field, vals[0][1], vals[1][1]))
        merged[field] = vals[0][1] if vals else None
    chat_id = merged["owner_chat_id"]
    chat_name = merged["owner_chat_name"]
    system = (merged["system_owner"] or "").lower() or None
    # "system:<name>" supplied through either chat field normalizes to
    # a system owner instead of masquerading as a chat.
    for field in ("owner_chat_id", "owner_chat_name"):
        value = merged[field]
        if value and value.lower().startswith("system:"):
            named = value.split(":", 1)[1].strip().lower()
            if system and named and system != named:
                raise GovernorError(
                    "invalid owner: system owner %r disagrees with %s %r"
                    % (system, field, value))
            system = system or named or None
            merged[field] = None
    chat_id, chat_name = merged["owner_chat_id"], merged["owner_chat_name"]
    for field, value in (("owner_chat_id", chat_id),
                         ("owner_chat_name", chat_name)):
        if value and value.lower() in PLACEHOLDER_OWNERS:
            raise GovernorError(
                "invalid owner: %s %r is a placeholder, not an owner — %s"
                % (field, value, OWNER_REMEDIATION))
    if system:
        if chat_id or chat_name:
            raise GovernorError(
                "invalid owner: --system-owner cannot combine with "
                "--owner-chat-id/--owner-chat-name; pick the chat that "
                "owns the result, or the system owner when no chat does")
        if not SYSTEM_OWNER_RE.match(system):
            raise GovernorError(
                "invalid owner: system owner %r must match "
                "[a-z0-9][a-z0-9._-]* (e.g. janitor, refill, "
                "janitor-refill)" % system)
        return {"owner_chat_id": None,
                "owner_chat_name": "system:" + system,
                "system_owner": system}
    if not chat_id and not chat_name:
        raise GovernorError(
            "missing owner: enqueue requires a dispatch owner — %s"
            % OWNER_REMEDIATION)
    return {"owner_chat_id": chat_id, "owner_chat_name": chat_name,
            "system_owner": None}


# ---------- limits (tiny parser for the flat two-level limits.yaml) ----------

def _coerce(v):
    v = v.strip()
    if v.lower() in ("true", "false"):
        return v.lower() == "true"
    try:
        return int(v)
    except ValueError:
        pass
    try:
        return float(v)
    except ValueError:
        return v.strip('"').strip("'")


def load_limits(path):
    limits = {}
    section = None
    with open(path) as f:
        for raw in f:
            line = raw.split("#", 1)[0].rstrip()
            if not line.strip():
                continue
            if not line.startswith(" "):
                section = line.rstrip(":").strip()
                limits[section] = {}
            else:
                key, _, val = line.strip().partition(":")
                limits[section][key.strip()] = _coerce(val)
    return limits


def lim(limits, section, key, default=None):
    return limits.get(section, {}).get(key, default)


# ---------- small helpers ----------

def now_iso(ts):
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def slugify(title):
    s = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return (s[:40] or "item").rstrip("-")


def read_loadavg():
    try:
        with open("/proc/loadavg") as f:
            return float(f.read().split()[0])
    except Exception:
        return 0.0


def percentile(values, pct):
    if not values:
        return None
    vs = sorted(values)
    idx = max(0, math.ceil(pct / 100.0 * len(vs)) - 1)
    return vs[idx]


# ---------- store ----------

class Store:
    def __init__(self, base_dir=None):
        self.dir = base_dir or BASE_DIR
        self.limits_path = os.path.join(self.dir, "limits.yaml")
        self.queue_path = os.path.join(self.dir, "queue.jsonl")
        self.state_path = os.path.join(self.dir, "state.json")
        self.prev_path = os.path.join(self.dir, "state.prev.json")
        self.metrics_path = os.path.join(self.dir, "metrics.jsonl")
        self.heartbeat_path = os.path.join(self.dir, "janitor-heartbeat.json")
        self.heartbeat_state_path = os.path.join(
            self.dir, "janitor-heartbeat-state.json")
        self.lease_path = os.path.join(self.dir, "janitor-lease.json")
        self.takeover_path = os.path.join(self.dir, "janitor-takeover.json")
        self.briefs_dir = os.path.join(self.dir, "briefs")
        self.lock_dir = os.path.join(self.dir, "lock")
        self.limits = load_limits(self.limits_path)
        self._lock_depth = 0
        self._lock_token = None
        os.makedirs(self.briefs_dir, exist_ok=True)
        for p in (self.queue_path, self.metrics_path):
            if not os.path.exists(p):
                open(p, "a").close()
        self.state = self._load_state()

    # ----- state io -----
    def _empty_state(self):
        return {"version": 1, "items": {}, "updated_at": None}

    def _load_state(self):
        try:
            with open(self.state_path) as f:
                st = json.load(f)
            if isinstance(st, dict) and "items" in st:
                return st
        except Exception:
            pass
        return self.rebuild()

    def save_state(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(self.state_path):
            try:
                shutil.copyfile(self.state_path, self.prev_path)
            except Exception:
                pass
        os.replace(tmp, self.state_path)

    def append_event(self, event):
        # A crash mid-append leaves a torn line with no newline. Start on
        # a fresh line, or this event is glued onto it and lost too.
        prefix = ""
        with open(self.queue_path, "rb") as f:
            if f.seek(0, os.SEEK_END) > 0:
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    prefix = "\n"
        with open(self.queue_path, "a") as f:
            f.write(prefix + json.dumps(event, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def read_events(self):
        events = []
        with open(self.queue_path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue  # torn line: damage bounded to it (design S10)
        return events

    def rebuild(self):
        items = {}
        for ev in self.read_events():
            item = ev.get("item")
            if item and item.get("id"):
                items[item["id"]] = item
        self.state = {"version": 1, "items": items, "updated_at": None}
        return self.state

    # ----- metrics / lock-steal threshold -----
    def pass_durations(self):
        vals = []
        try:
            with open(self.metrics_path) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            vals.append(float(json.loads(line)["duration_s"]))
                        except Exception:
                            continue
        except FileNotFoundError:
            pass
        maxn = int(lim(self.limits, "metrics", "max_pass_samples", 200))
        return vals[-maxn:]

    def record_pass(self, duration_s, admitted_count):
        rec = {"ts": now_iso(time.time()), "duration_s": round(duration_s, 6),
               "admitted": admitted_count}
        with open(self.metrics_path, "a") as f:
            f.write(json.dumps(rec) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def steal_threshold(self):
        """Council modification 3: from measured pass durations
        (a multiple of observed p95, with a sane floor). Until enough
        passes are measured, the floor alone applies."""
        floor = float(lim(self.limits, "lock_steal", "floor_seconds", 5))
        mult = float(lim(self.limits, "lock_steal", "p95_multiple", 10))
        min_samples = int(lim(self.limits, "lock_steal", "min_samples", 5))
        durations = self.pass_durations()
        if len(durations) < min_samples:
            return floor
        p95 = percentile(durations, 95)
        return max(floor, mult * p95)

    # ----- lock -----
    def _read_holder(self, lock_dir=None):
        """The lock's {"ts", "token"}, or None when there is no lock."""
        lock_dir = lock_dir or self.lock_dir
        try:
            with open(os.path.join(lock_dir, "holder.json")) as f:
                data = json.load(f)
            return {"ts": float(data["ts"]), "token": data.get("token")}
        except Exception:
            try:
                return {"ts": os.path.getmtime(lock_dir), "token": None}
            except OSError:
                return None

    def _steal_lock(self, seen):
        """Remove the stale lock described by `seen`. Another waiter may
        have stolen and retaken it since, so move it aside, check it is
        the one judged stale, and put it back if it is not."""
        grave = "%s.stale.%s" % (self.lock_dir, uuid.uuid4().hex)
        try:
            os.rename(self.lock_dir, grave)
        except OSError:
            return False
        if self._read_holder(grave) != seen:
            try:
                os.rename(grave, self.lock_dir)
                return False
            except OSError:
                pass  # a third process already holds a new lock
        shutil.rmtree(grave, ignore_errors=True)
        return True

    def acquire_lock(self, wait_seconds=None):
        if self._lock_depth > 0:  # reentrant within one process (fan-out enqueue)
            self._lock_depth += 1
            return
        if wait_seconds is None:
            wait_seconds = float(lim(self.limits, "lock", "wait_seconds", 10))
        retry = float(lim(self.limits, "lock", "retry_interval_seconds", 0.1))
        deadline = time.time() + wait_seconds
        while True:
            try:
                os.mkdir(self.lock_dir)
            except FileExistsError:
                holder = self._read_holder()
                if holder is None:
                    continue
                age = time.time() - holder["ts"]
                if age > self.steal_threshold():
                    self._steal_lock(holder)
                    continue
                if time.time() >= deadline:
                    raise LockBusy(
                        "governor lock held (age %.1fs, steal threshold %.1fs)"
                        % (age, self.steal_threshold()))
                time.sleep(retry)
                continue
            token = uuid.uuid4().hex
            with open(os.path.join(self.lock_dir, "holder.json"), "w") as f:
                json.dump({"pid": os.getpid(), "ts": time.time(),
                           "token": token}, f)
            self._lock_token = token
            self._lock_depth = 1
            # The state was loaded when this Store was built, and another
            # process may have written since. Re-read it under the lock so
            # this writer never overwrites that work.
            self.state = self._load_state()
            return

    def release_lock(self):
        if self._lock_depth > 1:
            self._lock_depth -= 1
            return
        self._lock_depth = 0
        token, self._lock_token = self._lock_token, None
        holder = self._read_holder()
        # Overran the steal threshold: the lock is someone else's now.
        if holder and token is not None and holder["token"] == token:
            shutil.rmtree(self.lock_dir, ignore_errors=True)


# ---------- priority ----------

def effective_rank(item, now, limits):
    """Aging: +1 class per aging interval queued, never above the cap
    class, and never demoting a class already at/above the cap."""
    base = CLASS_RANK[item["class"]]
    cap = CLASS_RANK[lim(limits, "aging", "cap_class", "P2")]
    if base <= cap:
        return base
    step_min = float(lim(limits, "aging", "promote_after_minutes", 60))
    waited_min = max(0.0, (now - item["enqueued_at"]) / 60.0)
    steps = int(waited_min // step_min) if step_min > 0 else 0
    return max(cap, base - steps)


def rank_name(rank):
    for name, r in CLASS_RANK.items():
        if r == rank:
            return name
    return "P?"


def promotion_key(item, now, limits):
    """Council modification 2: (effective class, base class, enqueue time).
    An aged P4 must not precede a fresh P2 at equal effective class."""
    return (effective_rank(item, now, limits),
            CLASS_RANK[item["class"]],
            item["enqueued_at"],
            item["id"])


def deps_done(item, items):
    for dep in item.get("depends_on", []):
        other = items.get(dep)
        if other is None or other["state"] != "done":
            return False
    return True


def resolution_order(items_list, now, limits):
    """The order an admission pass resolves queued items in, and the
    order status/queue_position display them in: the urgent lane
    first (Pete, Oct 23 2026 — urgent admissions resolve before
    non-urgent ones in a mixed pass), each lane internally in
    promotion order."""
    urgent = sorted((it for it in items_list if is_urgent(it)),
                    key=lambda it: promotion_key(it, now, limits))
    normal = sorted((it for it in items_list if not is_urgent(it)),
                    key=lambda it: promotion_key(it, now, limits))
    return urgent + normal


def is_urgent(item):
    """An item is urgent only when it carries one of the qualifying
    categories recorded at enqueue. Items enqueued before the urgent
    category existed have no `urgent` field and are never urgent."""
    return item.get("urgent") in URGENT_CATEGORIES


LIGHT_WORK_WORDS = ("research", "planning", "plan ", "design", "mockup", "ui prep", "diagnos", "verification", "verify", "check", "prep", "rendering", "recovery", "fix", "implementation", "implement", "page", "calibration", "enrollment", "setup", "notification", "ha ")
BUILD_EXECUTION_PREFIXES = ("compile", "build ", "test ", "ota ", "flash ", "deploy ", "remote ssh", "remote-ssh")

def classify_resource(title, brief_text=None):
    """Agent sessions are light/local by default. Only an item whose
    own work is actual compile/test/OTA/flash/deploy/remote-SSH
    execution is build; coding/research/UI/HA work stays light and
    leases a remote slot only while executing a build command."""
    t = (title or "").strip().lower()
    if any(w in t for w in LIGHT_WORK_WORDS):
        return "light"
    if t.startswith(BUILD_EXECUTION_PREFIXES):
        return "build"
    return "light"

def has_remote_lease(item):
    return bool(item.get("remote_lease_slot"))

def remote_config(limits):
    cfg = dict(limits.get("remote_build", {}) or {})
    cfg.setdefault("capacity", 0)
    cfg.setdefault("placement_policy", "remote_first")
    cfg.setdefault("host_name", "prometheus")
    cfg.setdefault("available", False)
    cfg.setdefault("stale_minutes", 15)
    return cfg


def effective_placement_policy(store, item=None):
    if item and item.get("placement_policy") in PLACEMENT_POLICIES:
        return item["placement_policy"]
    settings = store.state.get("settings", {}) or {}
    if settings.get("placement_policy") in PLACEMENT_POLICIES:
        return settings["placement_policy"]
    pol = remote_config(store.limits).get("placement_policy")
    return pol if pol in PLACEMENT_POLICIES else "remote_first"


def remote_available(snapshot, limits):
    cfg = remote_config(limits)
    snap = (snapshot or {}).get("remote_build") or {}
    if isinstance(snap, dict) and "available" in snap:
        return bool(snap["available"]), snap
    hosts = (snapshot or {}).get("remote_hosts") or {}
    host = hosts.get(cfg.get("host_name")) if isinstance(hosts, dict) else None
    if isinstance(host, dict) and "available" in host:
        return bool(host["available"]), host
    return bool(cfg.get("available")), {}


def _release_remote_slot(item):
    if item.get("placement") == "remote":
        item["last_placement"] = "remote"
        item["last_remote_host"] = item.get("remote_host")
        item["last_remote_slot"] = item.get("remote_slot")
    item["placement"] = None
    item["remote_slot"] = None
    item["remote_lease_slot"] = None
    item["remote_lease_kind"] = None
    item["remote_lease_at"] = None


def remote_status(store, snapshot=None, now=None):
    now = time.time() if now is None else now
    cfg = remote_config(store.limits)
    capacity = int(cfg.get("capacity", 0))
    avail, health = remote_available(snapshot, store.limits)
    slots = []
    used = 0
    by_slot = {}
    for it in store.state["items"].values():
        slot = it.get("remote_slot") if it.get("placement") == "remote" else it.get("remote_lease_slot")
        if slot and it["state"] in ("admitted", "running"):
            used += 1
            by_slot[int(slot)] = it
    stale_min = float(cfg.get("stale_minutes", 15))
    for n in range(1, capacity + 1):
        it = by_slot.get(n)
        if it is None:
            slots.append({"slot": n, "state": "free", "item_id": None})
            continue
        hb = it.get("remote_checkpoint_at") or it.get("started_at") or it.get("admitted_at")
        slots.append({
            "slot": n, "state": it["state"], "item_id": it["id"],
            "title": it.get("title"), "host": it.get("remote_host"),
            "worktree": it.get("remote_worktree"),
            "artifact_dir": it.get("remote_artifact_dir"),
            "log_path": it.get("remote_log_path"),
            "checkpoint_state": it.get("remote_checkpoint_state"),
            "direct_build": bool(it.get("direct_build")),
            "direct_kind": it.get("direct_kind") or it.get("remote_lease_kind"),
            "lease": bool(it.get("remote_lease_slot")),
            "resource": it.get("resource"),
            "checkpoint_age_s": None if hb is None else max(0, int(now - hb)),
            "stale": bool(hb is not None and now - hb > stale_min * 60),
        })
    return {
        "capacity": capacity, "used": used, "free": max(0, capacity - used),
        "placement_policy": effective_placement_policy(store),
        "policies": list(PLACEMENT_POLICIES),
        "host": {"name": cfg.get("host_name"), "address": cfg.get("host_address"),
                 "user": cfg.get("host_user"), "available": avail,
                 "health": health,
                 "worktree_root": cfg.get("worktree_root"),
                 "artifact_root": cfg.get("artifact_root")},
        "slots": slots,
    }


def usage(items, snapshot, limits, exclude_urgent=False):
    """Slots consumed by admitted/running items plus cron reservations
    declared in the snapshot (light-equivalents, design S8).

    Always reports "urgent": the number of admitted/running urgent
    items. With exclude_urgent=True the build/light/total counts omit
    urgent items entirely (cron reservations still count): that is
    the accounting non-urgent admission decisions are made against,
    because the urgent pool is additional capacity and light
    admissions are completely unaffected by urgent occupancy."""
    u = {"build": 0, "light": 0, "total": 0, "urgent": 0,
         "remote_build": 0}
    active_parents = {it["id"] for it in items.values()
                      if it.get("bundle_parent")
                      and it["state"] in ("admitted", "running")}
    for it in items.values():
        if it["state"] in ("admitted", "running"):
            if is_urgent(it):
                u["urgent"] += 1
                if exclude_urgent and it.get("placement") != "remote":
                    continue
            if it.get("placement") == "remote":
                u["remote_build"] += 1
                continue
            if has_remote_lease(it):
                u["remote_build"] += 1
            if is_urgent(it) and exclude_urgent:
                continue
            u[it["resource"]] += 1
            u["total"] += 1
    # Bundle reservation children (Oct 24, 2026): never admitted or
    # started themselves, but each reserves one slot of its resource
    # class for exactly as long as its parent (the coordinator) is
    # admitted or running — that reservation is the fan-out accounting
    # of DESIGN S5.5. Children in an active state themselves (a legacy
    # or manually-started child) were already counted above.
    for it in items.values():
        if it.get("reservation") and it.get("bundle") in active_parents \
                and it["state"] not in ("admitted", "running"):
            parent = items.get(it.get("bundle"), {})
            if parent.get("placement") == "remote":
                u["remote_build"] += 1
            else:
                u[it["resource"]] += 1
                u["total"] += 1
    cron_table = limits.get("cron_reservations", {})
    for name in (snapshot or {}).get("cron_active", []) or []:
        n = int(cron_table.get(name, 0))
        u["light"] += n
        u["total"] += n
    return u


def build_admission_cap(u_all, limits):
    """Capacity for NEW non-urgent build admissions (Pete, Oct 23
    2026): max(0, build slots - active urgent items). Each active
    urgent item consumes one build slot of admission capacity,
    whatever its own resource class. Builds already running above the
    reduced capacity are grandfathered — the cap binds admissions
    only, and a new build admits only when the total running build
    count (u_all["build"], urgent builds included) is below it.
    Light admissions have no equivalent limiter."""
    slots = int(lim(limits, "budgets", "build_slots", 1))
    return max(0, slots - u_all["urgent"])


def fits(item, u, limits):
    if u["total"] + 1 > int(lim(limits, "budgets", "total_workers", 5)):
        return False
    if item["resource"] == "build":
        return u["build"] + 1 <= int(lim(limits, "budgets", "build_slots", 1))
    return u["light"] + 1 <= int(lim(limits, "budgets", "light_slots", 4))


# ---------- janitor support (self-contained mode, Oct 21 2026) ----------

COMPILER_COMMS = ("cargo", "rustc", "clippy-driver")
# Brief hard rules: never reap a light item younger than 60 minutes; the
# same blanket is applied to builds (a conservative superset), and a build
# item of any age is protected while compiler processes are alive.
JANITOR_PROTECT_MINUTES = 60.0
JANITOR_MAX_ATTEMPTS = 2  # DESIGN S10: auto-requeue below this, then fail

# Checkpoint heartbeats (Oct 21, 2026): a worker on a tracker-linked
# item writes a GOVERNOR-CHECKPOINT line into its Work Tracker entry's
# details at least every 5 minutes (see parse_checkpoint for the
# format). A checkpoint younger than CHECKPOINT_FRESH_MINUTES is
# liveness evidence equal to the <60-minute blanket above; a stale or
# missing checkpoint confers nothing, and checkpoints never protect
# terminal items (the snapshot only ever lists running ones).
CHECKPOINT_MARKER = "GOVERNOR-CHECKPOINT"
CHECKPOINT_FRESH_MINUTES = 10.0
CHECKPOINT_SKEW_SECONDS = 60.0  # tolerated future skew on checkpoint ts
# Absent-worker reaping (Dec 16, 2026): a complete snapshot older than
# this is stale evidence — it describes a worker set that may no longer
# exist — so it cannot reap anyone. Snapshots without generated_at are
# trusted on the caller's completeness attestation alone.
SNAPSHOT_STALE_SECONDS = 600.0


def _heartbeat_fresh(item, checkpoints, now, limits=None):
    """Any fresh liveness heartbeat on the item: a bound tracker
    checkpoint, a generic worker-heartbeat, or a remote-heartbeat.
    Heartbeats are positive evidence the worker is alive NOW; they
    outrank snapshot omission at any item age."""
    if _checkpoint_fresh(item, checkpoints, now):
        return True
    for field, window_min in (
            ("last_heartbeat_at", CHECKPOINT_FRESH_MINUTES),
            ("remote_checkpoint_at",
             float(lim(limits or {}, "remote_build", "stale_minutes",
                       15))),
            ("remote_lease_at",
             float(lim(limits or {}, "remote_build", "stale_minutes",
                       15)))):
        ts = item.get(field)
        if ts is None:
            continue
        try:
            age = now - float(ts)
        except (TypeError, ValueError):
            continue
        if -CHECKPOINT_SKEW_SECONDS <= age < window_min * 60:
            return True
    return False


def _is_direct_worker(item):
    """Direct-build items are worked by the chat agent itself; their
    worker id (direct:*) never appears in any worker listing, so
    absence from a snapshot is expected, not evidence."""
    wid = item.get("worker_agent_id") or ""
    return bool(item.get("direct_build")) or str(wid).startswith("direct:")


def _snapshot_complete(snapshot, now):
    """(complete, reason) — may this snapshot's omissions be treated
    as evidence a worker is gone? Only on an explicit completeness
    attestation, and not when the snapshot is provably stale."""
    snap = snapshot or {}
    if snap.get("complete") is not True:
        return False, "snapshot_incomplete"
    gen = snap.get("generated_at")
    if gen is not None:
        try:
            age = now - float(gen)
        except (TypeError, ValueError):
            return False, "snapshot_stale"
        if age > SNAPSHOT_STALE_SECONDS or age < -CHECKPOINT_SKEW_SECONDS:
            return False, "snapshot_stale"
    return True, None


def _norm_tracker_ref(ref):
    """Tracker entry ids are integers; accept int-like strings so CLI
    callers can pass them verbatim. Anything else is kept as-is."""
    if ref is None:
        return None
    try:
        return int(ref)
    except (TypeError, ValueError):
        return str(ref)


def parse_checkpoint(details):
    """Extract the last GOVERNOR-CHECKPOINT heartbeat from a Work
    Tracker entry's details text. Format (conventionally the last line
    of details):
      GOVERNOR-CHECKPOINT {"item": "<governor item id>",
                            "ts": <epoch seconds>,
                            "state": "<one-line state>"}
    The marker is found ANYWHERE in the text, not only at line start
    (hardening, Oct 21, 2026: a worker buried the marker mid-paragraph
    and line-start-only parsing silently missed it). The last marker
    occurrence whose following JSON parses wins; a marker followed by
    malformed JSON is ignored. Returns {"item", "ts", "state"} or
    None when absent/malformed."""
    if not details:
        return None
    text = str(details)
    starts = []
    idx = text.find(CHECKPOINT_MARKER)
    while idx != -1:
        starts.append(idx)
        idx = text.find(CHECKPOINT_MARKER, idx + len(CHECKPOINT_MARKER))
    decoder = json.JSONDecoder()
    for start in reversed(starts):
        rest = text[start + len(CHECKPOINT_MARKER):].lstrip()
        try:
            data, _end = decoder.raw_decode(rest)
            return {"item": str(data["item"]), "ts": float(data["ts"]),
                    "state": str(data.get("state", ""))}
        except Exception:
            continue
    return None


def extract_checkpoints(tracker_items):
    """Map governor item id -> {"ts", "tracker_id", "state"} from Work
    Tracker entries (the item dicts the tracker's listitems action
    returns). When two entries claim the same governor item, the
    freshest checkpoint wins."""
    out = {}
    for entry in tracker_items or []:
        if not isinstance(entry, dict):
            continue
        cp = parse_checkpoint(entry.get("details"))
        if cp is None:
            continue
        prev = out.get(cp["item"])
        if prev is None or cp["ts"] > prev["ts"]:
            out[cp["item"]] = {"ts": cp["ts"],
                               "tracker_id": entry.get("id"),
                               "state": cp["state"]}
    return out


def _checkpoint_fresh(item, checkpoints, now):
    """True when the item's linked tracker entry carries a checkpoint
    naming this item, younger than CHECKPOINT_FRESH_MINUTES. The link
    is the item's tracker_ref: without it the item gets no checkpoint
    protection, and a checkpoint carried by any other entry confers
    nothing."""
    if not checkpoints:
        return False
    ref = item.get("tracker_ref")
    if ref is None:
        return False
    cp = checkpoints.get(item["id"])
    if not cp:
        return False
    if str(cp.get("tracker_id")) != str(ref):
        return False
    try:
        age = now - float(cp["ts"])
    except (TypeError, ValueError):
        return False
    return -CHECKPOINT_SKEW_SECONDS <= age < CHECKPOINT_FRESH_MINUTES * 60


def find_malformed_checkpoints(store, tracker_items, now=None):
    """Silent-failure visibility (hardening, Oct 21, 2026): the ids of
    running, tracker-linked items whose LINKED entry contains the
    checkpoint marker but yields no valid bound checkpoint for the
    item — unparseable JSON after the marker, a checkpoint naming a
    different item, or a timestamp outside the freshness window (the
    observed live case was exactly one year stale). An entry with NO
    marker at all is not malformation: absence is the ordinary stale
    case and confers nothing, silently by design. Only running items
    are examined; a terminal item's entry is never read."""
    now = time.time() if now is None else now
    by_id = {}
    for entry in tracker_items or []:
        if isinstance(entry, dict) and entry.get("id") is not None:
            by_id[str(entry["id"])] = entry
    checkpoints = extract_checkpoints(tracker_items)
    malformed = []
    for it in store.state["items"].values():
        if it["state"] != "running":
            continue
        ref = it.get("tracker_ref")
        if ref is None:
            continue
        entry = by_id.get(str(ref))
        if entry is None:
            continue
        details = entry.get("details")
        if not details or CHECKPOINT_MARKER not in str(details):
            continue
        if not _checkpoint_fresh(it, checkpoints, now):
            malformed.append(it["id"])
    return sorted(malformed)


def scan_compiler_processes(proc_root="/proc"):
    """Live compiler processes from /proc (by comm name). Evidence for
    the janitor's guards; best-effort and never raises."""
    found = []
    try:
        names = os.listdir(proc_root)
    except Exception:
        return found
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(proc_root, name, "comm")) as f:
                comm = f.read().strip()
        except Exception:
            continue
        if comm in COMPILER_COMMS:
            found.append({"pid": int(name), "comm": comm})
    return found


def build_janitor_snapshot(store, now=None, compiler_alive=False,
                           live_agent_ids=(), checkpoints=None):
    """Admission snapshot for the janitor, derived ONLY from governor
    state plus /proc evidence — never from subagent.list (cron-lineage
    sessions see zero agents; visibility tests Oct 19 and Oct 21, 2026).

    A running item's worker is reported "running" (protected from
    reconciliation) when ANY of these hold:
      - the item started less than JANITOR_PROTECT_MINUTES ago;
      - it is a build item and compiler processes are alive anywhere on
        the VM (they cannot be attributed to one item, so every build
        is protected);
      - its worker id is in live_agent_ids (explicit liveness evidence);
      - its linked Work Tracker entry carries a checkpoint younger
        than CHECKPOINT_FRESH_MINUTES (checkpoints: the map produced
        by extract_checkpoints; see _checkpoint_fresh for the binding
        rules). Only running items are ever listed, so a checkpoint
        can never protect a terminal item or block a close-out;
      - it carries a fresh worker/remote heartbeat on the item itself
        (see _heartbeat_fresh), or it is a direct-build item, whose
        worker never appears in any listing.
    Otherwise the worker is omitted. The snapshot attests
    `"complete": true` in the reconcile sense: every running item was
    evaluated against the protections above, so an omission is a
    considered "no liveness evidence found", never an unexamined gap.
    Reconcile still requires sustained absence past
    running_absent_minutes before interrupting (see _reconcile).
    cron_active is always empty: cron reservations are declared by
    chat passes that can see the crons; janitor admissions are bounded
    by state-derived usage, the load circuit-breaker, and the per-tick
    spawn cap in the janitor's body."""
    now = time.time() if now is None else now
    live = set(live_agent_ids or ())
    agents = []
    for it in store.state["items"].values():
        if it["state"] != "running":
            continue
        wid = it.get("worker_agent_id")
        if not wid:
            continue
        young = (now - (it.get("started_at") or 0)) \
            < JANITOR_PROTECT_MINUTES * 60
        if young or (it["resource"] == "build" and compiler_alive) \
                or wid in live or _is_direct_worker(it) \
                or _heartbeat_fresh(it, checkpoints, now, store.limits):
            agents.append({"agent_id": wid, "status": "running"})
    return {"agents": agents, "cron_active": [], "complete": True,
            "source": "janitor", "generated_at": now}


# ---------- circuit breaker + executability sanity check ----------
# (Oct 24, 2026; see the module docstring for the incident and design)

PLACEHOLDER_MARKER = "(brief not supplied at enqueue)"


def breaker_threshold(store):
    return int(lim(store.limits, "circuit_breaker",
                   "no_progress_threshold", 5))


def _trip_breaker(store, item, now, tripped, error, strikes=None):
    """Fail an item through the circuit breaker: exactly one
    `circuit_breaker` event per item (the item is terminal afterwards,
    so no code path can strike it again)."""
    item["state"] = "failed"
    item["finished_at"] = now
    item["worker_agent_id"] = None
    item["last_error"] = error
    _emit(store, "circuit_breaker", item, now, {"strikes": strikes})
    tripped.append(item["id"])


def _note_no_progress(store, item, now, tripped, kind, sanity_reason=None):
    """Record one strike on an item and trip the breaker when the
    configured threshold is reached. Returns True when the item
    tripped (and is now failed). Two counters, because the signals
    differ: `no_progress_strikes` covers admission-side non-progress
    (kinds "cycle" — a stale admitted reservation that never started
    — and "sanity" — a failed executability check) and is reset when
    a worker actually starts; `worker_failure_strikes` covers kind
    "worker_failure" (a started worker reporting failure/absence) and
    accumulates across attempts, since a start followed by a failure
    is not progress. A sanity trip names the failed check in
    last_error; other trips name the strike count."""
    field = "worker_failure_strikes" if kind == "worker_failure" \
        else "no_progress_strikes"
    item[field] = int(item.get(field, 0)) + 1
    if item[field] < breaker_threshold(store):
        return False
    if kind == "sanity":
        error = "sanity-check: %s" % sanity_reason
    else:
        error = ("circuit-breaker: no progress after %d cycles"
                 % item[field])
    _trip_breaker(store, item, now, tripped, error, strikes=item[field])
    return True


def sanity_check(store, item):
    """Pre-admission executability check (Oct 24, 2026): is this item
    actually runnable as briefed? Returns a short reason string when
    the item is NOT executable, or None when it is. Reservation
    children are never passed here — they are not work items (see
    do_admit). The placeholder test keys on the exact marker text the
    old silent default wrote, so pre-fix placeholder briefs already on
    disk are caught as well as anything flagged at enqueue."""
    try:
        resolve_owner(item.get("owner_chat_id"),
                      item.get("owner_chat_name"),
                      item.get("system_owner"))
    except GovernorError as e:
        # Absent owner keeps the historical reason string; a present
        # but placeholder/malformed/conflicting owner is named invalid.
        return ("missing owner" if str(e).startswith("missing owner")
                else "invalid owner: %s" % e)
    brief_rel = item.get("brief")
    if not brief_rel:
        return "missing brief reference"
    path = brief_rel if os.path.isabs(brief_rel) \
        else os.path.join(store.dir, brief_rel)
    try:
        with open(path) as f:
            text = f.read()
    except Exception:
        return "brief missing or unreadable"
    if PLACEHOLDER_MARKER in text or item.get("brief_placeholder"):
        return "placeholder brief"
    if _brief_owner_metadata is not None:
        meta = _brief_owner_metadata(text)
        if meta:
            try:
                resolve_owner(item.get("owner_chat_id"),
                              item.get("owner_chat_name"),
                              item.get("system_owner"), brief_meta=meta)
            except GovernorError as e:
                return "owner mismatch: %s" % e
    min_bytes = int(lim(store.limits, "circuit_breaker",
                        "min_brief_bytes", 32))
    if len(text.encode("utf-8")) < min_bytes:
        return "brief below minimum substance (%d bytes)" % len(
            text.encode("utf-8"))
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 2:
        return "brief has no body beyond the title line"
    return None


def do_requeue_interrupted(store, now=None, max_attempts=JANITOR_MAX_ATTEMPTS):
    """DESIGN S10 standing rule for interrupted items: below the attempt
    cap an interrupted item returns to queued at its original class; at
    the cap it is failed, so the item reaches a terminal state its owner
    can see instead of sitting interrupted forever."""
    now = time.time() if now is None else now
    store.acquire_lock()
    try:
        _bundle_parent_terminal_cleanup(store, now, [])
        requeued, failed = [], []
        for it in store.state["items"].values():
            if it["state"] != "interrupted":
                continue
            it["worker_agent_id"] = None
            it["started_at"] = None
            it["absent_since"] = None
            strikes = max(int(it.get("no_progress_strikes", 0)),
                          int(it.get("worker_failure_strikes", 0)))
            if strikes >= breaker_threshold(store):
                # Circuit breaker (Oct 24, 2026): an item that has
                # already accumulated the threshold of strikes on
                # either counter is parked failed here instead of
                # requeued, even when its raw attempt count is below
                # the DESIGN S10 cap.
                tripped = []
                _trip_breaker(
                    store, it, now, tripped,
                    "circuit-breaker: no progress after %d cycles"
                    % strikes, strikes=strikes)
                failed.extend(tripped)
            elif int(it.get("attempts", 0)) < int(max_attempts):
                it["state"] = "queued"
                it["finished_at"] = None
                _emit(store, "requeue", it, now,
                      {"via": "janitor_interrupted"})
                requeued.append(it["id"])
            else:
                it["state"] = "failed"
                it["finished_at"] = now
                it["last_error"] = ((it.get("last_error") or "")
                                    + " [janitor: max attempts reached]"
                                    ).strip()
                _emit(store, "failed", it, now,
                      {"via": "janitor_max_attempts"})
                failed.append(it["id"])
        store.state["updated_at"] = now_iso(now)
        store.save_state()
        return {"requeued": requeued, "failed": failed}
    finally:
        store.release_lock()


# ---------- janitor v2: heartbeat, lease, takeover (Oct 22, 2026) ----------

# The refresher beats every ~60s, so a live janitor is never more than
# ~2 minutes stale; 900s of staleness is unambiguous (JANITOR-V2-DESIGN
# S4.1). The takeover guard stops the watchdog from starting a second
# replacement while the first is still coming up.
HEARTBEAT_STALE_SECONDS = 900
TAKEOVER_GUARD_SECONDS = 1800
TAKEOVER_REPORT_AFTER_SECONDS = 600


def _read_json_file(path):
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_json_atomic(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def do_heartbeat_write(store, run_id, state=None, hold=None, workers=None,
                       expires_ts=None, last_scan_ts=None, now=None):
    """The janitor agent's intent record (janitor-heartbeat-state.json).
    Merge semantics: fields not supplied keep their previous values, so
    a turn only states what changed; a different run_id starts a fresh
    record (a new run inherits nothing from its predecessor). `state`
    is collapsed to a single line. Called on every janitor turn."""
    now = time.time() if now is None else now
    existing = _read_json_file(store.heartbeat_state_path)
    if existing is None or existing.get("run_id") != run_id:
        rec = {"run_id": run_id, "state": "", "hold": False, "workers": 0,
               "expires_ts": None, "last_scan_ts": None}
    else:
        rec = dict(existing)
    if state is not None:
        rec["state"] = " ".join(str(state).split())
    if hold is not None:
        rec["hold"] = bool(hold)
    if workers is not None:
        rec["workers"] = int(workers)
    if expires_ts is not None:
        rec["expires_ts"] = float(expires_ts)
    if last_scan_ts is not None:
        rec["last_scan_ts"] = float(last_scan_ts)
    rec["updated_ts"] = now
    _write_json_atomic(store.heartbeat_state_path, rec)
    return rec


def do_heartbeat_beat(store, run_id, now=None, pid=None):
    """One refresher beat: re-publish the agent's state record as the
    watchdog-facing janitor-heartbeat.json, but only while this run is
    still the legitimate janitor. Refuses (returns beat=False with a
    reason) when the state record is missing or names another run, the
    lease names another run (a replacement has taken over), or the
    run's recorded expiry has passed — so a refresher can never keep a
    dead or superseded run looking alive. The refresher shell loop
    exits on the first refusal."""
    now = time.time() if now is None else now
    st = _read_json_file(store.heartbeat_state_path)
    if st is None:
        return {"beat": False, "reason": "no_state_record"}
    if st.get("run_id") != run_id:
        return {"beat": False, "reason": "state_run_mismatch"}
    lease = _read_json_file(store.lease_path)
    if lease is not None and lease.get("run_id") != run_id:
        return {"beat": False, "reason": "superseded"}
    expires = st.get("expires_ts")
    if expires is not None and now > float(expires):
        return {"beat": False, "reason": "expired"}
    hb = {"ts": now, "run_id": run_id,
          "state": st.get("state", ""), "hold": bool(st.get("hold", False)),
          "workers": int(st.get("workers") or 0),
          "state_updated_ts": st.get("updated_ts"),
          "beat_pid": os.getpid() if pid is None else int(pid)}
    _write_json_atomic(store.heartbeat_path, hb)
    return {"beat": True, "ts": now, "run_id": run_id}


def do_heartbeat_read(store, stale_after=HEARTBEAT_STALE_SECONDS, now=None):
    """The watchdog's health probe: presence, freshness and age of
    janitor-heartbeat.json. A missing or unparseable file reads as
    absent (never raises)."""
    now = time.time() if now is None else now
    hb = _read_json_file(store.heartbeat_path)
    if hb is None:
        return {"present": False, "fresh": False, "stale": True,
                "age_seconds": None, "stale_after": stale_after,
                "heartbeat": None}
    try:
        age = now - float(hb.get("ts", 0))
    except (TypeError, ValueError):
        age = float("inf")
    return {"present": True, "fresh": age <= stale_after,
            "stale": age > stale_after, "age_seconds": round(age, 1),
            "stale_after": stale_after, "heartbeat": hb}


def do_janitor_lease(store, action, run_id=None, now=None):
    """Single-janitor ownership (janitor-lease.json). `acquire` takes
    the lease when it is free, already ours, or the current holder is
    provably gone — its heartbeat is stale/absent for its run id, or
    its recorded run expiry has passed. A live holder is never
    displaced: the second janitor yields (JANITOR-V2-DESIGN S5).
    `check` reports ownership and touches updated_ts when we own it.
    `release` removes the lease only for its owner."""
    now = time.time() if now is None else now
    lease = _read_json_file(store.lease_path)
    if action == "status":
        return {"lease": lease}
    if action not in ("acquire", "check", "release"):
        raise GovernorError("unknown lease action %s" % action)
    if not run_id:
        raise GovernorError("lease action %s requires a run id" % action)
    if action == "check":
        owns = lease is not None and lease.get("run_id") == run_id
        if owns:
            lease["updated_ts"] = now
            _write_json_atomic(store.lease_path, lease)
        return {"owns": owns, "lease": lease}
    if action == "release":
        if lease is not None and lease.get("run_id") == run_id:
            try:
                os.remove(store.lease_path)
            except OSError:
                pass
            return {"released": True}
        return {"released": False, "reason": "not_owner", "lease": lease}
    # acquire
    if lease is None or lease.get("run_id") == run_id:
        rec = {"run_id": run_id,
               "acquired_ts": (lease or {}).get("acquired_ts", now),
               "updated_ts": now}
        _write_json_atomic(store.lease_path, rec)
        return {"acquired": True, "lease": rec}
    holder = lease.get("run_id")
    hb = _read_json_file(store.heartbeat_path)
    holder_fresh = False
    if hb is not None and hb.get("run_id") == holder:
        try:
            holder_fresh = (now - float(hb.get("ts", 0))) \
                <= HEARTBEAT_STALE_SECONDS
        except (TypeError, ValueError):
            holder_fresh = False
    st = _read_json_file(store.heartbeat_state_path)
    holder_expired = False
    if st is not None and st.get("run_id") == holder \
            and st.get("expires_ts") is not None:
        holder_expired = now > float(st["expires_ts"])
    if holder_fresh and not holder_expired:
        return {"acquired": False, "reason": "holder_alive", "lease": lease}
    rec = {"run_id": run_id, "acquired_ts": now, "updated_ts": now,
           "previous_run_id": holder}
    _write_json_atomic(store.lease_path, rec)
    return {"acquired": True, "took_over_from": holder, "lease": rec}


def do_janitor_takeover(store, action, by=None, previous_run_id=None,
                        now=None):
    """The watchdog's takeover record (janitor-takeover.json). `read`
    reports the record plus guard state: guard_active within
    TAKEOVER_GUARD_SECONDS of the takeover, and failed_replacement
    when a takeover is older than TAKEOVER_REPORT_AFTER_SECONDS and
    has not yet been reported to Pete (the watchdog separately
    confirms the heartbeat is still stale before reporting).
    `record` starts a fresh record (reported reset); `mark-reported`
    makes the failure report exactly-once per takeover."""
    now = time.time() if now is None else now
    rec = _read_json_file(store.takeover_path)
    if action == "read":
        if rec is None:
            return {"takeover": None, "guard_active": False,
                    "age_seconds": None, "failed_replacement": False}
        try:
            age = now - float(rec.get("ts", 0))
        except (TypeError, ValueError):
            age = float("inf")
        return {"takeover": rec,
                "guard_active": age < TAKEOVER_GUARD_SECONDS,
                "age_seconds": round(age, 1),
                "failed_replacement": bool(
                    age > TAKEOVER_REPORT_AFTER_SECONDS
                    and not rec.get("reported"))}
    if action == "record":
        new = {"ts": now, "by": by or "watchdog",
               "previous_run_id": previous_run_id, "reported": False}
        _write_json_atomic(store.takeover_path, new)
        return {"recorded": True, "takeover": new}
    if action == "mark-reported":
        if rec is None:
            return {"marked": False, "reason": "no_takeover_recorded"}
        rec["reported"] = True
        _write_json_atomic(store.takeover_path, rec)
        return {"marked": True, "takeover": rec}
    raise GovernorError("unknown takeover action %s" % action)


# ---------- operations (each assumes the caller holds the lock, except
# enqueue/admit/started/done/fail which take it themselves) ----------

def _emit(store, event_type, item, now, extra=None):
    ev = {"ts": now_iso(now), "event": event_type, "item": dict(item)}
    if extra:
        ev.update(extra)
    store.append_event(ev)


def _new_id(title, now, items):
    dt = datetime.fromtimestamp(now).astimezone()
    base = "%s-%s-%s" % (dt.strftime("%Y%m%d-%H%M%S"), slugify(title),
                         uuid.uuid4().hex[:4])
    ident, n = base, 2
    while ident in items:
        ident = "%s-%d" % (base, n)
        n += 1
    return ident


BUILD_PRIORITY_MARKER = "<!-- governor:build-priority -->"


def build_priority_block(limits):
    """The standard low-priority instruction appended to build briefs.

    Policy lives in limits.yaml (build_priority section; Pete, Oct 22,
    2026): every build, test, clippy, and codegen command a build-class
    worker runs goes through the governor's wrapper at nice 19 with idle
    I/O scheduling, so builds cannot starve interactive work. Every spawn
    path (chat dispatch and janitor ticks alike) hands the worker the
    stored brief verbatim, so injecting the requirement at enqueue is
    what carries the policy to the worker.
    """
    nice = lim(limits, "build_priority", "build_nice", 19)
    ionice = lim(limits, "build_priority", "build_ionice", "idle")
    wrapper = lim(limits, "build_priority", "wrapper", "bgrun.sh")
    return (
        "\n\n%s\n"
        "## Governor build priority (mandatory)\n\n"
        "Run every build, test, clippy, and codegen command (cargo, npm, "
        "and similar) through the governor's low-priority wrapper, e.g. "
        "`~/workspace/parallelism-governor/%s cargo test`. Policy: "
        "limits.yaml `build_priority` (nice %s, ionice %s). Niceness is "
        "inherited by child processes, so wrapping the top-level command "
        "covers rustc, linkers, and other subprocesses. Do not run "
        "build-class commands unwrapped.\n"
        % (BUILD_PRIORITY_MARKER, wrapper, nice, ionice))


def _with_build_priority(text, limits):
    if BUILD_PRIORITY_MARKER in text:
        return text
    return text.rstrip("\n") + build_priority_block(limits) + "\n"


CONSTRAINED_MARKER = "<!-- governor:constrained-fix -->"


def constrained_fix_block(limits):
    """The standard fast-path instruction appended to constrained-fix briefs.

    Pete, Oct 22, 2026: a constrained fix (criteria in STATUS.md,
    "Constrained-fix fast path"; protocol draft in
    ~/workspace/your_files/llmdil-testing-protocol.md) verifies locally
    with lint only, then runs its full build + gate suite on Prometheus
    via gates_dispatch.py. Injecting the rules into the stored brief at
    enqueue carries them to every spawn path (chat dispatch and janitor
    ticks spawn the stored brief verbatim), exactly like the
    build-priority block above. The policy switch lives in limits.yaml
    (constrained_fix.enabled); do_enqueue refuses --constrained when it
    is off.
    """
    return (
        "\n\n%s\n"
        "## Governor constrained-fix fast path (mandatory)\n\n"
        "This item is classified as a CONSTRAINED FIX. Local verification "
        "on this VM is LINT ONLY:\n\n"
        "- UI changes: in `ui/`, run `npx tsc --noEmit`; run "
        "`npm run smoke` only when a smoke case already covers the "
        "touched view.\n"
        "- Rust changes: `rustfmt --check` on each changed .rs file, "
        "plus `cargo check -p <affected crate>` and "
        "`cargo clippy -p <affected crate> --all-targets -- -D warnings` "
        "- the affected package only.\n"
        "- Docs/comment-only changes: no build commands; read the edited "
        "files back.\n\n"
        "FORBIDDEN locally: full-workspace builds or test suites "
        "(`cargo test --workspace`, `cargo clippy --workspace`, a local "
        "`npm run build` gate, any src-tauri gate run). After lint "
        "passes, push the branch and run the full build + gate suite on "
        "Prometheus via `~/workspace/parallelism-governor/"
        "gates_dispatch.py`; merge-and-release-by-default applies on the "
        "Prometheus result.\n\n"
        "If the diff outgrows the constrained criteria (extra files or "
        "areas, API/schema/dependency changes, behavior beyond the "
        "stated fix), STOP, say so in your report, and follow the full "
        "path in this brief instead.\n"
        % CONSTRAINED_MARKER)


def _with_constrained_fix(text, limits):
    if CONSTRAINED_MARKER in text:
        return text
    return text.rstrip("\n") + constrained_fix_block(limits) + "\n"


def do_enqueue(store, title, cls="P3", resource="auto", owner_chat_id=None,
               owner_chat_name=None, system_owner=None, brief_text=None,
               brief_file=None,
               resume_pointer=None, depends_on=None, idempotency_key=None,
               tracker_ref=None, constrained=False, urgent=None,
               placement_policy=None, remote_host=None,
               fanout=1, now=None, _bundle=None, _bundle_index=None,
               allow_no_brief=False, _reservation=False,
               _parent_brief=None):
    now = time.time() if now is None else now
    if cls not in CLASS_RANK or cls == "P1":
        raise GovernorError("class must be P2, P3 or P4 (P1 bypasses the queue)")
    if resource not in ("build", "light", "auto"):
        raise GovernorError("resource must be build, light or auto")
    if resource == "auto":
        resource = classify_resource(title)
    if placement_policy is not None and placement_policy not in PLACEMENT_POLICIES:
        raise GovernorError("placement_policy must be one of: %s"
                            % ", ".join(PLACEMENT_POLICIES))
    if urgent is not None:
        if urgent not in URGENT_CATEGORIES:
            raise GovernorError(
                "urgent category must be one of: %s"
                % ", ".join(URGENT_CATEGORIES))
        if _bundle is None and fanout and int(fanout) > 1:
            raise GovernorError(
                "urgent work is a single scoped item; "
                "--urgent cannot combine with --fanout")
    if constrained:
        if _bundle is None and fanout and int(fanout) > 1:
            raise GovernorError(
                "a constrained fix is a single scoped item; "
                "--constrained cannot combine with --fanout")
        if not lim(store.limits, "constrained_fix", "enabled", True):
            raise GovernorError(
                "constrained-fix fast path is disabled in limits.yaml "
                "(constrained_fix.enabled)")
    # Dispatch-owner strictness (Dec 16, 2026): resolve the owner from
    # flags and/or brief frontmatter BEFORE the lock, any brief write,
    # or the idempotency shortcut — an ownerless enqueue fails fast
    # here instead of creating an item admission later rejects as
    # "missing owner". Reservation children inherit the parent's
    # already-resolved owner and skip re-resolution.
    resolved_brief_text = brief_text
    if _bundle is None and not _reservation:
        if resolved_brief_text is None and brief_file:
            try:
                with open(brief_file) as f:
                    resolved_brief_text = f.read()
            except OSError as e:
                raise GovernorError("brief file unreadable: %s (%s)"
                                    % (brief_file, e))
        meta = {}
        if resolved_brief_text and _brief_owner_metadata is not None:
            meta = _brief_owner_metadata(resolved_brief_text)
        owner = resolve_owner(owner_chat_id, owner_chat_name,
                              system_owner, brief_meta=meta)
        owner_chat_id = owner["owner_chat_id"]
        owner_chat_name = owner["owner_chat_name"]
        system_owner = owner["system_owner"]
    if _bundle is None and brief_text is None and brief_file is None \
            and not allow_no_brief:
        # Oct 24, 2026: a briefless enqueue used to write the
        # "(brief not supplied at enqueue)" placeholder as the item's
        # brief, creating work no worker could execute. Refuse it; a
        # caller that genuinely needs a placeholder/reservation entry
        # must say so with --allow-no-brief, which flags the item
        # `brief_placeholder` so the sanity check and circuit breaker
        # handle it explicitly. Bundle children never reach this
        # check: they are reservations inheriting the parent's brief
        # by reference (see the fan-out path below).
        raise GovernorError(
            "enqueue requires a brief (--brief-file or --brief-text); "
            "placeholder briefs are not created silently — pass "
            "--allow-no-brief for an explicit placeholder item")
    store.acquire_lock()
    try:
        items = store.state["items"]
        if idempotency_key:
            for it in items.values():
                if (it.get("idempotency_key") == idempotency_key
                        and it["state"] in ("queued", "admitted", "running")):
                    pos = queue_position(store, it["id"], now)
                    return {"id": it["id"], "position": pos,
                            "duplicate": True,
                            "owner_chat_id": it.get("owner_chat_id"),
                            "owner_chat_name": it.get("owner_chat_name"),
                            "system_owner": it.get("system_owner")}
        if fanout and int(fanout) > 1 and _bundle is None:
            parent = do_enqueue(
                store, title, cls=cls, resource="light",
                owner_chat_id=owner_chat_id, owner_chat_name=owner_chat_name,
                system_owner=system_owner,
                brief_text=resolved_brief_text, brief_file=None,
                resume_pointer=resume_pointer, depends_on=depends_on,
                idempotency_key=idempotency_key, tracker_ref=tracker_ref,
                fanout=int(fanout), now=now,
                placement_policy=placement_policy, remote_host=remote_host,
                _bundle="self", allow_no_brief=allow_no_brief)
            # Root cause of the Oct 24, 2026 incident: this loop used
            # to pass brief_text but DROP brief_file, so every child
            # of a --brief-file enqueue (the normal procedure) fell
            # into the placeholder default below and was written a
            # 103-byte "(brief not supplied at enqueue)" brief of its
            # own — indistinguishable from executable work, so admit
            # and the janitor cycled the children forever. Children
            # are slot reservations for the coordinator's own fan-out
            # (the coordinator spawns its workers against the PARENT
            # brief), so they are now created as reservations sharing
            # the parent's brief file by reference; no child brief
            # file is written at all.
            parent_brief = items[parent["id"]]["brief"]
            children = []
            for i in range(int(fanout)):
                child = do_enqueue(
                    store, "%s (child %d of %d)" % (title, i + 1, int(fanout)),
                    cls=cls, resource=resource, owner_chat_id=owner_chat_id,
                    owner_chat_name=owner_chat_name,
                    system_owner=system_owner,
                    resume_pointer=resume_pointer, depends_on=depends_on,
                    placement_policy=placement_policy, remote_host=remote_host,
                    now=now, _bundle=parent["id"], _bundle_index=i,
                    _reservation=True, _parent_brief=parent_brief)
                children.append(child["id"])
            return {"id": parent["id"], "bundle": parent["id"],
                    "children": children,
                    "owner_chat_id": owner_chat_id,
                    "owner_chat_name": owner_chat_name,
                    "system_owner": system_owner,
                    "position": queue_position(store, parent["id"], now)}
        ident = _new_id(title, now, items)
        brief_placeholder = False
        if _reservation:
            # Reservation child: no brief file of its own; the brief
            # reference points at the bundle parent's real brief.
            brief_rel = _parent_brief
        else:
            brief_path = os.path.join(store.briefs_dir, ident + ".md")
            text = resolved_brief_text
            if text is None:
                # Reachable only via the explicit --allow-no-brief
                # opt-in (the top-of-function check refuses the
                # silent case, and reservations never get here). The
                # placeholder text is kept for continuity but the
                # item is flagged, so the sanity check names it and
                # the breaker parks it instead of cycling it.
                text = "# %s\n\n(brief not supplied at enqueue)\n" % title
                brief_placeholder = True
            if not brief_placeholder:
                # Brief lint (Nov 26, 2026): an in-scope brief (output
                # becomes an artifact/UI) must carry Pete's standing
                # artifact instruction. Rejects before the brief file
                # is written or any queue event emitted; fix with
                # brief_lint.py --fix <brief>. Reservations share the
                # parent's brief and are never linted separately.
                if _brief_lint_text is None:
                    raise GovernorError(
                        "brief_lint.py is missing beside governor.py — "
                        "cannot lint brief; restore it")
                ok, reason = _brief_lint_text(text)
                if not ok:
                    raise GovernorError(
                        "enqueue rejected: %s (fix: brief_lint.py --fix "
                        "<brief>)" % reason)
            if resource == "build":
                text = _with_build_priority(text, store.limits)
            if constrained:
                text = _with_constrained_fix(text, store.limits)
            with open(brief_path, "w") as f:
                f.write(text)
            brief_rel = os.path.relpath(brief_path, store.dir)
        item = {
            "id": ident, "title": title, "class": cls, "resource": resource,
            "owner_chat_id": owner_chat_id, "owner_chat_name": owner_chat_name,
            "system_owner": system_owner,
            "brief": brief_rel,
            "resume_pointer": resume_pointer,
            "depends_on": list(depends_on or []),
            "idempotency_key": idempotency_key,
            "tracker_ref": _norm_tracker_ref(tracker_ref),
            "constrained": bool(constrained),
            "urgent": urgent,
            "placement_policy": placement_policy,
            "placement": None, "remote_host": remote_host,
            "remote_slot": None, "remote_lease_slot": None,
            "remote_lease_kind": None, "remote_lease_at": None, "remote_worktree": None,
            "remote_artifact_dir": None, "remote_log_path": None,
            "remote_checkpoint_at": None, "remote_checkpoint_state": None,
            "last_heartbeat_at": None, "last_heartbeat_state": None,
            "absent_since": None,
            "fanout": int(fanout) if _bundle == "self" else 1,
            "bundle": None if _bundle in (None, "self") else _bundle,
            "bundle_parent": _bundle == "self",
            "bundle_index": _bundle_index,
            "reservation": bool(_reservation),
            "executable": not _reservation,
            "brief_placeholder": brief_placeholder,
            "no_progress_strikes": 0,
            "worker_failure_strikes": 0,
            "last_sanity_error": None,
            "state": "queued",
            "enqueued_at": now, "enqueued_iso": now_iso(now),
            "admitted_at": None, "started_at": None, "finished_at": None,
            "worker_agent_id": None, "attempts": 0, "last_error": None,
        }
        items[ident] = item
        _emit(store, "enqueue", item, now)
        store.state["updated_at"] = now_iso(now)
        store.save_state()
        return {"id": ident, "position": queue_position(store, ident, now),
                "owner_chat_id": owner_chat_id,
                "owner_chat_name": owner_chat_name,
                "system_owner": system_owner}
    finally:
        store.release_lock()


def do_set_owner(store, item_id, owner_chat_id=None, owner_chat_name=None,
                 system_owner=None, now=None):
    """Retrofit a dispatch owner onto a live item (Dec 16, 2026) — the
    recovery path for a legacy/corrupt item admission sanity-checks as
    missing/invalid owner, mirroring set-tracker-ref. Terminal items
    are refused. Owner-caused sanity strikes reset; other strikes stay."""
    owner = resolve_owner(owner_chat_id, owner_chat_name, system_owner)
    now = time.time() if now is None else now
    store.acquire_lock()
    try:
        it = store.state["items"].get(item_id)
        if it is None:
            raise GovernorError("unknown item %s" % item_id)
        if it["state"] in TERMINAL:
            raise GovernorError(
                "item %s is %s; set-owner is only for live items"
                % (item_id, it["state"]))
        it["owner_chat_id"] = owner["owner_chat_id"]
        it["owner_chat_name"] = owner["owner_chat_name"]
        it["system_owner"] = owner["system_owner"]
        err = it.get("last_sanity_error") or ""
        if err.startswith(("missing owner", "invalid owner",
                           "owner mismatch")):
            it["last_sanity_error"] = None
            it["no_progress_strikes"] = 0
        _emit(store, "set_owner", it, now, dict(owner))
        store.state["updated_at"] = now_iso(now)
        store.save_state()
        return {"id": item_id, **owner}
    finally:
        store.release_lock()


def queue_position(store, item_id, now):
    items = store.state["items"]
    queued = [it for it in items.values()
              if it["state"] == "queued" and not it.get("reservation")]
    for i, it in enumerate(resolution_order(queued, now, store.limits), 1):
        if it["id"] == item_id:
            return i
    return None


def _bundle_autocomplete(store, now, events_out):
    items = store.state["items"]
    for it in list(items.values()):
        if not it.get("bundle_parent") or it["state"] not in ("admitted", "running"):
            continue
        children = [c for c in items.values() if c.get("bundle") == it["id"]]
        if children and all(c["state"] in TERMINAL for c in children):
            it["state"] = "done"
            it["finished_at"] = now
            _emit(store, "done", it, now, {"via": "bundle_autocomplete"})
            events_out.append(("bundle_done", it["id"]))


def _bundle_parent_terminal_cleanup(store, now, events_out):
    """Reverse of _bundle_autocomplete (Oct 24, 2026): when a bundle
    parent is terminal while children are still queued/admitted and
    were never started, the children must not orphan — the Oct 24
    incident's 6 health-folder children cycled in admission for ~6
    hours after their parent was closed done. Close them with the
    parent (done if the parent is done, failed otherwise). Children
    that actually started are left to their own reconcile path.
    Returns the ids closed."""
    items = store.state["items"]
    closed = []
    for parent in list(items.values()):
        if not parent.get("bundle_parent") \
                or parent["state"] not in TERMINAL:
            continue
        outcome = "done" if parent["state"] == "done" else "failed"
        for child in items.values():
            if child.get("bundle") != parent["id"]:
                continue
            if child["state"] not in ("queued", "admitted"):
                continue
            if child.get("started_at") is not None \
                    or child.get("worker_agent_id"):
                continue
            child["state"] = outcome
            child["finished_at"] = now
            child["admitted_at"] = None
            if outcome == "failed":
                child["last_error"] = "bundle parent %s" % parent["state"]
            _emit(store, outcome, child, now,
                  {"via": "bundle_parent_terminal"})
            events_out.append((outcome, child["id"]))
            closed.append(child["id"])
    return closed


def _reconcile(store, snapshot, now):
    """Compare state against the caller-supplied worker snapshot.
    Returns (interrupted_ids, requeued_ids, breaker_tripped_ids,
    absent_held) where absent_held is [{id, reason, ...}] for running
    items a snapshot omitted but reconcile refused to interrupt.

    Absent-worker rules (Dec 16, 2026 incident — a running worker
    interrupted twice at ~10 minutes old for snapshot absence): an
    omission interrupts a running item ONLY when every gate passes —
    the snapshot attests completeness and is not stale
    (_snapshot_complete), the worker is not a direct-build worker, the
    item is older than JANITOR_PROTECT_MINUTES, no heartbeat on the
    item is fresh, and the absence is sustained: a first complete
    omission only stamps `absent_since` (event `absent_observed`), and
    interruption requires a later complete omission at least
    running_absent_minutes after that stamp. Seeing the worker running
    or a fresh heartbeat clears the stamp (event `absent_cleared`).
    `unknown` status is treated as absence, not as a failure report.
    Explicit done/failed/interrupted statuses are positive sightings
    and close the item at any age, heartbeat or not.

    Circuit breaker (Oct 24, 2026): a worker reporting failure, a
    confirmed sustained absence, or an admitted reservation that goes
    stale without starting records a no-progress strike; at the
    configured threshold the item is failed by the breaker instead of
    cycling again."""
    interrupted, requeued, tripped, held = [], [], [], []
    items = store.state["items"]
    agents = {}
    for a in (snapshot or {}).get("agents", []) or []:
        if not isinstance(a, dict):
            continue
        aid = a.get("agent_id") or a.get("id")
        if aid:
            agents[aid] = (a.get("status") or "").lower()
    checkpoints = (snapshot or {}).get("checkpoints")
    complete, incomplete_reason = _snapshot_complete(snapshot, now)
    stale_min = float(lim(store.limits, "reservations",
                          "admitted_stale_minutes", 5))
    absent_min = float(lim(store.limits, "reservations",
                           "running_absent_minutes", 10))
    for it in items.values():
        wid = it.get("worker_agent_id")
        if it["state"] == "running":
            status = agents.get(wid) if wid else None
            if status in ("done", "completed"):
                _release_remote_slot(it)
                it["state"] = "done"
                it["finished_at"] = now
                it["absent_since"] = None
                _emit(store, "done", it, now, {"via": "reconcile"})
                continue
            if status in ("failed", "interrupted"):
                _release_remote_slot(it)
                it["state"] = "interrupted"
                it["finished_at"] = now
                it["absent_since"] = None
                it["last_error"] = "worker reported %s" % status
                _emit(store, "interrupt", it, now, {"via": "reconcile"})
                if not _note_no_progress(store, it, now, tripped,
                                         "worker_failure"):
                    interrupted.append(it["id"])
                continue
            if status == "running" or _heartbeat_fresh(
                    it, checkpoints, now, store.limits):
                # Positive liveness: any absence stamp is void.
                if it.get("absent_since") is not None:
                    it["absent_since"] = None
                    _emit(store, "absent_cleared", it, now,
                          {"via": "reconcile"})
                continue
            # Absent (or status unknown) with no fresh heartbeat.
            # Every gate below holds the reap and says why.
            if _is_direct_worker(it):
                held.append({"id": it["id"], "reason": "direct_worker"})
                continue
            if not complete:
                held.append({"id": it["id"], "reason": incomplete_reason})
                continue
            started_at = it.get("started_at")
            if started_at is None or \
                    (now - started_at) < JANITOR_PROTECT_MINUTES * 60:
                held.append({"id": it["id"], "reason": "young_worker"})
                continue
            absent_since = it.get("absent_since")
            if absent_since is None or absent_since > now:
                it["absent_since"] = now
                _emit(store, "absent_observed", it, now,
                      {"via": "reconcile_absent"})
                held.append({"id": it["id"], "reason": "absent_grace",
                             "absent_since": now,
                             "eligible_at": now + absent_min * 60})
                continue
            if (now - absent_since) < absent_min * 60:
                held.append({"id": it["id"], "reason": "absent_grace",
                             "absent_since": absent_since,
                             "eligible_at": absent_since
                             + absent_min * 60})
                continue
            _release_remote_slot(it)
            it["state"] = "interrupted"
            it["finished_at"] = now
            it["absent_since"] = None
            it["last_error"] = ("worker absent from complete snapshots "
                                "since %s" % now_iso(absent_since))
            _emit(store, "interrupt", it, now,
                  {"via": "reconcile_absent",
                   "absent_since": absent_since})
            if not _note_no_progress(store, it, now, tripped,
                                     "worker_failure"):
                interrupted.append(it["id"])
        elif it["state"] == "admitted":
            live = wid is not None and agents.get(wid) == "running"
            if not live and it.get("admitted_at") is not None \
                    and (now - it["admitted_at"]) > stale_min * 60:
                if it.get("started_at") is None and _note_no_progress(
                        store, it, now, tripped, "cycle"):
                    continue  # breaker tripped: failed, not requeued
                _release_remote_slot(it)
                it["state"] = "queued"
                it["admitted_at"] = None
                it["worker_agent_id"] = None
                it["absent_since"] = None
                _emit(store, "requeue", it, now, {"via": "stale_reservation"})
                requeued.append(it["id"])
    return interrupted, requeued, tripped, held

def do_admit(store, snapshot, now=None, load1=None,
             block_resources=frozenset()):
    """One admission pass. Returns a result dict; the caller spawns the
    admitted items outside this call. Resources in block_resources are
    treated as fully occupied for this pass (the janitor's unexplained-
    compiler guard blocks "build" this way) while other resources are
    admitted normally.

    Two lanes, resolved in this order (urgent work: Pete, Oct 23,
    2026). The URGENT lane admits items carrying a qualifying urgent
    category against the urgent slot pool only — the build/light/
    total caps and the load circuit breaker do not bind them, so an
    urgent item admits even in a pass where the breaker is tripped.
    Unfinished dependencies and a per-pass resource block still bind
    them: both are correctness/safety constraints, not capacity. The
    pre-admission executability sanity check (Oct 24, 2026) binds both
    lanes for the same reason — an item whose brief is missing or a
    placeholder is not executable however urgent it is. The
    NON-URGENT lane then runs only when the breaker is untripped,
    against budgets that exclude urgent occupancy — with one
    exception: new build admissions are capped by build_admission_cap
    (build slots minus active urgent items), so urgent occupancy
    throttles build intake while never touching light intake."""
    started = time.monotonic()
    now = time.time() if now is None else now
    load1 = read_loadavg() if load1 is None else load1
    store.acquire_lock()
    try:
        interrupted, requeued, tripped, absent_held = _reconcile(
            store, snapshot, now)
        _bundle_autocomplete(store, now, [])
        _bundle_parent_terminal_cleanup(store, now, [])
        threshold = float(lim(store.limits, "circuit_breaker",
                               "loadavg_threshold", 5.0))
        breaker = load1 > threshold
        admitted = []
        urgent_admitted = []
        items = store.state["items"]
        u_all = usage(items, snapshot, store.limits)
        u_norm = usage(items, snapshot, store.limits, exclude_urgent=True)
        urgent_slots = int(lim(store.limits, "budgets", "urgent_slots", 0))
        total_cap = int(lim(store.limits, "budgets", "total_workers", 5))
        # Pre-admission executability sanity check (Oct 24, 2026):
        # reservation children are not work items and never enter
        # admission; every other queued, deps-ready candidate is
        # checked before either lane may promote it. A failing item
        # stays queued with the failure on its record and in this
        # result, and takes a no-progress strike; at the breaker
        # threshold it is parked failed with a sanity-check error
        # instead of being re-examined forever.
        sanity_failed = []
        candidates = [it for it in items.values()
                      if it["state"] == "queued"
                      and not it.get("reservation")
                      and deps_done(it, items)]
        queued = []
        for it in candidates:
            reason = sanity_check(store, it)
            if reason is None:
                it["last_sanity_error"] = None
                queued.append(it)
                continue
            it["last_sanity_error"] = reason
            _note_no_progress(store, it, now, tripped, "sanity",
                              sanity_reason=reason)
            sanity_failed.append(
                {"id": it["id"], "reason": reason,
                 "strikes": int(it.get("no_progress_strikes", 0))})
        queued.sort(key=lambda it: promotion_key(it, now, store.limits))

        placements = {}
        remote_cfg = remote_config(store.limits)
        remote_capacity = int(remote_cfg.get("capacity", 0))
        remote_avail, _remote_health = remote_available(snapshot, store.limits)

        def _placement_for(it, urgent_lane):
            if it["resource"] != "build":
                return "local"
            policy = effective_placement_policy(store, it)
            local_ok = True
            if not urgent_lane:
                if breaker or "build" in block_resources:
                    local_ok = False
                elif u_norm["total"] + 1 > total_cap:
                    local_ok = False
                elif u_all["build"] + 1 > build_admission_cap(u_all, store.limits):
                    local_ok = False
            elif "build" in block_resources:
                local_ok = False
            remote_ok = (remote_avail and remote_capacity > 0
                         and "remote_build" not in block_resources
                         and u_all["remote_build"] + 1 <= remote_capacity)
            order = {"remote_first": ("remote", "local"),
                     "local_first": ("local", "remote"),
                     "remote_only": ("remote",),
                     "local_only": ("local",)}[policy]
            for place in order:
                if place == "remote" and remote_ok:
                    return "remote"
                if place == "local" and local_ok:
                    return "local"
            return None

        def _admit(it, urgent_lane, placement="local"):
            it["state"] = "admitted"
            it["admitted_at"] = now
            it["attempts"] += 1
            it["placement"] = placement if it["resource"] == "build" else None
            if placement == "remote":
                used_slots = {int(x.get("remote_slot") or x.get("remote_lease_slot")) for x in items.values()
                              if x["state"] in ("admitted", "running")
                              and (x.get("remote_slot") or x.get("remote_lease_slot"))}
                slot = next((n for n in range(1, remote_capacity + 1)
                             if n not in used_slots), None)
                it["remote_slot"] = slot
                it["remote_host"] = it.get("remote_host") or remote_cfg.get("host_name")
                slug = slugify(it["title"]) or it["id"]
                wt_root = str(remote_cfg.get("worktree_root") or "").rstrip("\\/")
                art_root = str(remote_cfg.get("artifact_root") or "").rstrip("\\/")
                sep = "\\" if "\\" in wt_root else "/"
                it["remote_worktree"] = sep.join(
                    [x for x in (wt_root, slug, it["id"]) if x])
                it["remote_artifact_dir"] = sep.join(
                    [x for x in (art_root, it["id"]) if x])
                it["remote_log_path"] = it["remote_artifact_dir"] + sep + "build.log"
                u_all["remote_build"] += 1
                if not urgent_lane:
                    u_norm["remote_build"] += 1
            else:
                u_all[it["resource"]] += 1
                u_all["total"] += 1
                if not urgent_lane:
                    u_norm[it["resource"]] += 1
                    u_norm["total"] += 1
            if urgent_lane:
                u_all["urgent"] += 1
                urgent_admitted.append(it["id"])
            placements[it["id"]] = {
                "placement": it.get("placement"),
                "policy": effective_placement_policy(store, it),
                "host": it.get("remote_host") if placement == "remote" else None,
                "slot": it.get("remote_slot"),
                "worktree": it.get("remote_worktree"),
                "artifact_dir": it.get("remote_artifact_dir"),
                "log_path": it.get("remote_log_path"),
            }
            if it.get("bundle_parent"):
                # Reserve the fan-out slots in this pass's accounting
                # too (usage() counts them from state on later
                # passes): each reservation child holds one slot of
                # its resource class while the parent is active.
                for child in items.values():
                    if child.get("bundle") == it["id"] \
                            and child.get("reservation") \
                            and child["state"] not in TERMINAL:
                        if placement == "remote":
                            u_all["remote_build"] += 1
                            if not urgent_lane:
                                u_norm["remote_build"] += 1
                        else:
                            u_all[child["resource"]] += 1
                            u_all["total"] += 1
                            if not urgent_lane:
                                u_norm[child["resource"]] += 1
                                u_norm["total"] += 1
            _emit(store, "admit", it, now)
            admitted.append(it["id"])

        # Urgent lane first: urgent admissions resolve before any
        # non-urgent admission in the same pass, breaker or not.
        for it in queued:
            if not is_urgent(it):
                continue
            if u_all["urgent"] + 1 <= urgent_slots:
                place = _placement_for(it, True)
                if place is not None:
                    _admit(it, True, place)
        for it in queued:
            if is_urgent(it) or it["state"] != "queued":
                continue
            if it["resource"] == "build":
                place = _placement_for(it, False)
                if place is None:
                    continue
                _admit(it, False, place)
            else:
                light_threshold = float(lim(store.limits, "circuit_breaker", "light_loadavg_threshold", threshold))
                if breaker or load1 > light_threshold or it["resource"] in block_resources:
                    continue
                if not fits(it, u_norm, store.limits):
                    continue
                _admit(it, False, "local")
        store.state["updated_at"] = now_iso(now)
        store.save_state()
        duration = time.monotonic() - started
        result = {"admitted": admitted, "urgent_admitted": urgent_admitted,
                  "interrupted": interrupted, "absent_held": absent_held,
                  "snapshot_complete": _snapshot_complete(snapshot, now)[0],
                  "requeued": requeued, "circuit_breaker": breaker,
                  "sanity_failed": sanity_failed,
                  "circuit_breaker_tripped": tripped,
                  "blocked_resources": sorted(block_resources),
                  "placements": placements,
                  "remote_build": remote_status(store, snapshot, now),
                  "load1": load1, "duration_s": round(duration, 6)}
        store.record_pass(duration, len(admitted))
        return result
    finally:
        store.release_lock()


def do_started(store, item_id, worker_agent_id, now=None, tracker_ref=None):
    now = time.time() if now is None else now
    store.acquire_lock()
    try:
        it = store.state["items"].get(item_id)
        if it is None:
            raise GovernorError("unknown item %s" % item_id)
        if it["state"] != "admitted":
            raise GovernorError("item %s is %s, not admitted"
                                % (item_id, it["state"]))
        it["state"] = "running"
        it["worker_agent_id"] = worker_agent_id
        it["started_at"] = now
        it["absent_since"] = None
        it["last_heartbeat_at"] = now
        # A worker starting cures admission-side non-progress
        # (Oct 24, 2026): reset the no-progress strikes and clear any
        # recorded sanity failure. Worker-failure strikes are NOT
        # reset — they accumulate across attempts by design, because
        # a start followed by a failure is not progress.
        it["no_progress_strikes"] = 0
        it["last_sanity_error"] = None
        if tracker_ref is not None:
            it["tracker_ref"] = _norm_tracker_ref(tracker_ref)
        _emit(store, "start", it, now)
        store.state["updated_at"] = now_iso(now)
        store.save_state()
        return {"id": item_id, "state": "running"}
    finally:
        store.release_lock()


def do_set_tracker_ref(store, item_id, tracker_ref, now=None):
    """Retrofit (Oct 21, 2026): set/refresh an existing item's Work
    Tracker link after enqueue — the checkpoint build made tracker_ref
    settable only at enqueue/started, but items enqueued before their
    tracker entry existed (e.g. the two LLMdil relaunches) had no way
    to gain checkpoint protection. Allowed on queued/admitted/running
    items; terminal items are refused (their checkpoints could never
    be read, and rewriting a closed record would corrupt the log's
    meaning). Goes through the normal event/state machinery, so the
    value survives a rebuild like every other field."""
    now = time.time() if now is None else now
    store.acquire_lock()
    try:
        it = store.state["items"].get(item_id)
        if it is None:
            raise GovernorError("unknown item %s" % item_id)
        if it["state"] not in ("queued", "admitted", "running"):
            raise GovernorError(
                "item %s is %s; tracker_ref can only be set on a "
                "queued, admitted or running item"
                % (item_id, it["state"]))
        it["tracker_ref"] = _norm_tracker_ref(tracker_ref)
        _emit(store, "set_tracker_ref", it, now,
              {"tracker_ref": it["tracker_ref"]})
        store.state["updated_at"] = now_iso(now)
        store.save_state()
        return {"id": item_id, "state": it["state"],
                "tracker_ref": it["tracker_ref"]}
    finally:
        store.release_lock()


def do_checkpoint_line(store, item_id, state, now=None):
    """Generate the fully-formed GOVERNOR-CHECKPOINT line for an item
    (hardening, Oct 21, 2026). The worker's side of the checkpoint
    convention is reduced to copy-and-append: the item id comes from
    the item's own record and `ts` from the system clock here, so a
    worker can no longer hand-type a wrong id, bury the format by
    hand, or compute a stale timestamp — the three failure modes
    observed live on Oct 21, 2026. Refuses unknown items, terminal
    items (their checkpoints could never be read), and items with no
    tracker_ref (no entry exists to carry the line). Read-only: no
    event is emitted and no state changes."""
    now = time.time() if now is None else now
    it = store.state["items"].get(item_id)
    if it is None:
        raise GovernorError("unknown item %s" % item_id)
    if it["state"] in TERMINAL:
        raise GovernorError(
            "item %s is %s; checkpoints are only for live items"
            % (item_id, it["state"]))
    if it.get("tracker_ref") is None:
        raise GovernorError(
            "item %s has no tracker_ref; link it first "
            "(enqueue/started --tracker-ref, or set-tracker-ref)"
            % item_id)
    payload = {"item": item_id, "ts": int(now), "state": str(state)}
    return "%s %s" % (CHECKPOINT_MARKER, json.dumps(payload))


def do_set_placement_policy(store, policy, now=None):
    if policy not in PLACEMENT_POLICIES:
        raise GovernorError("placement_policy must be one of: %s"
                            % ", ".join(PLACEMENT_POLICIES))
    now = time.time() if now is None else now
    store.acquire_lock()
    try:
        settings = store.state.setdefault("settings", {})
        settings["placement_policy"] = policy
        store.append_event({"type": "set_placement_policy", "ts": now,
                            "placement_policy": policy})
        store.state["updated_at"] = now_iso(now)
        store.save_state()
        return {"placement_policy": policy,
                "remote_build": remote_status(store, None, now)}
    finally:
        store.release_lock()


def do_worker_heartbeat(store, item_id, state=None, now=None):
    """Generic liveness heartbeat for ANY running/admitted item
    (Dec 16, 2026): tracker checkpoints need a tracker_ref and
    remote-heartbeat needs remote placement, which left ordinary
    local/light workers with no way to prove liveness past the
    60-minute blanket. A heartbeat younger than
    CHECKPOINT_FRESH_MINUTES protects the item in the janitor
    snapshot and in reconcile exactly like a tracker checkpoint, and
    clears any absence stamp. Workers should beat every ~5 minutes
    during long quiet phases."""
    now = time.time() if now is None else now
    store.acquire_lock()
    try:
        it = store.state["items"].get(item_id)
        if it is None:
            raise GovernorError("unknown item %s" % item_id)
        if it["state"] in TERMINAL:
            raise GovernorError(
                "item %s is %s; heartbeats are only for live items"
                % (item_id, it["state"]))
        it["last_heartbeat_at"] = now
        it["last_heartbeat_state"] = state
        it["absent_since"] = None
        _emit(store, "worker_heartbeat", it, now, {"state": state})
        store.state["updated_at"] = now_iso(now)
        store.save_state()
        return {"id": item_id, "heartbeat_at": now_iso(now),
                "state": state}
    finally:
        store.release_lock()


def do_remote_heartbeat(store, item_id, state=None, now=None):
    now = time.time() if now is None else now
    store.acquire_lock()
    try:
        it = store.state["items"].get(item_id)
        if it is None:
            raise GovernorError("unknown item %s" % item_id)
        if it.get("placement") != "remote" and not has_remote_lease(it):
            raise GovernorError("item %s is not remote-placed or leased" % item_id)
        it["remote_checkpoint_at"] = now
        it["remote_checkpoint_state"] = state
        it["last_heartbeat_at"] = now
        it["last_heartbeat_state"] = state
        it["absent_since"] = None
        _emit(store, "remote_heartbeat", it, now, {"state": state})
        store.state["updated_at"] = now_iso(now)
        store.save_state()
        return {"id": item_id, "remote_slot": it.get("remote_slot") or it.get("remote_lease_slot"),
                "checkpoint_at": now_iso(now), "state": state}
    finally:
        store.release_lock()


DIRECT_BUILD_KINDS = ("compile", "build", "test", "ota", "flash", "deploy", "remote-ssh", "other")

def do_direct_build(store, title, kind="build", cls="P2", owner_chat_id=None,
                    owner_chat_name=None, system_owner=None,
                    brief_file=None, brief_text=None, worker=None,
                    placement_policy=None, snapshot=None, now=None, load1=None):
    """Record a chat-agent-direct build/OTA/flash/deploy command.

    Enqueue + admit + started in one call so a single direct command
    (e.g. ESPHome OTA over SSH) consumes exactly one build slot:
    remote_build when placed remote, local build otherwise. Remote
    placement never consumes local build/total budgets. Caller must
    heartbeat (remote-heartbeat) and close done/fail.
    """
    if kind not in DIRECT_BUILD_KINDS:
        raise GovernorError("direct kind must be one of: %s" % ", ".join(DIRECT_BUILD_KINDS))
    now = time.time() if now is None else now
    # A supplied brief file is the brief (its frontmatter may carry the
    # owner); only synthesize the stub brief when none was supplied.
    # Owner strictness is do_enqueue's: no owner, no slot record.
    text = brief_text
    if text is None and not brief_file:
        text = ("# %s\n\nDirect %s command recorded under governor. "
                "Heartbeat while running; close done/fail at end.\n"
                % (title, kind))
    enq = do_enqueue(store, title, cls=cls, resource="build",
                     owner_chat_id=owner_chat_id,
                     owner_chat_name=owner_chat_name,
                     system_owner=system_owner, brief_file=brief_file,
                     brief_text=text, placement_policy=placement_policy, now=now)
    item_id = enq["id"]
    store.acquire_lock()
    try:
        it = store.state["items"][item_id]
        it["direct_build"] = True
        it["direct_kind"] = kind
        store.save_state()
    finally:
        store.release_lock()
    adm = do_admit(store, snapshot or {"agents": [], "cron_active": []},
                   now=now, load1=load1)
    if item_id not in adm["admitted"]:
        return {"id": item_id, "state": "queued", "direct_build": True,
                "direct_kind": kind, "admitted": False,
                "remote_build": adm["remote_build"]}
    do_started(store, item_id, worker or "direct:chat", now=now)
    it = store.state["items"][item_id]
    return {"id": item_id, "state": "running", "direct_build": True,
            "direct_kind": kind, "admitted": True,
            "placement": it.get("placement"), "remote_slot": it.get("remote_slot"),
            "remote_host": it.get("remote_host"),
            "worktree": it.get("remote_worktree"),
            "artifact_dir": it.get("remote_artifact_dir"),
            "log_path": it.get("remote_log_path"),
            "remote_build": remote_status(store, snapshot, now)}


def do_remote_lease(store, item_id, kind="build", now=None):
    if kind not in DIRECT_BUILD_KINDS:
        raise GovernorError("lease kind must be one of: %s" % ", ".join(DIRECT_BUILD_KINDS))
    now = time.time() if now is None else now
    store.acquire_lock()
    try:
        it = store.state["items"].get(item_id)
        if it is None: raise GovernorError("unknown item %s" % item_id)
        if it["state"] not in ("admitted", "running"):
            raise GovernorError("item %s is %s, not active" % (item_id, it["state"]))
        if it.get("placement") == "remote" or has_remote_lease(it):
            return {"id": item_id, "leased": True, "remote_slot": it.get("remote_slot") or it.get("remote_lease_slot"), "kind": it.get("remote_lease_kind") or kind, "resource": it["resource"]}
        cfg = remote_config(store.limits); capacity = int(cfg.get("capacity", 0))
        if not cfg.get("available") or capacity <= 0:
            return {"id": item_id, "leased": False, "reason": "remote unavailable", "resource": it["resource"]}
        used = {int(x.get("remote_slot") or x.get("remote_lease_slot")) for x in store.state["items"].values() if x["state"] in ("admitted","running") and (x.get("remote_slot") or x.get("remote_lease_slot"))}
        slot = next((n for n in range(1, capacity+1) if n not in used), None)
        if slot is None:
            return {"id": item_id, "leased": False, "reason": "remote build slots full", "resource": it["resource"]}
        it["remote_lease_slot"] = slot; it["remote_lease_kind"] = kind; it["remote_lease_at"] = now
        it["remote_host"] = it.get("remote_host") or cfg.get("host_name")
        _emit(store, "remote_lease", it, now, {"kind": kind, "slot": slot})
        store.state["updated_at"] = now_iso(now); store.save_state()
        return {"id": item_id, "leased": True, "remote_slot": slot, "kind": kind, "resource": it["resource"], "host": it["remote_host"]}
    finally: store.release_lock()

def do_remote_release(store, item_id, now=None):
    now = time.time() if now is None else now
    store.acquire_lock()
    try:
        it = store.state["items"].get(item_id)
        if it is None: raise GovernorError("unknown item %s" % item_id)
        slot = it.get("remote_lease_slot")
        it["remote_lease_slot"] = None; it["remote_lease_kind"] = None; it["remote_lease_at"] = None
        _emit(store, "remote_release", it, now, {"slot": slot})
        store.state["updated_at"] = now_iso(now); store.save_state()
        return {"id": item_id, "released": bool(slot), "remote_slot": slot, "resource": it["resource"]}
    finally: store.release_lock()

def do_migrate_work_distribution(store, now=None):
    """Convert active non-direct build sessions that are agent work to
    light/local; they lease remote slots only for build execution."""
    now = time.time() if now is None else now; migrated=[]
    store.acquire_lock()
    try:
        for it in store.state["items"].values():
            if it["state"] in ("admitted","running") and it.get("resource")=="build" and not it.get("direct_build") and classify_resource(it.get("title"))=="light":
                _release_remote_slot(it); it["resource"]="light"; migrated.append(it["id"])
                _emit(store, "work_distribution_migration", it, now, {"resource":"light"})
        store.state["updated_at"]=now_iso(now); store.save_state()
        return {"migrated": migrated, "count": len(migrated)}
    finally: store.release_lock()

def do_close(store, item_id, outcome, error=None, now=None):
    now = time.time() if now is None else now
    store.acquire_lock()
    try:
        it = store.state["items"].get(item_id)
        if it is None:
            raise GovernorError("unknown item %s" % item_id)
        if it["state"] in TERMINAL:
            raise GovernorError("item %s already %s" % (item_id, it["state"]))
        _release_remote_slot(it)
        it["state"] = outcome
        it["finished_at"] = now
        if error:
            it["last_error"] = error
        _emit(store, outcome, it, now)
        if it.get("bundle_parent"):
            _bundle_parent_terminal_cleanup(store, now, [])
        _bundle_autocomplete(store, now, [])
        store.state["updated_at"] = now_iso(now)
        store.save_state()
        return {"id": item_id, "state": outcome}
    finally:
        store.release_lock()


# ---------- status ----------

def status_text(store, now=None, load1=None):
    now = time.time() if now is None else now
    load1 = read_loadavg() if load1 is None else load1
    limits = store.limits
    items = store.state["items"]
    u = usage(items, None, limits)
    rs = remote_status(store, None, now)
    lines = []
    lines.append("Parallelism governor status (%s)" % now_iso(now))
    lines.append("Limits: Build remote %d | local %d, Light %d, Total %d, urgent %d | load1 %.2f "
                 "(light guard %.1f, circuit breaker at %.1f) | aging +1 class per %s min, cap %s"
                 % (rs["capacity"],
                    lim(limits, "budgets", "build_slots", 1),
                    lim(limits, "budgets", "light_slots", 4),
                    lim(limits, "budgets", "total_workers", 5),
                    lim(limits, "budgets", "urgent_slots", 0),
                    load1,
                    float(lim(limits, "circuit_breaker", "light_loadavg_threshold", 12.0)),
                    float(lim(limits, "circuit_breaker", "loadavg_threshold", 5.0)),
                    lim(limits, "aging", "promote_after_minutes", 60),
                    lim(limits, "aging", "cap_class", "P2")))
    lines.append("Remote build: %d/%d used, %d free | policy %s | host %s %s"
                 % (rs["used"], rs["capacity"], rs["free"],
                    rs["placement_policy"], rs["host"]["name"],
                    "available" if rs["host"]["available"] else "unavailable"))
    gates = limits.get("gates", {})
    lines.append("Gates: janitor cron %s; interim AGENTS.md cap %s"
                 % ("ACTIVE" if gates.get("janitor_cron_active") else "NOT active",
                    "IN FORCE" if gates.get("interim_cap_in_force") else "retired"))
    active = [it for it in items.values() if it["state"] in ("admitted", "running")]
    active.sort(key=lambda it: (it["state"], it.get("started_at") or 0))
    lines.append("Running/admitted (%d workers: Build remote %d/%d | local %d/%d, Light %d/%d, Total %d/%d, urgent %d/%d):"
                 % (len(active), u["remote_build"], rs["capacity"],
                    u["build"], lim(limits, "budgets", "build_slots", 1),
                    u["light"], lim(limits, "budgets", "light_slots", 4),
                    u["total"], lim(limits, "budgets", "total_workers", 5),
                    u["urgent"], lim(limits, "budgets", "urgent_slots", 0)))
    for it in active:
        since = it.get("started_at") or it.get("admitted_at") or now
        tag = " URGENT:%s" % it["urgent"] if is_urgent(it) else ""
        place = (" remote slot %s" % it.get("remote_slot")) if it.get("placement") == "remote" else ((" remote-lease:%s slot %s" % (it.get("remote_lease_kind"), it.get("remote_lease_slot"))) if has_remote_lease(it) else (" local" if it["resource"] == "build" else ""))
        direct = " direct:%s" % it.get("direct_kind") if it.get("direct_build") else ""
        if it.get("absent_since"):
            direct += " absent-since:%s" % now_iso(it["absent_since"])
        lines.append("  - [%s %s %s%s%s%s] %s — %s — %d min — %s"
                     % (it["state"], it["class"], it["resource"], place, direct, tag,
                        it["title"],
                        it["id"], max(0, int((now - since) / 60)),
                        it.get("owner_chat_name") or it.get("owner_chat_id") or "?"))
    if not active:
        lines.append("  (none)")
    queued = [it for it in items.values()
              if it["state"] == "queued" and not it.get("reservation")]
    lines.append("Queued (%d, in admission order):" % len(queued))
    for i, it in enumerate(resolution_order(queued, now, limits), 1):
        eff = rank_name(effective_rank(it, now, limits))
        blocked = "" if deps_done(it, items) else " [blocked: deps]"
        tag = " URGENT:%s" % it["urgent"] if is_urgent(it) else ""
        lines.append("  %d. [%s eff %s %s%s] %s — %s%s"
                     % (i, it["class"], eff, it["resource"], tag,
                        it["title"],
                        it["id"], blocked))
    if not queued:
        lines.append("  (none)")
    durations = store.pass_durations()
    if durations:
        recent = ", ".join("%.3fs" % d for d in durations[-5:])
        lines.append("Recent admission passes: %s | p95 %.3fs | lock-steal "
                     "threshold %.1fs"
                     % (recent, percentile(durations, 95),
                        store.steal_threshold()))
    else:
        lines.append("Recent admission passes: none recorded yet | lock-steal "
                     "threshold %.1fs (floor; no measured passes)"
                     % store.steal_threshold())
    done24 = sum(1 for it in items.values()
                 if it["state"] == "done" and it.get("finished_at")
                 and now - it["finished_at"] < 86400)
    failed = sum(1 for it in items.values() if it["state"] == "failed")
    lines.append("Done in last 24h: %d | Failed (all time): %d" % (done24, failed))
    return "\n".join(lines)


# ---------- CLI ----------

def _load_snapshot(path):
    if path is None:
        return {"agents": [], "cron_active": []}
    raw = sys.stdin.read() if path == "-" else open(path).read()
    data = json.loads(raw)
    if isinstance(data, list):
        return {"agents": data, "cron_active": []}
    return data


def _load_tracker_entries(path):
    """Unwrap a Work Tracker listitems result file (or a bare items
    list) into the entry dicts extract_checkpoints consumes."""
    with open(path) as f:
        raw = json.load(f)
    if isinstance(raw, dict):
        return (raw.get("data") or {}).get("items") or raw.get("items") or []
    return raw


def main(argv=None):
    ap = argparse.ArgumentParser(prog="governor.py",
                                 description="Parallelism governor (DESIGN.md)")
    ap.add_argument("--dir", default=BASE_DIR, help="governor directory")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("enqueue")
    p.add_argument("--title", required=True)
    p.add_argument("--class", dest="cls", default="P3", choices=["P2", "P3", "P4"])
    p.add_argument("--resource", default="auto", choices=["build", "light", "auto"], help="auto: agent session light/local; build only actual execution")
    p.add_argument("--owner-chat-id",
                   help="dispatch owner chat id (required unless "
                        "--owner-chat-name, --system-owner, or brief "
                        "frontmatter supplies the owner)")
    p.add_argument("--owner-chat-name",
                   help="dispatch owner chat name, e.g. the Home "
                        "Assistant chat for HA work")
    p.add_argument("--system-owner",
                   help="explicit system owner for janitor/refill "
                        "maintenance no chat owns (stored as "
                        "system_owner + owner_chat_name system:<name>); "
                        "cannot combine with owner-chat flags")
    p.add_argument("--brief-text")
    p.add_argument("--brief-file")
    p.add_argument("--resume-pointer")
    p.add_argument("--depends-on", action="append", default=[])
    p.add_argument("--idempotency-key")
    p.add_argument("--tracker-ref",
                   help="Work Tracker entry id this item is linked to "
                        "(enables checkpoint protection)")
    p.add_argument("--constrained", action="store_true",
                   help="classify as a constrained fix: injects the "
                        "fast-path block (local lint only, full gates on "
                        "Prometheus) into the brief; criteria in STATUS.md")
    p.add_argument("--urgent", choices=list(URGENT_CATEGORIES),
                   default=None,
                   help="classify as urgent work in this qualifying "
                        "category (Pete, Oct 23 2026): the item admits "
                        "into the dedicated urgent slots regardless of "
                        "the build/light/total caps and the load "
                        "circuit breaker; normal features and ordinary "
                        "bug reports must not be marked urgent")
    p.add_argument("--placement-policy", choices=list(PLACEMENT_POLICIES),
                   default=None,
                   help="per-job build placement override: remote_first, "
                        "local_first, remote_only, or local_only")
    p.add_argument("--remote-host",
                   help="remote build host name (default from limits.yaml)")
    p.add_argument("--fanout", type=int, default=1)
    p.add_argument("--allow-no-brief", action="store_true",
                   help="create an explicitly flagged placeholder item "
                        "without a brief (Oct 24 2026: briefless "
                        "enqueues are otherwise refused; placeholder "
                        "items fail the pre-admission sanity check and "
                        "are parked by the circuit breaker)")

    p = sub.add_parser("admit")
    p.add_argument("--snapshot", help="JSON snapshot file from the worker "
                                     "listing ('-' for stdin); omit for an "
                                     "empty snapshot. Set complete:true + "
                                     "generated_at ONLY for a global, "
                                     "unfiltered listing — an incomplete "
                                     "snapshot never interrupts a running "
                                     "worker for absence")
    p.add_argument("--block-remote-build", action="store_true",
                   help="treat remote build capacity as unavailable this pass")
    p.add_argument("--block-build", action="store_true",
                   help="treat build capacity as fully occupied this pass "
                        "(janitor unexplained-compiler guard)")

    p = sub.add_parser("janitor-snapshot")
    p.add_argument("--out", help="also write the snapshot JSON to this file")
    p.add_argument("--checkpoints",
                   help="JSON file of extracted checkpoints (output of "
                        "extract-checkpoints); fresh checkpoints protect "
                        "their running items")
    p.add_argument("--tracker-json",
                   help="file holding the Work Tracker listitems result "
                        "JSON (or a bare items list); when given, the "
                        "diagnostics also report checkpoint_malformed: "
                        "running tracker-linked items whose linked entry "
                        "carries the marker but no valid bound checkpoint")

    p = sub.add_parser("checkpoint-line")
    p.add_argument("--id", required=True)
    p.add_argument("--state", required=True,
                   help="one-line state text for the checkpoint; the "
                        "item id and timestamp are generated, never "
                        "supplied by the caller")

    p = sub.add_parser("extract-checkpoints")
    p.add_argument("--tracker-json", required=True,
                   help="file holding the Work Tracker listitems result "
                        "JSON (or a bare items list)")
    p.add_argument("--out", help="also write the checkpoints map JSON "
                                 "to this file")

    sub.add_parser("requeue-interrupted")

    p = sub.add_parser("heartbeat-write")
    p.add_argument("--run-id", required=True,
                   help="this janitor run's id, verbatim from its "
                        "scheduled-run handoff header")
    p.add_argument("--state", help="one-line description of current work")
    p.add_argument("--hold", choices=["true", "false"],
                   help="whether the janitor is holding (HOLD file)")
    p.add_argument("--workers", type=int,
                   help="active worker count to publish")
    p.add_argument("--expires-ts", type=float,
                   help="epoch seconds when this run's budget ends "
                        "(+grace); the refresher stops at expiry")
    p.add_argument("--last-scan-ts", type=float,
                   help="epoch seconds of the last refill scan")

    p = sub.add_parser("heartbeat-beat")
    p.add_argument("--run-id", required=True)
    p.add_argument("--pid", type=int,
                   help="pid to record as the refresher's (defaults to "
                        "this process's pid)")

    p = sub.add_parser("heartbeat-read")
    p.add_argument("--stale-after", type=int, default=HEARTBEAT_STALE_SECONDS,
                   help="staleness threshold in seconds (default 900)")

    p = sub.add_parser("janitor-lease")
    p.add_argument("--action", required=True,
                   choices=["acquire", "check", "release", "status"])
    p.add_argument("--run-id")

    p = sub.add_parser("janitor-takeover")
    p.add_argument("--action", required=True,
                   choices=["read", "record", "mark-reported"])
    p.add_argument("--by", default="watchdog")
    p.add_argument("--previous-run-id")

    p = sub.add_parser("started")
    p.add_argument("--id", required=True)
    p.add_argument("--worker", required=True)
    p.add_argument("--tracker-ref",
                   help="set/refresh the item's Work Tracker entry link")

    p = sub.add_parser("set-tracker-ref")
    p.add_argument("--id", required=True)
    p.add_argument("--tracker-ref", required=True,
                   help="Work Tracker entry id to link to an existing "
                        "queued/admitted/running item")

    p = sub.add_parser("set-owner",
                       help="retrofit a dispatch owner onto a live "
                            "queued/admitted/running item")
    p.add_argument("--id", required=True)
    p.add_argument("--owner-chat-id")
    p.add_argument("--owner-chat-name")
    p.add_argument("--system-owner")

    p = sub.add_parser("done")
    p.add_argument("--id", required=True)

    p = sub.add_parser("fail")
    p.add_argument("--id", required=True)
    p.add_argument("--error")

    p = sub.add_parser("direct-build", help="record a chat-agent-direct compile/build/test/OTA/flash/deploy/remote-SSH command: enqueue+admit+started, one slot")
    p.add_argument("--title", required=True)
    p.add_argument("--kind", default="build", choices=list(DIRECT_BUILD_KINDS))
    p.add_argument("--class", dest="cls", default="P2", choices=["P2", "P3", "P4"])
    p.add_argument("--owner-chat-id",
                   help="dispatch owner chat id (required unless "
                        "--owner-chat-name/--system-owner/brief "
                        "frontmatter supplies the owner)")
    p.add_argument("--owner-chat-name")
    p.add_argument("--system-owner",
                   help="explicit system owner, e.g. janitor")
    p.add_argument("--brief-file")
    p.add_argument("--brief-text")
    p.add_argument("--worker", default="direct:chat")
    p.add_argument("--placement-policy", choices=list(PLACEMENT_POLICIES), default=None)
    p.add_argument("--snapshot")
    p = sub.add_parser("remote-lease", help="lease one remote build slot for actual execution; agent session remains light/local")
    p.add_argument("--id", required=True); p.add_argument("--kind", default="build", choices=list(DIRECT_BUILD_KINDS))
    p = sub.add_parser("remote-release", help="release transient remote build lease")
    p.add_argument("--id", required=True)
    sub.add_parser("migrate-work-distribution")
    sub.add_parser("status")
    sub.add_parser("remote-status")
    p = sub.add_parser("set-placement-policy")
    p.add_argument("--policy", required=True, choices=list(PLACEMENT_POLICIES))
    p = sub.add_parser("remote-heartbeat")
    p.add_argument("--id", required=True)
    p.add_argument("--state")
    p = sub.add_parser("worker-heartbeat")
    p.add_argument("--id", required=True)
    p.add_argument("--state")
    sub.add_parser("rebuild")

    args = ap.parse_args(argv)
    store = Store(args.dir)
    try:
        if args.cmd == "enqueue":
            out = do_enqueue(store, args.title, cls=args.cls,
                             resource=args.resource,
                             owner_chat_id=args.owner_chat_id,
                             owner_chat_name=args.owner_chat_name,
                             system_owner=args.system_owner,
                             brief_text=args.brief_text,
                             brief_file=args.brief_file,
                             resume_pointer=args.resume_pointer,
                             depends_on=args.depends_on,
                             idempotency_key=args.idempotency_key,
                             tracker_ref=args.tracker_ref,
                             constrained=args.constrained,
                             urgent=args.urgent,
                             placement_policy=args.placement_policy,
                             remote_host=args.remote_host,
                             fanout=args.fanout,
                             allow_no_brief=args.allow_no_brief)
            print(json.dumps(out))
        elif args.cmd == "admit":
            snapshot = _load_snapshot(args.snapshot)
            load_override = os.environ.get("GOVERNOR_LOAD1")
            blocked = frozenset(
                (["build"] if args.block_build else [])
                + (["remote_build"] if args.block_remote_build else []))
            out = do_admit(store, snapshot,
                           load1=float(load_override) if load_override else None,
                           block_resources=blocked)
            print(json.dumps(out))
        elif args.cmd == "janitor-snapshot":
            compilers = scan_compiler_processes()
            checkpoints = None
            if args.checkpoints:
                with open(args.checkpoints) as f:
                    checkpoints = json.load(f)
            snap = build_janitor_snapshot(
                store, compiler_alive=bool(compilers),
                checkpoints=checkpoints)
            if args.out:
                with open(args.out, "w") as f:
                    f.write(json.dumps(snap) + "\n")
            running_builds = [it["id"] for it in store.state["items"].values()
                              if it["state"] == "running"
                              and it["resource"] == "build"]
            checkpoint_protected = sorted(
                it["id"] for it in store.state["items"].values()
                if it["state"] == "running"
                and _checkpoint_fresh(it, checkpoints, time.time()))
            malformed = []
            if args.tracker_json:
                malformed = find_malformed_checkpoints(
                    store, _load_tracker_entries(args.tracker_json))
            print(json.dumps({
                "snapshot": snap,
                "compiler_processes": compilers,
                "running_build_items": running_builds,
                "unexplained_compilers": bool(compilers) and not running_builds,
                "checkpoint_protected": checkpoint_protected,
                "checkpoint_malformed": malformed,
            }))
        elif args.cmd == "checkpoint-line":
            print(do_checkpoint_line(store, args.id, args.state))
        elif args.cmd == "extract-checkpoints":
            entries = _load_tracker_entries(args.tracker_json)
            checkpoints = extract_checkpoints(entries)
            if args.out:
                with open(args.out, "w") as f:
                    f.write(json.dumps(checkpoints) + "\n")
            print(json.dumps({"checkpoints": checkpoints,
                              "count": len(checkpoints)}))
        elif args.cmd == "requeue-interrupted":
            print(json.dumps(do_requeue_interrupted(store)))
        elif args.cmd == "heartbeat-write":
            out = do_heartbeat_write(
                store, args.run_id, state=args.state,
                hold=None if args.hold is None else args.hold == "true",
                workers=args.workers, expires_ts=args.expires_ts,
                last_scan_ts=args.last_scan_ts)
            print(json.dumps(out))
        elif args.cmd == "heartbeat-beat":
            out = do_heartbeat_beat(store, args.run_id, pid=args.pid)
            print(json.dumps(out))
            return 0 if out.get("beat") else 4
        elif args.cmd == "heartbeat-read":
            print(json.dumps(do_heartbeat_read(
                store, stale_after=args.stale_after)))
        elif args.cmd == "janitor-lease":
            print(json.dumps(do_janitor_lease(
                store, args.action, run_id=args.run_id)))
        elif args.cmd == "janitor-takeover":
            print(json.dumps(do_janitor_takeover(
                store, args.action, by=args.by,
                previous_run_id=args.previous_run_id)))
        elif args.cmd == "started":
            print(json.dumps(do_started(store, args.id, args.worker,
                                        tracker_ref=args.tracker_ref)))
        elif args.cmd == "set-tracker-ref":
            print(json.dumps(do_set_tracker_ref(store, args.id,
                                                args.tracker_ref)))
        elif args.cmd == "set-owner":
            print(json.dumps(do_set_owner(
                store, args.id, owner_chat_id=args.owner_chat_id,
                owner_chat_name=args.owner_chat_name,
                system_owner=args.system_owner)))
        elif args.cmd == "done":
            print(json.dumps(do_close(store, args.id, "done")))
        elif args.cmd == "fail":
            print(json.dumps(do_close(store, args.id, "failed",
                                      error=args.error)))
        elif args.cmd == "direct-build":
            print(json.dumps(do_direct_build(
                store, args.title, kind=args.kind, cls=args.cls,
                owner_chat_id=args.owner_chat_id,
                owner_chat_name=args.owner_chat_name,
                system_owner=args.system_owner, brief_file=args.brief_file,
                brief_text=args.brief_text, worker=args.worker,
                placement_policy=args.placement_policy,
                snapshot=_load_snapshot(args.snapshot))))
        elif args.cmd == "remote-lease":
            print(json.dumps(do_remote_lease(store, args.id, args.kind)))
        elif args.cmd == "remote-release":
            print(json.dumps(do_remote_release(store, args.id)))
        elif args.cmd == "migrate-work-distribution":
            print(json.dumps(do_migrate_work_distribution(store)))
        elif args.cmd == "status":
            load_override = os.environ.get("GOVERNOR_LOAD1")
            print(status_text(store,
                              load1=float(load_override) if load_override else None))
        elif args.cmd == "remote-status":
            print(json.dumps(remote_status(store)))
        elif args.cmd == "set-placement-policy":
            print(json.dumps(do_set_placement_policy(store, args.policy)))
        elif args.cmd == "remote-heartbeat":
            print(json.dumps(do_remote_heartbeat(store, args.id, args.state)))
        elif args.cmd == "worker-heartbeat":
            print(json.dumps(do_worker_heartbeat(store, args.id, args.state)))
        elif args.cmd == "rebuild":
            store.acquire_lock()
            try:
                store.rebuild()
                store.state["updated_at"] = now_iso(time.time())
                store.save_state()
            finally:
                store.release_lock()
            print(json.dumps({"rebuilt_items": len(store.state["items"])}))
        return 0
    except LockBusy as e:
        print(json.dumps({"error": "lock_busy", "detail": str(e)}))
        return 3
    except GovernorError as e:
        print(json.dumps({"error": "governor", "detail": str(e)}))
        return 2


if __name__ == "__main__":
    sys.exit(main())
