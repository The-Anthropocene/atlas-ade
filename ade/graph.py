# id: ade.graph
# what: derive the graph from five-line headers (and the data files, globs and folders their reads and writes name), each language reader's imports, test globs and the docs that name a file
# cmd: -
# reads: tracked and untracked-not-ignored source and markdown files
# writes: -
import ast
import json
import re
import shlex
import tomllib
from stat import S_ISREG
from pathlib import Path, PurePosixPath

from ade import host, lang
from ade.config import matches
from ade.gitx import git

KEYS = ("id", "what", "cmd", "reads", "writes")
_LINE = re.compile(r"(?:#|//)\s*(id|what|cmd|reads|writes):\s*(.*)")
_PATHISH = re.compile(r"[A-Za-z0-9_./@-]+")


def paths(h, *keys):
    """The paths a header's reads/writes name: comma-separated, each maybe backquoted, spaces and '+' kept, '-' dropped."""
    return [t for k in keys for t in _entries(h, k) if not t.startswith("run:")]


def _entries(h, k):
    return [t for t in (x.strip().strip("`").strip() for x in (h.get(k) or "").split(",")) if t and t != "-"]


def _found(text):
    found = {}
    for line in text.splitlines()[:8]:
        m = _LINE.match(line)
        if m:
            found[m[1]] = m[2].strip()
    if found and "writes" not in found and len(found) == len(KEYS) - 1:
        found["writes"] = "-"  # a reads-only header still counts: it writes nothing
    return found


def header(text):
    found = _found(text)
    return found if len(found) == len(KEYS) else None


def lacks(text):
    """The keys a partial header misses (none when it is whole or absent)."""
    found = _found(text)
    return [k for k in KEYS if k not in found] if found else []


def _listed(root, names=None):
    # Untracked files count, so a lane's new module is in the graph before it is committed.
    # build() lists once and passes the list on; a step called alone lists for itself.
    return git(root, "ls-files", "-co", "--exclude-standard").splitlines() if names is None else names


def _shebang(first):
    # The language an extensionless script's first line (at most 128 bytes) names, or None.
    if not first.startswith(b"#!"):
        return None
    words = first[2:].decode("latin-1").split()
    prog = PurePosixPath(words[0]).name if words else ""
    if prog == "env":
        prog = next((PurePosixPath(w).name for w in words[1:] if not w.startswith("-") and "=" not in w), "")
    if prog.startswith("python"):
        return "py"
    if prog in ("sh", "bash", "dash", "zsh"):
        return "sh"
    return "ts" if prog == "node" else None


def _sources(root, cfg, readers, names=None):
    names = _listed(root, names)
    by_ext = {e: lg for lg, r in readers.items() for e in r.EXTS}
    for name in sorted(set(names)):
        p = root / name
        if matches(name, cfg["graph"]["exclude"]):
            continue
        lg = by_ext.get(PurePosixPath(name).suffix)
        try:
            if not S_ISREG(p.stat().st_mode):
                continue
            if lg is None and "." not in PurePosixPath(name).name:
                with open(p, "rb") as f:
                    first = f.readline(128)
                lg = _shebang(first)
            if lg or name.endswith(".md"):
                yield name, host.read(p, errors="replace").removeprefix("﻿"), lg
        except FileNotFoundError:  # tracked but deleted in the worktree (not yet staged): it leaves the graph
            continue
        except OSError:  # a sandbox or secrets guard denies the read: build() carries this file's entry from the old graph
            yield name, None, lg


def _docs(texts, files):
    # Prose that names a code file by its repo path; staleness lives where prose describes code.
    out = {}
    for name, text in texts.items():
        for tok in {t.removeprefix("./").rstrip(".") for t in _PATHISH.findall(text)}:  # one entry per (file, doc)
            if tok in files:
                out.setdefault(tok, []).append(name)
    return {k: sorted(v) for k, v in sorted(out.items())}


_SEG = re.compile(r"&&|\|\||[;|`]|\$\(")


