# id: ade.survey
# what: read an existing repo's quirks at first init (trunk, mirror refspecs, CI and deploy triggers, deps, typecheck, all-prose) and pick safe ade.toml values
# cmd: -
# reads: git config and refs, template.toml, .github/workflows/*.yml, .gitlab-ci.yml, .circleci/config.yml, bitbucket-pipelines.yml, azure-pipelines.yml, package.json, yarn.lock, bun.lock, bun.lockb, .yarnrc.yml, .gitignore'd dependency folders
# writes: -
import json
import re
import shutil
import tomllib
from pathlib import Path

from ade import host, push
from ade.config import matches
from ade.gitx import git

# A step that ships something when it runs. A push that starts one is a deploy, so landings must not make it.
DEPLOY = re.compile(r"wrangler\s+(pages\s+)?(deploy|publish)|vercel\s+(deploy|--prod)|netlify\s+deploy|firebase\s+deploy"
                    r"|fly\s+deploy|gh-pages|aws\s+s3\s+sync|kubectl\s+apply|terraform\s+apply|heroku|npm\s+run\s+deploy",
                    re.I)
CODE_EXT = {".py", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".go", ".rs", ".rb", ".java",
            ".c", ".cc", ".cpp", ".h", ".cs", ".php", ".sh", ".vue", ".svelte", ".astro"}  # files a reviewer reads as code
LOCKS = [("package-lock.json", "npm ci"), ("pnpm-lock.yaml", "pnpm install --frozen-lockfile"),
         ("yarn.lock", "yarn install --frozen-lockfile"),
         ("bun.lock", "bun install --frozen-lockfile"), ("bun.lockb", "bun install --frozen-lockfile")]
# Test scripts that wait for the next edit when they are done (Create React App's and Angular's own, or a watch flag), so a card's tests
# would only end at [tests] timeout, and the flags that make each run once.
WATCH = [(r"\b(react-scripts|craco|react-app-rewired)\s+test\b|\bjest\b.*\s--watch(All)?\b(?!=)", "--watch=false --watchAll=false"),
         (r"\bng\s+test\b", "--watch=false"), (r"\bvitest\b.*\s(watch|dev|-w|--watch)\b(?!=)", "--run"),
         (r"\bmocha\b.*\s(-w|--watch)\b(?!=)|\bnode\s(?=.*--test\b).*--watch\b", "--no-watch")]


def _once(script):
    """The flags that make a package.json test script run once: they reach its last command, so only that one counts."""
    last = re.split(r"&&|\|\||[;|]", script)[-1]
    return "" if re.search(r"watch(All)?=false|--no-watch", last) else next((flags for pat, flags in WATCH if re.search(pat, last)), "")


def _venvs(at):
    """The virtual environments in a folder: .venv, venv, or whatever holds a pyvenv.cfg (env and ENV are in GitHub's own .gitignore)."""
    return dict.fromkeys((".venv", "venv", *sorted(p.parent.name for p in at.glob("*/pyvenv.cfg"))))


def _venv_python(root, venv):
    """The venv's interpreter path: Scripts/python.exe for a Windows venv, else bin/python."""
    if not (root / venv / "bin").is_dir() and (root / venv / "Scripts").is_dir():
        return f"{venv}/Scripts/python.exe"
    return f"{venv}/bin/python"


