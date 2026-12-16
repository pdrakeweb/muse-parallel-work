#!/usr/bin/env python3
"""brief_lint.py — reject governor briefs whose output becomes an artifact/UI
but lack the user's standing artifact instruction (AGENTS.md §2).

Usage:
  brief_lint.py BRIEF [BRIEF ...] [--fix] [--artifact | --no-artifact]
                [--require-owner] [--quiet]

Owner metadata (Dec 16, 2026): a brief may declare its dispatch owner in
frontmatter — `owner_chat_id:`, `owner_chat_name:`, or `system_owner:`
(e.g. `system_owner: janitor-refill`). governor.py enqueue accepts the
owner from its flags OR this frontmatter and refuses the enqueue when
neither supplies a valid owner, so an item can never be created ownerless
and only fail later at admission. `--require-owner` makes this linter
check the frontmatter owner standalone; `--fix` never invents an owner.

How a brief is classified (first match wins):
  1. --artifact / --no-artifact flag.
  2. Frontmatter `output_type:` / `output:` value in ARTIFACT_TYPES -> in scope;
     any other value -> not in scope.
  3. No frontmatter hint -> keyword heuristic over the body (artifact, dashboard,
     UI, widget, wishlist, page, tracker, infographic). Errs toward "in scope",
     matching the rule "never dispatch a brief whose output becomes an
     artifact/UI without that line".

Exit codes: 0 = all briefs pass or are out of scope; 1 = at least one in-scope
brief lacks the standing line (after --fix, 0 if every missing one was fixed);
2 = usage or I/O error.

INTEGRATION (governor.py do_enqueue): the check runs on the resolved
brief text, after the --allow-no-brief placeholder fallback and before
the brief file is written or any queue event emitted, so a rejection
creates nothing:

    from brief_lint import lint_text

    if not brief_placeholder:
        ok, reason = lint_text(text)
        if not ok:
            raise GovernorError(
                "enqueue rejected: %s (fix: brief_lint.py --fix <brief>)"
                % reason)

Reservation children share their parent's brief by reference and are
never linted separately; the parent's brief is linted once.

Stdlib only; Python 3.8+.
"""
from __future__ import annotations

import argparse
import re
import sys
import unicodedata
from pathlib import Path
from typing import Dict, Optional, Tuple

STANDING_LINE = (
    "Standing instruction from the user (Nov 8 and Nov 13, 2026): artifacts are primarily "
    "infographic/chart/table, minimal narrative — lead with numbers as visualizations; "
    "prose only as short labels, captions, and footnotes; convert prose findings into "
    "charts/tables rather than embedding paragraphs."
)
CHART_VERIFY_LINE = (
    "Chart verification (Pete, Nov 27, 2026): legibility is NOT verification. Every chart, "
    "gauge, bar, or plot must be verified numerically before the build is reported done — "
    "each plotted value, threshold line, and bar length checked against its own axis and "
    "labels from the source numbers, with a screenshot of the chart itself as evidence. "
    "Any misplaced value is a failed build."
)
PORT_LINE = (
    "Local server ports (Pete, Dec 12 and Dec 15, 2026): use only pre-approved "
    "localhost ports 45211-45220 for any local server, preview, or test harness. "
    "Never random or framework-default ports; if all ten are busy, use file-based "
    "rendering instead of prompting Pete for a new port approval."
)
WORK_DISTRIBUTION_LINE = (
    "Work distribution (Pete, Dec 16, 2026): agent sessions are light/local "
    "(25 total); remote_build is only actual compile/test/OTA/flash/deploy/remote-SSH "
    "execution on Prometheus (10 slots), local build 3. A light session leases a "
    "remote slot with governor.py remote-lease --id <item> --kind <kind> immediately "
    "before execution and remote-release immediately after; session remains light."
)
DIRECT_BUILD_LINE = (
    "Direct build/OTA rule (Pete, Dec 16, 2026): any compile, build, test gate, "
    "OTA, flash, deploy, or remote SSH build command, even a single chat-agent-direct "
    "command, must first record a governor slot (governor.py direct-build) before "
    "execution; remote placement consumes remote_build only, never local build/total. "
    "Heartbeat while running and close done/fail. Quick status/read checks exempt; "
    "P1 emergency records the slot immediately after."
)
FIX_BLOCK = f"\n\n## Standing instruction\n\n{STANDING_LINE}\n\n{CHART_VERIFY_LINE}\n\n{PORT_LINE}\n\n{DIRECT_BUILD_LINE}\n\n{WORK_DISTRIBUTION_LINE}\n"