def ade_calls(text):
    """(line number, argv after `ade`) for each ade command a script runs: a shell segment whose command is ade,
    bin/ade or `python -m ade`, as a shell line, a workflow `run:` or a listed step. Comments and prose do not count."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if "ade" not in line or line.startswith(("#", "//", "REM ")):
            continue
        for seg in _SEG.split(line):
            seg = re.sub(r"^\s*(?:-\s+)?(?:run:\s*|\$\s+)?", "", seg).strip().strip("'\"")
            try:
                toks = shlex.split(seg, comments=True)
            except ValueError:
                continue
            if toks[:3] and PurePosixPath(toks[0].replace("\\", "/")).stem in ("python", "python3", "py") \
                    and toks[1:3] == ["-m", "ade"]:
                toks = toks[2:]
            if len(toks) > 1 and PurePosixPath(toks[0].replace("\\", "/")).name in ("ade", "ade.exe", "ade.cmd", "ade.bat", "ade.ps1") and re.match(r"[a-z]", toks[1]):
                out.append((n, toks[1:]))
    return out


ROUTE = "ade/route.toml"


def _binds(root, cfg, names=None):
    # Scripts bound to the verbs they run, and the conductor's route to the verbs and stages it names
    # (ARCHITECTURE.md 12.6): the briefing reads these, and land checks each one still parses.
    names = _listed(root, names)
    out = {}
    for name in sorted(set(names)):
        p = root / name
        script = matches(name, cfg["graph"]["scripts"]) and not matches(name, cfg["graph"]["exclude"])
        if name != ROUTE and not script or name.endswith(".md"):  # markdown is prose, never a script
            continue
        try:
            if not S_ISREG(p.stat().st_mode):
                continue
            if name == ROUTE:
                rows = tomllib.loads(host.read(p)).get("stop", [])
                got = {f"ade {shlex.split(r['run'])[1]}" for r in rows if r.get("run")}
                got |= {f"stage:{r['stage']}" for r in rows if r.get("stage", "*") != "*"}
            else:
                got = {f"ade {argv[0]}" for _, argv in ade_calls(host.read(p, errors="replace"))}
        except OSError:  # deleted, or denied by a sandbox: binds only what can be read
            continue
        if got:
            out[name] = sorted(got)
    return out


def own_new(root, globs):
    """Untracked, not-ignored files under the card's path globs: the ones land commits with the card."""
    return [n for n in git(root, "ls-files", "-o", "--exclude-standard").splitlines() if matches(n, list(globs))]


def _collected(root, cfg):
    """Whether the project's own `pytest` run would collect a Python file: inside its testpaths and named as its python_files say.
    Named on the command line pytest runs the rest too: a helper that will not import alone, a suite that needs a database."""
    if not re.search(r"\b(pytest|tox)\b", cfg["tests"]["command"]):
        return lambda n: True
    text = "\n".join(host.read(root / f, errors="replace") for f in ("pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg") if (root / f).is_file())

    def listed(key):
        m = re.search(rf"(?m)^\s*{key}\s*=(.*(?:\n[ \t]+.*)*)", text)
        return re.findall(r"[\w./*?-]+", m[1]) if m else []
    names, under = listed("python_files") or ["test_*.py", "*_test.py"], [r.strip("./") for r in listed("testpaths")]
    return lambda n: (any(matches(f"/{n}", [f"*/{g}"]) if "/" in g else matches(n.rsplit("/", 1)[-1], [g]) for g in names)
                      and (not all(under) or not under or matches(n, [g for r in under for g in (r, f"{r}/*")])))