def _uv_run(pyproject):
    """`uv run`, plus the flag that brings pytest in where a plain one leaves it out: a group that isn't on by default (requests keeps it in
    `test`), or an extra. "" when pyproject.toml never names pytest."""
    try:
        d = tomllib.loads(pyproject)
    except tomllib.TOMLDecodeError:
        return ""
    key, project, uv = lambda k: re.sub(r"[-_.]+", "-", k).lower(), d.get("project", {}), d.get("tool", {}).get("uv", {})
    groups = {key(k): v for k, v in d.get("dependency-groups", {}).items()}

    def has(reqs, seen=()):  # pytest or a plugin of it, by way of an include-group too
        return any(re.match(r"pytest(?![a-z0-9])", r, re.I) if isinstance(r, str) else
                   (g := key(r.get("include-group", ""))) not in seen and has(groups.get(g, []), (*seen, g)) for r in reqs)
    on = uv.get("default-groups", ["dev"])
    if any(map(has, (project.get("dependencies", []), uv.get("dev-dependencies", []), *(groups.get(key(g), []) for g in (groups if on == "all" else on))))):
        return "uv run"
    flags = [f"--{kind} {k}" for kind, t in (("group", d.get("dependency-groups", {})), ("extra", project.get("optional-dependencies", {})))
             for k, v in t.items() if re.fullmatch(r"[\w.-]+", k) and has(v)]
    return min((f"uv run {f}" for f in flags), key=lambda f: ("test" not in f, "dev" not in f), default="")


def _push_branches(text):
    """Branches a workflow's `on: push` fires for: a list, ["*"] when push has no branch filter, or [] for none."""
    m = re.search(r"(?m)^on:[ \t]*(.*)$", text)
    if not m:
        return []
    if m.group(1).strip():  # on: push  /  on: [push, pull_request]
        return ["*"] if re.search(r"\bpush\b", m.group(1)) else []
    block = text[m.end():]
    end = re.search(r"(?m)^\S", block)
    block = block[:end.start()] if end else block
    push = re.search(r"(?m)^([ \t]+)push:(.*)$", block)
    if not push:
        return []
    body = block[push.end():]
    nxt = re.search(rf"(?m)^{push.group(1)}\S", body)  # the next key at push's own indent ends its block
    body = push.group(2) + "\n" + (body[:nxt.start()] if nxt else body)
    inline = re.search(r"branches:\s*\[([^\]]*)\]", body)
    if inline:
        return [b.strip().strip("'\"") for b in inline.group(1).split(",") if b.strip()]
    listed = re.search(r"(?m)^[ \t]+branches:\s*\n((?:[ \t]+-.*\n?)+)", body)
    if listed:
        return [x.strip()[1:].strip().strip("'\"") for x in listed.group(1).splitlines() if x.strip()]
    return [] if "tags:" in body else ["*"]


def _fires(branches, name):
    return any(b == name or b in ("*", "**") or (b.endswith("*") and name.startswith(b.rstrip("*"))) for b in branches)


