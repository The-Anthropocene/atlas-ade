# id: ade.stages.test
# what: test stage: always-run checks, then graph-selected tests; one identical rerun of a failure, a pass on rerun stops as flaky, reds also on main are carried
# cmd: -
# reads: .ade/records.jsonl, lane worktree, graph
# writes: .ade/records.jsonl (test, test_red: card, test, touched)
import functools
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
import tomllib
from pathlib import Path

from ade import config, graph, host, parts, push, q, records
from ade.gitx import git
from ade.refuse import refuse
from ade.stages import build, lane
from ade.stages import Result, cached, lane_path, main, touched, tree


def split(cmd):
    if os.name == "nt":  # backslashes are path separators there, not escapes
        lex = shlex.shlex(cmd, posix=True)
        lex.whitespace_split = True
        lex.escape = ""
        lex.commenters = ""
        return host.substitute(list(lex), python=host.PYTHON)
    return host.substitute(shlex.split(cmd), python=host.PYTHON)


def values(ctx, wt, base=None):
    """{paths}, {base} and {tip} for the tree at wt: the files changed since base (default main), base, and wt's HEAD."""
    base = base or git(ctx.root, "rev-parse", main(ctx))
    tip = git(wt, "rev-parse", "HEAD")
    return {"paths": git(wt, "diff", "--name-only", "--no-renames", f"{base}...{tip}").splitlines(), "base": base, "tip": tip}


def unit_map(ctx, root, paths, brief=False):
    """(units, note) from [tests] map: the project's own runner names units per path. The output is cached per commit
    and paths under .ade; a failing or non-JSON map gives no units and a one-line note, so the graph stands alone.
    brief (the first-edit hook) runs a cache miss under a few seconds, never the tests timeout; a failure is silent."""
    cmd = ctx.cfg["tests"].get("map") or ""
    if not cmd or not paths:
        return [], ""
    key = hashlib.sha1(json.dumps([git(root, "rev-parse", "HEAD"), cmd, sorted(paths)]).encode()).hexdigest()
    cache = ctx.state / "testmap" / (key + ".json")
    try:
        if cache.is_file():
            got = json.loads(host.read(cache))
        else:
            argv = host.substitute(split(cmd), paths=list(paths))
            r = subprocess.run(host.which(argv), cwd=root, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=3 if brief else ctx.cfg["tests"]["timeout"])
            if r.returncode:
                raise ValueError(f"exit {r.returncode}")
            got = json.loads(r.stdout)
            if not isinstance(got, dict):
                raise ValueError("not a JSON object")
            cache.parent.mkdir(parents=True, exist_ok=True)
            host.write(cache, json.dumps(got))
        bad = [p for p in paths if p in got
               and not (isinstance(got[p], list) and all(isinstance(u, str) for u in got[p]))]
        units = sorted({u for p in paths if p not in bad for u in got.get(p, [])})
        return units, (f"[tests] map ignored a value that is not a list of strings ({bad[0]})" if bad else "")
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        return [], "" if brief else f"[tests] map failed ({str(e)[:80]}); the graph selects alone"


def _windows():
    return os.name == "nt"


def _parts(base, each):
    """each split into lists whose joined argv stays under the Windows command-line limit (about 30,000 characters,
    8,000 for a .cmd or .bat runner); elsewhere, or when it fits, one list."""
    if not _windows() or not each:
        return [each]
    limit = 8000 if base[0].lower().endswith((".cmd", ".bat")) else 30000
    room = limit - len(shlex.join(host.substitute(base, tests=[]))) - 1
    parts, cur, used = [], [], 0
    for f in each:
        n = len(shlex.join([f])) + 1
        if cur and used + n > room:
            parts.append(cur)
            cur, used = [], 0
        cur.append(f)
        used += n
    return parts + [cur]


