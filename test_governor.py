#!/usr/bin/env python3
"""Tests for governor.py. Run: python3 -m unittest test_governor -v
All tests use temp directories and synthetic snapshots; no real workers,
no builds."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    "governor", os.path.join(HERE, "governor.py"))
gov = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gov)

T0 = 1_700_000_000.0  # fixed epoch for deterministic clocks
EMPTY = {"agents": [], "cron_active": []}


def running_snapshot(*agent_ids):
    return {"agents": [{"agent_id": a, "status": "running"} for a in agent_ids],
            "cron_active": []}


def complete_snapshot(now, *agents):
    """A snapshot attesting it enumerates every live worker — the only
    kind whose omissions may reap (Dec 16, 2026 absent-worker fix).
    agents are (agent_id, status) pairs."""
    return {"agents": [{"agent_id": a, "status": st} for a, st in agents],
            "cron_active": [], "complete": True, "generated_at": now}


class GovernorCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="gov-test-")
        shutil.copy(os.path.join(HERE, "limits.yaml"),
                    os.path.join(self.dir, "limits.yaml"))
        # Fixture pin: the budget/breaker tests were authored against
        # build 1 / light 4 / total 5 / breaker 12.0 (DESIGN S4;
        # STATUS.md). The live limits.yaml moved on (build 2 on Oct 20,
        # 2026; light 9, total 10, breaker 15.0 on Oct 21, 2026), which
        # silently reddens those tests; the suite tests mechanics
        # against a fixed budget fixture, so pin the authored values
        # here. The live limits.yaml itself is never modified.
        path = os.path.join(self.dir, "limits.yaml")
        with open(path) as f:
            text = f.read()
        for old, new in (("build_slots: 3", "build_slots: 1"),
                         ("build_slots: 2", "build_slots: 1"),
                         ("light_slots: 25", "light_slots: 4"), ("light_slots: 9", "light_slots: 4"),
                         ("total_workers: 25", "total_workers: 5"), ("total_workers: 10", "total_workers: 5"),
                         ("loadavg_threshold: 15.0",
                          "loadavg_threshold: 12.0"),
                         ("capacity: 10", "capacity: 0")):
            text = text.replace(old, new)
        with open(path, "w") as f:
            f.write(text)
        self.store = gov.Store(self.dir)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def enqueue(self, title, **kw):
        kw.setdefault("now", T0)
        # Oct 24, 2026: briefless enqueues are refused and admission
        # sanity-checks owner + brief substance, so the default test
        # item carries both (individual tests override as needed).
        kw.setdefault("owner_chat_id", "test-chat")
        if "brief_text" not in kw and "brief_file" not in kw \
                and not kw.get("allow_no_brief"):
            kw["brief_text"] = ("# %s\n\nDo the work the title names, "
                                "then report back with evidence.\n"
                                % title)
        return gov.do_enqueue(self.store, title, **kw)

    def admit(self, snapshot=EMPTY, now=T0, load1=1.0):
        return gov.do_admit(self.store, snapshot, now=now, load1=load1)

    def items(self):
        return self.store.state["items"]


class TestBudgets(GovernorCase):
    def test_never_a_second_build(self):
        ids = [self.enqueue("build %d" % i, resource="build")["id"]
               for i in range(3)]
        out = self.admit()
        self.assertEqual(len(out["admitted"]), 1)
        first = out["admitted"][0]
        gov.do_started(self.store, first, "w-first", now=T0)
        out = self.admit(snapshot=running_snapshot("w-first"))
        self.assertEqual(out["admitted"], [])  # running build holds the slot
        gov.do_close(self.store, first, "done", now=T0 + 10)
        out = self.admit(now=T0 + 10)
        self.assertEqual(len(out["admitted"]), 1)
        self.assertIn(out["admitted"][0], ids)

    def test_total_cap_five_with_mix(self):
        b = self.enqueue("the build", resource="build")["id"]
        lights = [self.enqueue("light %d" % i)["id"] for i in range(6)]
        out = self.admit()
        self.assertEqual(len(out["admitted"]), 5)  # 1 build + 4 light
        self.assertIn(b, out["admitted"])
        for lid in lights:
            if lid in out["admitted"]:
                gov.do_started(self.store, lid, "w-" + lid, now=T0)
        gov.do_started(self.store, b, "w-build", now=T0)
        snap = running_snapshot(*["w-" + i for i in out["admitted"]],
                                "w-build")
        out2 = self.admit(snapshot=snap)
        self.assertEqual(out2["admitted"], [])  # total budget exhausted

    def test_light_cap_four(self):
        for i in range(6):
            self.enqueue("light %d" % i)
        out = self.admit()
        self.assertEqual(len(out["admitted"]), 4)

    def test_skip_does_not_block(self):
        b1 = self.enqueue("build one", resource="build")["id"]
        self.admit()
        gov.do_started(self.store, b1, "w-b1", now=T0)
        self.enqueue("build two", resource="build", now=T0 + 1)
        light = self.enqueue("light behind", now=T0 + 2)["id"]
        out = self.admit(snapshot=running_snapshot("w-b1"), now=T0 + 3)
        self.assertEqual(out["admitted"], [light])  # build waits, light passes


class TestPromotionOrder(GovernorCase):
    def test_aged_p4_does_not_precede_fresh_p2(self):
        aged_p4 = self.enqueue("old p4", cls="P4", now=T0 - 7200)["id"]
        fresh_p2 = self.enqueue("fresh p2", cls="P2", now=T0)["id"]
        fresh_p3 = self.enqueue("fresh p3", cls="P3", now=T0)["id"]
        # All three have effective class P2 after aging; council order is
        # (effective, base, enqueued): fresh P2, then aged P4, then... P3's
        # effective class is P3, so it goes last.
        out = self.admit(now=T0)
        self.assertEqual(out["admitted"], [fresh_p2, aged_p4, fresh_p3])

    def test_aging_promotes_p4_to_p2_after_two_hours(self):
        old = self.enqueue("old p4", cls="P4", now=T0 - 7200)["id"]
        p3 = self.enqueue("fresh p3", cls="P3", now=T0)["id"]
        item = self.items()[old]
        self.assertEqual(gov.effective_rank(item, T0, self.store.limits), 2)
        out = self.admit(now=T0)
        self.assertEqual(out["admitted"], [old, p3])

    def test_aging_caps_at_p2_and_never_demotes(self):
        ancient = self.enqueue("ancient p4", cls="P4", now=T0 - 86400)["id"]
        item = self.items()[ancient]
        self.assertEqual(gov.effective_rank(item, T0, self.store.limits), 2)
        p2 = self.enqueue("a p2", cls="P2", now=T0)["id"]
        self.assertEqual(gov.effective_rank(self.items()[p2], T0,
                                            self.store.limits), 2)

    def test_fifo_within_same_class(self):
        a = self.enqueue("first", cls="P3", now=T0)["id"]
        b = self.enqueue("second", cls="P3", now=T0 + 60)["id"]
        out = self.admit(now=T0 + 120)
        self.assertEqual(out["admitted"], [a, b])

    def test_blocked_dependency_waits(self):
        dep = self.enqueue("prerequisite")["id"]
        blocked = self.enqueue("dependent", depends_on=[dep], now=T0 + 1)["id"]
        out = self.admit(now=T0 + 2)
        self.assertEqual(out["admitted"], [dep])
        self.assertEqual(self.items()[blocked]["state"], "queued")


class TestFanout(GovernorCase):
    def test_bundle_children_consume_individual_slots(self):
        # Reservation semantics (Oct 24, 2026): children are slot
        # reservations, not work items — only the parent is admitted,
        # but while the parent is active every child counts against
        # the budgets (DESIGN S5.5 fan-out accounting).
        res = self.enqueue("code review bundle", cls="P4", fanout=11)
        self.assertEqual(len(res["children"]), 11)
        out = self.admit()
        self.assertEqual(out["admitted"], [res["id"]])
        for child in res["children"]:
            self.assertEqual(self.items()[child]["state"], "queued")
            self.assertTrue(self.items()[child]["reservation"])
        u = gov.usage(self.items(), EMPTY, self.store.limits)
        self.assertEqual(u["total"], 12)  # parent + 11 reservations
        self.assertEqual(u["light"], 12)
        # The reservations hold the capacity: nothing else admits.
        self.enqueue("other work", now=T0 + 1)
        out2 = self.admit(now=T0 + 2)
        self.assertEqual(out2["admitted"], [])

    def test_bundle_parent_completes_when_children_done(self):
        res = self.enqueue("small bundle", fanout=2)
        out = self.admit()
        self.assertEqual(out["admitted"], [res["id"]])
        gov.do_started(self.store, res["id"], "w-parent", now=T0)
        for child in res["children"]:
            gov.do_close(self.store, child, "done", now=T0 + 5)
        self.assertEqual(self.items()[res["id"]]["state"], "done")


class TestReservations(GovernorCase):
    def test_stale_reservation_reaped(self):
        iid = self.enqueue("will stall")["id"]
        out = self.admit(now=T0)
        self.assertEqual(out["admitted"], [iid])
        old_admitted_at = self.items()[iid]["admitted_at"]
        out = self.admit(now=T0 + 6 * 60)  # stale after 5 min, never started
        self.assertIn(iid, out["requeued"])
        events = [e["event"] for e in self.store.read_events()]
        self.assertIn("requeue", events)
        # Re-admitted in the same pass with a fresh reservation.
        self.assertEqual(self.items()[iid]["state"], "admitted")
        self.assertGreater(self.items()[iid]["admitted_at"], old_admitted_at)

    def test_running_worker_absent_becomes_interrupted(self):
        # Dec 16, 2026 contract: absence reaps only from a complete
        # snapshot, only past the 60-minute blanket, and only when
        # sustained past running_absent_minutes from first observation.
        iid = self.enqueue("doomed worker")["id"]
        self.admit(now=T0)
        gov.do_started(self.store, iid, "w-gone", now=T0)
        out = self.admit(now=T0 + 11 * 60)  # incomplete snapshot: no reap
        self.assertEqual(out["interrupted"], [])
        out = self.admit(snapshot=complete_snapshot(T0 + 11 * 60),
                         now=T0 + 11 * 60)  # complete but young: held
        self.assertEqual(out["interrupted"], [])
        self.assertEqual(out["absent_held"],
                         [{"id": iid, "reason": "young_worker"}])
        out = self.admit(snapshot=complete_snapshot(T0 + 61 * 60),
                         now=T0 + 61 * 60)  # first old omission: grace
        self.assertEqual(out["interrupted"], [])
        self.assertEqual(out["absent_held"][0]["reason"], "absent_grace")
        out = self.admit(snapshot=complete_snapshot(T0 + 72 * 60),
                         now=T0 + 72 * 60)  # sustained absence: reap
        self.assertEqual(out["interrupted"], [iid])
        self.assertEqual(self.items()[iid]["state"], "interrupted")
        # The freed slot admits new work in the same pass.
        nxt = self.enqueue("next up", now=T0 + 72 * 60)["id"]
        out = self.admit(now=T0 + 72 * 60)
        self.assertIn(nxt, out["admitted"])

    def test_cron_reservation_consumes_light_budget(self):
        for i in range(4):
            self.enqueue("light %d" % i)
        snap = {"agents": [], "cron_active": ["camera_sweep"]}  # 3 light-eq
        out = self.admit(snapshot=snap)
        self.assertEqual(len(out["admitted"]), 1)

    def test_circuit_breaker_blocks_admissions(self):
        self.enqueue("queued work")
        out = self.admit(load1=13.0)
        self.assertTrue(out["circuit_breaker"])
        self.assertEqual(out["admitted"], [])


class TestStateAndLock(GovernorCase):
    def test_rebuild_equivalence(self):
        a = self.enqueue("one", resource="build")["id"]
        self.enqueue("two")
        out = self.admit()
        gov.do_started(self.store, out["admitted"][0], "w-1", now=T0)
        gov.do_close(self.store, out["admitted"][0], "done", now=T0 + 30)
        self.admit(now=T0 + 40)
        before = json.loads(json.dumps(self.items()))
        self.store.rebuild()
        self.store.save_state()
        self.assertEqual(self.items(), before)
        self.assertEqual(self.items()[a]["state"], "done")

    def test_idempotent_enqueue(self):
        r1 = self.enqueue("same job", idempotency_key="repo:branch-x")
        r2 = self.enqueue("same job", idempotency_key="repo:branch-x",
                          now=T0 + 5)
        self.assertEqual(r1["id"], r2["id"])
        self.assertTrue(r2.get("duplicate"))
        self.assertEqual(len(self.items()), 1)

    def test_lock_contention_fails_cleanly(self):
        # A waiter whose wait budget is shorter than the steal threshold
        # must fail cleanly: past the threshold a held lock is presumed
        # abandoned and stealing is the designed behavior (see the steal
        # test), so contention is exercised inside the no-steal window.
        path = os.path.join(self.dir, "limits.yaml")
        with open(path) as f:
            text = f.read()
        with open(path, "w") as f:
            f.write(text.replace("wait_seconds: 10", "wait_seconds: 1"))
        self.store = gov.Store(self.dir)
        iid = self.enqueue("queued under lock")["id"]
        self.store.acquire_lock()  # simulate another holder
        try:
            other = gov.Store(self.dir)
            with self.assertRaises(gov.LockBusy):
                gov.do_admit(other, EMPTY, now=T0, load1=1.0)
        finally:
            self.store.release_lock()
        # No double admission, item untouched.
        self.assertEqual(self.items()[iid]["state"], "queued")
        out = self.admit()
        self.assertEqual(out["admitted"], [iid])

    def test_stale_lock_is_stolen(self):
        # Seed metrics so the steal threshold is at its floor-ish value,
        # then plant a lock older than it.
        for i in range(6):
            self.store.record_pass(0.05, 0)
        threshold = self.store.steal_threshold()
        self.assertGreaterEqual(threshold, 5.0)
        os.mkdir(self.store.lock_dir)
        with open(os.path.join(self.store.lock_dir, "holder.json"), "w") as f:
            json.dump({"pid": 999999, "ts": time.time() - threshold - 30}, f)
        other = gov.Store(self.dir)
        other.acquire_lock(wait_seconds=2)  # must steal, not raise
        other.release_lock()

    def test_steal_threshold_uses_measured_p95(self):
        self.assertEqual(self.store.steal_threshold(), 5.0)  # floor, no data
        for i in range(10):
            self.store.record_pass(1.0, 0)
        # p95 of 1.0s passes x10 multiple = 10s, above the 5s floor.
        self.assertAlmostEqual(self.store.steal_threshold(), 10.0, places=5)


class TestCli(unittest.TestCase):
    def test_cli_round_trip(self):
        d = tempfile.mkdtemp(prefix="gov-cli-")
        try:
            shutil.copy(os.path.join(HERE, "limits.yaml"),
                        os.path.join(d, "limits.yaml"))
            env = dict(os.environ, GOVERNOR_LOAD1="1.0")
            script = os.path.join(HERE, "governor.py")

            def run(*argv):
                return subprocess.run(
                    [sys.executable, script, "--dir", d] + list(argv),
                    capture_output=True, text=True, env=env, timeout=30)

            r = run("enqueue", "--title", "cli job", "--resource", "build",
                    "--owner-chat-id", "test-chat",
                    "--brief-text", "# cli job\n\nDo the work, then "
                                    "report back with evidence.\n")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            iid = json.loads(r.stdout)["id"]
            with open(os.path.join(d, "snap.json"), "w") as f:
                json.dump({"agents": [], "cron_active": []}, f)
            r = run("admit", "--snapshot", os.path.join(d, "snap.json"))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(json.loads(r.stdout)["admitted"], [iid])
            r = run("started", "--id", iid, "--worker", "w-cli")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            r = run("status")
            self.assertEqual(r.returncode, 0)
            self.assertIn("cli job", r.stdout)
            r = run("done", "--id", iid)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            r = run("rebuild")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(json.loads(r.stdout)["rebuilt_items"], 1)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestJanitorSnapshot(GovernorCase):
    """The janitor's snapshot is built from state + /proc evidence only.
    Protection rules (brief, Oct 21 2026): young items always protected;
    builds protected while any compiler process is alive; explicit
    liveness evidence protects; otherwise the worker is omitted and the
    ordinary running-absent TTL applies."""

    def _running(self, title, resource="light", started_at=T0, **kw):
        iid = self.enqueue(title, resource=resource, now=started_at, **kw)["id"]
        out = self.admit(now=started_at)
        self.assertIn(iid, out["admitted"])
        gov.do_started(self.store, iid, "w-" + iid, now=started_at)
        return iid

    def _protected_ids(self, snap):
        return {a["agent_id"] for a in snap["agents"]}

    def test_young_light_worker_protected(self):
        iid = self._running("young light")
        snap = gov.build_janitor_snapshot(self.store, now=T0 + 30 * 60)
        self.assertIn("w-" + iid, self._protected_ids(snap))
        self.assertEqual(snap["cron_active"], [])

    def test_old_light_worker_unprotected_without_evidence(self):
        iid = self._running("old light")
        snap = gov.build_janitor_snapshot(self.store, now=T0 + 61 * 60)
        self.assertNotIn("w-" + iid, self._protected_ids(snap))

    def test_old_light_worker_protected_by_live_evidence(self):
        iid = self._running("evidenced light")
        snap = gov.build_janitor_snapshot(
            self.store, now=T0 + 61 * 60, live_agent_ids={"w-" + iid})
        self.assertIn("w-" + iid, self._protected_ids(snap))

    def test_build_protected_while_compiler_alive(self):
        iid = self._running("old build", resource="build")
        snap = gov.build_janitor_snapshot(self.store, now=T0 + 180 * 60,
                                          compiler_alive=True)
        self.assertIn("w-" + iid, self._protected_ids(snap))

    def test_build_unprotected_when_no_compiler(self):
        iid = self._running("stale build", resource="build")
        snap = gov.build_janitor_snapshot(self.store, now=T0 + 180 * 60,
                                          compiler_alive=False)
        self.assertNotIn("w-" + iid, self._protected_ids(snap))

    def test_admitted_items_contribute_no_agents(self):
        iid = self.enqueue("just admitted")["id"]
        self.admit(now=T0)
        self.assertEqual(self.items()[iid]["state"], "admitted")
        snap = gov.build_janitor_snapshot(self.store, now=T0)
        self.assertEqual(snap["agents"], [])


class TestCheckpoints(GovernorCase):
    """Checkpoint heartbeats (Oct 21, 2026): a worker on a
    tracker-linked item writes a GOVERNOR-CHECKPOINT line into its
    Work Tracker entry's details every ~5 minutes. A checkpoint younger
    than 10 minutes protects the running item in the janitor snapshot
    exactly like the <60-minute blanket; stale/missing checkpoints,
    unlinked items, and checkpoints carried by the wrong entry confer
    nothing."""

    NOW = T0 + 70 * 60  # worker started 70 min ago: past every old rule

    def _details(self, item_id, ts, state="working"):
        return ('Human notes stay.\nGOVERNOR-CHECKPOINT '
                '{"item": "%s", "ts": %s, "state": "%s"}'
                % (item_id, ts, state))

    def _running_old(self, title, tracker_ref=None, resource="light"):
        iid = self.enqueue(title, resource=resource, now=T0,
                           tracker_ref=tracker_ref)["id"]
        self.admit(now=T0)
        gov.do_started(self.store, iid, "w-" + iid, now=T0)
        return iid

    def _cps(self, iid, ts, tracker_id=72):
        return {iid: {"ts": ts, "tracker_id": tracker_id,
                      "state": "working"}}

    def _protected(self, snap):
        return {a["agent_id"] for a in snap["agents"]}

    def test_parse_checkpoint_reads_last_marker_line(self):
        details = (self._details("item-a", T0, "early") + "\n"
                   + self._details("item-a", T0 + 300, "later"))
        cp = gov.parse_checkpoint(details)
        self.assertEqual(cp["item"], "item-a")
        self.assertEqual(cp["ts"], T0 + 300)
        self.assertEqual(cp["state"], "later")

    def test_parse_checkpoint_absent_or_malformed(self):
        self.assertIsNone(gov.parse_checkpoint(None))
        self.assertIsNone(gov.parse_checkpoint(""))
        self.assertIsNone(gov.parse_checkpoint("no marker here"))
        self.assertIsNone(
            gov.parse_checkpoint("GOVERNOR-CHECKPOINT {not json"))
        self.assertIsNone(
            gov.parse_checkpoint('GOVERNOR-CHECKPOINT {"item": "x"}'))

    def test_extract_checkpoints_maps_entries_and_prefers_freshest(self):
        entries = [
            {"id": 72, "details": self._details("item-a", T0)},
            {"id": 73, "details": self._details("item-a", T0 + 240)},
            {"id": 74, "details": "no checkpoint in this one"},
            {"id": 75, "details": self._details("item-b", T0 + 60)},
            "not-a-dict",
        ]
        out = gov.extract_checkpoints(entries)
        self.assertEqual(set(out), {"item-a", "item-b"})
        self.assertEqual(out["item-a"]["ts"], T0 + 240)
        self.assertEqual(out["item-a"]["tracker_id"], 73)
        self.assertEqual(out["item-b"]["tracker_id"], 75)

    def test_fresh_checkpoint_protects_old_worker(self):
        iid = self._running_old("checkpointed", tracker_ref=72)
        snap = gov.build_janitor_snapshot(
            self.store, now=self.NOW,
            checkpoints=self._cps(iid, self.NOW - 60))
        self.assertIn("w-" + iid, self._protected(snap))

    def test_stale_checkpoint_confers_nothing(self):
        iid = self._running_old("stale checkpoint", tracker_ref=72)
        snap = gov.build_janitor_snapshot(
            self.store, now=self.NOW,
            checkpoints=self._cps(iid, self.NOW - 11 * 60))
        self.assertNotIn("w-" + iid, self._protected(snap))

    def test_checkpoint_requires_matching_tracker_ref(self):
        iid = self._running_old("wrong entry", tracker_ref=72)
        snap = gov.build_janitor_snapshot(
            self.store, now=self.NOW,
            checkpoints=self._cps(iid, self.NOW - 60, tracker_id=99))
        self.assertNotIn("w-" + iid, self._protected(snap))

    def test_unlinked_item_gets_no_checkpoint_protection(self):
        iid = self._running_old("no link")  # tracker_ref None
        snap = gov.build_janitor_snapshot(
            self.store, now=self.NOW,
            checkpoints=self._cps(iid, self.NOW - 60))
        self.assertNotIn("w-" + iid, self._protected(snap))

    def test_checkpoint_never_protects_terminal_item(self):
        iid = self._running_old("already done", tracker_ref=72)
        gov.do_close(self.store, iid, "done", now=T0 + 30 * 60)
        snap = gov.build_janitor_snapshot(
            self.store, now=self.NOW,
            checkpoints=self._cps(iid, self.NOW - 60))
        self.assertEqual(snap["agents"], [])

    def test_admit_keeps_checkpointed_worker_running(self):
        iid = self._running_old("long quiet phase", tracker_ref=72)
        snap = gov.build_janitor_snapshot(
            self.store, now=self.NOW,
            checkpoints=self._cps(iid, self.NOW - 120))
        out = gov.do_admit(self.store, snap, now=self.NOW, load1=1.0)
        self.assertEqual(out["interrupted"], [])
        self.assertEqual(self.items()[iid]["state"], "running")
        # Control: the same worker without checkpoint evidence is
        # held for the absent grace on first omission, then
        # interrupted once the absence is sustained past the TTL.
        iid2 = self._running_old("no heartbeat", tracker_ref=73)
        snap2 = gov.build_janitor_snapshot(self.store, now=self.NOW,
                                           checkpoints={})
        out2 = gov.do_admit(self.store, snap2, now=self.NOW, load1=1.0)
        self.assertNotIn(iid2, out2["interrupted"])
        self.assertIn({"id": iid2, "reason": "absent_grace",
                       "absent_since": self.NOW,
                       "eligible_at": self.NOW + 600},
                      out2["absent_held"])
        snap3 = gov.build_janitor_snapshot(self.store,
                                           now=self.NOW + 11 * 60,
                                           checkpoints={})
        out3 = gov.do_admit(self.store, snap3, now=self.NOW + 11 * 60,
                            load1=1.0)
        self.assertIn(iid2, out3["interrupted"])

    def test_tracker_ref_recorded_at_enqueue_and_started(self):
        iid = self.enqueue("linked at enqueue", tracker_ref="72")["id"]
        self.assertEqual(self.items()[iid]["tracker_ref"], 72)
        iid2 = self.enqueue("linked at start")["id"]
        self.assertIsNone(self.items()[iid2]["tracker_ref"])
        self.admit(now=T0)
        gov.do_started(self.store, iid2, "w-2", now=T0,
                       tracker_ref="75")
        self.assertEqual(self.items()[iid2]["tracker_ref"], 75)


class TestCheckpointCli(unittest.TestCase):
    def test_checkpoint_cli_round_trip(self):
        d = tempfile.mkdtemp(prefix="gov-checkpoint-cli-")
        try:
            shutil.copy(os.path.join(HERE, "limits.yaml"),
                        os.path.join(d, "limits.yaml"))
            env = dict(os.environ, GOVERNOR_LOAD1="1.0")
            script = os.path.join(HERE, "governor.py")

            def run(*argv):
                return subprocess.run(
                    [sys.executable, script, "--dir", d] + list(argv),
                    capture_output=True, text=True, env=env, timeout=30)

            r = run("enqueue", "--title", "checkpoint cli job",
                    "--tracker-ref", "72",
                    "--owner-chat-id", "test-chat",
                    "--brief-text", "# checkpoint cli job\n\nDo the work, "
                                    "then report back with evidence.\n")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            iid = json.loads(r.stdout)["id"]
            r = run("admit")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            r = run("started", "--id", iid, "--worker", "w-cli")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

            details = ('notes\nGOVERNOR-CHECKPOINT {"item": "%s", '
                       '"ts": %s, "state": "cli demo"}'
                       % (iid, time.time()))
            tracker_path = os.path.join(d, "tracker.json")
            with open(tracker_path, "w") as f:
                json.dump({"data": {"items": [
                    {"id": 72, "details": details}]}}, f)
            cps_path = os.path.join(d, "checkpoints.json")
            r = run("extract-checkpoints", "--tracker-json", tracker_path,
                    "--out", cps_path)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(json.loads(r.stdout)["count"], 1)
            r = run("janitor-snapshot", "--checkpoints", cps_path)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            diag = json.loads(r.stdout)
            self.assertEqual(diag["checkpoint_protected"], [iid])
            self.assertIn({"agent_id": "w-cli", "status": "running"},
                          diag["snapshot"]["agents"])
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestSetTrackerRef(GovernorCase):
    """Retrofit command (Oct 21, 2026): tracker_ref settable on an
    existing queued/admitted/running item — items enqueued before
    their tracker entry existed can still gain checkpoint protection.
    Terminal items are refused; the value rides the event log, so it
    survives a rebuild."""

    def test_set_on_queued(self):
        iid = self.enqueue("queued relaunch")["id"]
        out = gov.do_set_tracker_ref(self.store, iid, "74", now=T0)
        self.assertEqual(out, {"id": iid, "state": "queued",
                               "tracker_ref": 74})
        self.assertEqual(self.items()[iid]["tracker_ref"], 74)

    def test_set_on_admitted(self):
        iid = self.enqueue("admitted relaunch")["id"]
        self.admit(now=T0)
        self.assertEqual(self.items()[iid]["state"], "admitted")
        out = gov.do_set_tracker_ref(self.store, iid, 75, now=T0 + 1)
        self.assertEqual(out["state"], "admitted")
        self.assertEqual(self.items()[iid]["tracker_ref"], 75)

    def test_set_on_running(self):
        iid = self.enqueue("running relaunch")["id"]
        self.admit(now=T0)
        gov.do_started(self.store, iid, "w-run", now=T0)
        out = gov.do_set_tracker_ref(self.store, iid, "76", now=T0 + 60)
        self.assertEqual(out["state"], "running")
        item = self.items()[iid]
        self.assertEqual(item["tracker_ref"], 76)
        self.assertEqual(item["worker_agent_id"], "w-run")  # untouched

    def test_refused_on_done(self):
        iid = self.enqueue("finished")["id"]
        self.admit(now=T0)
        gov.do_started(self.store, iid, "w-done", now=T0)
        gov.do_close(self.store, iid, "done", now=T0 + 10)
        with self.assertRaises(gov.GovernorError):
            gov.do_set_tracker_ref(self.store, iid, 77, now=T0 + 20)
        self.assertIsNone(self.items()[iid]["tracker_ref"])

    def test_refused_on_failed(self):
        iid = self.enqueue("doomed")["id"]
        self.admit(now=T0)
        gov.do_started(self.store, iid, "w-fail", now=T0)
        gov.do_close(self.store, iid, "failed", error="boom", now=T0 + 10)
        with self.assertRaises(gov.GovernorError):
            gov.do_set_tracker_ref(self.store, iid, 77, now=T0 + 20)

    def test_unknown_item_refused(self):
        with self.assertRaises(gov.GovernorError):
            gov.do_set_tracker_ref(self.store, "no-such-item", 77, now=T0)

    def test_survives_rebuild(self):
        iid = self.enqueue("rebuild me")["id"]
        gov.do_set_tracker_ref(self.store, iid, "88", now=T0)
        events = [e["event"] for e in self.store.read_events()]
        self.assertIn("set_tracker_ref", events)
        self.store.rebuild()
        self.store.save_state()
        self.assertEqual(self.items()[iid]["tracker_ref"], 88)

    def test_checkpoint_protection_after_retrofit(self):
        # The point of the retrofit: a long-running item linked after
        # the fact is protected by a fresh checkpoint in its entry.
        iid = self.enqueue("old runner")["id"]
        self.admit(now=T0)
        gov.do_started(self.store, iid, "w-old", now=T0)
        gov.do_set_tracker_ref(self.store, iid, 72, now=T0 + 3600)
        now = T0 + 70 * 60
        cps = {iid: {"ts": now - 60, "tracker_id": 72,
                     "state": "working"}}
        snap = gov.build_janitor_snapshot(self.store, now=now,
                                          checkpoints=cps)
        self.assertIn("w-old", {a["agent_id"] for a in snap["agents"]})


class TestSetTrackerRefCli(unittest.TestCase):
    def test_set_tracker_ref_cli(self):
        d = tempfile.mkdtemp(prefix="gov-setref-cli-")
        try:
            shutil.copy(os.path.join(HERE, "limits.yaml"),
                        os.path.join(d, "limits.yaml"))
            env = dict(os.environ, GOVERNOR_LOAD1="1.0")
            script = os.path.join(HERE, "governor.py")

            def run(*argv):
                return subprocess.run(
                    [sys.executable, script, "--dir", d] + list(argv),
                    capture_output=True, text=True, env=env, timeout=30)

            r = run("enqueue", "--title", "unlinked job",
                    "--owner-chat-id", "test-chat",
                    "--brief-text", "# unlinked job\n\nDo the work, then "
                                    "report back with evidence.\n")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            iid = json.loads(r.stdout)["id"]
            r = run("set-tracker-ref", "--id", iid, "--tracker-ref", "91")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(json.loads(r.stdout)["tracker_ref"], 91)
            r = run("done", "--id", iid)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            r = run("set-tracker-ref", "--id", iid, "--tracker-ref", "92")
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("done", json.loads(r.stdout)["detail"])
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestBlockResources(GovernorCase):
    def test_block_build_admits_light_only(self):
        b = self.enqueue("blocked build", resource="build")["id"]
        l = self.enqueue("free light")["id"]
        out = gov.do_admit(self.store, EMPTY, now=T0, load1=1.0,
                           block_resources=frozenset(["build"]))
        self.assertEqual(out["admitted"], [l])
        self.assertEqual(out["blocked_resources"], ["build"])
        self.assertEqual(self.items()[b]["state"], "queued")
        out2 = self.admit(now=T0 + 1)  # unblocked pass admits the build
        self.assertEqual(out2["admitted"], [b])


class TestCompilerScan(unittest.TestCase):
    def test_scan_reads_comm_names_from_proc_root(self):
        d = tempfile.mkdtemp(prefix="gov-proc-")
        try:
            for pid, comm in ((123, "rustc"), (456, "bash"),
                              (789, "clippy-driver"), (999, None)):
                os.mkdir(os.path.join(d, str(pid)))
                if comm is not None:
                    with open(os.path.join(d, str(pid), "comm"), "w") as f:
                        f.write(comm + "\n")
            os.mkdir(os.path.join(d, "self"))  # non-numeric entry ignored
            found = gov.scan_compiler_processes(d)
            self.assertEqual({p["comm"] for p in found},
                             {"rustc", "clippy-driver"})
            self.assertEqual({p["pid"] for p in found}, {123, 789})
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_scan_missing_root_returns_empty(self):
        self.assertEqual(gov.scan_compiler_processes("/nonexistent-proc"),
                         [])


class TestRequeueInterrupted(GovernorCase):
    def _interrupted(self, title, start_at=T0):
        iid = self.enqueue(title, now=start_at)["id"]
        self.admit(now=start_at)
        gov.do_started(self.store, iid, "w-" + iid, now=start_at)
        # Sustained absence from complete snapshots past the blanket.
        self.admit(snapshot=complete_snapshot(start_at + 61 * 60),
                   now=start_at + 61 * 60)
        out = self.admit(snapshot=complete_snapshot(start_at + 72 * 60),
                         now=start_at + 72 * 60)
        self.assertEqual(out["interrupted"], [iid])
        return iid

    def test_interrupted_below_attempt_cap_requeues(self):
        iid = self._interrupted("flaky once")  # attempts == 1
        out = gov.do_requeue_interrupted(self.store, now=T0 + 73 * 60)
        self.assertEqual(out["requeued"], [iid])
        self.assertEqual(out["failed"], [])
        item = self.items()[iid]
        self.assertEqual(item["state"], "queued")
        self.assertIsNone(item["worker_agent_id"])
        self.assertIsNone(item["started_at"])

    def test_interrupted_at_attempt_cap_fails(self):
        iid = self._interrupted("flaky twice")          # attempts 1
        gov.do_requeue_interrupted(self.store, now=T0 + 73 * 60)
        self.admit(now=T0 + 74 * 60)                    # attempts 2
        gov.do_started(self.store, iid, "w-again", now=T0 + 74 * 60)
        self.admit(snapshot=complete_snapshot(T0 + 135 * 60),
                   now=T0 + 135 * 60)                   # grace stamp
        out = self.admit(snapshot=complete_snapshot(T0 + 146 * 60),
                         now=T0 + 146 * 60)
        self.assertEqual(out["interrupted"], [iid])
        out = gov.do_requeue_interrupted(self.store, now=T0 + 147 * 60)
        self.assertEqual(out["requeued"], [])
        self.assertEqual(out["failed"], [iid])
        item = self.items()[iid]
        self.assertEqual(item["state"], "failed")
        self.assertIn("max attempts", item["last_error"])

    def test_other_states_untouched(self):
        done_id = self.enqueue("finisher")["id"]
        self.admit(now=T0)
        gov.do_started(self.store, done_id, "w-done", now=T0)
        gov.do_close(self.store, done_id, "done", now=T0 + 1)
        queued_id = self.enqueue("still waiting", now=T0 + 2)["id"]
        out = gov.do_requeue_interrupted(self.store, now=T0 + 3)
        self.assertEqual(out, {"requeued": [], "failed": []})
        self.assertEqual(self.items()[done_id]["state"], "done")
        self.assertEqual(self.items()[queued_id]["state"], "queued")


class TestJanitorFlow(GovernorCase):
    """End-to-end conservative behavior: a 16-hour phantom is reconciled
    and requeued by a janitor pass, while a young chat-owned worker and
    a compiler-backed build are left strictly alone."""

    def test_phantom_reaped_young_and_build_protected(self):
        phantom = self.enqueue("phantom light", now=T0)["id"]
        self.admit(now=T0)
        gov.do_started(self.store, phantom, "w-phantom", now=T0)
        t1 = T0 + 16 * 3600
        young = self.enqueue("young light", now=t1 - 300)["id"]
        build = self.enqueue("live build", resource="build",
                             now=t1 - 300)["id"]
        out = self.admit(now=t1 - 300)
        self.assertIn(young, out["admitted"])
        self.assertIn(build, out["admitted"])
        gov.do_started(self.store, young, "w-young", now=t1 - 300)
        gov.do_started(self.store, build, "w-build", now=t1 - 300)
        # The empty (incomplete) snapshot pass above must NOT have
        # interrupted the phantom: omission without a completeness
        # attestation proves nothing (Dec 16, 2026).
        self.assertEqual(self.items()[phantom]["state"], "running")
        snap = gov.build_janitor_snapshot(self.store, now=t1,
                                          compiler_alive=True)
        protected = {a["agent_id"] for a in snap["agents"]}
        self.assertEqual(protected, {"w-young", "w-build"})
        self.assertTrue(snap["complete"])
        out = gov.do_admit(self.store, snap, now=t1, load1=1.0)
        # First janitor omission of the phantom: grace, not a reap.
        self.assertEqual(out["interrupted"], [])
        self.assertEqual(self.items()[young]["state"], "running")
        self.assertEqual(self.items()[build]["state"], "running")
        # Sustained absence past running_absent_minutes: now it reaps.
        t2 = t1 + 11 * 60
        snap = gov.build_janitor_snapshot(self.store, now=t2,
                                          compiler_alive=True)
        out = gov.do_admit(self.store, snap, now=t2, load1=1.0)
        self.assertEqual(out["interrupted"], [phantom])
        self.assertEqual(self.items()[young]["state"], "running")
        self.assertEqual(self.items()[build]["state"], "running")
        out = gov.do_requeue_interrupted(self.store, now=t2)
        self.assertEqual(out["requeued"], [phantom])
        self.assertEqual(self.items()[phantom]["state"], "queued")


class TestJanitorCli(unittest.TestCase):
    def test_janitor_cli_round_trip(self):
        d = tempfile.mkdtemp(prefix="gov-janitor-cli-")
        try:
            shutil.copy(os.path.join(HERE, "limits.yaml"),
                        os.path.join(d, "limits.yaml"))
            env = dict(os.environ, GOVERNOR_LOAD1="1.0")
            script = os.path.join(HERE, "governor.py")

            def run(*argv):
                return subprocess.run(
                    [sys.executable, script, "--dir", d] + list(argv),
                    capture_output=True, text=True, env=env, timeout=30)

            r = run("enqueue", "--title", "janitor cli job",
                    "--owner-chat-id", "test-chat",
                    "--brief-text", "# janitor cli job\n\nDo the work, "
                                    "then report back with evidence.\n")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            snap_path = os.path.join(d, "janitor-snap.json")
            r = run("janitor-snapshot", "--out", snap_path)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            diag = json.loads(r.stdout)
            self.assertIn("unexplained_compilers", diag)
            with open(snap_path) as f:
                snap = json.load(f)
            self.assertEqual(snap["cron_active"], [])
            r = run("admit", "--snapshot", snap_path, "--block-build")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(json.loads(r.stdout)["blocked_resources"],
                             ["build"])
            r = run("requeue-interrupted")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(json.loads(r.stdout),
                             {"requeued": [], "failed": []})
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestCheckpointParserTolerance(GovernorCase):
    """Parser tolerance (hardening, Oct 21, 2026): the marker is found
    ANYWHERE in the details text, not only at line start — a worker
    buried the marker mid-paragraph and line-start-only parsing
    silently missed it. Binding rules are unchanged."""

    def _cp(self, item_id, ts, state="working"):
        return ('GOVERNOR-CHECKPOINT {"item": "%s", "ts": %s, '
                '"state": "%s"}' % (item_id, ts, state))

    def test_embedded_mid_paragraph_parses(self):
        details = ("The worker is mid-way through the gates run and "
                   + self._cp("item-a", T0, "gates running")
                   + " with more prose after it.\nA second paragraph.")
        cp = gov.parse_checkpoint(details)
        self.assertIsNotNone(cp)
        self.assertEqual(cp["item"], "item-a")
        self.assertEqual(cp["ts"], T0)
        self.assertEqual(cp["state"], "gates running")

    def test_last_occurrence_wins_mixed_positions(self):
        line_start_old = self._cp("item-a", T0, "old") + "\n"
        embedded_new = ("prose " + self._cp("item-a", T0 + 300, "new")
                        + " more prose")
        cp = gov.parse_checkpoint(line_start_old + embedded_new)
        self.assertEqual(cp["ts"], T0 + 300)
        self.assertEqual(cp["state"], "new")
        # And the reverse layout: embedded older, line-start newer.
        embedded_old = "prose " + self._cp("item-a", T0, "old") + "\n"
        line_start_new = self._cp("item-a", T0 + 300, "new")
        cp = gov.parse_checkpoint(embedded_old + line_start_new)
        self.assertEqual(cp["ts"], T0 + 300)
        self.assertEqual(cp["state"], "new")

    def test_malformed_json_after_embedded_marker_ignored(self):
        self.assertIsNone(gov.parse_checkpoint(
            "prose GOVERNOR-CHECKPOINT {not json at all"))
        # A malformed LAST marker does not hide an earlier valid one.
        details = (self._cp("item-a", T0, "good")
                   + "\nprose GOVERNOR-CHECKPOINT {broken")
        cp = gov.parse_checkpoint(details)
        self.assertEqual(cp["state"], "good")


class TestCheckpointLine(GovernorCase):
    """Helper command (hardening, Oct 21, 2026): the checkpoint line's
    item id and timestamp are machine-derived — workers append the
    printed line verbatim and never hand-write either."""

    NOW = T0 + 70 * 60

    def _running_linked(self, title, tracker_ref=72):
        iid = self.enqueue(title, now=T0, tracker_ref=tracker_ref)["id"]
        self.admit(now=T0)
        gov.do_started(self.store, iid, "w-" + iid, now=T0)
        return iid

    def test_line_for_linked_item_round_trips_and_binds(self):
        iid = self._running_linked("generates a line")
        line = gov.do_checkpoint_line(self.store, iid, "gates running",
                                      now=self.NOW)
        self.assertTrue(line.startswith(gov.CHECKPOINT_MARKER + " "))
        self.assertEqual(line.count("\n"), 0)
        cp = gov.parse_checkpoint("human notes\n" + line)
        self.assertEqual(cp["item"], iid)
        self.assertEqual(cp["ts"], self.NOW)
        self.assertEqual(cp["state"], "gates running")
        item = self.items()[iid]
        cps = {iid: {"ts": cp["ts"], "tracker_id": 72,
                     "state": cp["state"]}}
        self.assertTrue(gov._checkpoint_fresh(item, cps, self.NOW + 30))

    def test_state_with_quotes_and_unicode_survives(self):
        iid = self._running_linked("tricky state")
        state = 'fixing "quoted" bits — ünïcode ✓ and \\backslash'
        line = gov.do_checkpoint_line(self.store, iid, state, now=self.NOW)
        cp = gov.parse_checkpoint(line)
        self.assertEqual(cp["state"], state)

    def test_refused_for_unknown_item(self):
        with self.assertRaises(gov.GovernorError):
            gov.do_checkpoint_line(self.store, "no-such-item", "x",
                                   now=self.NOW)

    def test_refused_for_unlinked_item(self):
        iid = self.enqueue("no link at all", now=T0)["id"]
        with self.assertRaises(gov.GovernorError) as ctx:
            gov.do_checkpoint_line(self.store, iid, "x", now=self.NOW)
        self.assertIn("tracker_ref", str(ctx.exception))

    def test_refused_for_terminal_items(self):
        iid = self._running_linked("will finish")
        gov.do_close(self.store, iid, "done", now=T0 + 10)
        with self.assertRaises(gov.GovernorError):
            gov.do_checkpoint_line(self.store, iid, "x", now=self.NOW)
        iid2 = self._running_linked("will fail", tracker_ref=73)
        gov.do_close(self.store, iid2, "failed", error="boom",
                     now=T0 + 10)
        with self.assertRaises(gov.GovernorError):
            gov.do_checkpoint_line(self.store, iid2, "x", now=self.NOW)

    def test_queued_linked_item_can_generate(self):
        # A worker checkpointing before its first admit window still
        # gets a line; only unknown/unlinked/terminal are refused.
        iid = self.enqueue("queued but linked", now=T0,
                           tracker_ref=72)["id"]
        line = gov.do_checkpoint_line(self.store, iid, "starting",
                                      now=self.NOW)
        self.assertEqual(gov.parse_checkpoint(line)["item"], iid)


class TestCheckpointLineCli(unittest.TestCase):
    def test_checkpoint_line_cli(self):
        d = tempfile.mkdtemp(prefix="gov-cpline-cli-")
        try:
            shutil.copy(os.path.join(HERE, "limits.yaml"),
                        os.path.join(d, "limits.yaml"))
            env = dict(os.environ, GOVERNOR_LOAD1="1.0")
            script = os.path.join(HERE, "governor.py")

            def run(*argv):
                return subprocess.run(
                    [sys.executable, script, "--dir", d] + list(argv),
                    capture_output=True, text=True, env=env, timeout=30)

            r = run("enqueue", "--title", "linked job",
                    "--tracker-ref", "72",
                    "--owner-chat-id", "test-chat",
                    "--brief-text", "# linked job\n\nDo the work, then "
                                    "report back with evidence.\n")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            iid = json.loads(r.stdout)["id"]
            before = time.time()
            r = run("checkpoint-line", "--id", iid, "--state",
                    "cli state")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            line = r.stdout.strip()
            cp = gov.parse_checkpoint(line)
            self.assertEqual(cp["item"], iid)
            self.assertEqual(cp["state"], "cli state")
            self.assertGreaterEqual(cp["ts"], before - 1)
            self.assertLessEqual(cp["ts"], time.time() + 1)
            r = run("enqueue", "--title", "unlinked job",
                    "--owner-chat-id", "test-chat",
                    "--brief-text", "# unlinked job\n\nDo the work, then "
                                    "report back with evidence.\n")
            iid2 = json.loads(r.stdout)["id"]
            r = run("checkpoint-line", "--id", iid2, "--state", "x")
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("tracker_ref",
                          json.loads(r.stdout)["detail"])
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestMalformedCheckpoints(GovernorCase):
    """Malformation visibility (hardening, Oct 21, 2026): a running,
    tracker-linked item whose linked entry CONTAINS the marker but
    yields no valid bound checkpoint is flagged — unparseable, wrong
    item name, or absurd timestamp. No marker at all is the ordinary
    stale case and is NOT flagged."""

    NOW = T0 + 70 * 60
    YEAR = 365 * 24 * 3600

    def _running_linked(self, title, tracker_ref):
        iid = self.enqueue(title, now=T0, tracker_ref=tracker_ref)["id"]
        self.admit(now=T0)
        gov.do_started(self.store, iid, "w-" + iid, now=T0)
        return iid

    def _details(self, item_id, ts, state="working"):
        return ('notes\nGOVERNOR-CHECKPOINT {"item": "%s", "ts": %s, '
                '"state": "%s"}' % (item_id, ts, state))

    def _malformed(self, entries):
        return gov.find_malformed_checkpoints(self.store, entries,
                                              now=self.NOW)

    def test_wrong_item_marker_flagged(self):
        iid = self._running_linked("wrong name", 72)
        entries = [{"id": 72,
                    "details": self._details("some-other-item",
                                             self.NOW - 60)}]
        self.assertEqual(self._malformed(entries), [iid])

    def test_year_stale_ts_flagged(self):
        iid = self._running_linked("year stale", 72)
        entries = [{"id": 72,
                    "details": self._details(iid, self.NOW - self.YEAR)}]
        self.assertEqual(self._malformed(entries), [iid])

    def test_unparseable_marker_flagged(self):
        iid = self._running_linked("broken json", 72)
        entries = [{"id": 72,
                    "details": "notes GOVERNOR-CHECKPOINT {oops"}]
        self.assertEqual(self._malformed(entries), [iid])

    def test_wellformed_fresh_not_flagged(self):
        iid = self._running_linked("healthy", 72)
        entries = [{"id": 72,
                    "details": self._details(iid, self.NOW - 60)}]
        self.assertEqual(self._malformed(entries), [])

    def test_no_marker_not_flagged(self):
        self._running_linked("never checkpointed", 72)
        entries = [{"id": 72, "details": "plain human notes only"}]
        self.assertEqual(self._malformed(entries), [])

    def test_marker_in_wrong_entry_not_flagged_for_this_item(self):
        # The marker sits in some OTHER entry; this item's linked
        # entry carries none — ordinary absence, not malformation.
        iid = self._running_linked("clean link", 72)
        entries = [{"id": 72, "details": "nothing here"},
                   {"id": 99,
                    "details": self._details(iid, self.NOW - 60)}]
        self.assertEqual(self._malformed(entries), [])

    def test_queued_item_not_examined(self):
        iid = self.enqueue("queued with bad entry", now=T0,
                           tracker_ref=72)["id"]
        entries = [{"id": 72,
                    "details": self._details("some-other-item",
                                             self.NOW - 60)}]
        self.assertEqual(self._malformed(entries), [])


class TestJanitorV2(GovernorCase):
    """Janitor v2 heartbeat / lease / takeover (JANITOR-V2-DESIGN.md,
    Oct 22, 2026). All clocks are explicit; files live in the temp
    governor directory from GovernorCase."""

    RUN_A = "run-aaaa"
    RUN_B = "run-bbbb"

    def write(self, run=RUN_A, **kw):
        kw.setdefault("now", T0)
        return gov.do_heartbeat_write(self.store, run, **kw)

    def beat(self, run=RUN_A, now=T0):
        return gov.do_heartbeat_beat(self.store, run, now=now, pid=4242)

    # ----- heartbeat write / beat / read -----

    def test_heartbeat_write_fields_and_merge(self):
        rec = self.write(state="two\nlines   here", hold=True, workers=3,
                         expires_ts=T0 + 86400, last_scan_ts=T0 - 60)
        self.assertEqual(rec["run_id"], self.RUN_A)
        self.assertEqual(rec["state"], "two lines here")
        self.assertTrue(rec["hold"])
        self.assertEqual(rec["workers"], 3)
        self.assertEqual(rec["expires_ts"], T0 + 86400)
        self.assertEqual(rec["last_scan_ts"], T0 - 60)
        self.assertEqual(rec["updated_ts"], T0)
        # A later turn states only what changed; the rest is kept.
        rec2 = self.write(state="idle", now=T0 + 120)
        self.assertEqual(rec2["state"], "idle")
        self.assertTrue(rec2["hold"])
        self.assertEqual(rec2["expires_ts"], T0 + 86400)
        self.assertEqual(rec2["updated_ts"], T0 + 120)

    def test_heartbeat_write_new_run_resets(self):
        self.write(expires_ts=T0 + 100, workers=5)
        rec = gov.do_heartbeat_write(self.store, self.RUN_B, now=T0 + 10)
        self.assertEqual(rec["run_id"], self.RUN_B)
        self.assertIsNone(rec["expires_ts"])
        self.assertEqual(rec["workers"], 0)

    def test_beat_publishes_heartbeat(self):
        self.write(state="working", workers=2)
        out = self.beat(now=T0 + 30)
        self.assertTrue(out["beat"])
        with open(self.store.heartbeat_path) as f:
            hb = json.load(f)
        self.assertEqual(hb["ts"], T0 + 30)
        self.assertEqual(hb["run_id"], self.RUN_A)
        self.assertEqual(hb["state"], "working")
        self.assertEqual(hb["workers"], 2)
        self.assertEqual(hb["state_updated_ts"], T0)
        self.assertEqual(hb["beat_pid"], 4242)
        read = gov.do_heartbeat_read(self.store, now=T0 + 60)
        self.assertTrue(read["present"])
        self.assertTrue(read["fresh"])

    def test_beat_refuses_without_state_record(self):
        out = self.beat()
        self.assertFalse(out["beat"])
        self.assertEqual(out["reason"], "no_state_record")

    def test_beat_refuses_run_mismatch(self):
        self.write()
        out = self.beat(run=self.RUN_B)
        self.assertFalse(out["beat"])
        self.assertEqual(out["reason"], "state_run_mismatch")

    def test_beat_refuses_when_superseded(self):
        self.write()
        self.assertTrue(self.beat(now=T0)["beat"])
        gov.do_janitor_lease(self.store, "acquire", self.RUN_A, now=T0)
        got = gov.do_janitor_lease(self.store, "acquire", self.RUN_B,
                                   now=T0 + 1000)
        self.assertTrue(got["acquired"])
        out = self.beat(now=T0 + 1000)
        self.assertFalse(out["beat"])
        self.assertEqual(out["reason"], "superseded")

    def test_beat_refuses_after_expiry(self):
        self.write(expires_ts=T0 + 100)
        self.assertTrue(self.beat(now=T0 + 50)["beat"])
        out = self.beat(now=T0 + 101)
        self.assertFalse(out["beat"])
        self.assertEqual(out["reason"], "expired")

    def test_heartbeat_read_absent_and_stale(self):
        read = gov.do_heartbeat_read(self.store, now=T0)
        self.assertFalse(read["present"])
        self.assertTrue(read["stale"])
        self.write()
        self.beat(now=T0)
        self.assertTrue(gov.do_heartbeat_read(self.store, now=T0 + 899)
                        ["fresh"])
        read = gov.do_heartbeat_read(self.store, now=T0 + 901)
        self.assertTrue(read["stale"])
        self.assertFalse(read["fresh"])
        self.assertEqual(read["age_seconds"], 901)

    # ----- lease -----

    def test_lease_acquire_and_check(self):
        out = gov.do_janitor_lease(self.store, "acquire", self.RUN_A, now=T0)
        self.assertTrue(out["acquired"])
        again = gov.do_janitor_lease(self.store, "acquire", self.RUN_A,
                                     now=T0 + 5)
        self.assertTrue(again["acquired"])
        self.assertEqual(again["lease"]["acquired_ts"], T0)
        self.assertTrue(gov.do_janitor_lease(
            self.store, "check", self.RUN_A, now=T0 + 6)["owns"])
        self.assertFalse(gov.do_janitor_lease(
            self.store, "check", self.RUN_B, now=T0 + 6)["owns"])

    def test_lease_refuses_while_holder_fresh(self):
        self.write()
        self.beat(now=T0)
        gov.do_janitor_lease(self.store, "acquire", self.RUN_A, now=T0)
        out = gov.do_janitor_lease(self.store, "acquire", self.RUN_B,
                                   now=T0 + 60)
        self.assertFalse(out["acquired"])
        self.assertEqual(out["reason"], "holder_alive")

    def test_lease_takeover_when_holder_stale(self):
        self.write()
        self.beat(now=T0)
        gov.do_janitor_lease(self.store, "acquire", self.RUN_A, now=T0)
        out = gov.do_janitor_lease(self.store, "acquire", self.RUN_B,
                                   now=T0 + 1000)
        self.assertTrue(out["acquired"])
        self.assertEqual(out["took_over_from"], self.RUN_A)

    def test_lease_takeover_when_holder_expired_but_heartbeat_fresh(self):
        # Day rollover: the outgoing run's refresher may still beat
        # inside its grace, but its recorded expiry has passed, so the
        # incoming run takes the lease without waiting out staleness.
        self.write(expires_ts=T0 + 100)
        self.beat(now=T0)
        gov.do_janitor_lease(self.store, "acquire", self.RUN_A, now=T0)
        out = gov.do_janitor_lease(self.store, "acquire", self.RUN_B,
                                   now=T0 + 150)
        self.assertTrue(out["acquired"])

    def test_lease_release_owner_only(self):
        gov.do_janitor_lease(self.store, "acquire", self.RUN_A, now=T0)
        out = gov.do_janitor_lease(self.store, "release", self.RUN_B, now=T0)
        self.assertFalse(out["released"])
        out = gov.do_janitor_lease(self.store, "release", self.RUN_A, now=T0)
        self.assertTrue(out["released"])
        self.assertIsNone(gov.do_janitor_lease(
            self.store, "status", now=T0)["lease"])

    # ----- takeover record -----

    def test_takeover_guard_and_report_cycle(self):
        read = gov.do_janitor_takeover(self.store, "read", now=T0)
        self.assertIsNone(read["takeover"])
        self.assertFalse(read["guard_active"])
        out = gov.do_janitor_takeover(self.store, "record", now=T0,
                                      previous_run_id=self.RUN_A)
        self.assertTrue(out["recorded"])
        read = gov.do_janitor_takeover(self.store, "read", now=T0 + 100)
        self.assertTrue(read["guard_active"])
        self.assertFalse(read["failed_replacement"])
        read = gov.do_janitor_takeover(self.store, "read", now=T0 + 700)
        self.assertTrue(read["guard_active"])
        self.assertTrue(read["failed_replacement"])
        marked = gov.do_janitor_takeover(self.store, "mark-reported",
                                         now=T0 + 700)
        self.assertTrue(marked["marked"])
        read = gov.do_janitor_takeover(self.store, "read", now=T0 + 800)
        self.assertFalse(read["failed_replacement"])
        read = gov.do_janitor_takeover(self.store, "read", now=T0 + 1900)
        self.assertFalse(read["guard_active"])

    def test_takeover_mark_reported_without_record(self):
        out = gov.do_janitor_takeover(self.store, "mark-reported", now=T0)
        self.assertFalse(out["marked"])


class TestJanitorV2Cli(unittest.TestCase):
    def test_janitor_v2_cli_round_trip(self):
        d = tempfile.mkdtemp(prefix="gov-jv2-cli-")
        try:
            shutil.copy(os.path.join(HERE, "limits.yaml"),
                        os.path.join(d, "limits.yaml"))
            script = os.path.join(HERE, "governor.py")

            def run(*argv):
                return subprocess.run(
                    [sys.executable, script, "--dir", d] + list(argv),
                    capture_output=True, text=True, timeout=30)

            r = run("heartbeat-read")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertFalse(json.loads(r.stdout)["present"])
            r = run("heartbeat-write", "--run-id", "run-cli",
                    "--state", "starting", "--workers", "0",
                    "--expires-ts", "9999999999")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            r = run("janitor-lease", "--action", "acquire",
                    "--run-id", "run-cli")
            self.assertTrue(json.loads(r.stdout)["acquired"])
            r = run("heartbeat-beat", "--run-id", "run-cli")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertTrue(json.loads(r.stdout)["beat"])
            r = run("heartbeat-beat", "--run-id", "run-other")
            self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
            self.assertFalse(json.loads(r.stdout)["beat"])
            r = run("heartbeat-read")
            self.assertTrue(json.loads(r.stdout)["fresh"])
            r = run("janitor-takeover", "--action", "record",
                    "--previous-run-id", "run-cli")
            self.assertTrue(json.loads(r.stdout)["recorded"])
            r = run("janitor-takeover", "--action", "read")
            self.assertTrue(json.loads(r.stdout)["guard_active"])
            r = run("janitor-lease", "--action", "check",
                    "--run-id", "run-cli")
            self.assertTrue(json.loads(r.stdout)["owns"])
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestBuildPriority(GovernorCase):
    """Build-priority policy (Pete, Oct 22, 2026): every build-class
    brief gets the low-priority wrapper requirement injected at enqueue
    (limits.yaml build_priority: nice 19, ionice idle, via bgrun.sh), so
    chat dispatch and verbatim janitor spawns alike carry it. Light
    briefs are untouched, and injection never duplicates."""

    def _brief_text(self, item_id):
        rel = self.items()[item_id]["brief"]
        with open(os.path.join(self.dir, rel)) as f:
            return f.read()

    def test_build_brief_gets_priority_block(self):
        iid = self.enqueue("compile it", resource="build",
                           brief_text="# compile it\n\ndo the build\n")["id"]
        text = self._brief_text(iid)
        self.assertIn(gov.BUILD_PRIORITY_MARKER, text)
        self.assertIn("bgrun.sh", text)
        self.assertIn("nice 19", text)
        self.assertTrue(text.startswith("# compile it"))

    def test_light_brief_untouched(self):
        iid = self.enqueue("read things", resource="light",
                           brief_text="# read things\n")["id"]
        self.assertNotIn(gov.BUILD_PRIORITY_MARKER, self._brief_text(iid))

    def test_injection_not_duplicated(self):
        body = "# b\n\n%s\n\nalready here\n" % gov.BUILD_PRIORITY_MARKER
        iid = self.enqueue("b", resource="build", brief_text=body)["id"]
        text = self._brief_text(iid)
        self.assertEqual(text.count(gov.BUILD_PRIORITY_MARKER), 1)
        self.assertEqual(text.count("## Governor build priority"), 0)

    def test_build_brief_file_also_injected(self):
        src = os.path.join(self.dir, "src-brief.md")
        with open(src, "w") as f:
            f.write("# from file\n")
        iid = self.enqueue("b", resource="build", brief_file=src)["id"]
        self.assertIn(gov.BUILD_PRIORITY_MARKER, self._brief_text(iid))


class TestConstrainedFix(GovernorCase):
    """Constrained-fix fast path (Pete, Oct 22, 2026): enqueue
    --constrained records the classification on the item and injects the
    fast-path block (local lint only; full gates on Prometheus via
    gates_dispatch.py) into the stored brief, so verbatim spawns on
    every path carry it. Non-constrained briefs are untouched; the flag
    refuses fan-out bundles and a limits.yaml-disabled fast path."""

    def _brief_text(self, item_id):
        rel = self.items()[item_id]["brief"]
        with open(os.path.join(self.dir, rel)) as f:
            return f.read()

    def test_constrained_brief_gets_block_and_flag(self):
        iid = self.enqueue("fix the tile", resource="light",
                           brief_text="# fix the tile\n",
                           constrained=True)["id"]
        text = self._brief_text(iid)
        self.assertIn(gov.CONSTRAINED_MARKER, text)
        self.assertIn("gates_dispatch.py", text)
        self.assertIn("LINT ONLY", text)
        self.assertTrue(self.items()[iid]["constrained"])

    def test_unconstrained_brief_untouched(self):
        iid = self.enqueue("plain work", resource="light",
                           brief_text="# plain\n")["id"]
        self.assertNotIn(gov.CONSTRAINED_MARKER, self._brief_text(iid))
        self.assertFalse(self.items()[iid]["constrained"])

    def test_constrained_build_gets_both_blocks(self):
        iid = self.enqueue("small rust fix", resource="build",
                           brief_text="# small rust fix\n",
                           constrained=True)["id"]
        text = self._brief_text(iid)
        self.assertIn(gov.BUILD_PRIORITY_MARKER, text)
        self.assertIn(gov.CONSTRAINED_MARKER, text)

    def test_constrained_brief_file_also_injected(self):
        src = os.path.join(self.dir, "src-brief.md")
        with open(src, "w") as f:
            f.write("# from file\n")
        iid = self.enqueue("b", resource="light", brief_file=src,
                           constrained=True)["id"]
        self.assertIn(gov.CONSTRAINED_MARKER, self._brief_text(iid))

    def test_injection_not_duplicated(self):
        body = "# b\n\n%s\n\nalready here\n" % gov.CONSTRAINED_MARKER
        iid = self.enqueue("b", resource="light", brief_text=body,
                           constrained=True)["id"]
        text = self._brief_text(iid)
        self.assertEqual(text.count(gov.CONSTRAINED_MARKER), 1)
        self.assertEqual(text.count("## Governor constrained-fix"), 0)

    def test_constrained_fanout_refused(self):
        with self.assertRaises(gov.GovernorError):
            self.enqueue("bundle", brief_text="# b\n", constrained=True,
                         fanout=2)

    def test_constrained_disabled_refused(self):
        self.store.limits["constrained_fix"] = {"enabled": False}
        with self.assertRaises(gov.GovernorError):
            self.enqueue("b", brief_text="# b\n", constrained=True)


class TestUrgentWork(GovernorCase):
    """Urgent-work category (Pete, Oct 23, 2026): a dedicated pool of
    urgent slots (budgets.urgent_slots; the fixture inherits the live
    value 2). Only the four qualifying categories may carry the mark.
    Urgent items admit against the urgent pool only — bypassing the
    build/light/total caps and the load circuit breaker — resolve
    first in a mixed pass, and never lend their slots to non-urgent
    work. Urgent occupancy instead limits NEW build admissions
    (capacity = build slots - active urgent items, grandfathering
    running builds) and never limits light admissions."""

    def _fill_normal_budgets(self):
        """Admit and start 1 build + 4 light non-urgent items: every
        normal budget in the fixture (build 1, light 4, total 5) is
        fully consumed. Returns the worker ids."""
        b = self.enqueue("the build", resource="build")["id"]
        lights = [self.enqueue("light %d" % i)["id"] for i in range(4)]
        out = self.admit()
        self.assertEqual(len(out["admitted"]), 5)
        workers = []
        for iid in out["admitted"]:
            gov.do_started(self.store, iid, "w-" + iid, now=T0)
            workers.append("w-" + iid)
        return workers

    def _restore_build_slots(self, n):
        # The fixture pins build_slots to 1; the limiter cases are
        # specified against Pete's build limit of 2, so restore it and
        # reload the store (the lock-contention test's rewrite
        # pattern).
        path = os.path.join(self.dir, "limits.yaml")
        with open(path) as f:
            text = f.read()
        with open(path, "w") as f:
            f.write(text.replace("build_slots: 1",
                                 "build_slots: %d" % n))
        self.store = gov.Store(self.dir)

    def test_urgent_admits_with_build_and_light_full(self):
        workers = self._fill_normal_budgets()
        u = self.enqueue("urgent fix", resource="build",
                         urgent="broken-build", now=T0 + 1)["id"]
        out = self.admit(snapshot=running_snapshot(*workers), now=T0 + 2)
        self.assertEqual(out["admitted"], [u])
        self.assertEqual(out["urgent_admitted"], [u])
        self.assertEqual(self.items()[u]["state"], "admitted")

    def test_urgent_admits_under_tripped_circuit_breaker(self):
        n = self.enqueue("normal work")["id"]
        u = self.enqueue("urgent fix", urgent="security", now=T0 + 1)["id"]
        out = self.admit(now=T0 + 2, load1=13.0)  # fixture breaker: 12.0
        self.assertTrue(out["circuit_breaker"])
        self.assertEqual(out["admitted"], [u])
        self.assertEqual(self.items()[n]["state"], "queued")

    def test_third_urgent_waits_for_a_slot(self):
        u1 = self.enqueue("urgent one", urgent="broken-build")["id"]
        u2 = self.enqueue("urgent two", urgent="user-urgent",
                          now=T0 + 1)["id"]
        out = self.admit(now=T0 + 2)
        self.assertEqual(out["admitted"], [u1, u2])
        u3 = self.enqueue("urgent three", urgent="security",
                          now=T0 + 3)["id"]
        out = self.admit(now=T0 + 4)
        self.assertEqual(out["admitted"], [])  # both urgent slots held
        gov.do_started(self.store, u1, "w-u1", now=T0 + 4)
        gov.do_started(self.store, u2, "w-u2", now=T0 + 4)
        out = self.admit(snapshot=running_snapshot("w-u1", "w-u2"),
                         now=T0 + 5)
        self.assertEqual(out["admitted"], [])  # running holds them too
        gov.do_close(self.store, u1, "done", now=T0 + 6)
        out = self.admit(snapshot=running_snapshot("w-u2"), now=T0 + 7)
        self.assertEqual(out["admitted"], [u3])

    def test_nonurgent_never_consumes_urgent_capacity(self):
        workers = self._fill_normal_budgets()
        n = self.enqueue("normal extra", now=T0 + 1)["id"]
        u = self.enqueue("urgent extra", urgent="human-waiting",
                         now=T0 + 2)["id"]
        out = self.admit(snapshot=running_snapshot(*workers), now=T0 + 3)
        # The urgent pool has room; the non-urgent item cannot use it.
        self.assertEqual(out["admitted"], [u])
        self.assertEqual(self.items()[n]["state"], "queued")
        gov.do_started(self.store, u, "w-u", now=T0 + 3)
        gov.do_close(self.store, u, "done", now=T0 + 4)
        out = self.admit(snapshot=running_snapshot(*workers), now=T0 + 5)
        self.assertEqual(out["admitted"], [])  # normal caps still bind

    def test_urgent_resolves_before_nonurgent_in_mixed_pass(self):
        n = self.enqueue("fresh p2", cls="P2")["id"]
        u = self.enqueue("older urgent", cls="P4", urgent="user-urgent",
                         now=T0 + 1)["id"]
        out = self.admit(now=T0 + 2)
        self.assertEqual(out["admitted"], [u, n])

    def test_urgent_category_round_trips_enqueue_to_status(self):
        iid = self.enqueue("fix the heat", urgent="human-waiting")["id"]
        self.assertEqual(self.items()[iid]["urgent"], "human-waiting")
        plain = self.enqueue("plain work")["id"]
        self.assertIsNone(self.items()[plain].get("urgent"))
        text = gov.status_text(self.store, now=T0, load1=1.0)
        self.assertIn("urgent 2", text)  # the pool size in the limits line
        self.assertIn("URGENT:human-waiting", text)  # queued line marker
        self.store.rebuild()
        self.assertEqual(self.items()[iid]["urgent"], "human-waiting")

    def test_invalid_urgent_category_refused(self):
        with self.assertRaises(gov.GovernorError):
            self.enqueue("not qualifying", urgent="whenever")

    def test_urgent_fanout_refused(self):
        with self.assertRaises(gov.GovernorError):
            self.enqueue("bundle", urgent="security", fanout=2)

    def test_limiter_one_urgent_caps_new_builds_at_one(self):
        self._restore_build_slots(2)
        u = self.enqueue("urgent repair", urgent="human-waiting")["id"]
        out = self.admit()
        self.assertEqual(out["admitted"], [u])
        gov.do_started(self.store, u, "w-u", now=T0)
        b1 = self.enqueue("build one", resource="build", now=T0 + 1)["id"]
        b2 = self.enqueue("build two", resource="build", now=T0 + 2)["id"]
        out = self.admit(snapshot=running_snapshot("w-u"), now=T0 + 3)
        self.assertEqual(out["admitted"], [b1])
        self.assertEqual(self.items()[b2]["state"], "queued")

    def test_limiter_two_urgent_block_new_builds_light_unaffected(self):
        self._restore_build_slots(2)
        u1 = self.enqueue("urgent one", urgent="broken-build")["id"]
        u2 = self.enqueue("urgent two", resource="build",
                          urgent="security", now=T0 + 1)["id"]
        out = self.admit(now=T0 + 2)
        self.assertEqual(out["admitted"], [u1, u2])
        gov.do_started(self.store, u1, "w-u1", now=T0 + 2)
        gov.do_started(self.store, u2, "w-u2", now=T0 + 2)
        b = self.enqueue("a build", resource="build", now=T0 + 3)["id"]
        lite = self.enqueue("a light", now=T0 + 4)["id"]
        out = self.admit(snapshot=running_snapshot("w-u1", "w-u2"),
                         now=T0 + 5)
        self.assertEqual(out["admitted"], [lite])  # build blocked, light fine
        self.assertEqual(self.items()[b]["state"], "queued")

    def test_limiter_restores_when_urgent_completes(self):
        self._restore_build_slots(2)
        u = self.enqueue("urgent repair", urgent="broken-build")["id"]
        self.admit()
        gov.do_started(self.store, u, "w-u", now=T0)
        b1 = self.enqueue("build one", resource="build", now=T0 + 1)["id"]
        b2 = self.enqueue("build two", resource="build", now=T0 + 2)["id"]
        out = self.admit(snapshot=running_snapshot("w-u"), now=T0 + 3)
        self.assertEqual(out["admitted"], [b1])
        gov.do_started(self.store, b1, "w-b1", now=T0 + 3)
        gov.do_close(self.store, u, "done", now=T0 + 4)
        out = self.admit(snapshot=running_snapshot("w-b1"), now=T0 + 5)
        self.assertEqual(out["admitted"], [b2])  # intake restored

    def test_limiter_grandfathers_running_builds(self):
        self._restore_build_slots(2)
        b1 = self.enqueue("build one", resource="build")["id"]
        b2 = self.enqueue("build two", resource="build",
                          now=T0 + 1)["id"]
        out = self.admit(now=T0 + 2)
        self.assertEqual(out["admitted"], [b1, b2])
        gov.do_started(self.store, b1, "w-b1", now=T0 + 2)
        gov.do_started(self.store, b2, "w-b2", now=T0 + 2)
        u = self.enqueue("urgent arrival", urgent="user-urgent",
                         now=T0 + 3)["id"]
        out = self.admit(snapshot=running_snapshot("w-b1", "w-b2"),
                         now=T0 + 4)
        self.assertEqual(out["admitted"], [u])  # urgent pool admits it
        gov.do_started(self.store, u, "w-u", now=T0 + 4)
        # Neither running build is halted or preempted.
        self.assertEqual(self.items()[b1]["state"], "running")
        self.assertEqual(self.items()[b2]["state"], "running")
        b3 = self.enqueue("build three", resource="build",
                          now=T0 + 5)["id"]
        snap = running_snapshot("w-b1", "w-b2", "w-u")
        out = self.admit(snapshot=snap, now=T0 + 6)
        self.assertEqual(out["admitted"], [])  # 2 running >= cap 1
        gov.do_close(self.store, b1, "done", now=T0 + 7)
        out = self.admit(snapshot=running_snapshot("w-b2", "w-u"),
                         now=T0 + 8)
        self.assertEqual(out["admitted"], [])  # 1 running, cap 1: not below
        gov.do_close(self.store, b2, "done", now=T0 + 9)
        out = self.admit(snapshot=running_snapshot("w-u"), now=T0 + 10)
        self.assertEqual(out["admitted"], [b3])  # below cap: intake resumes

    def test_janitor_snapshot_pass_admits_urgent(self):
        # The janitor path end to end: snapshot derived from governor
        # state + /proc evidence only (build_janitor_snapshot — the
        # janitor never sees a chat-supplied snapshot), then the same
        # do_admit entry point the janitor's admit call runs.
        workers = self._fill_normal_budgets()
        u = self.enqueue("urgent fix", resource="build",
                         urgent="broken-build", now=T0 + 1)["id"]
        snap = gov.build_janitor_snapshot(self.store, now=T0 + 2)
        self.assertEqual(len(snap["agents"]), 5)  # young workers protected
        out = gov.do_admit(self.store, snap, now=T0 + 2, load1=1.0)
        self.assertEqual(out["admitted"], [u])
        self.assertEqual(out["urgent_admitted"], [u])

    def test_urgent_cli_round_trip(self):
        d = tempfile.mkdtemp(prefix="gov-cli-urgent-")
        try:
            shutil.copy(os.path.join(HERE, "limits.yaml"),
                        os.path.join(d, "limits.yaml"))
            env = dict(os.environ, GOVERNOR_LOAD1="1.0")
            script = os.path.join(HERE, "governor.py")

            def run(*argv):
                return subprocess.run(
                    [sys.executable, script, "--dir", d] + list(argv),
                    capture_output=True, text=True, env=env, timeout=30)

            r = run("enqueue", "--title", "cli urgent fix",
                    "--resource", "build", "--urgent", "broken-build",
                    "--owner-chat-id", "test-chat",
                    "--brief-text", "# cli urgent fix\n\nFix the broken "
                                    "build, then report back.\n")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            iid = json.loads(r.stdout)["id"]
            with open(os.path.join(d, "state.json")) as f:
                item = json.load(f)["items"][iid]
            self.assertEqual(item["urgent"], "broken-build")
            r = run("status")
            self.assertEqual(r.returncode, 0)
            self.assertIn("URGENT:broken-build", r.stdout)
            self.assertIn("urgent 2", r.stdout)
            r = run("enqueue", "--title", "not qualifying",
                    "--urgent", "whenever",
                    "--owner-chat-id", "test-chat",
                    "--brief-text", "# not qualifying\n\nDo the work.\n")
            self.assertNotEqual(r.returncode, 0)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestCircuitBreakerAndSanity(GovernorCase):
    """Oct 24, 2026: placeholder-brief root-cause fix, pre-admission
    sanity check, no-progress circuit breaker, bundle-parent terminal
    cleanup. Incident shape: health-folder bundle parent ...9105 done
    while its 6 children (103-byte placeholder briefs, attempts 51)
    cycled queued->admitted for ~6 hours holding 6 of 9 light slots."""

    REAL_BRIEF = ("# real work\n\nInvestigate the thing, fix it, and "
                  "report back with evidence.\n")

    def _breaker_events(self, item_id):
        return [ev for ev in self.store.read_events()
                if ev.get("event") == "circuit_breaker"
                and ev.get("item", {}).get("id") == item_id]

    def test_fanout_children_are_reservations_sharing_parent_brief(self):
        src = os.path.join(self.dir, "src-brief.md")
        with open(src, "w") as f:
            f.write(self.REAL_BRIEF)
        res = self.enqueue("bundle via file", brief_file=src, fanout=3)
        parent = self.items()[res["id"]]
        with open(os.path.join(self.dir, parent["brief"])) as f:
            parent_text = f.read()
        self.assertEqual(parent_text, self.REAL_BRIEF)
        for child_id in res["children"]:
            child = self.items()[child_id]
            self.assertTrue(child["reservation"])
            self.assertFalse(child["executable"])
            # Shares the parent's brief by reference; no child brief
            # file was written, and nothing contains the placeholder.
            self.assertEqual(child["brief"], parent["brief"])
            self.assertFalse(os.path.exists(os.path.join(
                self.dir, "briefs", child_id + ".md")))
            self.assertNotIn(gov.PLACEHOLDER_MARKER, parent_text)
        out = self.admit()
        self.assertEqual(out["admitted"], [res["id"]])

    def test_enqueue_without_brief_refused(self):
        with self.assertRaises(gov.GovernorError) as ctx:
            gov.do_enqueue(self.store, "no brief job",
                           owner_chat_id="test-chat", now=T0)
        self.assertIn("requires a brief", str(ctx.exception))
        self.assertEqual(self.items(), {})
        # The explicit opt-in still works and is flagged, never silent.
        out = gov.do_enqueue(self.store, "explicit placeholder",
                             owner_chat_id="test-chat", now=T0,
                             allow_no_brief=True)
        item = self.items()[out["id"]]
        self.assertTrue(item["brief_placeholder"])
        with open(os.path.join(self.dir, item["brief"])) as f:
            text = f.read()
        self.assertIn(gov.PLACEHOLDER_MARKER, text)

    def test_sanity_placeholder_strikes_then_breaker_parks(self):
        out = gov.do_enqueue(self.store, "placeholder job",
                             owner_chat_id="test-chat", now=T0,
                             allow_no_brief=True)
        iid = out["id"]
        for cycle in range(1, 5):
            res = self.admit(now=T0 + cycle)
            self.assertEqual(res["admitted"], [])
            self.assertEqual(res["sanity_failed"][0]["id"], iid)
            self.assertEqual(res["sanity_failed"][0]["reason"],
                             "placeholder brief")
            self.assertEqual(res["circuit_breaker_tripped"], [])
            self.assertEqual(self.items()[iid]["state"], "queued")
            self.assertEqual(self.items()[iid]["no_progress_strikes"],
                             cycle)
            self.assertEqual(self.items()[iid]["last_sanity_error"],
                             "placeholder brief")
        res = self.admit(now=T0 + 5)
        self.assertEqual(res["circuit_breaker_tripped"], [iid])
        item = self.items()[iid]
        self.assertEqual(item["state"], "failed")
        self.assertEqual(item["last_error"],
                         "sanity-check: placeholder brief")
        # Parked: later passes neither re-examine nor re-trip it, and
        # exactly one breaker event exists for the item.
        res = self.admit(now=T0 + 6)
        self.assertEqual(res["sanity_failed"], [])
        self.assertEqual(res["circuit_breaker_tripped"], [])
        self.assertEqual(len(self._breaker_events(iid)), 1)

    def test_sanity_check_reasons(self):
        iid = self.enqueue("will lose brief")["id"]
        os.unlink(os.path.join(self.dir, self.items()[iid]["brief"]))
        self.assertEqual(gov.sanity_check(self.store, self.items()[iid]),
                         "brief missing or unreadable")
        iid2 = self.enqueue("will lose owner")["id"]
        self.items()[iid2]["owner_chat_id"] = None
        self.items()[iid2]["owner_chat_name"] = None
        self.store.save_state()
        self.assertEqual(gov.sanity_check(self.store, self.items()[iid2]),
                         "missing owner")
        iid3 = self.enqueue("tiny brief", brief_text="# only a title\n",
                            )["id"]
        self.assertIsNotNone(gov.sanity_check(self.store,
                                              self.items()[iid3]))

    def test_breaker_trips_on_stale_cycles_without_start(self):
        iid = self.enqueue("never picked up")["id"]
        self.admit()  # admitted at T0, never started
        tripped_at = None
        for cycle in range(1, 8):
            res = self.admit(now=T0 + cycle * 600)
            if res["circuit_breaker_tripped"]:
                tripped_at = cycle
                break
            self.assertIn(iid, res["requeued"])
            self.assertIn(iid, res["admitted"])  # cycled again
        self.assertEqual(tripped_at, 5)
        item = self.items()[iid]
        self.assertEqual(item["state"], "failed")
        self.assertEqual(item["last_error"],
                         "circuit-breaker: no progress after 5 cycles")
        self.assertEqual(len(self._breaker_events(iid)), 1)
        res = self.admit(now=T0 + 99 * 600)
        self.assertEqual(res["admitted"], [])
        self.assertEqual(res["requeued"], [])

    def test_repeated_worker_failures_trip_breaker(self):
        iid = self.enqueue("flaky worker job")["id"]
        for cycle in range(5):
            now = T0 + cycle * 1000
            out = self.admit(now=now)
            self.assertIn(iid, out["admitted"])
            gov.do_started(self.store, iid, "w-%d" % cycle, now=now)
            snap = {"agents": [{"agent_id": "w-%d" % cycle,
                                "status": "failed"}],
                    "cron_active": []}
            res = self.admit(snapshot=snap, now=now + 10)
            if cycle < 4:
                self.assertEqual(res["interrupted"], [iid])
                self.assertEqual(self.items()[iid]["state"],
                                 "interrupted")
                # Isolate the breaker from the DESIGN S10 attempt cap.
                gov.do_requeue_interrupted(self.store, now=now + 20,
                                           max_attempts=99)
                self.assertEqual(self.items()[iid]["state"], "queued")
            else:
                self.assertEqual(res["circuit_breaker_tripped"], [iid])
                self.assertEqual(self.items()[iid]["state"], "failed")
                self.assertEqual(
                    self.items()[iid]["last_error"],
                    "circuit-breaker: no progress after 5 cycles")

    def test_breaker_never_trips_checkpoint_protected_worker(self):
        iid = self.enqueue("long job", tracker_ref=72)["id"]
        self.admit()
        gov.do_started(self.store, iid, "w-long", now=T0)
        for k in range(1, 7):
            now = T0 + k * 3600  # hours past the absent-worker TTL
            checkpoints = {iid: {"ts": now, "tracker_id": 72,
                                 "state": "working"}}
            snap = gov.build_janitor_snapshot(
                self.store, now=now, checkpoints=checkpoints)
            self.assertEqual(snap["agents"],
                             [{"agent_id": "w-long", "status": "running"}])
            self.admit(snapshot=snap, now=now)
            item = self.items()[iid]
            self.assertEqual(item["state"], "running")
            self.assertEqual(item["no_progress_strikes"], 0)
        # A bare snapshot carrying the checkpoints map protects it too.
        now = T0 + 10 * 3600
        snap = {"agents": [], "cron_active": [],
                "checkpoints": {iid: {"ts": now, "tracker_id": 72,
                                      "state": "working"}}}
        self.admit(snapshot=snap, now=now)
        self.assertEqual(self.items()[iid]["state"], "running")

    def test_starting_resets_strikes(self):
        iid = self.enqueue("slow to pick up")["id"]
        self.admit()
        self.admit(now=T0 + 600)   # stale cycle 1 (requeued+readmitted)
        out = self.admit(now=T0 + 1200)  # stale cycle 2
        self.assertIn(iid, out["admitted"])
        self.assertEqual(self.items()[iid]["no_progress_strikes"], 2)
        gov.do_started(self.store, iid, "w-slow", now=T0 + 1200)
        self.assertEqual(self.items()[iid]["no_progress_strikes"], 0)

    def test_bundle_parent_terminal_closes_children(self):
        src = os.path.join(self.dir, "bundle-brief.md")
        with open(src, "w") as f:
            f.write(self.REAL_BRIEF)
        res = self.enqueue("incident shaped bundle", brief_file=src,
                           fanout=6)
        self.admit()
        gov.do_started(self.store, res["id"], "w-coord", now=T0)
        gov.do_close(self.store, res["id"], "done", now=T0 + 60)
        for child in res["children"]:
            self.assertEqual(self.items()[child]["state"], "done")
        u = gov.usage(self.items(), EMPTY, self.store.limits)
        self.assertEqual(u["total"], 0)  # all slots freed
        res2 = self.enqueue("failing bundle", brief_file=src, fanout=2,
                            now=T0 + 100)
        self.admit(now=T0 + 100)
        gov.do_started(self.store, res2["id"], "w-coord2", now=T0 + 100)
        gov.do_close(self.store, res2["id"], "failed", error="boom",
                     now=T0 + 160)
        for child in res2["children"]:
            item = self.items()[child]
            self.assertEqual(item["state"], "failed")
            self.assertEqual(item["last_error"],
                             "bundle parent failed")

    def test_orphaned_children_closed_by_next_admit(self):
        # The pre-fix incident state, hand-built: a parent closed
        # done outside do_close, children still queued. The next
        # admission pass must close them instead of cycling them.
        res = self.enqueue("pre-orphaned bundle", fanout=3)
        parent = self.items()[res["id"]]
        parent["state"] = "done"
        parent["finished_at"] = T0
        self.store.save_state()
        self.admit(now=T0 + 10)
        for child in res["children"]:
            self.assertEqual(self.items()[child]["state"], "done")


class TestCircuitBreakerCli(unittest.TestCase):
    def test_cli_briefless_enqueue_refused_allow_no_brief_works(self):
        d = tempfile.mkdtemp(prefix="gov-breaker-cli-")
        try:
            shutil.copy(os.path.join(HERE, "limits.yaml"),
                        os.path.join(d, "limits.yaml"))
            script = os.path.join(HERE, "governor.py")

            def run(*argv):
                return subprocess.run(
                    [sys.executable, script, "--dir", d] + list(argv),
                    capture_output=True, text=True, timeout=30)

            r = run("enqueue", "--title", "no brief cli",
                    "--owner-chat-id", "test-chat")
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("requires a brief",
                          json.loads(r.stdout)["detail"])
            r = run("enqueue", "--title", "flagged placeholder cli",
                    "--owner-chat-id", "test-chat", "--allow-no-brief")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            iid = json.loads(r.stdout)["id"]
            with open(os.path.join(d, "state.json")) as f:
                item = json.load(f)["items"][iid]
            self.assertTrue(item["brief_placeholder"])
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestAbsentWorkerReconcile(GovernorCase):
    """Dec 16, 2026 incident: a running capture-fix worker was
    interrupted twice (~10 and ~13 minutes after starting) for being
    absent from a snapshot while actually running; five workers hit
    the same shape that day, including a direct-build worker killed
    2 minutes after a fresh remote heartbeat. Absence now reaps only
    from a complete, fresh snapshot, past the 60-minute blanket, with
    no fresh heartbeat, sustained past running_absent_minutes."""

    def _running(self, title="capture fix", started_at=T0, worker="w-cap"):
        iid = self.enqueue(title, now=started_at)["id"]
        self.admit(now=started_at)
        gov.do_started(self.store, iid, worker, now=started_at)
        return iid

    def test_incident_replay_incomplete_snapshot_never_reaps(self):
        iid = self._running()
        for offset in (608, 773, 3600, 3 * 3600):  # 10m08, 12m53, ...
            out = self.admit(now=T0 + offset)  # EMPTY = incomplete
            self.assertEqual(out["interrupted"], [])
            self.assertFalse(out["snapshot_complete"])
            self.assertIn({"id": iid, "reason": "snapshot_incomplete"},
                          out["absent_held"])
            self.assertEqual(self.items()[iid]["state"], "running")
            self.assertEqual(
                self.items()[iid].get("worker_failure_strikes", 0), 0)
            self.assertIsNone(self.items()[iid].get("absent_since"))

    def test_complete_snapshot_young_worker_held(self):
        iid = self._running()
        out = self.admit(snapshot=complete_snapshot(T0 + 11 * 60),
                         now=T0 + 11 * 60)
        self.assertEqual(out["interrupted"], [])
        self.assertEqual(out["absent_held"],
                         [{"id": iid, "reason": "young_worker"}])
        self.assertEqual(self.items()[iid]["state"], "running")

    def test_sustained_absence_reaps_after_grace(self):
        iid = self._running()
        t1 = T0 + 61 * 60
        out = self.admit(snapshot=complete_snapshot(t1), now=t1)
        self.assertEqual(out["interrupted"], [])
        self.assertEqual(self.items()[iid]["absent_since"], t1)
        out = self.admit(snapshot=complete_snapshot(t1 + 9 * 60),
                         now=t1 + 9 * 60)
        self.assertEqual(out["interrupted"], [])  # grace not elapsed
        out = self.admit(snapshot=complete_snapshot(t1 + 11 * 60),
                         now=t1 + 11 * 60)
        self.assertEqual(out["interrupted"], [iid])
        self.assertIn("absent from complete snapshots",
                      self.items()[iid]["last_error"])

    def test_running_sighting_clears_absence_stamp(self):
        iid = self._running()
        t1 = T0 + 61 * 60
        self.admit(snapshot=complete_snapshot(t1), now=t1)
        self.assertEqual(self.items()[iid]["absent_since"], t1)
        out = self.admit(
            snapshot=complete_snapshot(t1 + 300, ("w-cap", "running")),
            now=t1 + 300)
        self.assertEqual(out["interrupted"], [])
        self.assertIsNone(self.items()[iid]["absent_since"])
        # A later absence starts a fresh grace, not the old stamp.
        out = self.admit(snapshot=complete_snapshot(t1 + 11 * 60),
                         now=t1 + 11 * 60)
        self.assertEqual(out["interrupted"], [])
        self.assertEqual(self.items()[iid]["absent_since"], t1 + 11 * 60)

    def test_fresh_worker_heartbeat_protects_and_clears(self):
        iid = self._running()
        t1 = T0 + 61 * 60
        self.admit(snapshot=complete_snapshot(t1), now=t1)
        gov.do_worker_heartbeat(self.store, iid, state="building",
                                now=t1 + 60)
        self.assertIsNone(self.items()[iid]["absent_since"])
        snap = gov.build_janitor_snapshot(self.store, now=t1 + 120)
        self.assertIn("w-cap", {a["agent_id"] for a in snap["agents"]})
        out = self.admit(snapshot=complete_snapshot(t1 + 20 * 60),
                         now=t1 + 20 * 60)
        # Heartbeat stale by then, but absence grace restarts here.
        self.assertEqual(out["interrupted"], [])
        self.assertEqual(self.items()[iid]["state"], "running")

    def test_fresh_remote_heartbeat_protects_direct_worker(self):
        iid = self._running(title="direct ota", worker="direct:chat")
        self.items()[iid]["direct_build"] = True
        self.items()[iid]["placement"] = "remote"
        self.store.save_state()
        gov.do_remote_heartbeat(self.store, iid, state="ota running",
                                now=T0 + 10 * 60)
        for offset in (12 * 60, 61 * 60, 3 * 3600):
            out = self.admit(
                snapshot=complete_snapshot(T0 + offset),
                now=T0 + offset)
            self.assertEqual(out["interrupted"], [])
            self.assertEqual(self.items()[iid]["state"], "running")
        snap = gov.build_janitor_snapshot(self.store, now=T0 + 3 * 3600)
        self.assertIn("direct:chat",
                      {a["agent_id"] for a in snap["agents"]})

    def test_stale_complete_snapshot_cannot_reap(self):
        iid = self._running()
        t1 = T0 + 3 * 3600
        snap = complete_snapshot(t1 - 3600)  # taken an hour ago
        out = self.admit(snapshot=snap, now=t1)
        self.assertEqual(out["interrupted"], [])
        self.assertIn({"id": iid, "reason": "snapshot_stale"},
                      out["absent_held"])

    def test_unknown_status_is_absence_not_failure(self):
        iid = self._running()
        out = self.admit(
            snapshot=complete_snapshot(T0 + 11 * 60,
                                       ("w-cap", "unknown")),
            now=T0 + 11 * 60)
        self.assertEqual(out["interrupted"], [])
        self.assertEqual(self.items()[iid]["state"], "running")

    def test_explicit_failure_closes_young_worker(self):
        iid = self._running()
        gov.do_worker_heartbeat(self.store, iid, now=T0 + 120)
        out = self.admit(
            snapshot=complete_snapshot(T0 + 180, ("w-cap", "failed")),
            now=T0 + 180)
        self.assertEqual(out["interrupted"], [iid])
        self.assertEqual(self.items()[iid]["state"], "interrupted")

    def test_direct_build_pass_does_not_reap_running_worker(self):
        iid = self._running()
        out = gov.do_direct_build(self.store, "chat direct command",
                                  owner_chat_id="test-chat",
                                  now=T0 + 3 * 3600, load1=1.0)
        self.assertTrue(out["admitted"])
        self.assertEqual(self.items()[iid]["state"], "running")

    def test_absent_stamp_survives_rebuild(self):
        iid = self._running()
        t1 = T0 + 61 * 60
        self.admit(snapshot=complete_snapshot(t1), now=t1)
        before = json.loads(json.dumps(self.items()))
        self.store.rebuild()
        self.assertEqual(self.items(), before)
        self.assertEqual(self.items()[iid]["absent_since"], t1)

    def test_worker_heartbeat_refuses_terminal_item(self):
        iid = self._running()
        gov.do_close(self.store, iid, "done", now=T0 + 60)
        with self.assertRaises(gov.GovernorError):
            gov.do_worker_heartbeat(self.store, iid, now=T0 + 120)


class TestStateLockLogRaces(GovernorCase):
    """v0.3.6: writers never lose each other's work, locks or log."""

    def _age_lock(self, store):
        holder = os.path.join(store.lock_dir, "holder.json")
        with open(holder) as f:
            data = json.load(f)
        data["ts"] = time.time() - 3600
        with open(holder, "w") as f:
            json.dump(data, f)

    def test_second_process_does_not_lose_first_process_write(self):
        # Both Stores load state before either takes the lock, as two
        # overlapping CLI calls do.
        other = gov.Store(self.dir)
        a = self.enqueue("from store one")["id"]
        b = gov.do_enqueue(other, "from store two", now=T0,
                           brief_text="x", owner_chat_id="c1")["id"]
        with open(self.store.state_path) as f:
            on_disk = json.load(f)["items"]
        self.assertIn(a, on_disk)
        self.assertIn(b, on_disk)

    def test_release_after_steal_keeps_new_holders_lock(self):
        self.store.acquire_lock()
        self._age_lock(self.store)
        thief = gov.Store(self.dir)
        thief.acquire_lock(wait_seconds=1)
        self.store.release_lock()  # the original holder finally finishes
        self.assertTrue(os.path.isdir(thief.lock_dir))
        thief.release_lock()
        self.assertFalse(os.path.isdir(thief.lock_dir))

    def test_steal_puts_back_a_lock_that_was_just_retaken(self):
        # Two waiters judge the same lock stale; the slower one must not
        # remove the lock the faster one has since taken.
        self.store.acquire_lock()
        self._age_lock(self.store)
        slow = gov.Store(self.dir)
        seen = slow._read_holder()
        fast = gov.Store(self.dir)
        fast.acquire_lock(wait_seconds=1)
        self.assertFalse(slow._steal_lock(seen))
        self.assertEqual(slow._read_holder()["token"], fast._lock_token)
        fast.release_lock()
        self.assertFalse(os.path.isdir(fast.lock_dir))

    def test_torn_line_mid_log_does_not_truncate_rebuild(self):
        a = self.enqueue("before the crash")["id"]
        with open(self.store.queue_path, "a") as f:
            f.write('{"event": "enqueue", "item": {"id": "torn')  # no newline
        b = self.enqueue("after the crash")["id"]
        self.store.rebuild()
        self.assertIn(a, self.items())
        self.assertIn(b, self.items())

    def test_fanout_keeps_tracker_ref_on_parent(self):
        out = self.enqueue("fan", fanout=2, tracker_ref="42")
        self.assertEqual(self.items()[out["id"]]["tracker_ref"], 42)