def survey(root, remote="origin"):
    """(findings to print, {ade.toml key: value} chosen). Every choice is the safe one, and each says why."""
    say, pick = [], {}
    here = git(root, "symbolic-ref", "-q", "--short", "HEAD", check=False).stdout.strip()
    head = git(root, "symbolic-ref", "-q", "--short", f"refs/remotes/{remote}/HEAD", check=False).stdout.strip()
    if here:
        pick["main"] = here
        say.append(f"trunk: {here} (the branch init ran on)")
    if head and here and head != f"{remote}/{here}":
        say.append(f"note: {remote}'s default branch is {head.split('/', 1)[1]}, not {here}; set [git] main if that is the trunk")
    elif here and here not in ("main", "master"):
        for alt in ("main", "master"):
            if git(root, "rev-parse", "-q", "--verify", f"refs/heads/{alt}", check=False).stdout.strip():
                say.append(f"note: a local branch {alt} also exists; trunk is {here} because init ran there; "
                           f'set [git] main = "{alt}" if {alt} is the trunk')
                break
    remotes = git(root, "remote", check=False).stdout.split()
    if remotes and remote not in remotes:
        say.append(f"note: no remote {remote}, so landings push nothing; set [git] remote to one of: {', '.join(remotes)}")
    # A mirror kept by remote.<name>.push refspecs: ade names its refspecs, which makes git skip these, so they
    # are copied into ade.toml where every clone sees them. Never with `+` (no force), never a delete.
    mirrors = []
    for spec in git(root, "config", "--get-all", f"remote.{remote}.push", check=False).stdout.split():
        src, _, dst = (x.removeprefix("refs/heads/") for x in spec.lstrip("+").partition(":"))
        if src and dst and src != dst:
            mirrors.append(f"{src}:{dst}")
    if mirrors:
        pick["mirror"] = mirrors
        how = ("GitHub moves it after each push (.github/workflows/ade-mirror.yml), so no machine pushes it"
               if push.on_github(root, remote) else "ade push sends it, fast-forward only")
        say.append(f"mirror: {', '.join(mirrors)} from remote.{remote}.push; {how}")
    if _commit_format(root):
        pick["commit_prefix"] = "chore(ade): "
        say.append("commit format: a commit-msg hook or commitlint config is here, so ade's commits start with 'chore(ade): ' "
                   "([git] commit_prefix; change it if your format differs)")
    pushed = {here} | {m.split(":")[1] for m in mirrors}
    wf, ci = root / ".github" / "workflows", []
    for f in sorted(wf.glob("*.y*ml")) if wf.is_dir() else []:
        text = re.sub(r"(?m)(^|\s)#.*$", "", host.read(f, errors="replace"))  # a comment never deploys
        hit = [b for b in sorted(pushed) if _fires(_push_branches(text), b)]
        ci += [f.name] if here in hit else []
        if hit and DEPLOY.search(text):
            pick["push"] = "manual"
            say.append(f"deploy: pushing {', '.join(hit)} runs {f.name}, which deploys ({DEPLOY.search(text).group(0)}); "
                       "landings will not push, so run `ade push` when you mean to ship (or move deploys off push)")
    for name in (".gitlab-ci.yml", ".circleci/config.yml", "bitbucket-pipelines.yml", "azure-pipelines.yml"):
        f = root / name  # another host's pipeline: it runs on any push, so a deploy there is a deploy
        text = re.sub(r"(?m)(^|\s)#.*$", "", host.read(f, errors="replace")) if f.is_file() else ""
        if DEPLOY.search(text):
            pick["push"] = "manual"
            say.append(f"deploy: pushing runs {name}, which deploys ({DEPLOY.search(text).group(0)}); "
                       "landings will not push, so run `ade push` when you mean to ship (or move deploys off push)")
    if here and wf.is_dir() and not ci:
        say.append(f"note: no workflow in .github/workflows runs on a push to {here}, so CI will not see landings"
                   + ("; a mirrored push starts no workflow on GitHub, so add it to CI's push branches" if mirrors else ""))
    prose = tomllib.loads(host.read(Path(__file__).with_name("template.toml")))["rigour"]["no_review"]
    tracked = [n for n in git(root, "ls-files", check=False).stdout.splitlines() if n]
    if "graph.json" in tracked and '"generated_by": "ade graph"' not in host.read(root / "graph.json", errors="replace"):
        pick["out"] = "ade-graph.json"  # the project's own graph.json is not ours to write over or delete
        say.append("graph: graph.json is the project's own, so the graph goes to ade-graph.json")
    vend = [g for g in ("vendor/*", "*/vendor/*", "third_party/*", "*/third_party/*", "dist/*", "*/dist/*", "*.min.js", "*.min.css")
            if any(matches(n, [g]) and Path(n).suffix.lower() in CODE_EXT for n in tracked)]
    if vend:  # vendored and built code is not ours to map: every graph build would parse it
        pick["exclude"] = vend
        say.append(f"graph: tracked code sits under {', '.join(vend)}, so [graph] exclude leaves it out of the graph")
    if tracked and all(matches(n, prose) for n in tracked):  # prose is the product here: no code stands behind a card
        pick["no_review"] = []
        say.append("rigour: every tracked file is prose, so reviews stay on (no_review = [])")
    elif any(n.startswith("docs/") and Path(n).suffix.lower() in CODE_EXT for n in tracked):
        pick["no_review"] = ["*.md"]  # docs/* would wave through code that lives under docs/
        say.append('rigour: docs/ holds code, so only *.md skips review (no_review = ["*.md"]); code under docs/ is reviewed and tested')
    pkg = root / "package.json"
    scripts = {}
    pm = ""
    has_deps = True  # an unreadable package.json is assumed to have some
    if pkg.is_file():
        scripts = _scripts(pkg)
        data = _pkg(pkg)
        if data is not None:
            pm = str(data.get("packageManager", ""))
            has_deps = any(data.get(k) for k in ("dependencies", "devDependencies"))
    share = [d for d in ("node_modules", *_venvs(root), "vendor") if (d != "node_modules" or pkg.is_file()) and _ignored(root, d)]
    for f in git(root, "ls-files", "--", "*/package.json", check=False).stdout.splitlines():
        nm = f[:-len("package.json")] + "node_modules"  # a workspace package's own links (pnpm, npm, yarn)
        if "node_modules/" not in f and nm not in share and _ignored(root, nm):
            share.append(nm)
    for sub in sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        for v in _venvs(root / sub):  # a subproject's own virtualenv (backend/.venv)
            if f"{sub}/{v}" not in share and _ignored(root, f"{sub}/{v}"):
                share.append(f"{sub}/{v}")
    if (pkg.is_file() and has_deps and "node_modules" not in share and not (root / "node_modules").exists()
            and git(root, "check-ignore", "-q", "node_modules/", check=False).returncode == 0):
        share.insert(0, "node_modules")  # not installed yet: lanes link it once it exists
    if (root / ".husky").is_dir() and not git(root, "ls-files", "--", ".husky/_", check=False).stdout.strip():
        share.append(".husky/_")  # husky's untracked runner: without it a lane's commits fail (husky 8) or skip every hook (husky 9)
    if share:
        pick["share"] = share
        say.append(f"deps: lanes link {', '.join(share)} from this checkout")
    envs = [e for e in (".env", ".env.local")
            if (root / e).is_file() and git(root, "check-ignore", "-q", e, check=False).returncode == 0]
    if envs:
        say.append(f"env: lanes do not get {', '.join(envs)}; if tests need it, add it to [lanes] share")
    runner = re.match(r"(pnpm|yarn|bun)@", pm)
    runner = runner.group(1) if runner else next(
        (c.split()[0] for f, c in LOCKS if (root / f).is_file() and not c.startswith("npm")), "npm")
    if pkg.is_file() and has_deps and not (root / "node_modules").exists():
        cmd = next((c for f, c in LOCKS if (root / f).is_file()), None)
        if cmd is None:  # no lockfile yet: packageManager names the tool
            cmd = {"pnpm": "pnpm install", "yarn": "yarn install", "bun": "bun install"}.get(runner, "npm install")
        elif cmd.startswith("yarn") and (  # berry (Yarn 2+) rejects --frozen-lockfile; local files only
                (root / ".yarnrc.yml").is_file() or re.match(r"yarn@(?![01]\.)\d", pm)
                or re.search(r"^__metadata:", host.read(root / "yarn.lock", errors="replace"), re.M)):
            cmd = "yarn install --immutable"
        say.append(f"note: package.json but no node_modules; install once here ({cmd}), lanes link it")
    if "typecheck" in scripts:
        pick["always"] = [f"{runner} run typecheck"]
        say.append(f"tests: `{runner} run typecheck` runs before every code change's tests")
    if pkg.is_file() and "test" in scripts and "no test specified" not in str(scripts["test"]):
        # bare `bun test` is Bun's own runner, so a script named test runs through `bun run`
        pick["command"] = ("bun test" if runner == "bun" and str(scripts["test"]).strip() == "bun test"
                           else f"{runner} run test" if runner == "bun" else f"{runner} test")
        once = _once(str(scripts["test"]))
        files = runner != "bun" and re.match(r"\s*(jest|vitest|mocha|node\s+--test)\b", str(scripts["test"]))
        if once or files:
            pick["command"] += (" --" if runner == "npm" else "") + (f" {once}" if once else "") + (" {tests}" if files else "")
        say.append(f"tests: `{pick['command']}` " + ("(the test script is a runner that takes files, so a card runs only its selection)" if files
                                                     else "(edit [tests] command to run the graph's selection per file)"))
        if once:
            say.append(f"tests: by itself the test script waits for the next edit and never ends; {once} makes it run once")
    npm_test = "command" in pick
    # Read once: the file list, pyproject.toml, the Makefile's test target and whether the venv has pytest.
    names = git(root, "ls-files", "-co", "--exclude-standard", check=False).stdout.split("\n")
    pp = root / "pyproject.toml"
    pyproject = host.read(pp, errors="replace") if pp.is_file() else None
    mk = root / "Makefile"
    make_test = mk.is_file() and bool(re.search(r"^test\s*:", host.read(mk, errors="replace"), re.M))
    venv = next((d for d in _venvs(root) if _ignored(root, d)), None)
    venv_pytest = bool(venv and ((root / venv / "bin" / "pytest").is_file() or (root / venv / "Scripts" / "pytest.exe").is_file()))
    py_tests = _py_tests(names)
    marker = (root / "pytest.ini").is_file() or (root / "conftest.py").is_file() or (
        pyproject is not None and "[tool.pytest.ini_options]" in pyproject)
    uv = pyproject is not None and shutil.which("uv") and (
        (root / "uv.lock").is_file() or re.search(r"^\[(dependency-groups|tool\.uv)\]", pyproject, re.M))
    uv_run = _uv_run(pyproject) if uv else ""
    pipfile = root / "Pipfile"
    keeps = {"poetry": (root / "poetry.lock").is_file() or re.search(r"^\[tool\.poetry[\].]", pyproject or "", re.M), "pipenv": pipfile.is_file()}
    keeper = next((k for k, here in keeps.items() if here and shutil.which(k)), "")
    manage = root / "manage.py"
    django = manage.is_file() and "django" in host.read(manage, errors="replace").lower()
    if django and not npm_test and not marker:
        if venv or keeper or uv:
            pick["command"] = f"{_venv_python(root, venv) if venv else (keeper or 'uv') + ' run python'} manage.py test"
            say.append(f"tests: Django project; `{pick['command']}` (no {{tests}}: Django rejects file-path labels, so it runs the whole suite)")
        else:
            say.append("note: Django project with no .venv; set [tests] command to `python manage.py test` (it takes no {tests})")
    elif not npm_test and (root / "tox.ini").is_file() and not venv_pytest and (
            tox := next((f"{venv}/{r}" for r in ("bin/tox", "Scripts/tox.exe") if venv and (root / venv / r).is_file()),
                        "tox" if shutil.which("tox") else None)):
        posargs = "{posargs}" in host.read(root / "tox.ini", errors="replace")
        pick["command"] = f"{tox} -q -- {{tests}}" if posargs else f"{tox} -q"
        say.append(f"tests: tox.ini and tox found; `{pick['command']}`" + ("" if posargs else " (tox.ini passes no {posargs}: whole suite)"))
    elif not npm_test and not venv_pytest and keeper:
        pyt = marker or re.search(r"\bpytest\b", (pyproject or "") + (host.read(pipfile, errors="replace") if pipfile.is_file() else ""))
        pick["command"] = f"{keeper} run pytest {{tests}}" if pyt else f"{keeper} run python -m unittest {{tests}}"
        say.append(f"tests: {keeper.capitalize()} project, {'pytest' if pyt else 'no pytest, so unittest'}; `{pick['command']}` (the kit Python does not see the project packages)")
    elif (venv or marker or uv_run) and not npm_test:
        if venv_pytest:
            pick["command"] = f"{_venv_python(root, venv)} -m pytest {{tests}}"
            say.append(f"tests: `{pick['command']}` (the kit Python does not see the project packages)")
        elif uv:
            pick["command"] = f"{uv_run or 'uv run'} pytest {{tests}}"
            say.append(f"tests: uv-managed project; `{pick['command']}` (the kit Python does not see the project packages)")
        elif marker and shutil.which("pytest"):
            pick["command"] = "pytest {tests}"
            say.append("tests: pytest configured and on PATH; `pytest {tests}` (it reads the project's own pytest settings, such as pythonpath)")
        elif venv:
            pick["command"] = f"{_venv_python(root, venv)} -m unittest {{tests}}"
            say.append(f"tests: `{pick['command']}` (the {venv} has no pytest, so unittest; the kit Python does not see the project packages)")
        else:
            say.append("tests: the kit Python will not see the project packages or pytest; "
                       "set [tests] command (for example `.venv/bin/python -m pytest {tests}`)")
    elif not npm_test and _bare_tests(root, names):
        if shutil.which("pytest"):
            pick["command"] = "pytest {tests}"
            say.append("tests: pytest-style test functions and no unittest; `pytest {tests}` (the kit default unittest would find none)")
        else:
            say.append("tests: pytest-style test functions and no unittest; set [tests] command (for example `pytest {tests}`)")
    if "command" not in pick and not pkg.is_file() and not any("[tests] command" in m for m in say) and py_tests and any(
            (root / f).is_file() for f in ("requirements.txt", "Pipfile", "setup.py", "pyproject.toml")):
        say.append("note: Python tests run on ADE's own interpreter, which does not see the project's packages; set [tests] command if they need them")
    if pkg.is_file() and "command" not in pick:
        say.append("note: no npm test script; set [tests] command (for example `npx tsx {test}`)")
    if not pkg.is_file() and "command" not in pick and not py_tests:
        other = next((c for f, c in (("go.mod", "go test ./..."), ("Cargo.toml", "cargo test")) if (root / f).is_file()), "")
        if not other:
            has = lambda *n: any((root / x).is_file() for x in n)
            gr = has("build.gradle", "build.gradle.kts")
            other = ("./gradlew test" if gr and has("gradlew") else "gradle test" if gr else
                     "./mvnw test" if has("mvnw") and has("pom.xml") else "mvn test" if has("pom.xml") else "")
            if not other and has("Rakefile") and re.search(
                    r"Rake::TestTask|^\s*task\s*\(?\s*(:test\b|test:)", host.read(root / "Rakefile", errors="replace"), re.M):
                other = "bundle exec rake test" if has("Gemfile.lock") and shutil.which("bundle") else "rake test"
        if make_test:
            other = "make test"
        if not other and len(list(root.glob("*.sln")) or list(root.glob("*.csproj"))) == 1:
            other = "dotnet test"  # exactly one solution, else exactly one project, at the root
        if other:
            pick["command"] = other
            say.append(f"tests: `{other}` (the kit default unittest would find none here)")
        else:
            say.append("no test command found; set [tests] command")
    web = _npm_subsuite(root, names) if not pkg.is_file() and py_tests and (
        pick.get("command", "") == "" or "unittest" in pick["command"] or "pytest" in pick["command"]) else ""
    if web and make_test:
        pick["command"] = "make test"
        say[:] = [m for m in say if not m.startswith("tests:")]  # one tests line: drop the superseded choice
        say.append(f"tests: Python tests plus {web}/'s npm suite, and the Makefile's test target runs both; "
                   "`make test` (whole suite: narrow it per half if you like)")
        return say, pick
    say.extend(_subsuites(root, names, pick.get("command", "")))
    return say, pick


