# id: ade.stages.build
# what: build stage: the builder role makes the change in the lane (again, with the person's note, when its land question was answered 'rework: TEXT'); the driver commits it
# cmd: -
# reads: lane worktree, roles/builder.voice.md (or the card's profile voice), .ade/records.jsonl
# writes: lane commit (the change, with the lane's graph and generated skill regenerated), .ade/records.jsonl (a land question marked reworked)
import os
import subprocess
import sys

from ade import budget, decisions, graph, host, install, parts, providers, q, records
from ade.config import matches
from ade.gitx import git, msg
from ade.stages import Result, branch, land, lane, lane_path, main, premise, test


def _feed(ctx):
    need = ctx.cfg["graph"]["require"]
    parts = (["a test that imports it"] if "tests" in need else []) + (["the five-line header"] if "header" in need else [])
    return f"Land checks that every code file you add or change has {' and '.join(parts)}; add it in this change.\n" if parts else ""


# The testing rule (CHARTER rule 10): tests are few, robust and documented, and assert what stays true.
TESTS = ("Tests: add one only where it guards a lasting invariant (a format, a contract, a property), never a "
         "literal example that is true only today; say in a comment what it guards. Fewer is better.")


def cap_line(ctx):
    """One line when the kit's test cap is full (the row exists only in the kit), so a full cap never means untested code."""
    for name, n, cap in budget.measure(ctx):
        if name == "test functions" and n >= cap:
            return (f"\n{name.capitalize()} {n} / {cap}: to add a test, replace or delete one the card's change makes "
                    f"redundant.")
    return ""


DONE = "DONE"


def said_done(answer):
    lines = [x.strip() for x in answer.splitlines() if x.strip()]
    return bool(lines) and lines[-1].strip("*`. ") == DONE


def met_evidence(answer):
    """The evidence after a last line `MET: ...`, or None when the builder did not end that way."""
    lines = [x.strip() for x in answer.splitlines() if x.strip()]
    last = lines[-1].strip("*`") if lines else ""
    return last[4:].strip() if last.startswith("MET:") else None


def owed_evidence(answer):
    """What the builder wrote on a line `OWED: ...` (evidence this lane cannot produce), or None."""
    owed = [x.strip().strip("*`")[5:].strip() for x in answer.splitlines() if x.strip().strip("*`").startswith("OWED:")]
    return owed[-1] if owed and owed[-1] else None


_told = []  # the stale-trunk-skill line prints once per run


def commit(ctx, c, lp, message):
    """Commit the lane. A repo pre-commit hook may fix files and refuse: stage what it changed and commit once more.
    None when committed; else a needs-judgement Result carrying the hook's whole output through q."""
    r = git(lp, "commit", "-q", "-m", message, check=False)
    if r.returncode and git(lp, "status", "--porcelain", "--ignore-submodules=untracked", check=False).stdout.strip():
        git(lp, "add", "-A")
        r = git(lp, "commit", "-q", "-m", message, check=False)
    if not r.returncode:
        return None
    out = (r.stdout + r.stderr).strip() or f"git commit exited {r.returncode} with no output"
    last = out.splitlines()[-1][:200]
    return Result("needs-judgement", f"git commit was refused in the lane (the repo's hook?): {last} [{q.store(ctx, out, 'git commit', r.returncode, c['id'])}: `ade q show` it for all]",
                  f"fix what the hook names in {lp}, commit, then `ade loop {c['id']}`")