def build(root, cfg, untracked=True, also=()):
    # untracked=False lists tracked files only (init, in the person's checkout, must not commit their WIP);
    # `also` names files init itself writes, which stay listed.
    root = Path(root)
    readers = lang.readers()
    tracked = _listed(root)
    if not untracked:
        keep = set(git(root, "ls-files").splitlines()) | set(also)
        tracked = [n for n in tracked if n in keep]
    found = list(_sources(root, cfg, readers, tracked))
    unreadable = sorted(n for n, t, _ in found if t is None)
    old = {}
    if unreadable:  # only then is the committed graph consulted; a stale or conflicted one carries nothing
        old = load(root, cfg) or {}
    # An unreadable file keeps its committed files row (so it stays code) and its doc edges.
    code = {n: (t, lg) for n, t, lg in found if lg and t is not None}
    code.update({n: (None, old["files"][n]["lang"]) for n in unreadable if n in old.get("files", {})})
    states = {lg: r.prepare(root, [n for n, (t, x) in code.items() if x == lg and t is not None]) for lg, r in readers.items()}
    files, data, collected = {}, {}, _collected(root, cfg)
    for name, (text, lg) in code.items():
        if text is None:
            files[name] = old["files"][name]
            data[name] = sorted(h for h, cs in old.get("callers", {}).items() if name in cs and h not in code)
            continue
        got = readers[lg].imports(name, text, states[lg])
        data[name] = sorted(x for x in got if x not in code)  # a data file a reader saw required, e.g. x.json
        files[name] = {"header": header(text), "imports": sorted(got & code.keys()),
                       "test": matches(name, cfg["graph"]["tests"]) and (lg != "py" or collected(name)), "lang": lg}
        if lacks(text):
            files[name]["lacks"] = lacks(text)
    callers = {n: [] for n in files}
    for m, f in sorted(files.items()):
        for n in callers.keys() & f["imports"]:  # an unreadable file's kept row can name one that is gone
            callers[n].append(m)
    # A data or config file no import reaches is still read by the code whose header names it (reads or writes):
    # those files are its callers, so two cards meeting only there are kept apart and its readers' tests run.
    names = {n for n in tracked
             if n not in files and n != cfg["graph"]["out"]  # the graph itself is derived, rewritten by every lane
             and not matches(n, cfg["graph"]["exclude"] + cfg["rigour"]["no_review"])}
    for n, f in files.items():
        for hit in data[n]:
            if hit in names:
                callers.setdefault(hit, []).append(n)
        # An entry that is not itself a tracked name or a glob is prose ("ade.toml [guards]"): fall back to its path-like words.
        ents = paths(f["header"] or {}, "reads", "writes")
        for tok in set(t for e in ents for t in ([e] if e in names or "*" in e or "?" in e else [e] + re.findall(r"[A-Za-z0-9_./@*?-]+", e))):
            # A token with * or ? is a glob over the tracked non-code names; any other must be exactly one.
            for hit in (sorted(x for x in names if matches(x, [tok])) if "*" in tok or "?" in tok else [tok] * (tok in names)):
                callers.setdefault(hit, []).append(n)
    # reads: run:PATH (a path or glob) makes the declaring file a caller of each matching file: it runs it.
    for n, f in files.items():
        for e in _entries(f["header"] or {}, "reads"):
            if e.startswith("run:"):
                for hit in sorted(x for x in tracked if x != n and matches(x, [e[4:].strip()])):
                    if n not in callers.get(hit, []):
                        callers.setdefault(hit, []).append(n)
    # Seeds are the tests a file reaches by no import or caller; tests_of walks callers up from them. A Rust file
    # with an inline #[cfg(test)] module carries its own tests: it is its own seed.
    reach = {}
    for n, (text, lg) in code.items():
        if n.endswith(".rs") and text and re.search(r"#\[cfg\(test\)\]", text):
            reach.setdefault(n, set()).add(n)
    # A test whose header names a tracked folder or file (prose included) reaches everything at or under it, for test
    # selection only: callers, and so review and clash, are untouched.
    for t in (n for n, f in files.items() if f["test"]):
        for tok in set(_PATHISH.findall(" ".join((files[t]["header"] or {}).get(k, "") for k in ("reads", "writes")))):
            under = tok.rstrip("/") + "/"
            for n in tracked:
                if n != cfg["graph"]["out"] and n != t and (n == tok or n.startswith(under)):
                    reach.setdefault(n, set()).add(t)
    # A Python test's string literal that is exactly a tracked file or folder (a subprocess argv, a fixture path)
    # reaches it the same way; other readers are untouched.
    listed, below = set(tracked), {}  # folder -> every file at any depth under it
    for n in tracked:
        for i, c in enumerate(n):
            if c == "/":
                below.setdefault(n[:i], []).append(n)
    for t in (n for n, f in files.items() if f["test"] and f["lang"] == "py"):
        try:
            strs = [x.value for x in ast.walk(ast.parse(code[t][0])) if isinstance(x, ast.Constant)
                    and isinstance(x.value, str) and x.value.strip("/")]
            lits = {v.rstrip("/") for v in strs}
            slashed = {v.rstrip("/") for v in strs if "/" in v}  # only a literal that held a '/' names a folder
        except (SyntaxError, ValueError, TypeError, MemoryError, RecursionError):
            continue
        for n in (lits & listed).union(*(below.get(v, ()) for v in slashed)) - {cfg["graph"]["out"], t}:
            reach.setdefault(n, set()).add(t)
    # A folder named as a whole entry of a code file's reads header (words inside prose do not count) hands that
    # file's tests to everything under it, for test selection only, as above.
    so_far = {"files": files, "callers": callers, "seeds": reach}
    readers_of = [(n, e.rstrip("/") + "/") for n, f in files.items() if not f["test"]
                  for e in paths(f["header"] or {}, "reads")]
    # Every reader's tests are taken before any is added, so the order of files cannot change the result.
    for under, tests in [(under, tests_of(so_far, n)) for n, under in readers_of]:
        for u in tracked:
            if tests and u != cfg["graph"]["out"] and u.startswith(under):
                reach.setdefault(u, set()).update(t for t in tests if t != u)
    docs = _docs({n: t for n, t, lg in found if not lg and t is not None and not matches(n, cfg["graph"]["history"])}, files)
    for tok, mds in old.get("docs", {}).items():
        if tok in files and set(mds) & set(unreadable):
            docs[tok] = sorted(set(docs.get(tok, [])) | (set(mds) & set(unreadable)))
    return {"generated_by": "ade graph", "files": files, "callers": {k: sorted(set(v)) for k, v in sorted(callers.items()) if v},
            "seeds": {k: sorted(v) for k, v in sorted(reach.items()) if v},
            "docs": dict(sorted(docs.items())), "binds": _binds(root, cfg, tracked), "unreadable": unreadable}