ARTIFACT_TYPES = {
    "artifact", "ui", "page", "webpage", "web-page", "dashboard", "tracker",
    "widget", "wishlist", "tool", "infographic", "report-artifact", "app",
}
KEYWORDS = re.compile(
    r"\b(artifacts?|dashboards?|web ?pages?|landing pages?|UI|widgets?|wishlists?|"
    r"infographics?|trackers?)\b",
    re.IGNORECASE,
)

_DASHES = dict.fromkeys(map(ord, "‒–—―−"), "-")
_QUOTES = {ord("‘"): "'", ord("’"): "'", ord("“"): '"', ord("”"): '"'}


def _normalize(text: str) -> str:
    """Make the presence check robust to dash/quote/whitespace/case drift."""
    text = unicodedata.normalize("NFKC", text).translate(_DASHES).translate(_QUOTES)
    text = re.sub(r"\s*-+\s*", " - ", text)  # "narrative—lead" == "narrative -- lead"
    return re.sub(r"\s+", " ", text).strip().lower()


def parse_frontmatter(text: str) -> Tuple[Dict[str, str], str]:
    """Minimal `---` frontmatter parser (key: value lines). Returns (meta, body)."""
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines(keepends=True)
    if lines[0].strip() != "---":
        return {}, text
    for i in range(1, len(lines)):
        if lines[i].strip() in ("---", "..."):
            meta: Dict[str, str] = {}
            for raw in lines[1:i]:
                if ":" in raw and not raw.lstrip().startswith("#"):
                    k, v = raw.split(":", 1)
                    meta[k.strip().lower().replace("-", "_")] = v.strip().strip("'\"")
            return meta, "".join(lines[i + 1:])
    return {}, text  # unterminated frontmatter: treat whole thing as body


def classify(text: str, force: Optional[bool] = None) -> Tuple[bool, str]:
    """Return (in_scope, why)."""
    if force is not None:
        return force, "forced by flag"
    meta, body = parse_frontmatter(text)
    otype = (meta.get("output_type") or meta.get("output") or "").lower() or None
    if otype:
        if otype in ARTIFACT_TYPES:
            return True, f"output_type: {otype}"
        return False, f"output_type: {otype} (not an artifact type)"
    m = KEYWORDS.search(body)
    if m:
        return True, f"keyword '{m.group(0)}' in body (add output_type: to frontmatter to be explicit)"
    return False, "no artifact signals"


# ---------- dispatch-owner metadata (Dec 16, 2026) ----------
# Mirrors governor.py resolve_owner: keep the placeholder set and the
# system-owner shape in sync. A system owner is for work no chat owns
# (janitor/refill maintenance); work whose result routes to a chat —
# including Home Assistant side-chat work — carries that chat's
# owner_chat_id / owner_chat_name instead.
OWNER_KEYS = ("owner_chat_id", "owner_chat_name", "system_owner")
PLACEHOLDER_OWNERS = {
    "", "?", "-", "unknown", "none", "null", "nil", "tbd", "n/a", "na",
    "<id>", "<chat-id>", "<chat_id>", "<owner>", "<owner-chat-id>",
    "chat-id", "chat_id", "system", "system:",
}
SYSTEM_OWNER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def parse_owner_metadata(text: str) -> Dict[str, str]:
    """Owner declared in brief frontmatter, {} when none is declared."""
    meta, _ = parse_frontmatter(text)
    return {k: meta[k].strip() for k in OWNER_KEYS
            if meta.get(k) and meta[k].strip()}


