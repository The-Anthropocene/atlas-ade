# id: ade.verbs.init
# what: start a new project in an empty folder, or install or refresh ADE in a repo from ade.toml; idempotent, --dry-run prints the diff
# cmd: ade init [--starter python|typescript] [--dry-run] [--yes] [--no-commit]
# reads: ade.toml, existing generated files
# writes: git repo and starter files (new project), ade.toml (once), .gitignore, .gitattributes, .claude/, .codex/hooks.json, .agents/hooks.json, .opencode/plugin/ade.ts, .pi/extensions/ade.ts, AGENTS.md (or the file it links to), graph.json, .ade/kit.json, .ade/template.toml, .ade/news.md
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

from ade import config, firstrun, guard, host, install, parts, providers, push, q, records, stages, starters, survey
from ade.gitx import git, msg
from ade.refuse import refuse
from ade.verbs import loop, setup


def add(p):
    p.add_argument("--dry-run", action="store_true", help="print what would change, write nothing")
    p.add_argument("--starter", choices=starters.names(),
                   help=f"for an empty folder: the starter project to write (default {starters.DEFAULT})")
    p.add_argument("--yes", action="store_true", help="do not open the setup picker on a first ade.toml")
    p.add_argument("--no-commit", action="store_true", help="in an existing repo, leave the written files uncommitted")


def _memory_ctx(root, text):
    # The config the proposed ade.toml TEXT would give, without writing it.
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "ade.toml").write_text(text, encoding="utf-8")
        return config.Ctx(Path(root).resolve(), config.load_at(tmp).cfg)


def _blocked(root, rels):
    # The first planned path that could not be written: its nearest existing parent (or the file itself) is not writable.
    for rel in rels:
        p = Path(root) / rel
        if p.exists() and not p.is_dir():
            ok = os.access(p, os.W_OK)
        else:
            q = p.parent
            while not q.exists() and q != q.parent:
                q = q.parent
            ok = os.access(q, os.W_OK | os.X_OK)
        if not ok:
            return rel
    return None


def _first_text(args, root, text, starter=()):
    """The ade.toml text a first run writes, or None when the person cancels; writes nothing either way.
    The picker works on the text in memory; every planned path is checked writable before the first write.
    starter: the files a new project gets besides the ones init owns."""
    ctx = _memory_ctx(root, text)
    interactive = not args.yes and sys.stdin.isatty() and sys.stdout.isatty()
    if interactive:
        rels = dict.fromkeys([*(r for r, _ in install.plan(ctx, text, with_graph=False)), *starter, ctx.cfg["graph"]["out"]])
        print(f"ade init will write ade.toml ({len(text.splitlines())} lines) and {len(rels) - 1} more file(s):")
        print("".join(f"  {r}\n" for r in rels if r != "ade.toml"), end="")
        try:
            text = setup.pick(text, parts.off(ctx.cfg), ctx.cfg["parts"]["override"])
        except (KeyboardInterrupt, EOFError):
            text = None
        if text is None:
            return None
        ctx = _memory_ctx(root, text)
    rels = [r for r, _ in install.plan(ctx, text, with_graph=False)] + [".ade/kit.json"]
    if (bad := _blocked(root, rels)):
        refuse("init.refused", f"{bad} is blocked (not writable here), so init wrote nothing",
               "rerun ade init in a normal shell (an agent sandbox may protect it)")
    return text


_JUNK = {".git", ".ds_store", "thumbs.db", "desktop.ini"}  # OS litter, not project files


def _empty(folder):
    return not any(p.name.lower() not in _JUNK for p in folder.iterdir())


