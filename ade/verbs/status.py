# id: ade.verbs.status
# what: one-line state for the Claude Code status line: repo, open cards, last stage outcome
# cmd: ade status [--line]
# reads: git worktree list and status of each lane, .ade/records.jsonl, the status-line JSON Claude Code sends on stdin (rate_limits), .ade/lanes/CARD.lock (a run that died: "cut off: cN ...")
# writes: the per-user ade/meters.jsonl in the machine config folder, via telemetry (Claude's five-hour and weekly use, when the status line is handed them)
import json
import sys
import time
from pathlib import Path

from ade import config, decisions, gitx, parts, records, wait
from ade.refuse import Refusal
from ade import telemetry as telemetry_core
from ade.verbs import card, cockpit, digest, telemetry


def add(p):
    p.add_argument("--line", action="store_true", help="status-line form; never fails")


def run(args, cwd):
    try:
        ctx = config.load(cwd)
    except Refusal as r:
        if args.line:
            print("ade: not initialised" if r.code == "config.missing" else "ade: " + " ".join(r.cause.split()))
            return 0
        raise
    if args.line and not sys.stdin.isatty():
        # Claude's only honest source of its own limits: never ~/.claude.json (credentials, and a cache seen frozen
        # for days) and never a usage endpoint. Absent before the first response and on logins without a plan.
        try:
            data = json.loads(sys.stdin.read() or "{}")
        except ValueError:
            data = {}
        if isinstance(data, dict) and isinstance(data.get("rate_limits"), dict):
            cost = (data.get("cost") or {}).get("total_cost_usd") if isinstance(data.get("cost"), dict) else None
            telemetry_core.note(ctx, "claude", "status line", data["rate_limits"], session=data.get("session_id"),
                                cost=cost)
    print(line(ctx))
    if not args.line:
        for row in lanes(ctx):
            print(row)
        for c, sha in digest.reverted(ctx, "7 days ago").items():
            if records.merged(ctx, "card").get(c, {}).get("status") == "landed":
                print(f"{c} landed, then reverted on trunk at {sha}")
        for row in cut_off(ctx):
            print(row)


def cut_off(ctx):
    cards = records.merged(ctx, "card")
    for p in sorted((ctx.state / "lanes").glob("*.lock")):
        try:
            pid, since = json.loads(p.read_text() or "null") or (0, None)
        except ValueError:  # a half-written lock reads as no holder, as ade loop treats it
            continue
        if pid and not wait.alive(pid, since) and cards.get(p.stem, {}).get("status") in ("open", "parked"):
            at = [r["stage"] for r in records.read(ctx, "journal") if r.get("card") == p.stem] or [f"started {since}"]
            yield f"cut off: {p.stem} (run {pid} died at {at[-1]}): ade loop {p.stem}"


def age(seconds):
    s = max(0, int(seconds))
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{s // n}{unit}"
    return f"{s}s"


def lanes(ctx):
    """One line per ade/* lane worktree: card id, age since the folder was made, dirty or clean."""
    rows, path = [], None
    for ln in gitx.git(ctx.root, "worktree", "list", "--porcelain", check=False).stdout.splitlines() + [""]:
        if ln.startswith("worktree "):
            path = ln[9:]
        elif ln.startswith("branch refs/heads/ade/") and path:
            card = ln[len("branch refs/heads/ade/"):]
            try:
                born = (Path(path) / ".git").stat().st_mtime  # written when the worktree is made, untouched after
            except OSError:
                continue
            dirty = "dirty" if gitx.git(path, "status", "--porcelain", check=False).stdout.strip() else "clean"
            rows.append(f"  {card} · {age(time.time() - born)} · {dirty}")
    return rows


def line(ctx):
    """The one-line state: repo, open cards, questions waiting, the last stage, the week meters."""
    shown = [card.shown(ctx, c) for c in records.merged(ctx, "card").values()]
    journal = records.read(ctx, "journal")
    last = f" · last {journal[-1]['card']} {cockpit.stage_outcome(journal[-1])}" if journal else ""
    qs = len(decisions.queue(ctx)) + len(decisions.waiting(ctx))
    meters = telemetry.meter_text(ctx)
    off = sorted(parts.off(ctx.cfg))  # overrides stay visible
    return (f"ade · {ctx.root.name} · {shown.count('open')} open{' · %d held' % shown.count('held') if 'held' in shown else ''}{f' · {qs} to decide: ade decide --desk' if qs else ''}{last}"
            + (f" · off: {', '.join(off)}" if off else "") + (f" · {meters}" if meters else ""))