def regenerate(ctx, lp, untracked=True, paths=()):
    """Rewrite the lane's graph, and each generated skill copy init rendered there (a verb's help change would
    otherwise leave it stale). A lane of the kit renders both with its own ade, so a card that changes the graph code
    or a verb's help ships files that code agrees with; any other lane uses the running one, and leaves a skill copy
    alone when trunk's differs from it (trunk's is from another kit: only a person's `ade init` fixes that).
    untracked=False lists tracked files only (land, in the person's checkout, must not record their WIP in the graph).
    paths: the card's globs; the untracked files matching them stay listed (land will commit them).
    Returns the paths written, relative to lp, so a caller stages exactly those."""
    written = [ctx.cfg["graph"]["out"]]
    skills = [lp / x for x in (install.SKILL, install.SKILL_CODEX) if (lp / x).is_file()]
    own = (lp / "ade" / "cli.py").is_file()
    if untracked and own and (lp / graph.ROUTE).is_file():
        subprocess.run([sys.executable, str(lp / "bin" / "ade"), "graph", "--tracked", *[x for p in paths for x in ("--keep", p)]], cwd=lp, check=True, capture_output=True, text=True)
    else:
        host.write(lp / ctx.cfg["graph"]["out"], graph.render(graph.build(lp, ctx.cfg, untracked=False, also=graph.own_new(lp, paths) if untracked else ())))
    if not skills:
        return written
    if own:
        code = "import sys; from ade import install; sys.stdout.write(install.skill())"
        text = subprocess.run([sys.executable, "-c", code], cwd=lp, check=True, capture_output=True, text=True,
                              env={**os.environ, "PYTHONPATH": str(lp)}).stdout
    else:
        text = install.skill()
    for skill in skills:
        trunk = ctx.root / skill.relative_to(lp)
        if not own and trunk.is_file() and host.read(trunk) != text:
            if not _told:
                print("the generated skill on trunk is from another kit: a person runs `ade init`")
                _told.append(1)
            continue
        host.write(skill, text)
        written.append(install.own_name(lp, skill.relative_to(lp)))
    return [x for x in written if x]  # None: a folder linked to somewhere outside the repo, so nothing for git


def settle(ctx, c, lp):
    """Render and commit the lane's graph where it is stale, before the review as well as before the tests, so the tree the
    review approves is the one land merges. None once settled, else the Result that stops."""
    if "graph" in parts.off(ctx.cfg) or not test.graph_stale(ctx, lp, c["paths"]):
        return None
    try:
        written = regenerate(ctx, lp, paths=c["paths"])
    except (OSError, subprocess.SubprocessError) as e:
        return Result("needs-judgement", f"{ctx.cfg['graph']['out']} is stale in the lane and regenerating it failed: {str(e)[:80]}",
                      f"cd {lp} && ade graph, fix what it names, commit; then `ade loop {c['id']}`")
    git(lp, "add", "--", *written)
    if git(lp, "diff", "--cached", "--quiet", check=False).returncode:
        return commit(ctx, c, lp, msg(ctx, f"{c['id']}: regenerate graph"))
    return None


def project_rules(ctx, role, files, card=None):
    """The project's <role> voice (the card's profile voice in its place, if it names one), then one "dN: text" line per
    live standing ruling and per ruling whose paths match one of files, standing first, then newest first, up to
    [budgets] rulings of them; past that one line says how many more govern: a role that never runs the handover still
    works under the project's contract."""
    voice = ctx.root / providers.role_cfg(ctx, role, card).get("voice", f"roles/{role}.voice.md")
    live = decisions.live(ctx)
    rules = [d for d in live if d.get("standing")][::-1] + [
        d for d in reversed(live) if not d.get("standing") and any(matches(f, d["paths"]) for f in files)]
    cap = ctx.cfg["budgets"]["rulings"]
    more = [f"{len(rules) - cap} more ruling{'s' * (len(rules) - cap > 1)} govern{'s' * (len(rules) - cap == 1)}: `ade decide --rulings`"] * (len(rules) > cap)
    return "".join(f"\n\n{x}" for x in ([host.read(voice).strip()] if voice.is_file() else [])
                   + [f"{d['id']}: {d['text']} {decisions.by(d)}" for d in rules[:cap]] + more)


def rework(ctx, c):
    """The card's newest land question when a person answered it 'rework: TEXT' and the lane is not yet rebuilt."""
    qs = [d for d in records.merged(ctx, "decision").values() if d.get("card") == c["id"] and d.get("rec") == "land"]
    return qs[-1] if qs and land.rework_note(qs[-1]) is not None and not qs[-1].get("reworked") else None