def _write(root, plan, dry_run, seen=()):
    changed = []
    for rel, new in plan:
        p = root / rel
        old = host.read(p) if p.is_file() else ""
        if old == (new or "") and (new is not None or not p.is_file()):
            continue
        if p.is_symlink() and new is not None:  # a linked AGENTS.md or CLAUDE.md: the write lands in the target, so name and commit that
            try:
                rel = p.resolve().relative_to(Path(root).resolve()).as_posix()
            except ValueError:
                refuse("init.refused", f"{rel} is a link to a file outside the repo, so init will not write through it",
                       f"replace {rel} with a real file or a link inside the repo, then rerun; nothing was changed")
        changed.append(rel)
        raw = p.read_bytes() if p.is_file() and new is not None else b""
        bom = raw.startswith(b"\xef\xbb\xbf")
        if bom or b"\r\n" in raw:  # host.write writes LF and no BOM, so the rewrite changes every line ending
            print(f"{'would rewrite' if dry_run else 'rewriting'} {rel} with LF line endings" + (" and no BOM" if bom else ""))
        if dry_run and new and not p.is_file():
            print(f"new  {rel}  {len((new).splitlines())} lines")
        elif dry_run:
            print("".join(difflib.unified_diff(old.splitlines(True), (new or "").splitlines(True), f"a/{rel}", f"b/{rel}")))
        elif new is None:
            p.unlink()
            print(f"removed {rel}")
        else:
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                host.write(p, new)
            except OSError as e:  # e.g. Codex's workspace-write sandbox protects .codex
                refuse("init.refused", f"{rel} is blocked ({e.strerror or e}), so init stopped after the files already written",
                       "rerun ade init in a normal shell to finish the rest")
            if rel not in seen:
                print(f"wrote {rel}")
    return changed


def _dirty(root, plan):
    # A file init would rewrite and then commit by path must not carry the person's uncommitted edits into that commit.
    local = {install.LOCAL, install.CODEX, install.AGY}  # per-machine: never committed
    rels = [r for r, new in plan if r not in local and (root / r).is_file() and host.read(root / r) != (new or "")]
    if not rels:
        return []
    out = git(root, "status", "--porcelain", "-z", "--untracked-files=all", "--", *rels, check=False).stdout.split("\0")
    new = dict(plan)
    # a file whose new content equals its committed one (a re-init after uninstall) commits none of the edits
    return [r for r in (e[3:] for e in out if len(e) > 3)
            if (new.get(r) or "") != git(root, "show", f"HEAD:{r}", check=False).stdout]


def _install(root, ctx, dry_run, seen=(), first="", commit=False):
    # The graph is built from disk, so on a real run its entry is rendered last, once the other files are written.
    sl = ctx.root / install.LOCAL
    local = install.read_json(host.read(sl), install.LOCAL) if sl.is_file() else {}
    if "statusLine" in local and not install._ours(local["statusLine"].get("command", "")):
        print("kept your own status line in .claude/settings.local.json")
    plan = install.plan(ctx, first, with_graph=dry_run)
    gout = ctx.cfg["graph"]["out"]
    gp = ctx.root / gout
    own = gp.is_file() and '"generated_by": "ade graph"' not in host.read(gp)
    if own:  # a graph file ade did not write is the person's: leave it and say how to cure
        print(f"kept your own {gout}: ade did not write it, so init leaves it alone; "
              "set [graph] out in ade.toml to another name to have ADE keep its graph there")
        plan = [(r, n) for r, n in plan if r != gout]
    if commit and (dirty := _dirty(root, plan)):
        refuse("init.refused", f"{', '.join(dirty)} has uncommitted changes, and ade init would commit its own edits to it together with yours",
               "commit or stash those changes and rerun `ade init`, or run `ade init --no-commit` to leave the files uncommitted")
    changed = _write(root, plan, dry_run, seen)
    if not dry_run and not own and gout not in parts.files_off(ctx.cfg):
        last = install.graph_entry(ctx, [r for r, _ in plan])
        changed += [r for r in _write(root, [last], False, (*seen, *changed)) if r not in changed]
        plan = plan + [last]
    return changed, [r for r, new in plan if new is not None]


def _identity(folder):
    # git var asks for the identity the way git commit does, so GIT_AUTHOR_*/GIT_COMMITTER_* count as well as user.*.
    for who in ("AUTHOR", "COMMITTER"):
        if git(folder, "var", f"GIT_{who}_IDENT", check=False).returncode != 0:
            refuse("init.refused", "git has no user name or email, so the first commit would fail after the files were written",
                   'run `git config --global user.name "Your Name"` and `git config --global user.email "you@example.com"`, then `ade init`')