if __name__ == "__main__":
    unittest.main()


class TestRemoteBuild(GovernorCase):
    def setUp(self):
        super().setUp()
        self.store.limits["remote_build"] = {
            "capacity": 2, "placement_policy": "remote_first",
            "host_name": "prometheus", "host_address": "100.102.115.106",
            "host_user": "Peter", "available": True, "stale_minutes": 15,
            "worktree_root": r"C:\Users\Peter\Source\.muse-worktrees",
            "artifact_root": r"C:\Users\Peter\Source\.muse-artifacts"}

    def test_remote_first_separate_budget_and_slot_release(self):
        ids = [self.enqueue("remote build %d" % i, resource="build")["id"]
               for i in range(3)]
        out = self.admit()
        # 2 remote slots + 1 local build slot, all admitted.
        self.assertEqual(len(out["admitted"]), 3)
        places = [out["placements"][i]["placement"] for i in ids]
        self.assertEqual(places, ["remote", "remote", "local"])
        self.assertEqual(out["remote_build"]["used"], 2)
        self.assertEqual(out["remote_build"]["free"], 0)
        gov.do_close(self.store, ids[0], "done", now=T0 + 10)
        self.assertIsNone(self.items()[ids[0]]["remote_slot"])
        self.assertEqual(gov.remote_status(self.store)["free"], 1)

    def test_local_first_and_per_job_override(self):
        a = self.enqueue("local first", resource="build",
                         placement_policy="local_first")["id"]
        b = self.enqueue("remote only", resource="build",
                         placement_policy="remote_only")["id"]
        out = self.admit()
        self.assertEqual(out["placements"][a]["placement"], "local")
        self.assertEqual(out["placements"][b]["placement"], "remote")

    def test_remote_unavailable_fallback_and_remote_only_waits(self):
        a = self.enqueue("fallback", resource="build")["id"]
        b = self.enqueue("remote only waits", resource="build",
                         placement_policy="remote_only")["id"]
        snap = {"agents": [], "cron_active": [],
                "remote_build": {"available": False}}
        out = self.admit(snapshot=snap)
        self.assertEqual(out["admitted"], [a])
        self.assertEqual(out["placements"][a]["placement"], "local")
        self.assertEqual(self.items()[b]["state"], "queued")

    def test_global_policy_selector_and_heartbeat(self):
        gov.do_set_placement_policy(self.store, "local_only", now=T0)
        a = self.enqueue("policy build", resource="build")["id"]
        out = self.admit()
        self.assertEqual(out["placements"][a]["placement"], "local")
        gov.do_set_placement_policy(self.store, "remote_only", now=T0)
        b = self.enqueue("heartbeat build", resource="build")["id"]
        out = self.admit(now=T0 + 1)
        self.assertEqual(out["placements"][b]["placement"], "remote")
        hb = gov.do_remote_heartbeat(self.store, b, "compiling", now=T0 + 2)
        self.assertEqual(hb["remote_slot"], 1)
        rs = gov.remote_status(self.store, now=T0 + 2)
        self.assertEqual(rs["slots"][0]["checkpoint_state"], "compiling")
        self.assertFalse(rs["slots"][0]["stale"])

    def test_ten_remote_plus_three_local_separate_budgets(self):
        self.store.limits["remote_build"]["capacity"] = 10
        self.store.limits["budgets"]["build_slots"] = 3
        self.store.limits["budgets"]["total_workers"] = 10
        ids = [self.enqueue("capacity build %d" % i, resource="build")["id"]
               for i in range(13)]
        out = self.admit()
        places = [out["placements"][i]["placement"] for i in ids]
        self.assertEqual(places.count("remote"), 10)
        self.assertEqual(places.count("local"), 3)
        u = gov.usage(self.items(), None, self.store.limits)
        self.assertEqual(u["remote_build"], 10)
        self.assertEqual(u["build"], 3)
        self.assertEqual(u["total"], 3)
        self.assertIn("Build remote 10/10 | local 3/3",
                      gov.status_text(self.store, now=T0, load1=0.1))

    def test_direct_ota_records_remote_slot_only(self):
        out = gov.do_direct_build(self.store, "ATOM OTA", kind="ota",
                                  owner_chat_id="chat", now=T0, load1=0.1)
        self.assertTrue(out["admitted"])
        self.assertEqual(out["placement"], "remote")
        self.assertEqual(out["remote_slot"], 1)
        u = gov.usage(self.items(), None, self.store.limits)
        self.assertEqual((u["remote_build"], u["build"], u["total"]), (1, 0, 0))
        rs = gov.remote_status(self.store, now=T0)
        self.assertTrue(rs["slots"][0]["direct_build"])
        self.assertEqual(rs["slots"][0]["direct_kind"], "ota")
        self.assertIn("direct:ota", gov.status_text(self.store, now=T0, load1=0.1))
        gov.do_remote_heartbeat(self.store, out["id"], "uploading", now=T0 + 5)
        gov.do_close(self.store, out["id"], "done", now=T0 + 10)
        self.assertEqual(gov.remote_status(self.store)["used"], 0)