def hooks_gate(ctx, c):
    """Before the lane's first paid builder call: a stop when the engine's hooks are not present and trusted, with
    one question (show | once | always). 'show' prints the trust cure and asks again; 'once' flies this card unhooked;
    'always' is the person's own [guards] unhooked = "allow" in ade.toml, which no agent writes."""
    mine = [d for d in records.merged(ctx, "decision").values() if d.get("card") == c["id"] and d.get("rec") == "hooks"]
    cure = None if ctx.cfg["guards"].get("unhooked") == "allow" else providers.hook_gap(ctx, providers.engine(ctx, "builder", card=c))
    once = next((d for d in mine if decisions.form(d) == "once"), None)
    if not cure or once:
        for d in mine:  # the gate passes: no hooks question stays open to hold land
            if "answer" not in d:
                records.append(ctx, "decision", {"id": d["id"], "answer": "closed: the hooks gate passes", "answered": records.today().isoformat()})
        return None, once["id"] if cure and once else None
    q = next((d for d in mine if "answer" not in d), None)
    if q is None:
        if mine and decisions.form(mine[-1]) == "always":
            cure = 'set [guards] unhooked = "allow" in ade.toml yourself (agents never write it), then rerun the card\n' + cure
        print(cure)  # the first stop already shows the cure
        q = records.append(ctx, "decision", {"text": f"{c['id']}: {providers.engine(ctx, 'builder', card=c)}'s hooks are not present and trusted, so its lane would run without ADE's guards",
                                             "kind": "question", "rec": "hooks", "paths": [], "default": "", "deadline": records.today().isoformat(),
                                             "card": c["id"]}, prefix="d")
    return Result("wait", q["text"], decisions.choice(q) + ' (always: you set [guards] unhooked = "allow" in ade.toml)'), None