def _pkg(pj):
    """A package.json's top-level object (a leading BOM is accepted), or None when unreadable, not JSON or not an object."""
    try:
        data = json.loads(host.read(pj).lstrip(chr(0xFEFF)))
    except (ValueError, OSError):
        return None
    return data if isinstance(data, dict) else None


def _scripts(pj):
    """A package.json's scripts dict, or {} when there is none."""
    scripts = (_pkg(pj) or {}).get("scripts")
    return scripts if isinstance(scripts, dict) else {}


def _npm_subsuite(root, names):
    """First subfolder whose package.json has a test script, else empty."""
    for d in sorted({n.split("/")[0] for n in names if "/" in n}):
        pj = root / d / "package.json"
        if pj.is_file():
            if "test" in _scripts(pj):
                return d
    return ""


def _commit_format(root):
    """True when the repo enforces a commit message format: a commit-msg hook (core.hooksPath, .husky/, .git/hooks) or a commitlint config."""
    hp = git(root, "config", "--get", "core.hooksPath", check=False).stdout.strip()
    gp = git(root, "rev-parse", "--git-path", "hooks", check=False).stdout.strip()
    dirs = [root / ".husky", root / (hp or gp or ".git/hooks")]
    return (any((d / "commit-msg").is_file() for d in dirs)
            or any(root.glob("commitlint.config.*")) or any(root.glob(".commitlintrc*")))