def validate_owner_metadata(meta: Dict[str, str]) -> Tuple[bool, str]:
    """(ok, reason) for a frontmatter owner dict from
    parse_owner_metadata. Empty dict is not ok: no owner declared."""
    if not meta:
        return False, ("no dispatch owner in brief frontmatter "
                       "(add owner_chat_id:/owner_chat_name:, or "
                       "system_owner: for janitor/refill work)")
    system = (meta.get("system_owner") or "").strip().lower()
    name = (meta.get("owner_chat_name") or "").strip()
    if name.lower().startswith("system:"):
        system = system or name.split(":", 1)[1].strip().lower()
        name = ""
    chat_id = (meta.get("owner_chat_id") or "").strip()
    if chat_id.lower().startswith("system:"):
        system = system or chat_id.split(":", 1)[1].strip().lower()
        chat_id = ""
    for label, value in (("owner_chat_id", chat_id),
                         ("owner_chat_name", name)):
        if value and value.lower() in PLACEHOLDER_OWNERS:
            return False, f"{label} is a placeholder ({value!r}), not an owner"
    if system:
        if chat_id or name:
            return False, ("system_owner cannot combine with "
                           "owner_chat_id/owner_chat_name")
        if not SYSTEM_OWNER_RE.match(system):
            return False, (f"system_owner {system!r} must match "
                           "[a-z0-9][a-z0-9._-]* (e.g. janitor, refill)")
        return True, f"owner system:{system}"
    if chat_id or name:
        return True, f"owner {name or chat_id}"
    return False, "no dispatch owner in brief frontmatter"


def has_standing_line(text: str) -> bool:
    return _normalize(STANDING_LINE) in _normalize(text)


def has_chart_line(text: str) -> bool:
    return _normalize(CHART_VERIFY_LINE) in _normalize(text)


def lint_text(text: str, force: Optional[bool] = None,
              require_owner: bool = False) -> Tuple[bool, str]:
    if require_owner:
        ok, reason = validate_owner_metadata(parse_owner_metadata(text))
        if not ok:
            return False, reason
    in_scope, why = classify(text, force)
    if not in_scope:
        return True, f"out of scope ({why})"
    if not has_standing_line(text):
        return False, f"in scope ({why}) but missing the user's standing artifact instruction"
    if not has_chart_line(text):
        return False, f"in scope ({why}) but missing the chart verification rule (Nov 27, 2026)"
    return True, f"ok ({why})"


def lint_file(path, force: Optional[bool] = None,
              require_owner: bool = False) -> Tuple[bool, str]:
    text = Path(path).read_text(encoding="utf-8")
    return lint_text(text, force, require_owner=require_owner)


def fix_file(path, force: Optional[bool] = None) -> bool:
    """Append the standing block if missing. Returns True if the file was changed.

    Appending keeps the user's own style words (already in the body) ahead of the
    standing line, per AGENTS.md §2 ordering. A brief that has the old standing
    block but not the chart verification line gets just that line appended.
    """
    p = Path(path)
    text = p.read_text(encoding="utf-8")
    ok, _ = lint_text(text, force)
    if ok:
        return False
    if not has_standing_line(text):
        p.write_text(text.rstrip("\n") + FIX_BLOCK, encoding="utf-8")
    else:
        p.write_text(
            text.rstrip("\n") + f"\n\n{CHART_VERIFY_LINE}\n", encoding="utf-8"
        )
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("briefs", nargs="+", help="brief file(s) to check")
    ap.add_argument("--fix", action="store_true", help="append the standing block where missing")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--artifact", dest="force", action="store_const", const=True,
                   help="treat brief(s) as in scope regardless of content")
    g.add_argument("--no-artifact", dest="force", action="store_const", const=False,
                   help="treat brief(s) as out of scope")
    ap.add_argument("--require-owner", action="store_true",
                    help="also require a valid dispatch owner in brief "
                         "frontmatter (owner_chat_id/owner_chat_name/"
                         "system_owner); --fix never invents one")
    ap.add_argument("--quiet", action="store_true", help="print failures only")
    args = ap.parse_args(argv)

    failed = 0
    for b in args.briefs:
        try:
            if args.fix and fix_file(b, args.force):
                print(f"FIXED  {b}: standing block appended")
                if not args.require_owner:
                    continue
            ok, reason = lint_file(b, args.force,
                                   require_owner=args.require_owner)
        except OSError as e:
            print(f"ERROR  {b}: {e}", file=sys.stderr)
            return 2
        if not ok:
            failed += 1
            print(f"FAIL   {b}: {reason}")
        elif not args.quiet:
            print(f"PASS   {b}: {reason}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