class TestWorkDistribution(TestRemoteBuild):
    def test_auto_classification_agent_light_execution_build(self):
        self.assertEqual(gov.classify_resource("IRK page design"), "light")
        self.assertEqual(gov.classify_resource("Wear verification"), "light")
        self.assertEqual(gov.classify_resource("Compile firmware"), "build")
        a=self.enqueue("Research compile options")["id"]
        self.assertEqual(self.items()[a]["resource"], "light")
    def test_light_session_transient_remote_lease(self):
        a=self.enqueue("Page implementation")["id"]; self.admit(); gov.do_started(self.store,a,"w",now=T0)
        out=gov.do_remote_lease(self.store,a,"test",now=T0+1)
        self.assertTrue(out["leased"]); self.assertEqual(out["resource"],"light")
        u=gov.usage(self.items(),None,self.store.limits)
        self.assertEqual((u["light"],u["total"],u["remote_build"]),(1,1,1))
        self.assertTrue(gov.remote_status(self.store,now=T0+1)["slots"][0]["lease"])
        gov.do_remote_release(self.store,a,now=T0+2)
        self.assertEqual(gov.remote_status(self.store)["used"],0)
        self.assertEqual(self.items()[a]["resource"],"light")
    def test_migration_and_load_guard_and_25(self):
        a=self.enqueue("Proxy health rendering",resource="build")["id"]; self.admit()
        self.assertEqual(self.items()[a]["placement"],"remote")
        out=gov.do_migrate_work_distribution(self.store,now=T0+1)
        self.assertEqual(out["migrated"],[a]); self.assertEqual(self.items()[a]["resource"],"light")
        self.assertIsNone(self.items()[a]["placement"])
        self.store.limits["budgets"].update(light_slots=25,total_workers=25)
        self.store.limits["circuit_breaker"]["light_loadavg_threshold"]=12.0
        ids=[self.enqueue("agent %d"%i,resource="light")["id"] for i in range(24)]
        self.assertEqual(self.admit(load1=13.0)["admitted"],[])
        admitted=self.admit(load1=1.0)["admitted"]
        self.assertEqual(len(admitted),24)
        self.assertIn("Light 25, Total 25",gov.status_text(self.store,now=T0,load1=1))