def run(ctx, c):
    lp = lane_path(ctx, c["id"])
    rw = rework(ctx, c)
    # A landing cut off after its merge leaves main holding the lane, so main..HEAD is empty but the work is built.
    if land.merge_of(ctx, c):
        return Result("advance", "already built")
    if rw is None and int(git(lp, "rev-list", "--count", f"{main(ctx)}..HEAD")):
        return settle(ctx, c, lp) or Result("advance", "already built")  # a commit made by hand may have left the graph stale
    prompt = (f"You are the ADE builder in {lp}. Card {c['id']}: {c['title']}{chr(10) + 'Why: ' + c['why'] if c.get('why') else ''}\nPaths: {', '.join(c['paths'])}\n"
              f"Done when: {c['done']}\nMake the smallest change that meets it. Do not commit; the driver commits.\n"
              f"Change files with your edit tools (Edit or Write), never through a shell heredoc, sed -i or a redirect.\n"
              f"Keep working until the done line is met; do not stop to ask or to check in unless you are blocked, "
              f"and then say what blocks you.\n"
              f"If the done line is already met at base with no change, make none and end with the last line "
              f"\"MET: <one line of evidence>\"; "
              f"use MET only when you changed no file, and if you edited anything, end with {DONE}.\n"
              f"If the done line asks for evidence this lane cannot produce (a screenshot, a browser walk, a run on "
              f"another machine or a command you may not run), write one line \"OWED: <what>\" before your last line.\n"
              f"{_feed(ctx)}{TESTS}\nRun tests, builds and anything long as `ade q run -- <command>`.\n"
              f"When the card's done line is met, end your answer with a last line: {DONE}\n"
              f"DONE means the card's edits are made: the driver regenerates the graph and the test stage runs the "
              f"tests, so a command you may not run is no reason to withhold {DONE} (say which in your answer).")
    blessed = ctx.cfg["graph"].get("blessed")
    if blessed:
        globs = ", ".join([blessed] if isinstance(blessed, str) else blessed)
        prompt += (f"\nBlessed helpers live in {globs}: search them and reuse a helper before writing a new one, and say "
                   f"in your answer when new code repeats a pattern that should become a blessed helper.")
    prompt += cap_line(ctx)
    if c.get("proofs"):
        prompt += f"\nland will run these on the merged main and they must exit 0: {'; '.join(c['proofs'])}"
    missing = premise(ctx, c, lp)
    if missing:
        prompt += (f"\nCheck the card first: its files do not yet contain {', '.join(missing)}. Fine if the card adds "
                   f"them; if it means existing code, its premise is wrong, so make the nearest change that meets its "
                   f"intent and say plainly what differed.")
    dirty = bool(git(lp, "status", "--porcelain").strip())
    if dirty:  # an earlier attempt left edits uncommitted: say so, and record the retry in the stage's outcome
        prompt += "\nThe lane holds uncommitted edits from an earlier attempt: read them and finish the card."
    retry = " (retry on earlier edits)" if dirty else ""
    tracked = git(lp, "ls-files").splitlines()
    prompt += project_rules(ctx, "builder", c["paths"] + [f for f in tracked if matches(f, c["paths"])], c)
    stop, once = hooks_gate(ctx, c)
    if stop:
        return stop
    unhooked = f", unhooked by your answer {once}" if once else ""
    answer = providers.call(ctx, "builder", prompt, lp, c)
    # A builder that committed despite the instructions has built: commits ahead of trunk count as changes (none were there before).
    committed = rw is None and int(git(lp, "rev-list", "--count", f"{main(ctx)}..HEAD", check=False).stdout.strip() or 0) > 0
    evidence = None if rw else met_evidence(answer)  # a built lane is never closed as met at base
    if evidence is not None and not committed and not git(lp, "status", "--porcelain", "--ignore-submodules=untracked"):
        why = f"met at base: {evidence}"
        proofs = c.get("proofs") or []
        for cmd in proofs:  # the builder's word alone is not proof: run each in the lane (the base tree) first
            try:
                code, _ = test._run(ctx, test.split(cmd), lp)
            except (OSError, ValueError):
                code = 127
            if code:
                return Result("needs-judgement", f"the builder says the done line is already met, but the proof `{cmd}` exits {code} at base",
                              f"fix the card or its proof, then `ade loop {c['id']}`")
        if proofs:
            why += f"; proofs passed: {', '.join(proofs)}"
        records.append(ctx, "card", {"id": c["id"], "status": "closed", "closed_why": why,
                                     "closed_by": decisions.who(), "closed_at": records.today().isoformat()})
        lane.unshare(ctx, lp)  # the lane holds no commits: drop it so status stops listing it and a recurring card starts fresh
        git(ctx.root, "worktree", "remove", "--force", str(lp), check=False)
        git(ctx.root, "branch", "-q", "-D", branch(c["id"]), check=False)
        return Result("done", "closed: done line already met")
    # A builder cut off part-way (turn limit, lost session) leaves a half-built tree; it must not reach review.
    met = met_evidence(answer)  # MET after editing is a DONE claim: the lane has changes, so it advances
    if not said_done(answer) and met is None:
        return Result("needs-judgement", f"the builder did not say DONE{retry}",
                      f"finish the card in {lp}, then `ade loop {c['id']}`")
    if not committed and not git(lp, "status", "--porcelain", "--ignore-submodules=untracked"):
        return Result("needs-judgement", "the builder changed nothing",
                      f"edit in {lp} (or reword the card), then `ade loop {c['id']}`")
    # The graph is derived, so the driver regenerates it rather than stopping when a builder forgot `ade graph`.
    if (lp / ctx.cfg["graph"]["out"]).is_file():
        try:
            regenerate(ctx, lp, paths=c["paths"])
        except subprocess.CalledProcessError as e:  # the lane's own code broke the graph: say why, not a traceback
            lines = (e.stderr or "").strip().splitlines()
            return Result("needs-judgement", f"the lane's `ade graph` failed: {lines[-1] if lines else f'exit {e.returncode}'}",
                          f"fix the lane, then `ade loop {c['id']}`")
    git(lp, "add", "-A")
    dirty_now = git(lp, "status", "--porcelain", "--ignore-submodules=untracked").strip()  # a builder that committed everything leaves nothing to commit
    stop = commit(ctx, c, lp, msg(ctx, f"{c['id']}: {c['title']}")) if dirty_now else None
    if stop:
        return stop
    if rw:  # delivered now that its build is committed: the next loop reads it built, and land asks again
        records.append(ctx, "decision", {"id": rw["id"], "reworked": records.today().isoformat()})
        return Result("advance", f"rework: {land.rework_note(rw)}")
    note = f" (builder ended MET: {met})" if met is not None and not said_done(answer) else ""
    owed = owed_evidence(answer)
    note += f" (owed outside the lane: {owed})" if owed else ""
    note += " (the builder committed its own work)" if committed else ""
    return Result("advance", f"built with {providers.engine(ctx, 'builder', card=c)}{unhooked}{note}{retry}{providers.backgrounded(c['id'])}")