def _subsuites(root, names, command):
    """One note per subfolder suite the chosen [tests] command (empty: the unittest default) will not reach."""
    out = []
    for d in sorted({n.split("/")[0] for n in names if "/" in n}):
        pj = root / d / "package.json"
        if pj.is_file():
            if "test" in _scripts(pj):
                once = _once(str(_scripts(pj)["test"]))
                out.append(f"tests: {d}/ has its own suite the [tests] command will not run; "
                           f"`npm --prefix {d} test{once and ' -- ' + once}` ([tests] always can carry it)")
        if (command == "" or "unittest" in command or "pytest" in command) and any(
                n.startswith(f"{d}/tests/") and n.endswith(".py") for n in names):
            if (command == "" or "unittest" in command) and {f"{d}/__init__.py", f"{d}/tests/__init__.py"} <= set(names):
                continue  # unittest discovery from the root reaches a package's own tests/
            out.append(f"tests: {d}/ has its own tests/ the [tests] command will not run; "
                       f"`python -m unittest discover -s {d} -t {d}` ([tests] always can carry it)")
    return out


def _py_tests(names):
    """True when the repo holds any Python test file."""
    return any(re.search(r"(^|/)(test_[^/]*|[^/]*_test)\.py$", n) for n in names)


def _bare_tests(root, names):
    """True when test files hold module-level `def test_` and none imports unittest."""
    texts = [host.read(root / n, errors="replace") for n in names
             if re.search(r"(^|/)(test_[^/]*|[^/]*_test)\.py$", n) and (root / n).is_file()]
    return bool(texts) and not any(re.search(r"^\s*(import|from)\s+unittest", t, re.M) for t in texts) \
        and any(re.search(r"^def test_", t, re.M) for t in texts)