def render(g):
    return json.dumps({k: v for k, v in g.items() if k != "unreadable"}, indent=1, sort_keys=True) + "\n"


def load(root, cfg):
    p = Path(root) / cfg["graph"]["out"]
    if not p.is_file():
        return None
    try:
        g = json.loads(host.read(p))
    except ValueError:  # merge markers or a half-written file read as no graph
        return None
    if isinstance(g, dict) and "tests" in g and "seeds" not in g:
        return None  # pre-c1766 shape: reach lived in a closure map, not seeds; rebuild rather than read it half-blind
    return g


def _climb(g, n):
    """The tests whose import closure holds n: those found walking importers up from n."""
    out, seen, todo = set(), set(), [n]
    while todo:
        x = todo.pop()
        for r in g["callers"].get(x, []):
            f = g["files"][r]
            if x in f["imports"]:
                if f["test"]:
                    out.add(r)
                if r not in seen:
                    seen.add(r)
                    todo.append(r)
    return out


def tests_of(g, n):
    """The tests that reach file n: its seeds, the tests that import it, and for a non-code file those that import
    or are seeded on each caller, each caller itself counting when it is a test."""
    seeds = g.get("seeds", {})

    def base(x):
        return _climb(g, x) | ({x} if x in seeds.get(x, ()) else set())
    if n in g["files"]:
        out = base(n)
    else:
        out = set()
        for r in g["callers"].get(n, []):
            out |= base(r) | set(seeds.get(r, ())) | ({r} if g["files"][r]["test"] else set())
    return sorted(out | set(seeds.get(n, ())))