def commands(cfg, g, chosen):
    """Every argv the stage runs: [tests].always first, then {tests} once with every selected file, or {test}
    once per file. chosen None means the whole suite: every graph test file (not __init__.py) goes to {tests} or {test},
    so a tests/ folder without __init__.py still runs."""
    runs = [split(cmd) for cmd in cfg["tests"]["always"]]
    base = split(cfg["tests"]["command"])
    # A package's __init__.py matches a test glob but is not a test to run.
    each = chosen if chosen is not None else sorted(
        n for n, f in g["files"].items() if f["test"] and not n.endswith("__init__.py"))
    if "{test}" in base:
        runs += [host.substitute(base, test=[f]) for f in each]
    else:
        runs += [host.substitute(base, tests=part) for part in _parts(base, each)]
    return runs  # {paths}, {base} and {tip} stay as tokens; host.substitute fills them from values()


# Poetry and Pipenv keep a project's environment outside it, under a name made from its path, so in a lane they would start an empty
# one. Asked in the main checkout, each prints where the real one is.
KEEPERS = {"poetry.lock": ("poetry", "env", "info", "-p"), "Pipfile.lock": ("pipenv", "--venv")}


@functools.cache
def _ask(root, cmd):
    return subprocess.run(host.which(cmd), cwd=root, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=True).stdout.strip()


def _kept(ctx, cwd):
    """The environment one of KEEPERS has for the main checkout, or "". Not for a tree whose lock file differs (one that git ignores
    may be missing): that card changes what is installed, so it needs an environment of its own."""
    for lock, cmd in KEEPERS.items():
        if (ctx.root / lock).is_file() and not (cwd / ".venv").exists() and (
                not (cwd / lock).is_file() or (cwd / lock).read_bytes() == (ctx.root / lock).read_bytes()):
            try:
                return _ask(ctx.root, cmd)
            except (OSError, subprocess.SubprocessError):  # no such program here, or no environment yet
                pass
    return ""


def _installed(ctx, cwd, env):
    """The tree's copy of each folder of this repo that a shared .venv, or env (the active or kept one), puts on Python's path: its
    editable installs (a uv workspace's packages, a backend/ of its own) name the main checkout, or the last lane that ran uv. Not a
    folder with compiled modules in place, which a worktree lacks."""
    main, links = ctx.root, [cwd / n for n in ctx.cfg.get("lanes", {}).get("share", []) if host.is_link(cwd / n)]
    tree = rf"(?:{re.escape(str(cwd.parent))}[\\/][^\\/'\"\n]+|{re.escape(str(main))})[\\/]([^'\"\n]+)"
    for venv in (*links, *([Path(env)] if env else [])):
        for site in (*venv.glob("lib/python*/site-packages"), venv / "Lib" / "site-packages"):
            for f in (*site.glob("*.pth"), *site.glob("__editable__*.py")):  # the second kind is setuptools', and names the package itself
                for rel in re.findall(tree, host.read(f, errors="replace")):
                    at = main / rel if f.suffix == ".pth" else (main / rel).parent
                    if not any(at.glob("*/*.so")) and not any(at.glob("*/*.pyd")):
                        yield cwd / at.relative_to(main)