class TestDispatchOwner(GovernorCase):
    """Dec 16, 2026: enqueue/direct-build fail fast without a valid
    dispatch owner instead of creating an item admission rejects."""

    BRIEF = "# T\n\nDo the work, then report back with evidence.\n"

    def raw_enqueue(self, title="ownerless work", **kw):
        kw.setdefault("now", T0)
        kw.setdefault("brief_text", self.BRIEF)
        return gov.do_enqueue(self.store, title, **kw)

    def test_enqueue_without_owner_fails_fast_and_creates_nothing(self):
        with self.assertRaises(gov.GovernorError) as cm:
            self.raw_enqueue()
        self.assertIn("missing owner", str(cm.exception))
        self.assertIn("--system-owner", str(cm.exception))
        self.assertEqual(self.items(), {})
        self.assertEqual(os.listdir(self.store.briefs_dir), [])

    def test_placeholder_and_blank_owners_refused(self):
        for kw in ({"owner_chat_id": "  "}, {"owner_chat_id": "<id>"},
                   {"owner_chat_name": "unknown"},
                   {"owner_chat_name": "system:"}):
            with self.assertRaises(gov.GovernorError, msg=str(kw)):
                self.raw_enqueue(**kw)
        self.assertEqual(self.items(), {})

    def test_chat_name_only_and_ha_id_plus_name(self):
        out = self.raw_enqueue(owner_chat_name="Home Assistant")
        item = self.items()[out["id"]]
        self.assertEqual(item["owner_chat_name"], "Home Assistant")
        self.assertIsNone(item["system_owner"])
        out = self.raw_enqueue("ha work", owner_chat_id="ha-chat-1",
                               owner_chat_name="Home Assistant")
        item = self.items()[out["id"]]
        self.assertEqual((item["owner_chat_id"], item["owner_chat_name"]),
                         ("ha-chat-1", "Home Assistant"))
        self.assertEqual(out["owner_chat_id"], "ha-chat-1")

    def test_system_owner_stored_explicitly(self):
        out = self.raw_enqueue(system_owner="janitor-refill")
        item = self.items()[out["id"]]
        self.assertEqual(item["system_owner"], "janitor-refill")
        self.assertEqual(item["owner_chat_name"], "system:janitor-refill")
        self.assertIsNone(item["owner_chat_id"])
        self.assertIsNone(gov.sanity_check(self.store, item))
        # system:<name> through the name field normalizes the same way.
        out = self.raw_enqueue("refill work",
                               owner_chat_name="system:refill")
        self.assertEqual(self.items()[out["id"]]["system_owner"], "refill")

    def test_system_owner_conflicts_and_shape(self):
        for kw in ({"system_owner": "janitor", "owner_chat_id": "c1"},
                   {"system_owner": "janitor",
                    "owner_chat_name": "Main chat"},
                   {"system_owner": "not a name!"},
                   {"system_owner": "-leading-dash"}):
            with self.assertRaises(gov.GovernorError, msg=str(kw)):
                self.raw_enqueue(**kw)
        self.assertEqual(self.items(), {})

    def test_brief_frontmatter_owner_satisfies_enqueue(self):
        brief = ("---\nowner_chat_id: ha-chat-9\n"
                 "owner_chat_name: Home Assistant\n---\n" + self.BRIEF)
        out = self.raw_enqueue(brief_text=brief)
        item = self.items()[out["id"]]
        self.assertEqual((item["owner_chat_id"], item["owner_chat_name"]),
                         ("ha-chat-9", "Home Assistant"))
        brief = "---\nsystem_owner: refill\n---\n" + self.BRIEF
        out = self.raw_enqueue("refill brief", brief_text=brief)
        self.assertEqual(self.items()[out["id"]]["system_owner"], "refill")

    def test_flag_frontmatter_owner_mismatch_refused(self):
        brief = "---\nowner_chat_id: ha-chat-9\n---\n" + self.BRIEF
        with self.assertRaises(gov.GovernorError) as cm:
            self.raw_enqueue(brief_text=brief, owner_chat_id="other-chat")
        self.assertIn("disagrees", str(cm.exception))
        self.assertEqual(self.items(), {})
        # Agreement between flag and frontmatter is fine.
        out = self.raw_enqueue(brief_text=brief, owner_chat_id="ha-chat-9")
        self.assertIn(out["id"], self.items())

    def test_fanout_children_inherit_owner(self):
        out = self.raw_enqueue("bundle", system_owner="janitor", fanout=2)
        for iid in [out["id"]] + out["children"]:
            self.assertEqual(self.items()[iid]["system_owner"], "janitor")
            self.assertEqual(self.items()[iid]["owner_chat_name"],
                             "system:janitor")

    def test_duplicate_key_without_owner_still_fails_fast(self):
        self.raw_enqueue(owner_chat_id="c1", idempotency_key="k1")
        with self.assertRaises(gov.GovernorError):
            self.raw_enqueue(idempotency_key="k1")

    def test_direct_build_requires_owner(self):
        with self.assertRaises(gov.GovernorError) as cm:
            gov.do_direct_build(self.store, "OTA", kind="ota", now=T0)
        self.assertIn("missing owner", str(cm.exception))
        self.assertEqual(self.items(), {})
        out = gov.do_direct_build(self.store, "OTA", kind="ota",
                                  owner_chat_name="Home Assistant",
                                  now=T0, load1=0.1)
        self.assertEqual(self.items()[out["id"]]["owner_chat_name"],
                         "Home Assistant")
        out = gov.do_direct_build(self.store, "janitor build",
                                  system_owner="janitor", now=T0,
                                  load1=0.1)
        self.assertEqual(self.items()[out["id"]]["system_owner"], "janitor")

    def test_admission_sanity_invalid_and_mismatched_owner(self):
        iid = self.enqueue("legacy item")["id"]
        item = self.items()[iid]
        item["owner_chat_id"] = "unknown"
        item["owner_chat_name"] = None
        self.assertTrue(gov.sanity_check(self.store, item)
                        .startswith("invalid owner"))
        item["owner_chat_id"] = "real-chat"
        brief_path = os.path.join(self.dir, item["brief"])
        with open(brief_path, "w") as f:
            f.write("---\nowner_chat_id: different-chat\n---\n"
                    "# T\n\nBody line one.\nBody line two.\n")
        self.assertTrue(gov.sanity_check(self.store, item)
                        .startswith("owner mismatch"))

    def test_set_owner_retrofits_live_item(self):
        iid = self.enqueue("will lose owner")["id"]
        item = self.items()[iid]
        item["owner_chat_id"] = None
        item["owner_chat_name"] = None
        item["last_sanity_error"] = "missing owner"
        item["no_progress_strikes"] = 3
        self.store.save_state()
        out = gov.do_set_owner(self.store, iid, owner_chat_id="ha-1",
                               owner_chat_name="Home Assistant", now=T0)
        self.assertEqual(out["owner_chat_id"], "ha-1")
        item = self.items()[iid]
        self.assertIsNone(item["last_sanity_error"])
        self.assertEqual(item["no_progress_strikes"], 0)
        self.assertIsNone(gov.sanity_check(self.store, item))
        gov.do_close(self.store, iid, "done", now=T0 + 1)
        with self.assertRaises(gov.GovernorError):
            gov.do_set_owner(self.store, iid, system_owner="janitor",
                             now=T0 + 2)
        with self.assertRaises(gov.GovernorError):
            gov.do_set_owner(self.store, "nope", system_owner="janitor")

    def test_cli_owner_strictness(self):
        gov_py = os.path.join(HERE, "governor.py")
        brief = os.path.join(self.dir, "brief.md")
        with open(brief, "w") as f:
            f.write(self.BRIEF)

        def run(*args):
            return subprocess.run(
                [sys.executable, gov_py, "--dir", self.dir] + list(args),
                capture_output=True, text=True)

        r = run("enqueue", "--title", "cli ownerless",
                "--brief-file", brief)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("missing owner", r.stdout)
        r = run("enqueue", "--title", "cli refill", "--brief-file", brief,
                "--system-owner", "refill")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["system_owner"], "refill")
        r = run("direct-build", "--title", "cli ota", "--kind", "ota")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("missing owner", r.stdout)
        r = run("enqueue", "--title", "cli ha", "--brief-file", brief,
                "--owner-chat-id", "ha-1",
                "--owner-chat-name", "Home Assistant")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        iid = json.loads(r.stdout)["id"]
        r = run("set-owner", "--id", iid, "--system-owner", "janitor")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["owner_chat_name"],
                         "system:janitor")