def _node_note(starter):
    """One line when the typescript starter's tests cannot run: Node missing or older than 22.6."""
    if starter != "typescript":
        return None
    need = "the typescript starter runs tests with node --experimental-strip-types, which needs Node 22.6 or newer"
    try:
        out = subprocess.run(["node", "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return f"note: Node is not on PATH; {need}"
    m = re.match(r"v?(\d+)\.(\d+)", out)
    if m and (int(m[1]), int(m[2])) < (22, 6):
        return f"note: Node {out.lstrip('v')} is older than 22.6; {need}"
    return None


def start(folder, starter, dry_run, args):
    files, card = starters.files(starter, folder.name)
    if dry_run:
        print(f"ade init --dry-run: a new {starter} project in {folder}, with {len(files)} starter files:")
        print("\n".join(f"  {rel}" for rel in sorted(files)))
        print("plus the generated settings, agents, AGENTS.md and graph; nothing written")
        return 0
    _identity(folder)
    if repo := config.toplevel(folder) is not None:  # a folder where git init already ran keeps that branch as trunk
        here = git(folder, "symbolic-ref", "-q", "--short", "HEAD", check=False).stdout.strip()
        if here:
            line = survey.apply('main = "main"', {"main": here})  # the toml holds only non-default keys
            toml = files["ade.toml"]
            files["ade.toml"] = toml.replace("[git]\n", f"[git]\n{line}\n", 1) if "[git]\n" in toml else f"{toml}\n[git]\n{line}\n"
    files["ade.toml"] = _first_text(args, folder, files["ade.toml"], sorted(files))
    if files["ade.toml"] is None:
        print("ade init: nothing written")
        return 0
    if not repo:
        git(folder, "init", "-q", "-b", "main")
    wrote = _write(folder, sorted(files.items()), False)
    ctx = config.load_at(folder)
    _install(folder, ctx, False, wrote)
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", msg(ctx, f"start {folder.name} with ade ({starter} starter)"))
    row = records.append(ctx, "card", {**card, "status": "open", "probed_at": stages.probe(ctx)}, prefix="c")
    ctx.state.mkdir(exist_ok=True)
    _stamp(ctx)
    note = _node_note(starter)
    if note:
        print(note)
    print(f"first card {row['id']}: {row['title']}\nnext: ade loop {row['id']}")
    return 0


def _stamp(ctx):
    """Write .ade/template.toml and .ade/kit.json; return the kit.json value they replaced (None if absent)."""
    try:
        old = json.loads(host.read(ctx.state / "kit.json"))["kit"]
    except (OSError, ValueError, KeyError, TypeError):
        old = None
    host.write(ctx.state / "template.toml", host.read(install.TEMPLATE))
    host.write(ctx.state / "kit.json", json.dumps({"kit": install.kit()}) + "\n")
    return old


def _news(ctx, old):
    """On an upgrade, .ade/news.md: the release-notes sections newer than OLD (Unreleased too), or a pointer."""
    ver = lambda t: tuple(int(x) for x in re.findall(r"\d+", t.split(" ")[0])[:3])
    notes = Path(install.__file__).resolve().parent.parent / "site" / "docs" / "08-release-notes.md"
    if notes.is_file():
        parts = re.split(r"(?m)^(?=## )", host.read(notes))[1:]
        body = "".join(p for p in parts if p.startswith("## Unreleased") or (
            re.match(r"## \d", p) and ver(p[3:]) > ver(old))) or "No newer release notes.\n"
    else:
        body = "Release notes: https://atlas-ade.dev/docs/release-notes/\n"
    host.write(ctx.state / "news.md", f"<!-- since {old} -->\n{body}")


def _say_push(ctx):
    # Says when the records branch has not left this machine yet; `ade push` (or the next landing) carries it.
    name = push.remote(ctx)
    have = git(ctx.root, "rev-parse", "-q", "--verify", f"refs/heads/{records.BRANCH}", check=False).returncode == 0
    if have and name and git(ctx.root, "rev-parse", "-q", "--verify",
                             f"refs/remotes/{name}/{records.BRANCH}", check=False).returncode:
        print(f"records branch {records.BRANCH} is only on this machine: ade push")


def _say_engine(ctx):
    # One line: the builder's engine and the bill as ADE knows it (claude: config; any other engine: only that it is on PATH).
    eng = providers.engine(ctx, "builder")
    cmd = ctx.cfg["providers"].get(eng, {}).get("cmd") or [eng]
    if eng == "claude":
        print("builder engine: claude; claude lanes bill: " + loop.claude_bill(ctx))
    else:
        print(f"builder engine: {eng}, " + ("on PATH" if shutil.which(cmd[0]) else "not on PATH") + "; billing source unverified")


def _say_land(ctx):
    # Under push = "land" with a remote, says where a landing pushes and how a pull-request-only project changes that.
    name = push.remote(ctx)
    if name and ctx.cfg["git"]["push"] == "land":
        print(f"each landing pushes {ctx.cfg['git']['main']} to {name}; a project taking changes only through pull requests sets [git] push = \"pr\" in ade.toml")


def _leaves(t, pre=""):
    for k, v in t.items():
        yield from _leaves(v, f"{pre}{k}.") if isinstance(v, dict) else [(pre + k, v)]


def _old_defaults(ctx):
    """Warn (never write) for each ade.toml value that equals the saved old template's but not the running kit's."""
    try:
        old = dict(_leaves(tomllib.loads(host.read(ctx.state / "template.toml"))))
    except (OSError, ValueError):
        return  # no saved copy: a first run, or a project installed before the copy was kept
    new, mine = dict(_leaves(tomllib.loads(host.read(install.TEMPLATE)))), dict(_leaves(ctx.cfg))
    try:
        written = dict(_leaves(tomllib.loads(host.read(ctx.root / "ade.toml"))))
    except (OSError, ValueError):
        written = mine
    one = lambda x: " ".join(json.dumps(x).split())[:60]  # as TOML reads it: true, "text", [1, 2]
    for k, v in old.items():
        if k not in written and v != new.get(k, v):
            print(f"{k} default changed {one(v)} -> {one(new[k])}; add the line to ade.toml to keep the old one")
        elif k in mine and mine[k] == v != new.get(k, v):
            print(f"{k} is the old default {one(v)}; the new default is {one(new[k])} (delete the line to take it)")


def run(args, cwd):
    folder = Path(cwd).resolve()
    root = config.toplevel(folder)
    if (root is None or root == folder) and _empty(folder):
        return start(folder, args.starter or starters.DEFAULT, args.dry_run, args)
    if args.starter:
        why = f"is inside the repository {root}" if root and root != folder else "already has files"
        refuse("init.refused", f"--starter writes a new project, and {folder} {why}",
               "run it in an empty folder, or drop --starter to install ADE into this repository")
    if root is None and (folder / ".git").is_dir() and not any((folder / ".git").iterdir()):
        refuse("init.refused", f"{folder}/.git is empty, which is what an agent sandbox (Codex's default workspace-write) mounts read-only",
               "approve `git init` and `ade init` for the agent, or run them yourself in a normal shell")
    if root is None:
        refuse("init.refused", f"{cwd} is not inside a git repository",
               "run `git init -b main` first, then `ade init`; or run `ade init` in an empty folder to start a project")
    main = config.main_worktree(folder)
    if main and main != root:  # a linked worktree: config.load reads the main checkout, so installing here would split the records
        refuse("init.refused", f"{root} is a linked worktree of {main}, and ADE reads its config and records from the main checkout",
               f"run ade init in {main}")
    if git(root, "symbolic-ref", "-q", "HEAD", check=False).returncode and git(root, "rev-parse", "-q", "--verify", "HEAD", check=False).returncode == 0:
        print("warning: HEAD is detached, so the 'ade init' commit lands on no branch; check out your trunk branch first")
    if root != folder:
        print(f"installing at {root} (the git repository root)")
    if not args.dry_run and not args.no_commit:
        _identity(root)
    install.check_json(root)
    unborn = git(root, "rev-parse", "--verify", "-q", "HEAD", check=False).returncode != 0
    ctx = config.load_at(root)
    made, kept, text = [], [], ""
    first = not (root / "ade.toml").is_file()
    if first:
        # An existing repo's quirks are read once, into the first ade.toml; each choice is printed with its reason.
        found, pick = survey.survey(root, ctx.cfg["git"]["remote"])
        print("\n".join(["ade init: this repository, as found"] + [f"  {x}" for x in found]))
        sf = root / ".claude" / "settings.json"
        kept = install.removed(ctx, install.read_json(host.read(sf), ".claude/settings.json")) if sf.is_file() else []
        if kept:
            print(f"ade init: keeping {len(kept)} rule(s) from .claude/settings.json" + (" (--dry-run would write them to ade.toml):" if args.dry_run else " in ade.toml"))
            if args.dry_run:
                print("\n".join(f"  {k:<5} {r}" for k, r in kept))
        text = firstrun.with_defaults(survey.apply(host.read(install.TEMPLATE), pick), kept)  # the one text a dry run shows and a real run writes
        if args.dry_run:
            ctx = _memory_ctx(root, text)  # every line below speaks for the ade.toml the real init would write
        else:
            text = _first_text(args, root, text)
            if text is None:
                print("ade init: nothing written")
                return 0
            host.write(root / "ade.toml", text)
            print("wrote ade.toml")
            made = ["ade.toml"]
            ctx = config.load_at(root)
    engines = install.engines(ctx)
    if firstrun.is_root() and (root / "ade.toml").is_file() and ctx.cfg["permissions"]["lane_mode"] == "bypassPermissions":
        print('ade.toml [permissions] lane_mode = "bypassPermissions": Claude Code refuses it as root; change it to "auto"')
    if "codex" in engines:
        miss = install.codex_untrusted(ctx)
        cure = install.codex_trust_cure(miss)
        if cure:
            print(cure)
        on_path = shutil.which("ade")
        if not (on_path and install._this_kit(on_path)):
            print("Codex hooks name this kit's folder, so an ADE update in a new folder moves them and needs them accepted again; "
                  "run ade link once so they name a path that survives updates")
    if "codex" in engines and any(g.startswith("tracked:") for g in ctx.cfg["guards"]["secret_ok"]):
        print("secret_ok tracked: globs do not reach Codex lanes: its profile cannot express an allow, so they keep the plain deny")
    hid = sorted(p for p in guard.tracked(str(root)) if guard.secret(ctx.cfg, str(root / p), str(root), str(root)))
    if hid:
        print(f"[guards] secrets hides {len(hid)} tracked file(s): {', '.join(hid[:5])}{' ...' if len(hid) > 5 else ''}; "
              "agents and reviewers cannot read them; allow them with [guards] secret_ok, e.g. 'tracked:GLOB' (allowed only while git tracks the file)")
    lane_mode, cx = ctx.cfg["permissions"]["lane_mode"], ctx.cfg["providers"].get("codex", {})
    cx_mode = cx.get("modes", {}).get(lane_mode, cx.get("modes", {}).get("default", []))
    if "codex" in engines and "{deny_reads}" not in cx_mode:  # an ade.toml from before every mode took the profile
        print(f"codex lanes run in {lane_mode} without {{deny_reads}}: [guards] secrets are not read-denied there "
              "(set [providers.codex] modes = { default = [\"{deny_reads}\"] } to guard them)")
    if "claude" in engines:  # an ade.toml from before the template scrubbed more of the host session's environment
        have = ctx.cfg["providers"].get("claude", {}).get("scrub_env", [])
        lack = [e for e in tomllib.loads(host.read(install.TEMPLATE))["providers"]["claude"]["scrub_env"] if e not in have]
        if lack:
            print(f"[providers.claude] scrub_env lacks {', '.join(lack)}: claude lanes will inherit them from the host session "
                  "(add them to scrub_env, or delete the scrub_env line to take the template's)")
    md = root / "CLAUDE.md"  # Claude Code reads AGENTS.md only when there is no CLAUDE.md; never edited here
    linked = md.resolve() == (root / "AGENTS.md").resolve()  # one file under both names: an @AGENTS.md line in it would import itself
    if "claude" in engines and md.is_file() and not linked and not re.search(r"(?m)^\s*@AGENTS\.md\s*$", host.read(md, errors="replace")):
        print("Claude Code reads CLAUDE.md instead of AGENTS.md here, so add the line `@AGENTS.md` to CLAUDE.md for Claude seats to see ADE's block")
    f = root / ".claude" / "settings.json"
    gone = install.removed(ctx, install.read_json(host.read(f), ".claude/settings.json")) if f.is_file() and not (kept and args.dry_run) else []  # a first dry run already listed them as kept
    if gone:
        print(f"ade init: removing {len(gone)} rule(s) from .claude/settings.json that ade.toml no longer has:")
        for kind, rule in gone:
            print(f"  {kind:<5} {rule}")
        print("add them to [permissions.allow] or [permissions.deny] to keep them")
    _old_defaults(ctx)
    changed, owned = _install(root, ctx, args.dry_run, first=text, commit=not args.no_commit)
    left = []
    _say_engine(ctx)
    _say_land(ctx)
    if not args.dry_run:
        records.seed(ctx)
        if dropped := records.prune(ctx):
            print(f"ade init: archived {dropped} non-durable rows older than 30 days from .ade/records.jsonl to .ade/records-archive.jsonl")
        ctx.state.mkdir(exist_ok=True)
        old = _stamp(ctx)  # None on a first install: no news
        if old and old != install.kit():
            _news(ctx, old)
        _say_push(ctx)
        if not args.no_commit:
            # An init that stopped part-way left its files untracked (a fresh project has no tracked ones): commit those
            # too, and "A " ones a refused commit left staged. Tracked files stay the person's; git status -z lists untracked as "?? path" with no quoting.
            owned = ["ade.toml", *owned, ".ade/kit.json", ".ade/template.toml", ".ade/news.md"]
            out = git(root, "status", "--porcelain", "-z", "--untracked-files=all", "--", *owned).split("\0")
            left = [e[3:] for e in out if e.startswith(("?? ", "A  ")) and e[3:] not in changed + made]
    if args.dry_run:  # what the real run does beyond the file diffs above
        if first:
            print(f"would write ade.toml  {len(text.splitlines())} lines (engines as named above; lanes run with [permissions] lane_mode = \"{ctx.cfg['permissions']['lane_mode']}\")")
        if git(root, "rev-parse", "-q", "--verify", f"refs/heads/{records.BRANCH}", check=False).returncode:
            print(f"would create branch {records.BRANCH} (the records live there)")
        print("would write .ade/ (records.jsonl, template.toml, kit.json" + ("" if first else ", news.md on an upgrade") + ")")
    if (changed or made) and not args.dry_run:
        print(f"ADE's hooks and settings load only for an agent session started in {root}; an agent started elsewhere should be restarted from this folder.")
    from ade.cli import _version  # the text `ade --version` prints
    subject = f"{'install' if first or 'ade.toml' in left else 'refresh'} ade {_version()}"
    if not changed and not made and not left:
        print("ade init: up to date")
    elif args.dry_run:
        print(f"ade init --dry-run: {len(changed)} file(s) would change; nothing written"
              + ("" if args.no_commit else f"; ade init will commit all but this machine's own files as '{msg(ctx, subject)}' (--no-commit leaves them for you)"))
    elif args.no_commit:
        print("next: review and commit these files, then `ade card add` and `ade loop <card>`")
    else:
        # Exactly the files written, by path, so the person's other changes stay unstaged and out of the commit.
        # Ignored ones (settings.local.json) are written but never committed; git add refuses them by name.
        files = list(dict.fromkeys(x for x in (install.own_name(root, p) for p in made + changed + left) if x))
        ignored = set(git(root, "check-ignore", "--", *files, check=False).stdout.splitlines())
        # Per-machine files hold this machine's absolute ade path: never committed, even when the repo already tracks them.
        local = {install.own_name(root, x) for x in (install.LOCAL, install.CODEX, install.AGY)} - {None}
        for f in git(root, "ls-files", "--", *sorted(local), check=False).stdout.splitlines():
            print(f"{f} is per-machine (it holds this machine's ade path) and was left out of the commit; untrack it: git rm --cached {f}")
        paths = [p for p in files if p not in ignored and p not in local]
        if paths:
            git(root, "add", "--", *paths)
            # Files rewritten identical to HEAD (uninstall then init) leave nothing to commit.
            if git(root, "diff", "--cached", "--quiet", "--", *paths, check=False).returncode == 1:
                for _ in range(2):  # twice: a hook that reformats what it is given refuses once, then takes its own fix
                    git(root, "add", "--", *paths)
                    r = git(root, "commit", "-q", "-m", msg(ctx, subject), "--", *paths, check=False)
                    if not r.returncode:
                        break
                else:
                    print("ade init: the files are staged, but the repo's hook or commit signing refused the commit:\n"
                          + q.emit(ctx, (r.stdout + r.stderr).strip() or "no output", "git commit", r.returncode))
                    print("cure: fix what it names and rerun `ade init`, or commit the staged files by hand; [git] commit_prefix in ade.toml sets how ADE's commit messages start")
                    return 1
                undo = "git update-ref -d HEAD" if unborn else "git reset --soft HEAD~1"  # a first commit has no parent to go back to
                print(f"committed: {subject} (undo: {undo}; --no-commit or --dry-run skips the commit)")
        print("next: `ade card add` and `ade loop <card>`")
    if unborn and not args.dry_run:
        # Lanes branch from committed files, so what a first commit left untracked is invisible to them.
        rest = [x for x in git(root, "ls-files", "--others", "--exclude-standard").splitlines() if x]
        hide = [x for x in rest if guard.secret(ctx.cfg, str(root / x), str(root), str(root))]
        if hide:
            print(f"note: {', '.join(hide)} may hold secrets: list it in .gitignore before you commit the rest")
        rest = [x for x in rest if x not in hide]
        if rest:
            more = f" and {len(rest) - 3} more" if len(rest) > 3 else ""
            print(f"note: this repo had no commits; {', '.join(rest[:3])}{more} still untracked: lanes branch from committed files: commit them first")