def _ignored(root, d):
    return (root / d).is_dir() and git(root, "check-ignore", "--", d, f"{d}/x", check=False).returncode == 0  # d/x: a .venv/.gitignore of `*` hides only its contents; no -q, which takes one path


def apply(toml, pick):
    """The template's text with the chosen values in place of its defaults, so the comments stay."""
    lines = {"main": ('main = "main"', lambda v: f'main = "{v}"'),
             "push": ('push = "land"', lambda v: f'push = "{v}"'),
             "mirror": ("mirror = []", lambda v: f"mirror = {json.dumps(v)}"),
             "command": ('command = "{python} -m unittest {tests}"', lambda v: f"command = {json.dumps(v)}"),
             "commit_prefix": ('commit_prefix = ""', lambda v: f"commit_prefix = {json.dumps(v)}"),
             "always": ("always = []", lambda v: f"always = {json.dumps(v)}"),
             "no_review": ('no_review = ["*.md", "docs/*"]', lambda v: f"no_review = {json.dumps(v)}"),
             "share": ("share = []", lambda v: f"share = {json.dumps(v)}"),
             "exclude": ("exclude = []", lambda v: f"exclude = {json.dumps(v)}"),
             "out": ('out = "graph.json"', lambda v: f'out = "{v}"')}
    for key, value in pick.items():
        old, new = lines[key]
        if old not in toml:
            raise ValueError(f"the template has no line for {key} ({old!r}), so the chosen value would be dropped")
        toml = toml.replace(old, new(value), 1)
        if key == "command" and "unittest" not in value:  # the agents' allow rule follows the chosen test command
            rule = value.split("{tests}")[0].replace("{python}", "python3").strip()
            unit = '"Bash(python3 -m unittest*)"'  # false drops the template's rule; ade.toml layers over it
            toml = toml.replace(unit, f"{unit} = false\n{json.dumps(f'Bash({rule}*)')}", 1)
    return toml