def import_env(ctx, cwd):
    """The environment for a test command in cwd: PYTHONPATH led by the tree's own src/ (when it exists) and root, then
    _installed, then any PYTHONPATH already set, so a shared .venv's editable install of the main checkout never shadows the lane's code;
    and VIRTUAL_ENV, by which `poetry run` and `pipenv run` use the _kept environment, unless one is active."""
    cwd, env = Path(cwd), dict(os.environ)
    if not env.get("VIRTUAL_ENV") and (kept := _kept(ctx, cwd)):
        env["VIRTUAL_ENV"] = kept
    active = env.get("VIRTUAL_ENV") or env.get("CONDA_PREFIX")
    roots = [str(p) for p in dict.fromkeys((cwd / "src", cwd, *_installed(ctx, cwd, active))) if p == cwd or p.is_dir()]
    env["PYTHONPATH"] = os.pathsep.join(roots + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    return env


def _run(ctx, argv, cwd):
    limit = ctx.cfg["tests"]["timeout"]
    # Its own group (a Job Object on Windows), so a timeout ends a wrapper's grandchildren too, not only the child.
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    # Windows resolves a relative executable against the parent's cwd, not cwd=; join it onto the lane first.
    if os.name == "nt" and argv and ("/" in argv[0] or "\\" in argv[0]) and not os.path.isabs(argv[0]):
        argv = [str(Path(cwd) / argv[0]), *argv[1:]]
    try:
        proc = subprocess.Popen(host.which(argv), cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=import_env(ctx, cwd), **group)
    except OSError as e:
        # A test command that cannot start is a red run that names it, not a traceback.
        return 127, f"{shlex.join(argv)} could not start: {e}\n"
    job = host.job_new(proc)
    try:
        so, se = proc.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        # A hang is a red run with the command named, not a crash of the loop.
        host.end_tree(proc, job, True)
        try:
            so, se = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            so = se = b""
        got = [x.decode(errors="replace") for x in (so, se)]
        return 124, "".join(got) + f"\nthe run passed the tests timeout of {limit} seconds: {shlex.join(argv)}\n"
    except BaseException:  # ade is being stopped: the tests stop with it
        host.stop_tree(proc, job)
        raise
    if job:
        host.end_tree(proc, job, False)  # a clean exit still closes the job
    return proc.returncode, (so + se).decode("utf-8", errors="replace")  # bytes that are not UTF-8 become U+FFFD


EMPTY = re.compile(r"Ran 0 tests|NO TESTS RAN|no tests ran|collected 0 items|No tests found|No test files found", re.I)


def empty_files(ctx, lp, g, vals, nolist=False):
    """The test files the lane adds or changes (not __init__.py, not a helper another file imports) in which the [tests] command, run on that file alone, finds no tests."""
    if nolist:
        return []  # the command takes no file list: each rerun would be the whole suite again
    found = []
    for f in vals["paths"]:
        if not (g["files"].get(f, {}).get("test") and not f.endswith("__init__.py") and (lp / f).is_file()):
            continue
        if g.get("callers", {}).get(f):
            continue  # a shared helper another file imports holds no tests of its own
        code, out = _run(ctx, host.substitute(commands(ctx.cfg, g, [f])[-1], **vals), lp)
        if code == 5 or EMPTY.search(out):
            found.append(f)
    return found


def _tail(argv, out):
    return f"$ {shlex.join(argv)}\n{out[-2000:]}"


def red_names(out):
    found = re.findall(r"^(?:FAIL|ERROR): (?:\S+ \(([^)\s]+)\)|(\S+))|^FAILED (\S+::\S+)"
                       r"|^\s*--- FAIL: (\S+)"  # Go
                       r"|^test (\S+) \.\.\. FAILED"  # Rust
                       r"|^\s*FAIL  (\S.*?)\s*$"  # Jest and Vitest
                       r"|^(\S+ > \S.*?) FAILED$"  # Gradle JUnit
                       r"|^\[ERROR\] (\S+) -- Time elapsed.*<<< (?:FAILURE|ERROR)!",  # Maven JUnit
                       out, re.M)
    return list(dict.fromkeys(next(x for x in f if x) for f in found))


def red_file(name, files):
    """The graph file a red test name belongs to, or None."""
    head = name.split("::")[0]
    bits = [head] if "::" in name else head.split(".")
    return next((x for x in ("/".join(bits[:n]) + ("" if bits[0].endswith(".py") else ".py") for n in range(len(bits), 0, -1))
                 if x in files), None)


def note_reds(ctx, c, argv, out, g, paths):
    """One test_red row per red test (the command when its output names none): card, test, and whether the lane's
    diff touched the test's subject, meaning the test file or anything it imports. A red we cannot place counts as touched."""
    files = g.get("files", {})
    for name in red_names(out) or [shlex.join(argv)]:
        f = red_file(name, files)
        subject = {f, *files[f].get("imports", [])} if f else None
        records.append(ctx, "test_red", {"card": c["id"], "test": name,
                                         "touched": True if subject is None else bool(subject & set(paths))})


def failed_names(argv, out):
    """Up to three test ids from a failing command's own failure lines (unittest FAIL/ERROR, pytest FAILED), with
    '+N more'; the command itself when its output has none."""
    names = red_names(out)
    if not names:
        return shlex.join(argv)
    return ", ".join(names[:3]) + (f" +{len(names) - 3} more" if len(names) > 3 else "")


def missing_module(out):
    """The package a failing run says is not installed (Python "No module named 'X'", Node "Cannot find module 'X'"
    for a package name, not a path), or None."""
    m = re.search(r"No module named ['\"]([\w.-]+)['\"]|Cannot find module ['\"]([^'\"./][^'\"]*)['\"]", out)
    return m and (m.group(1).split(".")[0] if m.group(1) else m.group(2))


def fingerprint(out, *roots):
    # The failure with its worktree paths and timings taken out, so the same red reads the same in a lane and on main.
    # When the output names its red tests, the sorted name set is the fingerprint: temp folders, ports and seeds
    # in the text do not matter. A named set never equals a text fingerprint.
    names = red_names(out)
    if names:
        return "names:" + hashlib.sha1("\n".join(sorted(names)).encode()).hexdigest()
    for r in roots:
        out = out.replace(str(r), "<root>").replace(Path(r).as_posix(), "<root>")
    out = re.sub(r"\d+(\.\d+)?\s*(ms|s|sec|seconds)\b", "<t>", out)
    return hashlib.sha1(re.sub(r"0x[0-9a-fA-F]+", "<addr>", out).encode()).hexdigest()


def red_on_main(ctx, argv, lp, lane_out, template=None):
    """True only when the same command fails on main with the same output (paths and timings aside). A lane
    that adds new failures to a command main already fails reads differently, and blocks."""
    mtree = git(ctx.root, "rev-parse", f"{main(ctx)}^{{tree}}")
    template = template or argv
    key = shlex.join(template)
    mine = fingerprint(lane_out, lp)
    def cached():
        for r in records.read(ctx, "test"):
            if r["card"] == "main" and r["tree"] == mtree and r["tests"] == key:
                return r["result"] == "fail" and r.get("fingerprint") == mine
        return None

    hit = cached()
    if hit is not None:
        return hit
    ctx.state.mkdir(parents=True, exist_ok=True)
    with host.lock(ctx.state / "main-tests.lock"):  # lanes share one _main worktree: one at a time
        hit = cached()  # another lane may have recorded it while we waited
        if hit is not None:
            return hit
        return _run_on_main(ctx, template, key, mtree, mine, lp)


def _run_on_main(ctx, template, key, mtree, mine, lp):
    mp = lane_path(ctx, "_main")
    if (mp / ".git").exists():
        git(mp, "checkout", "-q", "-f", "--detach", main(ctx))
        git(mp, "clean", "-fdq")  # no -x: share links stay
    else:
        mp.parent.mkdir(parents=True, exist_ok=True)
        git(ctx.root, "worktree", "add", "-q", "--detach", str(mp), main(ctx))
    lane.share(ctx, mp)
    lane.submodules(ctx, mp)
    msha = git(ctx.root, "rev-parse", main(ctx))
    margv = host.substitute(template, paths=[], base=msha, tip=msha)  # main's own shas, nothing changed
    if any((lp / a).is_file() and not (mp / a).is_file() for a in margv):
        return False  # it names a file main does not have, so main cannot vouch for it
    code, out = _run(ctx, margv, mp)
    theirs = fingerprint(out, mp)
    records.append(ctx, "test", {"card": "main", "tree": mtree, "tests": key, "result": "fail" if code else "pass",
                                 "tail": _tail(margv, out), "fingerprint": theirs})
    return bool(code) and theirs == mine


def graph_stale(ctx, lp, paths=()):
    """True when the lane's graph file is not what build.regenerate would write: a kit lane is checked by its own
    bin/ade (CI renders with the lane's code), any other lane against the running ade's render."""
    out = lp / ctx.cfg["graph"]["out"]
    if not out.is_file():
        return True
    if (lp / "ade" / "cli.py").is_file() and (lp / graph.ROUTE).is_file():
        r = subprocess.run([sys.executable, str(lp / "bin" / "ade"), "graph", "--check", "--tracked", *[x for p in paths for x in ("--keep", p)]], cwd=lp, capture_output=True)
        return r.returncode != 0
    return host.read(out) != graph.render(graph.build(lp, ctx.cfg, untracked=False, also=graph.own_new(lp, paths)))


def changed_test_keys(ctx, lp):
    """The keys under [tests] in ade.toml that the lane's diff against trunk adds, drops or changes."""
    def table(text):
        try:
            return tomllib.loads(text).get("tests", {})
        except tomllib.TOMLDecodeError:
            return {}

    base = git(lp, "merge-base", main(ctx), "HEAD")
    old = git(lp, "show", f"{base}:ade.toml", check=False)
    was = table(old.stdout if old.returncode == 0 else "")
    now = table(host.read(lp / "ade.toml") if (lp / "ade.toml").is_file() else "")
    return sorted(k for k in was.keys() | now.keys() if was.get(k) != now.get(k))


def run(ctx, c):
    lp = lane_path(ctx, c["id"])
    keys = changed_test_keys(ctx, lp)
    if keys:
        # A lane that edits its own test command changes what "tests passed" means for itself: a person decides.
        refuse("tests.protected", f"the lane changes [tests] in ade.toml: {', '.join(keys)}",
               f"to land it: a person approves, then `git -C {lp} push {push.remote(ctx) or ctx.cfg['git']['remote']} HEAD:refs/heads/ade/{c['id']}`, open the PR, and "
               f"`ade card close {c['id']} --why \"approved by <name>, landed by PR\"`; otherwise revert it in {lp}, then `ade loop {c['id']}`")
    t = tree(lp)
    if cached(ctx, "test", c, t, "pass"):
        return Result("advance", "tests cached for this tree")
    g, graph_on = graph.build(lp, ctx.cfg), "graph" not in parts.off(ctx.cfg)
    if graph_on and graph_stale(ctx, lp, c["paths"]):
        # The driver owns the graph: it is rendered and committed here; the tree changed, so the cache above no longer applies.
        stop = build.settle(ctx, c, lp)
        if stop:
            return stop
        t, g = tree(lp), graph.build(lp, ctx.cfg)
    # With the graph part off, nothing checks or selects from the graph file: the whole suite runs.
    paths = touched(ctx, c)
    chosen = graph.select_tests(g, paths, ctx.cfg) if graph_on else None
    units, mapnote = unit_map(ctx, lp, paths)
    if units and chosen is not None:
        chosen = sorted(set(chosen) | set(units))  # the project's own runner adds units the graph cannot reach
    if mapnote:
        print(mapnote)
    if chosen == []:
        records.append(ctx, "test", {"card": c["id"], "tree": t, "tests": [], "result": "pass", "tail": ""})
        return Result("advance", "no tests reach a prose-only change")
    cmd = ctx.cfg["tests"]["command"]
    nolist = "{tests}" not in cmd and "{test}" not in cmd  # the command runs everything whatever the graph selected
    label = "whole suite (the command takes no file list)" if nolist else "whole suite" if chosen is None else ", ".join(chosen)
    if ctx.cfg["tests"]["always"]:
        label += f" (after {len(ctx.cfg['tests']['always'])} always-run)"
    timing = re.compile(ctx.cfg["tests"]["timing"], re.I)
    flaky = []
    total = "whole suite, the command takes no file list" if nolist else "whole suite" if chosen is None else f"{len(chosen)} selected"
    missing, outside, failed, names, carried, retried, tail, walls, results, nothing, hung = None, False, None, "", [], [], "", {}, {}, [], ""
    vals = values(ctx, lp)
    for template in commands(ctx.cfg, g, chosen):
        argv = host.substitute(template, **vals)
        began = time.monotonic()
        code, out = _run(ctx, argv, lp)
        if code == 124:
            hung = f"; it did not end within [tests] timeout ({ctx.cfg['tests']['timeout']} s): if it waits for edits or input, set [tests] command to one that runs once"
        if code and code not in (124, 127):  # 124 is the tests timeout: a hang costs one, not two
            was, shaped = failed_names(argv, out), bool(timing.search(out))
            retried.append(shlex.join(argv))  # one identical rerun in the lane, never more
            code, out = _run(ctx, argv, lp)
            if not code and not shaped:  # a timing-shaped red that passes on retry advances, as before
                flaky.append(was)  # failed, then passed unchanged
        if EMPTY.search(out) and (code in (0, 5) or not red_names(out)):  # the runner found no tests, whatever its exit code (Jest exits 1; Python 3.11 unittest exits 0): not a red
            nothing.append(shlex.join("python" if a == host.PYTHON else a for a in template))  # the command as configured, not the interpreter's path
            code = 0
        # Each command's own time and result, so a typecheck's share of the stage (and which command failed) shows.
        walls[shlex.join(template)] = round(time.monotonic() - began, 2)
        results[shlex.join(template)] = "fail" if code else "pass"
        tail = _tail(argv, out)
        if code and code != 127 and red_on_main(ctx, argv, lp, out, template):
            carried.append({"test": shlex.join(template), "tail": tail[-1000:]})  # main is red too: carry, don't block
        elif code:
            # The whole failure goes to the store; the record and the screen get its head, tail and handle.
            names = failed_names(argv, out)
            reds = [red_file(n, g.get("files", {})) for n in red_names(out)]
            outside = bool(reds) and all(f and not config.matches(f, c["paths"]) for f in reds)
            missing = missing_module(out)
            if missing and any((Path(lp) / d / missing).is_dir() or (Path(lp) / d / f"{missing}.py").is_file() for d in (".", "src")):
                missing = None  # the project's own code: a typo or a lane edit to fix, not a package to install
            note_reds(ctx, c, argv, out, g, paths)
            failed = q.emit(ctx, f"$ {shlex.join(argv)}\n{out}", cmd=shlex.join(argv), rc=code, card=c["id"])
            break
    empty = [] if failed else empty_files(ctx, lp, g, vals, nolist)
    records.append(ctx, "test", {"card": c["id"], "tree": t, "tests": chosen, "result": "fail" if failed or empty else "pass",
                                 "tail": failed or tail, "retried": retried, "carried": carried, "wall_s": walls,
                                 "results": results, "empty": empty})
    if empty:
        return Result("needs-judgement", f"{', '.join(empty)} ran no tests (the runner found none: check the test style matches [tests] command)",
                      f"rewrite the tests in {lp} for the project's runner, commit, then `ade loop {c['id']}`")
    if failed and missing:
        return Result("needs-judgement", f"failed: {names} (of {total}); module {missing} is not installed",
                      f"install {missing} where the tests run (a folder [lanes] share links reaches every lane), "
                      f"then `ade loop {c['id']}`")
    if failed and outside:
        return Result("needs-judgement", f"failed: {names} (of {total}); every failing test is outside the card's paths",
                      f"either the test pins the behaviour the card changes: `ade card paths {c['id']} --path FILE --add` "
                      f"(its file), update it in {lp}, commit, then `ade loop {c['id']}`; or the card is wrong: "
                      f"`ade card close {c['id']} --why TEXT`")
    if failed:
        return Result("needs-judgement", f"failed: {names} (of {total}){hung}",
                      f"see `ade card show {c['id']}`, fix {'[tests] in ade.toml or the lane, ' if hung else 'in '}{lp}, commit, then `ade loop {c['id']}`")
    if flaky:
        return Result("needs-judgement", f"failed then passed unchanged on an identical rerun (flaky): {'; '.join(flaky)}",
                      f"rerun `ade loop {c['id']}`, or card the flaky test (`ade card add`)")
    if carried and len(carried) == len(results):  # every command that ran was red on main too: nothing ran green
        return Result("advance", f"nothing ran green: {label}; {len(carried)} red on main too, carried to the residuals card "
                                 f"(check the [tests] command with `ade config tests`){hung}")
    if nothing and len(nothing) == len(results):
        return Result("advance", f"no tests found by {', '.join(nothing)}{hung}")
    extra = f"; {len(carried)} red on main too, carried to the residuals card" if carried else ""
    return Result("advance", f"passed: {label}{extra}")