def comoves(g, rel, root, steps=3):
    """Co-move edges X -> Y via G from code headers with 'reads: X' and 'writes: Y' (paths or globs, not '-'):
    for a file matching X, the (Y, G) pairs that are generated from it, then those generated from each Y, at most
    `steps` from X; a file already seen is not followed again, so a loop ends.
    A writes entry counts only when it is a glob or a path that exists under `root`: prose names nothing to regenerate."""
    seen, out, level = {rel}, [], [rel]
    for _ in range(steps):
        nxt = []
        for x in level:
            for n, f in sorted(g["files"].items()):
                if not f.get("header") or n == x or not any(matches(x, [r]) for r in paths(f["header"], "reads")):
                    continue
                for y in paths(f["header"], "writes"):
                    if y not in seen and (any(c in y for c in "*?[") or (Path(root) / y).exists()):
                        seen.add(y)
                        out.append((y, n))
                        nxt.append(y)
        level = nxt
    return out


def writers(g, rel):
    """The files whose header's writes: glob matches rel: the tools that generate it."""
    return [n for n, f in sorted(g["files"].items()) if f.get("header") and n != rel
            and any(matches(rel, [w]) for w in paths(f["header"], "writes"))]


def rewriters(g, rel):
    """The tools whose header names rel (or a glob or folder matching it) in both reads and writes: they rewrite it in place."""
    return [n for n, f in sorted(g["files"].items()) if f.get("header") and n != rel
            and any(matches(rel, [x]) for x in paths(f["header"], "reads"))
            and any(matches(rel, [w]) for w in paths(f["header"], "writes"))]


def reach(g, globs, prose=()):
    """What a card's paths can disturb: the files they name, those files' callers and the tests that reach them.
    A code path the graph has no edges for (a language without a reader, or a file not written yet) stands for its
    whole folder instead, written "folder/", so two cards meeting only there are kept apart rather than guessed
    apart. Prose (the globs in `prose`) calls nothing, so it stands only for itself."""
    out = set()
    for pattern in globs:
        named = [n for n in {*g["files"], *g["callers"]} if matches(n, [pattern])]
        for n in named:
            out.add(n)
            out.update(g["callers"].get(n, []))
            out.update(tests_of(g, n))
        if matches(pattern, prose):
            out.add(pattern)
        elif not any(g["files"].get(n, {}).get("imports") or n in g["callers"] for n in named):
            out.add(pattern.split("*")[0].rpartition("/")[0] + "/")
    return out


def clash(a, b):
    # Shared files clash; a folder clashes with anything inside it, and "/" (the repo root) with everything.
    def inside(x, d):
        return d == "/" or x.startswith(d)
    return bool(a & b) or any(inside(x, d) for d in a if d.endswith("/") for x in b) or \
        any(inside(x, d) for d in b if d.endswith("/") for x in a) or \
        any(matches(x, [y]) or matches(y, [x]) for x in a for y in b)  # a glob entry matching an entry opposite


def select_tests(g, paths, cfg):
    """Tests reaching the touched paths; [] means none are needed, None means the whole suite."""
    if any(matches(p, cfg["rigour"]["proof_grade"]) for p in paths):
        return None  # proof-grade: the whole suite, never the graph's selection (CHARTER section 4)
    chosen, fallback = set(), False
    for p in paths:
        if p == cfg["graph"]["out"]:
            continue  # the regenerated graph is derived output; it selects no tests of its own
        f = g["files"].get(p)
        if matches(p, cfg["rigour"]["no_review"]):
            chosen.update(tests_of(g, p))  # prose reaches no code, but a test may read it
            continue
        # A test-tree helper (tests/helpers.py) is imported, never run: its importers stand in for it, as running
        # it alone finds no tests (exit 5). A real test file is imported by nothing, so it still selects itself.
        if f and f["test"] and not (tests_of(g, p) and any(p in o["imports"] for o in g["files"].values())):
            chosen.add(p)
        elif tests_of(g, p):
            chosen.update(tests_of(g, p))
        else:
            fallback = True  # unknown or untested path: the small critical set stands in
    if fallback:
        if not cfg["tests"]["critical"]:
            return None  # no critical set configured yet; ade.toml [tests].critical narrows this
        chosen.update(cfg["tests"]["critical"])
    return sorted(chosen)
