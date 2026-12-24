# id: ade.stages.lane
# what: lane stage: a git worktree per card under $ADE_WORK on branch ade/<card>
# cmd: -
# reads: lane worktree
# writes: $ADE_WORK lanes (with this machine's .claude/settings.local.json, .agents/hooks.json and [lanes] share links), ade/<card> branch,
#   an ade block in .git/info/exclude, ade-share.json (the share folders' entry names) in each lane's git dir
import json
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from ade import host
from ade.gitx import git
from ade.records import QUIET, read
from ade.install import AGY, LOCAL
from ade.refuse import refuse
from ade.stages import Result, branch, lane_path, main, moved, premise
from ade.survey import LOCKS


def _hooks(ctx, lp):
    # A worktree checks out tracked files only; the hooks live in the gitignored local settings, so they go too,
    # on every pass, so a lane made before an `ade init` rerun still runs this machine's current hooks.
    for rel in (LOCAL, AGY):  # AGY: .agents/hooks.json, agy's hooks
        src = ctx.root / rel
        if src.is_file():
            (lp / rel).parent.mkdir(exist_ok=True)
            host.write(lp / rel, host.read(src))


MARK = "# ade: the [lanes] share links in lanes; every lane pass rewrites this block, `ade uninstall` removes it"
END = "# ade: end of the [lanes] share links"


def _exclude(ctx, names):
    # A link is not a folder to git, so `node_modules/` in .gitignore misses it; the repo's own exclude file
    # (local, never committed, shared by every worktree) names each link so no lane commits one. Only the block
    # between the marks is ade's; lines before or after it are the user's and stay.
    p = Path(git(ctx.root, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "info" / "exclude"
    old = host.read(p) if p.is_file() else ""
    head, tail = old, ""
    if MARK in old:
        head, rest = old.split(MARK, 1)
        tail = rest.split(END, 1)[1].lstrip("\n") if END in rest else ""
    head = head.rstrip("\n") + "\n" if head.strip() else ""
    block = MARK + "\n" + "".join(f"/{n}\n" for n in names) + END + "\n" if names else ""
    new = head + block + tail
    if new != old and (p.is_file() or names):
        p.parent.mkdir(exist_ok=True)
        host.write(p, new)


def unexclude(ctx):
    _exclude(ctx, [])  # `ade uninstall`: the block goes, the user's own lines stay


def submodules(ctx, tree):
    """A worktree leaves submodule folders empty: when .gitmodules is tracked, check them out, or refuse naming the command."""
    if git(tree, "ls-files", "--error-unmatch", ".gitmodules", check=False).returncode:
        return
    cmd = ["git", "submodule", "update", "--init", "--recursive"]
    r = git(tree, *cmd[1:], check=False)
    if r.returncode:
        last = (r.stderr.strip() or r.stdout.strip()).splitlines()[-1:] or ["no output"]
        refuse("lane.refused", f"submodules would be missing in {tree}: `{' '.join(cmd)}` failed ({last[0]})",
               f"run `{' '.join(cmd)}` in {tree} (or fix the submodule url), then rerun the same ade command")


def _entries(d):
    # The names a share folder holds: its top level, or for a .venv its site-packages (where pip writes).
    sp = sorted(d.glob("lib/python*/site-packages")) if d.name == ".venv" else []
    return sorted(e.name for e in (sp[0] if sp else d).iterdir()) if d.is_dir() else []


def _snap(lp):
    r = git(lp, "rev-parse", "--absolute-git-dir", check=False) if lp.is_dir() else None
    return Path(r.stdout.strip()) / "ade-share.json" if r and r.returncode == 0 and r.stdout.strip() else None


def _built(ctx, lp, rel, ignored):
    """Give the lane the gitignored folders (dist/) in which this repo's package `rel` keeps what its package.json names, where the
    lane has none or an older build: its tests start from the main checkout's build, and a build in the lane replaces that. False
    when the build sits among the sources, which a lane's copy can't start from."""
    try:
        pkg = json.loads(host.read(lp / rel / "package.json"))
    except ValueError:
        return False
    for f in re.findall(r'"([^"]*)"', json.dumps([pkg.get(k) for k in ("main", "module", "types", "exports", "bin")])):
        p = Path(os.path.normpath(rel / f.split("*")[0]))
        out = next((q for q in (p, *p.parents) if f"{q}/" in ignored), None)
        if not out and str(p) in ignored:
            return False
        if out and (ctx.root / p).exists() and not ((lp / p).exists() and (lp / p).stat().st_mtime >= (ctx.root / p).stat().st_mtime):
            shutil.rmtree(lp / out, ignore_errors=True)
            shutil.copytree(ctx.root / out, lp / out, symlinks=True)
    return True


def _workspace(ctx, lp, src, dst):
    """Where src, a shared node_modules, links to this repo's own packages (an npm, pnpm, yarn or bun workspace), make dst a real
    folder of links with those aimed at the lane's copies: through one link the lane's tests would run the main checkout's code.
    A later pass adds what was installed since. False for any other folder, and on Windows, where each link can cost a process."""
    if os.name == "nt" or host.is_link(dst) or not src.is_dir():
        return False
    entries, own = [*src.iterdir(), *src.glob("@*/*"), *src.glob(".bin/*")], {}
    for e in entries:
        at = e.resolve() if host.is_link(e) else None
        if at and at.is_relative_to(ctx.root) and "node_modules" not in at.relative_to(ctx.root).parts:
            if (lp / at.relative_to(ctx.root) / "package.json").is_file():
                own[e] = at.relative_to(ctx.root)
    if own:
        ignored = set(git(ctx.root, "ls-files", "-z", "-oi", "--exclude-standard", "--directory", "--", *map(str, own.values())).split("\0"))
        own = {e: lp / rel for e, rel in own.items() if _built(ctx, lp, rel, ignored)}
    scopes = {src / ".bin", *(e.parent for e in own)} - {src}  # real folders too, so a link in them leads to the lane's packages
    for e in entries if own else ():
        to = dst / e.relative_to(src)
        if e in scopes or e.parent not in {src, *scopes} or to.exists() or host.is_link(to):
            continue
        to.parent.mkdir(parents=True, exist_ok=True)
        if e.is_dir():
            host.link_dir(own.get(e, e), to)
        elif e.is_file():
            shutil.copy2(e, to, follow_symlinks=False)
    return bool(own)


# What an install writes in a dependency folder every time: Composer, npm, pnpm, yarn 1 and yarn 4.
STAMPS = ("composer/*.*", ".package-lock.json", ".modules.yaml", ".yarn-integrity", ".yarn-state.yml")


def _real(ctx, lp, src, dst):
    """Give the lane a real dependency folder where a link can't work: hard links to the packages, and copies of the files that an
    install rewrites in place. Made again once the main checkout has installed since, but not where the lane's lock file differs from
    its own: that card installs for itself."""
    marks, mine = ({f for s in STAMPS for f in d.glob(s)} for d in (src, dst))

    def put(a, b):
        if Path(a) in marks:
            return  # these go last, so a copy that was cut short is made again
        if len(Path(a).relative_to(src).parts) > 2:
            try:
                return os.link(a, b)
            except OSError:  # another disk, or another user's file
                pass
        shutil.copy2(a, b)

    if dst.exists():
        last = [max((f.stat().st_mtime for f in fs), default=0) for fs in (marks, mine)]
        locks = [d / f for d in (ctx.root, src.parent) for f in ("composer.lock", *(name for name, _ in LOCKS))]
        if last[0] <= last[1] or any(f.is_file() and at.is_file() and f.read_bytes() != at.read_bytes()
                                     for f in locks for at in [lp / f.relative_to(ctx.root)]):
            return
        shutil.rmtree(dst)
    shutil.copytree(src, dst, symlinks=True, copy_function=put)
    for f in marks:
        shutil.copy2(f, dst / f.relative_to(src))


def share(ctx, lp):
    """Link each [lanes] share folder (dependencies such as node_modules or .venv, gitignored so a worktree lacks
    them) from the main checkout into the worktree, so its tests run without a fresh install."""
    names = ctx.cfg.get("lanes", {}).get("share", [])
    if names:
        _exclude(ctx, names)
    seen = {}
    # Next.js builds nothing that is really outside the project's folder. PHP says where a file really is, so through a link Composer's
    # autoloader, or PHPUnit, would find the main checkout, and a lane's tests would run its classes.
    nextjs = os.name != "nt" and any((ctx.root / n / "next" / "package.json").is_file() for n in names)
    for n in names:
        src, dst = ctx.root / n, lp / n
        if (src / "autoload.php").is_file() or (nextjs and src.name == "node_modules" and src.is_dir()):
            _real(ctx, lp, src, dst)
        if _workspace(ctx, lp, src, dst) or dst.exists() or host.is_link(dst):
            continue
        if src.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)  # a gitignored folder the worktree lacks, or one whose tracked files a card deleted
        if src.is_dir():
            host.link_dir(src, dst)
            seen[n] = _entries(src)
        elif src.is_file():  # a file such as .env: the lane's own copy, so an edit there never reaches the main checkout
            shutil.copy2(src, dst)
    snap = _snap(lp) if seen else None
    if snap:
        try:
            seen = {**json.loads(snap.read_text()), **seen}  # a folder added to [lanes] share later keeps the earlier names
        except (OSError, ValueError):
            pass
        snap.write_text(json.dumps(seen))


def unshare(ctx, lp):
    # Before a worktree goes: removing the link first means nothing ever deletes through it into the main checkout.
    snap = _snap(lp)
    try:
        seen = json.loads(snap.read_text()) if snap else {}
    except (OSError, ValueError):
        seen = {}
    for n in ctx.cfg.get("lanes", {}).get("share", []):
        p = lp / n
        if n in seen and host.is_link(p):
            new = sorted(x for x in set(_entries(ctx.root / n)) - set(seen[n]) if not x.startswith("."))  # a dot name is a tool cache (.vite), not an install
            if new:
                print(f"note: lane {lp.name} wrote into the main checkout's {n}: {', '.join(new)}")
        elif n in seen and p.is_dir():
            print(f"note: lane {lp.name} stopped sharing {n}: its link was replaced by a real folder (npm 10 does this)")
        if p.is_dir():
            host.unlink_dir(p)  # a folder link: Windows removes even a folder symlink with rmdir, not unlink
        elif p.is_symlink() or p.is_file():
            p.unlink()  # a file: the lane's own copy (or an older link) goes, never the original


def rename(ctx, old, new):
    # A card renumbered by records.reconcile keeps its work: its branch, its lane and its log follow the new id.
    if git(ctx.root, "rev-parse", "-q", "--verify", f"refs/heads/{branch(old)}", check=False).returncode == 0:
        git(ctx.root, "branch", "-m", branch(old), branch(new))
    lp = lane_path(ctx, old)
    if (lp / ".git").exists():
        git(ctx.root, "worktree", "move", str(lp), str(lane_path(ctx, new)))
    log = ctx.state / "lanes" / f"{old}.log"
    if log.is_file():
        log.replace(log.with_name(f"{new}.log"))


def _held_since(ctx, c):
    """When the card's last round landed or closed, if review's fallback = "hold" has held the card since; else None.
    By time, not file order: another machine's rows are folded in after ours."""
    ended = max(x["at"] for x in read(ctx, "card") if x["id"] == c["id"] and x.get("status") in ("landed", "closed"))
    # That hold's row carries the builder engine, or, when the engine was unknown, only its text.
    held = any(d.get("card") == c["id"] and d["at"] > ended and (d.get("builder") or "held: needs opposite review" in d.get("text", ""))
               for d in read(ctx, "decision"))
    return ended if held else None


def run(ctx, c):
    lp = lane_path(ctx, c["id"])
    if (lp / ".git").exists():
        common = git(lp, "rev-parse", "--path-format=absolute", "--git-common-dir", check=False)
        mine = git(ctx.root, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if common.returncode or os.path.realpath(common.stdout.strip()) != os.path.realpath(mine):
            refuse("lane.refused", f"the lane at {lp} belongs to another checkout, such as a project folder replaced at the same path",
                   f"mv {lp} {lp}.stale, run `git worktree prune` in the repo, then `ade loop {c['id']}` again")
        if git(lp, "rev-parse", "--abbrev-ref", "HEAD", check=False).stdout.strip() == main(ctx):
            refuse("lane.refused", f"lane {lp} is on the trunk branch {main(ctx)}, so its work would land on trunk itself",
                   f"git -C {lp} checkout -b {branch(c['id'])}")
        _hooks(ctx, lp)
        share(ctx, lp)
        t = main(ctx)  # a lane with no commits of its own and a clean tree follows trunk, so a parked card builds on today's
        ahead = git(lp, "rev-list", "--count", f"refs/heads/{t}..HEAD", check=False).stdout.strip()
        behind = git(lp, "rev-list", "--count", f"HEAD..refs/heads/{t}", check=False).stdout.strip()
        if ahead == "0" and behind.isdigit() and int(behind) > 0 and not git(lp, "status", "--porcelain", check=False).stdout.strip():
            if git(lp, "merge", "--ff-only", t, check=False).returncode == 0:
                return Result("advance", "; ".join(filter(None, [f"lane {lp}", moved(ctx, c)])))
        return Result("advance", f"lane {lp}")
    have = git(ctx.root, "branch", "--list", branch(c["id"]))
    if not have and git(ctx.root, "rev-parse", "-q", "--verify", f"refs/heads/{main(ctx)}", check=False).returncode:
        refuse("lane.refused", f"no local trunk branch {main(ctx)} to start {branch(c['id'])} from",
               f"git branch {main(ctx)} <remote>/{main(ctx)}")
    # No local ade/<card> but one on the [git] remote (a lane moved between machines): start from it, not from trunk.
    rb = f"refs/remotes/{ctx.cfg['git']['remote']}/{branch(c['id'])}"
    # Not for a card that landed before (a recurring card's next round): that branch is an old round's, left by a closed PR,
    # unless this round was pushed and held for the other engine's review since.
    again = not have and any(x["id"] == c["id"] and x.get("status") == "landed" for x in read(ctx, "card"))
    ended = _held_since(ctx, c) if again else None
    listed = ""
    if not have:  # one quiet fetch of this ref only, so a branch pushed since our last fetch is seen; failure carries on
        r, b = ctx.cfg["git"]["remote"], branch(c["id"])
        ask = ["ls-remote", r, f"refs/heads/{b}"] if again and not ended else ["fetch", "-q", r, f"+refs/heads/{b}:refs/remotes/{r}/{b}"]
        try:
            listed = git(ctx.root, *ask, check=False, timeout=15, env=QUIET).stdout.strip()
        except (OSError, subprocess.SubprocessError):  # no network or a slow remote: build as before
            pass
    onorigin = not have and git(ctx.root, "rev-parse", "-q", "--verify", rb, check=False).returncode == 0
    if ended and onorigin:  # the hold's push may have failed, so the tip itself must be newer than the last round's end
        again = int(git(ctx.root, "log", "-1", "--format=%ct", rb).strip()) <= datetime.fromisoformat(ended).timestamp()
    ignored = again and (onorigin or listed) and (f"ignored {ctx.cfg['git']['remote']}/{branch(c['id'])}: {c['id']} has landed "
                                                  f"before, so that branch is an earlier round's; started from {main(ctx)}")
    args = [str(lp), branch(c["id"])] if have else ["-b", branch(c["id"]), str(lp), rb if onorigin and not again else main(ctx)]
    if os.environ.get("CODEX_SANDBOX") or os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED"):  # Codex sets these in its sandbox
        refuse("lane.sandboxed", "ADE is running inside a Codex sandbox, where git refs under .git and the build engines "
               "(codex app-server, claude) cannot run",
               "run ade loop/conduct from a plain terminal, or start the Codex pilot with --sandbox danger-full-access "
               "(ADE's lanes carry their own guards)")
    t = main(ctx)  # a trunk behind its remote-tracking ref (local refs only, no fetch) would rebuild landed work
    remote = git(ctx.root, "config", "--get", f"branch.{t}.remote", check=False).stdout.strip() or "origin"
    if git(ctx.root, "rev-parse", "-q", "--verify", f"refs/remotes/{remote}/{t}", check=False).returncode == 0:
        n = git(ctx.root, "rev-list", "--count", f"refs/heads/{t}..refs/remotes/{remote}/{t}", check=False).stdout.strip()
        if n.isdigit() and int(n) > 0:
            up = git(ctx.root, "rev-list", "--count", f"refs/remotes/{remote}/{t}..refs/heads/{t}", check=False).stdout.strip()
            pull = f"git pull --no-rebase {remote} {t}" if up.isdigit() and int(up) > 0 else "git pull --ff-only"  # diverged: ff-only fails
            refuse("lane.refused", f"{t} is {n} commits behind {remote}/{t}, so the lane would rebuild work already landed there",
                   f"{pull}, then `ade loop {c['id']}`")
    try:
        lp.parent.mkdir(parents=True, exist_ok=True)
        probe = lp.parent / f".ade-probe-{c['id']}"  # an existing folder may still be unwritable
        probe.write_text("")
        probe.unlink()
        git(ctx.root, "worktree", "prune", check=False)  # a lane folder deleted by hand leaves git a stale registration
        git(ctx.root, "worktree", "add", *args)
    except OSError as e:
        refuse("lane.work_unwritable", f"cannot write the lane folder {lp.parent} ({e.strerror or e}); the engine's sandbox "
               "allows writes only inside the workspace",
               f"let the engine write {lp.parent} (Codex: add it to writable_roots under [sandbox_workspace_write] in "
               "~/.codex/config.toml), or set ADE_WORK to a writable folder outside the repo")
    _hooks(ctx, lp)
    share(ctx, lp)
    submodules(ctx, lp)
    # The pick: say if main moved under the card's paths since it was written, so the builder rereads them, and if
    # the card names code its files do not hold. Both are notes, never stops; the builder is told the second too.
    notes = [ignored, moved(ctx, c)] + [f"{c['id']} names {', '.join(missing)}, not yet in its files"
                                        for missing in [premise(ctx, c, lp)] if missing]
    return Result("advance", "; ".join([f"lane {lp}", *filter(None, notes)]))
