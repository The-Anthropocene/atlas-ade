# id: ade.providers
# what: provider adapters (claude, codex, opencode, pi from config argv; fake built in) behind one call
# cmd: -
# reads: [providers.<name>] cmd (which engines are on PATH, named in the missing-engine stop), ade.toml [report] seats (a 'config:' line per call), [roles.<role>] system_prompt (a repo-relative file) and subagents, [providers] (default_effort, auto_compact_token_limit and context_window for codex), [roles] (a card's [roles.<role>.profiles.<name>] over its role, picked by the card or [profiles] select), [permissions] allow/deny (deny with the Read and Grep rules of [guards] secrets) and [guards] secrets (claude and codex lanes, and the pass_env check), each provider's scrub_env (an engine with none takes the claude list plus lib/agent MARKERS), pass_env and secrets files (into its own call's environment only), Claude Code's user, project and local settings files (`ade config --seats`)
# writes: lane working tree (via the provider), .ade/records.jsonl (usage rows), .ade/lanes/<card>.log, .settings.json and .<role>.prompt.md (Pi reads its prompt as @file)
import fnmatch
import functools
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path

from ade import config, decisions, guard, host, install, parts, records, telemetry
from ade.refuse import refuse

STAGE = {"builder": "build", "reviewer": "review"}


BIG_PROMPT = 30_000 if os.name == "nt" else 100_000  # bytes: under the 32 KB Windows command line, else well under ARG_MAX


def engine(ctx, role, name=None, card=None):
    # ADE_PROVIDER forces every role, so a rehearsal can never spend usage by accident. `name` is a caller's
    # choice of provider for this call (the opposite-engine review); else the role's, as the card's profile sets it.
    return os.environ.get("ADE_PROVIDER") or name or role_cfg(ctx, role, card)["provider"]


def profiles(ctx):
    """Every profile name a role defines ([roles.<role>.profiles.<name>]), sorted; ADE ships none."""
    return sorted({n for r in ctx.cfg["roles"].values() for n in r.get("profiles", {})})


def profile(ctx, card):
    """The profile in force for a card: its own (`ade card add --profile`), else the first [profiles] select glob
    (in the order written) that matches one of its paths; None when neither names one."""
    if card.get("profile"):
        return card["profile"]
    sel = ctx.cfg.get("profiles", {}).get("select", {})
    return next((n for g, n in sel.items() if any(fnmatch.fnmatchcase(p, g) for p in card.get("paths", []))), None)


def role_cfg(ctx, role, card=None):
    """[roles.<role>] with the card's profile merged over it: voice (a file path) and provider replace, models and
    effort merge per engine. A role that does not define the profile is itself. env and test policy are not profile keys."""
    r = ctx.cfg["roles"][role]
    over = r.get("profiles", {}).get(profile(ctx, card), {}) if card else {}
    out = {**r, **({"provider": over["provider"]} if "provider" in over else {}), **{k: {**r.get(k, {}), **over[k]} if k != "voice" else over[k]
                   for k in ("voice", "models", "effort", "args") if k in over}}
    if "system_prompt" in over and "system_prompt" not in r:  # the role's own key wins over its profile's
        out["system_prompt"] = over["system_prompt"]
    return out


def system_prompt_file(ctx, role, card=None):
    """The role's system_prompt as a readable repo-relative file, or None; a missing or unreadable file refuses."""
    rel = role_cfg(ctx, role, card).get("system_prompt")
    if not rel:
        return None
    p = ctx.root / rel
    try:
        p.read_bytes()
    except OSError as e:
        refuse("provider.setup", f"[roles.{role}] system_prompt {rel!r} cannot be read: {e.strerror}",
               f"create {rel} (repo-relative), or remove system_prompt from [roles.{role}] in ade.toml")
    return p


def log_path(ctx, card_id, role=None, name=None):
    """.ade/lanes/<card>.log; given a role, a header line for the call that is about to write to it."""
    p = ctx.state / "lanes" / f"{card_id}.log"
    p.parent.mkdir(parents=True, exist_ok=True)
    if role:
        with host.opentext(p, "a") as f:
            f.write(f"--- {role} via {engine(ctx, role, name)} ---\n")
    return p


def ade_bin():
    """{"ADE_BIN": path} of this kit's ade when it has one (PATH's when it is this kit, else bin/ade on POSIX, else the launcher when it is one path), else {}."""
    found = shutil.which("ade")
    kit = Path(install.__file__).resolve().parent.parent / "bin" / "ade"
    path = found if found and install._this_kit(found) else str(kit) if os.name != "nt" and os.access(kit, os.X_OK) else ""
    if not path:  # pip, venv or bundle installs: the running ade's launcher, when it is one quoted path
        lau = install.launcher()
        path = lau[1:-1] if lau.count('"') == 2 and lau[0] == lau[-1] == '"' else ""
    return {"ADE_BIN": path} if path else {}


def _env(spec, name=None):
    # A provider started from inside another session (ade run from Claude Code) would inherit that session's
    # variables and act as it, not as the user's own login; [providers.<name>] scrub_env names what is dropped.
    # pass_env names what a project keeps though scrub_env would drop it (check_pass_env refused any secret's name at load).
    env = {k: v for k, v in os.environ.items() if not _scrubbed(spec, k, name)}
    return {**env, **{k: _secret(k, f) for k, f in spec.get("secrets", {}).items()}}


# Never passable: a key belongs in secrets (a file, this call only), and CLAUDE_CODE_REMOTE / CLAUDE_CODE_ENTRYPOINT
# would swap a lane onto the host's plan login. [guards] secrets globs are added to these at load.
KEY_GLOBS = ("*_KEY", "*_TOKEN", "*_SECRET", "*_PAT", "*PASSWORD")
PASS_NEVER = ("ANTHROPIC_API_KEY", *KEY_GLOBS, "CLAUDE_CODE_REMOTE", "CLAUDE_CODE_ENTRYPOINT")


# The one key an engine's lane keeps from the host (unless [providers.<engine>] secrets names it); every other
# *_KEY, *_TOKEN, *_SECRET, *_PAT and *PASSWORD host variable is dropped for every engine.
AUTH_ENV = {"claude": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"), "codex": ("OPENAI_API_KEY", "CODEX_API_KEY"), "opencode": ("OPENROUTER_API_KEY",), "grok": ("XAI_API_KEY", "GROK_CODE_XAI_API_KEY"), "agy": ("GEMINI_API_KEY",), "pi": ("OPENROUTER_API_KEY",)}


# An engine's plan login kept from the host (claude setup-token); not an API key, so not in AUTH_ENV's billing warnings.
LOGIN_ENV = {"claude": ("CLAUDE_CODE_OAUTH_TOKEN",)}


def _scrubbed(spec, k, name=None):
    """True when a call drops host variable k: a key, token or secret glob (bar the engine's own auth variable), or a scrub_env glob that pass_env does not keep."""
    if k in LOGIN_ENV.get(name, ()):
        return False
    if k not in AUTH_ENV.get(name, ()) and any(fnmatch.fnmatchcase(k.upper(), g) for g in KEY_GLOBS):
        return True
    if any(v == "env:" + k for v in spec.get("secrets", {}).values()):  # an env:NAME source never also passes under its own name
        return True
    return k not in spec.get("pass_env", []) and any(fnmatch.fnmatchcase(k, g) for g in spec.get("scrub_env", _shared_scrub()))


@functools.cache
def _shared_scrub():
    """The scrub list of an engine that names none: the template's claude scrub_env plus every other harness's session markers (lib/agent MARKERS)."""
    from ade.lib import agent
    return tomllib.loads(host.read(install.TEMPLATE))["providers"]["claude"]["scrub_env"] + [n for _, ns in agent.MARKERS for n in ns]


def _never(cfg, n):
    """The PASS_NEVER or [guards] secrets glob that name n matches (case-blind), or None: n names no secret."""
    never = PASS_NEVER + tuple(cfg.get("guards", {}).get("secrets", []))
    return next((g for g in never if fnmatch.fnmatchcase(str(n).lower(), g.lower())), None)


def check_pass_env(cfg):
    """Refuse a [providers.<engine>] pass_env name that matches PASS_NEVER or a [guards] secrets glob (case-blind)."""
    for eng, spec in cfg.get("providers", {}).items():
        for n in spec.get("pass_env", []):
            hit = _never(cfg, n)
            if hit:
                refuse("config.pass_env", f"[providers.{eng}] pass_env names {n}, which matches {hit!r}: a secret or the plan-login swap",
                       f"drop {n} from pass_env; give a key by file with [providers.{eng}] secrets (NAME = a key file path)")


def _secret(var, path):
    # [providers.<name>] secrets maps a variable to a key file outside the repo; the value reaches only this call's
    # environment, never ade's own, a log or a record. The file holds the key alone or one `name=key` line.
    if path.startswith("env:"):  # env:NAME reads host variable NAME; NAME itself is scrubbed from the lane (_scrubbed)
        v = os.environ.get(path[4:], "").strip()
        if not v:
            refuse("provider.secret", f"no host variable {path[4:]} for {var}", f"export {path[4:]} before ade runs, or point {var} at a key file")
        return v
    p = Path(path).expanduser()
    if not p.is_file():
        refuse("provider.secret", f"no key file at {p} for {var}", f"put the key in {p}, or drop {var} from secrets")
    cure = f"save the key in {p} as one line of UTF-8"
    try:
        lines = [x.strip() for x in p.read_bytes().decode("utf-8-sig").splitlines() if x.strip()]
    except UnicodeDecodeError:
        refuse("provider.secret", f"key file {p} for {var} is not UTF-8 text", cure)
    if len(lines) != 1:
        refuse("provider.secret", f"key file {p} for {var} holds {len(lines)} non-empty lines, not one", cure)
    line = lines[0]
    name, eq, rest = line.partition("=")
    # A bare key may end in base64 padding (`...==`), so only a name with a real value after it is a `name=key` line.
    return rest.strip() if eq and name.strip().isidentifier() and rest.strip() and not rest.startswith("=") else line


def fork_args(ctx, role, name=None, card=None):
    """(new, fork): the role's provider's argv pieces that start a session and fork one, each holding {session};
    None when it names no pair (codex, opencode), and the fake always has one so a rehearsal can fork."""
    name = engine(ctx, role, name, card)
    spec = {"new": ["--session-id", "{session}"], "fork": ["--resume", "{session}", "--fork-session"]} \
        if name == "fake" else ctx.cfg["providers"].get(name, {})
    return (spec["new"], spec["fork"]) if spec.get("new") and spec.get("fork") else None


def _on_path(ctx, name):
    """The other configured engines whose command is on PATH: what a stop can name as a way on (ADE never switches by itself)."""
    hooked = lambda n: all((ctx.root / dst).exists() for src, dst in install.ADAPTERS.items() if src.split("-")[0] == n)  # opencode and Pi run unhooked without their adapter file
    return [n for n, v in ctx.cfg["providers"].items() if n != name and v.get("cmd") and shutil.which(v["cmd"][0]) and hooked(n)]


def _switch(there, card_id):
    if sys.platform == "win32":  # cmd and PowerShell cannot run `VAR=x cmd`; this is PowerShell, and the variable lasts for that shell
        return f'$env:ADE_PROVIDER="{there[0]}"; ade loop {card_id} # the variable lasts for that shell'
    return f"ADE_PROVIDER={there[0]} ade loop {card_id}"


CAPACITY = re.compile("overloaded_error|529 overloaded|selected model is at capacity|usage limit reached"
                      r"|you(?:['’]ve| have) hit your (?:\S+ ){0,3}limit")  # claude's and codex's own words; the last is a plan's allowance: usage, session, weekly, Opus, monthly spend
CREDIT = "credit balance is too low"  # claude's synthetic answer (model '<synthetic>', 0 tokens) when the key is out of credit


def _git_dirs(cwd):
    """The absolute git dir and common dir of the checkout at cwd (in a worktree both sit outside it), or none outside git."""
    try:
        out = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"], cwd=cwd,
                             capture_output=True, text=True, encoding="utf-8", errors="replace", check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    return sorted({line.strip() for line in out.splitlines() if line.strip()})


def _deny_reads(ctx, cwd):
    """Codex -c pieces for a profile on :workspace that turns the network on and lets the lane write its git dirs (a
    worktree's sit outside cwd, so commits need them) and ADE's state folder (_state_writes, so `ade q run` and `ade decide`
    work). No filesystem deny globs: they hang, stall and warn per call on the host; ADE's hooks guard secret reads.
    :danger-full-access cannot be extended, so every lane_mode takes this profile."""
    rules = [f"{json.dumps(d)} = \"write\"" for d in [*_git_dirs(cwd), *_state_writes(ctx)]]
    if os.name == "nt":  # a per-user Python install is unreadable to codex's sandbox account, so python and ade would not run
        rules.append(f"{json.dumps(Path(sys.base_prefix).as_posix())} = \"read\"")
    return ["-c", 'default_permissions="ade"', "-c", 'permissions.ade.extends=":workspace"',
            "-c", "permissions.ade.network.enabled=true", "-c", "permissions.ade.filesystem={" + ", ".join(rules) + "}"]


def _state_writes(ctx):
    """What a sandboxed lane may write beyond its cwd, so `ade` verbs can write state: ctx.state (the main checkout's .ade:
    q.sqlite, records rows from decide/card). Lanes never write git refs: records.append skips the branch backup
    inside a lane. It does not overlap a [guards] secrets path, so denyRead still wins."""
    return [str(ctx.state)]


def _secret_ok_files(cwd, globs):
    """Absolute paths of files under cwd matching a relative secret_ok glob (by name, or by path under cwd). Claude's sandbox
    lets only an exact-path allowRead override a glob denyRead. A file created later is not listed, so it stays denied."""
    rel = [g.removeprefix(guard.TRACKED) for g in globs if not g.startswith(("/", "~/"))]
    only = {g.removeprefix(guard.TRACKED) for g in globs if g.startswith(guard.TRACKED)}  # tracked: globs: tracked files only
    found = []
    # In a git checkout only tracked and untracked-but-not-ignored files are candidates, so an ignored venv, build output
    # or cache is never walked; outside one, or if git fails, every file but .git's is.
    try:
        ls = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=cwd,
                            capture_output=True, text=True, encoding="utf-8", errors="replace", check=True).stdout
        paths = [os.path.join(cwd, n) for n in ls.split("\0") if n]
    except (OSError, subprocess.CalledProcessError):
        paths = []
        for root, dirs, files in os.walk(cwd):
            dirs[:] = [d for d in dirs if d != ".git"]
            paths += [os.path.join(root, n) for n in files]
    for path in paths:
        n = os.path.basename(path)
        r = os.path.relpath(path, cwd).replace(os.sep, "/")
        if os.path.isfile(path) and any((fnmatch.fnmatch(n, g) or fnmatch.fnmatch(r, g)) and (g not in only or r in guard.tracked(cwd))
                                        for g in rel):
            found.append(path)
    return sorted(found)


def _can_sandbox():
    """True where Claude Code's own sandbox works. On Linux it needs socat, bwrap and leave for bwrap to make namespaces. An Ubuntu
    desktop has bwrap alone, and Claude Code told to sandbox (failIfUnavailable) then refuses to start."""
    if not sys.platform.startswith("linux"):
        return sys.platform == "darwin"
    return bool(shutil.which("socat")) and os.system("bwrap --unshare-user --unshare-net --dev-bind / / true 2>/dev/null") == 0


def _lane_settings(ctx, card_id, cwd):
    """.ade/lanes/<card>.settings.json: the permission rules, and where Claude Code can sandbox (_can_sandbox)
    a read sandbox denying [guards] secrets. Given by --settings, the rules hold in a checkout that is not a trusted folder.
    With the sandbox part off, the person's own Claude Code settings decide; the file rules stay, so ADE's verbs work in theirs."""
    cfg = ctx.cfg
    settings = {"permissions": {"allow": list(cfg["permissions"].get("allow", {})), "deny": install._denied(ctx)},
                "autoMemoryEnabled": False}  # a lane's context is the repo, the records and the card, never the host's memory
    on = "sandbox" not in parts.off(cfg)
    if _can_sandbox():
        form = lambda gs: [g if g.startswith(("/", "~/")) else "/**/" + g for g in gs]
        settings["sandbox"] = {**({"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False} if on else {}),
                               "filesystem": {"denyRead": form(cfg["guards"]["secrets"]),
                                              "allowRead": form([g for g in cfg["guards"].get("secret_ok", []) if not g.startswith(guard.TRACKED)])
                                              + _secret_ok_files(cwd, cfg["guards"].get("secret_ok", [])),
                                              "allowWrite": _state_writes(ctx)}}
    elif on and sys.platform.startswith("linux") and shutil.which("bwrap"):  # bwrap without socat or namespaces: say it, not silence
        print("claude lane: no OS sandbox here (Claude Code's needs socat and bwrap namespaces); ADE's hooks alone guard [guards] secrets",
              file=sys.stderr)
    if not _wires_hooks(ctx, cwd):  # a repo never ade init-ed (ADE's own scratch clone) still gets the briefs and guards
        settings["hooks"] = install._fail_closed(install._add_hooks({}))["hooks"]
    p = ctx.state / "lanes" / f"{card_id}.settings.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    with host.opentext(p, "w") as f:
        f.write(json.dumps(settings, indent=2) + "\n")
    return p


def _wires_hooks(ctx, cwd):
    """True when the repo's own Claude settings (project or local, in the lane tree or the root) already run an ADE hook."""
    for base in {Path(cwd), Path(ctx.root)}:
        for rel in (".claude/settings.json", install.LOCAL):
            try:
                data = json.loads((base / rel).read_text())
            except (OSError, ValueError):
                continue
            if any(install._ours(h.get("command", "")) for v in (data.get("hooks") or {}).values() if isinstance(v, list)
                   for e in v if isinstance(e, dict) for h in e.get("hooks", [e]) if isinstance(h, dict)):
                return True
    return False


def _answered(out):
    """True when stdout holds a claude stream-json `result` event with is_error false (the model answered)."""
    for line in (out or "").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("type") == "result" and ev.get("is_error") is False:
            return True
    return False


def _last_error_event(out):
    """The message of the last `error` / `turn.failed` JSON event on stdout (codex's real cause), claude's `result` event with is_error true or Pi's failed turn, else ''."""
    msg = ""
    for line in (out or "").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("type") == "result" and ev.get("is_error") and isinstance(ev.get("result"), str) and ev["result"].strip():
            msg = ev["result"].strip().splitlines()[-1]  # claude's own cause, e.g. "Not logged in · Please run /login"
        elif isinstance(ev, dict) and ev.get("type") == "message_end" and (ev.get("message") or {}).get("stopReason") == "error":  # Pi: the HTTP status, then words or a JSON body
            msg = re.sub(r'\{.*?"message": ?"((?:[^"\\]|\\.)*)".*', r"\1", str(ev["message"].get("errorMessage") or "")).strip().split("\n")[0]
        elif isinstance(ev, dict) and ev.get("type") in ("error", "turn.failed"):
            err = ev.get("error")
            m = ev.get("message") or (err.get("message") if isinstance(err, dict) else None)
            if isinstance(m, str) and m.strip() and not re.search(r"deny[-_ ]read.*glob|glob.*deny[-_ ]read", m, re.I):  # codex warns per call about unbounded ** deny globs
                msg = m.strip().splitlines()[-1]
    return msg


def _is_429(line):
    """True when a line holds a JSON error (top level, or under error/data) whose status, statusCode or api_error_status (claude) is 429 or RESOURCE_EXHAUSTED."""
    i = line.find("{")
    try:
        obj = json.JSONDecoder().raw_decode(line[i:])[0] if i >= 0 else None
    except ValueError:
        return False
    if not isinstance(obj, dict):
        return False
    err = obj.get("error") if isinstance(obj.get("error"), dict) else {}
    for src in (obj, *(o for o in (err, obj.get("data"), err.get("data")) if isinstance(o, dict))):
        for k, v in src.items():  # keys compared lowercased: _call hands over lowercased lines, so statusCode arrives as statuscode
            if str(k).lower() in ("status", "statuscode", "api_error_status") and str(v).strip().lower() in ("429", "resource_exhausted"):
                return True
    return False


def _trim_error(line):
    """A failure line fit for records (they are pushed): a JSON error keeps name, status, message, retry-after; other text is cut and its secrets masked."""
    i = line.find("{")
    try:
        obj = json.JSONDecoder().raw_decode(line[i:])[0] if i >= 0 else None
    except ValueError:
        obj = None
    if not isinstance(obj, dict):
        line = re.sub(r"(?i)\b(set-cookie|cookie|authorization|user_id)\b(\W{0,4})[^\n]*", r"\1\2[hidden]", line)
        return line[:300]
    keep = {}
    err = obj.get("error") if isinstance(obj.get("error"), dict) else {}
    for src in (obj, *(o for o in (err, obj.get("data"), err.get("data")) if isinstance(o, dict))):
        for k in ("name", "status", "statusCode", "message"):
            if isinstance(src.get(k), (str, int)):
                keep[k] = src[k]
        for h in (src.get("responseHeaders"), src.get("headers")):
            if isinstance(h, dict):
                for k, v in h.items():
                    if str(k).lower() == "retry-after":
                        keep["retry-after"] = v
    return json.dumps(keep)[:300]


def _keep_stderr(ctx, card, err):
    """Whatever the engine wrote to stderr goes to the lane log after a marker, so `ade watch` shows its warnings."""
    if err and err.strip():
        with open(log_path(ctx, card["id"]), "a", encoding="utf-8") as f:
            f.write("\n--- stderr ---\n" + err.rstrip("\n") + "\n")


# How each engine takes a role's reasoning effort ([roles.*] effort = { claude = "high" }); unset passes no flag.
EFFORT_FLAG = {"claude": ["--effort", "{}"], "codex": ["-c", "model_reasoning_effort={}"], "opencode": ["--variant", "{}"], "grok": ["--reasoning-effort", "{}"], "agy": ["--effort", "{}"]}


def effort_level(ctx, role, name, card=None):
    level = role_cfg(ctx, role, card).get("effort", {}).get(name)
    if not level and name == "codex":  # codex would otherwise take the user's ~/.codex effort
        level = ctx.cfg.get("providers", {}).get("codex", {}).get("default_effort")
    return level if name in EFFORT_FLAG else None


def effort_args(ctx, role, name, card=None):
    """The argv pieces that set `role`'s reasoning effort on engine `name` (the card's profile over it); none when unset."""
    level = effort_level(ctx, role, name, card)
    return [a.format(level) for a in EFFORT_FLAG[name]] if level else []


@functools.cache
def _opencode2(exe):
    """True for OpenCode 2 and later: its `run` has no --variant flag, and the level goes on the model, as provider/model#level."""
    try:
        out = subprocess.run(host.which([exe, "--version"]), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return False  # a missing engine has its own stop
    return int((re.search(r"\d+", out) or ["1"])[0]) > 1  # "1.19.6", "opencode v2.6.7"


COMPACT_KEYS = (("auto_compact_token_limit", "model_auto_compact_token_limit"), ("context_window", "model_context_window"))


def compaction_args(ctx, name):
    """Codex's compaction limits when [providers.codex] sets them; none otherwise, so the lane inherits ~/.codex/config.toml."""
    pc = ctx.cfg.get("providers", {}).get("codex", {}) if name == "codex" else {}
    return [a for k, v in COMPACT_KEYS if pc.get(k) for a in ("-c", f"{v}={pc[k]}")]


def argv_for(ctx, role, name, prompt, cwd, card, extra=(), settings=None):
    """The engine argv of one call before host.which and the OS guard: [providers.<name>] cmd filled with prompt, model
    and the lane_mode's flags, then effort, compaction, the role's args, extra, and --settings <settings> when lane_settings is on."""
    spec, model = ctx.cfg["providers"][name], role_cfg(ctx, role, card)["models"][name]
    effort = effort_args(ctx, role, name, card)
    if name == "opencode" and effort and _opencode2(spec["cmd"][0]):
        model, effort = f"{model}#{effort[-1]}", []
    mode = ctx.cfg["permissions"]["lane_mode"]
    # A provider with a modes table gets the flag list for this lane_mode (an unlisted mode falls to "default"); without one, the mode string.
    if "modes" in spec:
        mode = spec["modes"].get(mode, spec["modes"].get("default", []))
    elif name == "grok" and mode in ("default", "acceptEdits", "dontAsk", "plan"):
        mode = "auto"  # live run (grok 1.0.92): these modes cancel headless edits (stopReason cancelled, rc 0); auto edits
    if "{deny_reads}" in mode:
        mode = [a for m in mode for a in (_deny_reads(ctx, cwd) if m == "{deny_reads}" else [m])]
    cmd = [a.replace("{model}", model) for a in spec["cmd"]]  # model and prompt_file first: the prompt text is filled last, so braces in it stay as written
    if any("{prompt_file}" in a for a in cmd):  # Pi reads the prompt as @file: a Windows .cmd launcher cuts argv at the first newline
        pf = ctx.state / "lanes" / f"{card['id']}.{role}.prompt.md"
        if prompt != "{prompt}":  # seats() lists with the placeholder and writes nothing
            pf.parent.mkdir(parents=True, exist_ok=True)
            host.write(pf, prompt)
        cmd = [a.replace("{prompt_file}", str(pf)) for a in cmd]
    argv = host.substitute([a.replace("{prompt}", prompt) for a in cmd], mode=mode)
    argv += effort + compaction_args(ctx, name) + role_cfg(ctx, role, card).get("args", {}).get(name, []) + list(extra)
    if name == "claude":  # added to Claude Code's own prompt, never replacing it; no subagents unless the seat opts in
        sp = system_prompt_file(ctx, role, card)
        argv += ["--append-system-prompt-file", str(sp)] if sp else []
        argv += [] if role_cfg(ctx, role, card).get("subagents") else ["--disallowedTools", "Agent"]
    if name == "codex":  # ADE's hooks as session flags, in a fixed order (install.codex_flags): one accept per machine
        argv += install.codex_flags()
    return argv + (["--settings", str(settings)] if spec.get("lane_settings") else [])


TTL = "CLAUDE_CODE_PROMPT_CACHE_TTL"
# Host variables that change what a claude lane does or costs; --seats marks them wherever they are passed or dropped.
BEHAVIOUR = (TTL, "MAX_THINKING_TOKENS", "ENABLE_PROMPT_CACHING_1H", "FORCE_PROMPT_CACHING_5M", "CLAUDE_EFFORT",
             "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL")
SYSTEM_PROMPT = ("--system-prompt", "--system-prompt-file", "--append-system-prompt", "--append-system-prompt-file")


def shown(ctx, env, n):
    """env's value for n, or only set/unset when n looks like a secret's name, so no report prints a key."""
    return ("set" if n in env else "unset") if _never(ctx.cfg, n) else env.get(n, "unset")


def system_prompt(argv):
    """sha8 of the system prompt argv passes (a *-file flag's file bytes, else the text itself), or 'none'."""
    for flag, val in zip(argv, argv[1:]):
        if flag in SYSTEM_PROMPT:
            p = Path(val).expanduser()
            return hashlib.sha256(p.read_bytes() if flag.endswith("-file") and p.is_file() else val.encode()).hexdigest()[:8]
    return "none"


def seat_line(ctx, role, name, card, argv, env, prompt=None):
    """The 'config:' line a call writes to its lane log under [report] seats; the prompt itself shows as {prompt}."""
    cmd = ["{prompt}" if a == prompt else a for a in argv]
    settings = cmd[cmd.index("--settings") + 1] if "--settings" in cmd else "none"
    ttl = shown(ctx, env, TTL) if TTL in env else "default"
    return (f"config: {role} {name} {role_cfg(ctx, role, card)['models'].get(name, '-')} "
            f"{effort_level(ctx, role, name, card) or '-'} {profile(ctx, card) or '-'} system_prompt={system_prompt(argv)} "
            f"ttl={ttl} settings={settings} argv={shlex.join(cmd)}\n")


def _marked(names):
    return ", ".join(k + (" (changes behaviour)" if k in BEHAVIOUR else "") for k in sorted(names)) or "none"


def _settings_files(ctx, spec, argv):
    """Lines for the Claude Code settings files a claude lane loads besides ADE's --settings: the model, env, permissions
    and hooks keys each sets, and a 'conflict:' line where one sets what ADE's argv overrides or scrub_env drops."""
    out = []  # read only: ADE never writes the user's file
    for label, p in [(lb, base / ".claude" / "settings.json") for lb, base in (("user", Path.home()), ("project", ctx.root))] \
            + [("lane settings.local.json", ctx.root / install.LOCAL)]:
        try:
            data = json.loads(host.read(p)) if p.is_file() else None
        except (OSError, ValueError):
            data = "unreadable"
        if not isinstance(data, dict):
            out.append(f"  settings {label} {p}: {data or 'absent'}")
            continue
        keys = [k for k in ("model", "env", "permissions", "hooks") if k in data]
        out.append(f"  settings {label} {p}: sets {', '.join(keys) or 'none of model, env, permissions, hooks'}")
        if "model" in data and "--model" in argv:
            out.append(f"  conflict: {p} sets model {data['model']}; ADE's --model {argv[argv.index('--model') + 1]} overrides it")
        if (data.get("permissions") or {}).get("defaultMode") and "--permission-mode" in argv:
            out.append(f"  conflict: {p} sets permissions.defaultMode; ADE's --permission-mode overrides it")
        out += [f"  conflict: {p} env sets {k}, which scrub_env drops from the host; Claude Code applies it anyway"
                for k in data.get("env") or {} if _scrubbed(spec, k, "claude")]
    return out


def seats(ctx):
    """`ade config --seats`: per role and engine, what a call is given, spending nothing: the 'config:' line with the
    exact argv, tools, voice and ruling count, env names passed and dropped, and Claude Code's settings files."""
    rulings = len(decisions.live(ctx))
    card, out = {"id": "<card>", "title": "seats", "paths": []}, []
    for role, r in ctx.cfg["roles"].items():
        for name in [n for n in r["models"] if n in ctx.cfg["providers"]]:
            spec = ctx.cfg["providers"][name]
            settings = ctx.state / "lanes" / "<card>.settings.json" if spec.get("lane_settings") else None
            argv = argv_for(ctx, role, name, "{prompt}", ctx.root, card, (), settings)
            env = {k: v for k, v in os.environ.items() if not _scrubbed(spec, k, name)}
            dropped = [k for k in os.environ if _scrubbed(spec, k, name)]
            voice = role_cfg(ctx, role).get("voice", f"roles/{role}.voice.md")
            out += [f"[{role}] {name}{' (active)' if name == engine(ctx, role) else ''}",
                    "  " + seat_line(ctx, role, name, card, argv, env).rstrip(),
                    f"  subagents: {'off (--disallowedTools Agent)' if '--disallowedTools' in argv else 'on'}",
                    f"  tools: no allow-list in argv (roster {r.get('tools', '-')!r} binds the .claude/agents subagent; a lane is"
                    " bounded by its permission mode and settings)",
                    f"  voice: {voice}{'' if (ctx.root / voice).is_file() else ' (absent)'}; profiles: {', '.join(profiles(ctx)) or 'none'};"
                    f" rulings: {rulings} live (a call carries standing rulings and those matching its card's files, up to {ctx.cfg['budgets']['rulings']})",
                    f"  env passed: {_marked(set(env) | set(spec.get('secrets', {})))}", f"  env scrubbed: {_marked(dropped)}"]
            out += [f"  conflict: host env sets {k}={shown(ctx, os.environ, k)}; scrub_env drops it" for k in sorted(dropped) if k in BEHAVIOUR]
            if "ANTHROPIC_MODEL" in env and "--model" in argv:
                out.append(f"  conflict: host env sets ANTHROPIC_MODEL={shown(ctx, env, 'ANTHROPIC_MODEL')}; ADE's --model overrides it")
            if name == "codex":
                out.append("  secret reads: codex's sandbox does not deny them; ADE's read and bash hooks do, once codex hooks are trusted")
            if name == "claude":
                out += _settings_files(ctx, spec, argv)
            if settings:
                out.append(f"  settings ADE --settings {settings}: sets permissions (and the read sandbox where available), written per call")
                out.append("  lane memory: off (autoMemoryEnabled=false in --settings)")
    return out


def call(ctx, role, prompt, cwd, card, *a, **kw):
    """_call, with the card's answered questions not yet delivered appended to the prompt ('a question on this card was
    answered: QUESTION -> ANSWER') and marked delivered (the 'reworked' field) once the call returns."""
    qs = decisions.undelivered(ctx, card["id"])
    prompt += "".join(f"\n\na question on this card was answered: {d['text']} -> " + (d["answer"] if "answer" in d else f"{d['default']} (the default that applied)") for d in qs)
    out = _call(ctx, role, prompt, cwd, card, *a, **kw)
    for d in qs:
        head, sep, _ = d.get("answer", "").partition(":")
        if d.get("rec") == "land" and sep and head.strip().lower() == "rework":  # as land.rework_note reads it
            continue  # build.run marks it once a build that used it is committed
        records.append(ctx, "decision", {"id": d["id"], "reworked": records.today().isoformat()})
    return out


BACKGROUNDED = {}  # card id -> jobs whose background_wait ended the last builder call


def backgrounded(card_id):
    """The build stage's note about jobs the last builder call left in the background."""
    bg = BACKGROUNDED.get(card_id)
    return f"; opencode moved {bg} to the background; ADE ended the call" if bg else ""


def hook_gap(ctx, name):
    """Before a lane's first paid call: the cure text when engine `name`'s hooks are not present and trusted, else None
    (codex: install.codex_untrusted; opencode, pi: their adapter file; agy: .agents/hooks.json; grok: the folder-trust opt-in)."""
    if name == "codex":
        miss = install.codex_untrusted(ctx)
        # 'different' counts only lane-flag keys: a stale entry of the person's own .codex/hooks.json session keys never stops a lane
        return None if miss is not None and not (miss["lanes"] or any(k.startswith("/<session-flags>/") for k in miss["different"])) else install.codex_trust_cure(miss)
    if name in ("opencode", "pi"):
        dst = next(d for s, d in install.ADAPTERS.items() if s.split("-")[0] == name)
        if (ctx.root / dst).exists():
            return None
        return f"{name} runs no ADE guard without {dst}: set a role's provider to {name} in ade.toml (a models entry or --model alone writes no adapter), then rerun `ade init`"
    if name == "agy":
        if (ctx.root / install.AGY).exists():
            return None
        return "agy lanes run without ADE's guards until a lane loads .agents/hooks.json: set a role's provider to agy in ade.toml, then rerun `ade init`"
    if name == "grok":
        if os.environ.get("GROK_FOLDER_TRUST") == "0" or "--trust" in ctx.cfg["providers"].get("grok", {}).get("cmd", []):
            return None
        return ("grok -p skips every project surface (hooks, skill, AGENTS.md, MCP) in an untrusted folder without asking; "
                "your own opt-in: `export GROK_FOLDER_TRUST=0` in the shell that runs ade (lanes then load ADE's Claude-format hooks and skill), "
                'or add "--trust" to [providers.grok] cmd (each lane then adds a row to $GROK_HOME/trusted_folders.toml); ADE itself passes neither')
    return None


def _call(ctx, role, prompt, cwd, card, extra=(), session=None, name=None):
    """Run one provider call in the lane and return its answer text. Every call, the fake included, writes one
    `usage` row from the provider's own report (telemetry.parse), so spend is counted where it happens. `extra`
    is argv appended after the template's (fork_args pieces, with {session} filled by the caller)."""
    guard.tracked.cache_clear()  # each call sees the lane's tracked files as they are now
    name, started, prof = engine(ctx, role, name, card), time.monotonic(), profile(ctx, card)
    if role == "builder":
        BACKGROUNDED.pop(card["id"], None)
    if name == "fake":
        text = _fake(role, cwd, card, prompt) + (f"fake: session {session}\n" if session else "")
        with host.opentext(log_path(ctx, card["id"], role, name), "a") as f:
            f.write(text)
        # The fake truly spends nothing, so its zeros are a reading, not a missing report.
        telemetry.record(ctx, card["id"], STAGE.get(role, role), role, "fake", "fake", time.monotonic() - started,
                         {k: 0 for k in telemetry.KINDS}, profile=prof)
        return text
    sp = system_prompt_file(ctx, role, card)
    if sp and name != "claude":  # codex and opencode have no append flag: the text leads the prompt
        prompt = f"# Project system prompt\n\n{host.read(sp).strip()}\n\n{prompt}"
    spec = ctx.cfg["providers"].get(name)
    model = role_cfg(ctx, role, card)["models"].get(name)
    if not spec or not model:
        refuse("provider.setup", f"no [providers.{name}] cmd or {role} model for {name} in ade.toml",
               f"configured engines: {', '.join(ctx.cfg['providers'])}; add both to ade.toml, or set ADE_PROVIDER=fake to rehearse")
    lane = _lane_settings(ctx, card["id"], cwd) if spec.get("lane_settings") else None
    sandbox = "claude" if lane and '"failIfUnavailable"' in host.read(lane) else None
    argv = argv_for(ctx, role, name, prompt, cwd, card, extra, lane)
    if not shutil.which(argv[0]):
        there = _on_path(ctx, name)
        refuse("provider.setup", f"{argv[0]} is not on PATH",
               f"{', '.join(there)} is on PATH: {_switch(there, card['id'])} switches this run; `ade config roles` shows the lasting setting"
               if there else "no engine is on PATH: `ade rehearse` runs the loop without one, or set ADE_PROVIDER=fake")
    argv, stdin = host.which(argv), None
    # npm installs claude and codex on Windows as .cmd shims, and cmd.exe ends every argument at the first newline
    # (dropping the flags after it too), so there a whole-token prompt goes on stdin, which both engines read when
    # no prompt is given. Platform: a cmd.exe-safe argv from subprocess, or native engine binaries, would delete this.
    # A cmd naming neither {prompt} nor {prompt_file} gets the prompt on stdin. A prompt over BIG_PROMPT bytes goes on stdin on every platform: argv that large fails Popen (E2BIG, Errno 7).
    nt_cmd = os.name == "nt" and Path(argv[0]).suffix.lower() in (".cmd", ".bat")
    if (nt_cmd or (name in ("claude", "codex") and len(prompt.encode("utf-8")) > BIG_PROMPT)) and prompt in argv:
        argv, stdin = [a for a in argv if a != prompt], prompt
    elif not any("{prompt}" in a or "{prompt_file}" in a for a in spec["cmd"]):
        stdin = prompt  # a cmd that names no prompt (agy) reads it on stdin, so no length reaches a command line
    # stdout streams into the lane log as it is written, so `ade watch` (and an Orca terminal running it) can follow
    # the engine live; the call's report is then read back from the bytes this call added.
    mark = ctx.state / "lanes" / f"{card['id']}.{role}.hooked"  # the lane's start hook touches it (ade hook start)
    mark.unlink(missing_ok=True)
    env = {**_env(spec, name), "ADE_ROLE": role, "ADE_MARK": str(mark), "PWD": str(cwd), **ade_bin(), **({"ADE_SANDBOX": sandbox} if sandbox else {})}  # ADE_SANDBOX: a tool tells a sandboxed lane from an open one; ADE_ROLE: the lane's SessionStart hook hands over this role; ADE_BIN: opencode and Pi adapters run this kit
    _host_key(spec, name, env)
    if name == "opencode":  # opencode's title call uses its own small model unless pinned; the user's own setting wins
        try:
            mine = json.loads(env.get("OPENCODE_CONFIG_CONTENT") or "{}")
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps({"small_model": model, **mine})
        except (ValueError, TypeError):
            pass  # not a JSON object: leave the user's value alone
    with open(log_path(ctx, card["id"], role, name), "ab") as log:
        if ctx.cfg.get("report", {}).get("seats"):  # before the engine starts, so `ade watch` shows what this call was given
            log.write(seat_line(ctx, role, name, card, argv, env, prompt).encode("utf-8"))
            log.flush()  # the line is on disk before the engine (sharing this file) writes its first byte
        start = log.tell()
        timeout = spec.get("timeout", 1800)
        # The engine gets its own process group so a timeout can kill an npm wrapper's native child too.
        group = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                 else {"start_new_session": True})
        try:
            proc = subprocess.Popen(argv, cwd=cwd, stdout=log, stderr=subprocess.PIPE, stdin=subprocess.PIPE, text=True,
                                    encoding="utf-8", errors="replace", **group,
                                    env=env)
        except OSError as e:  # e.g. Argument list too long: a stop for this card, never a traceback
            telemetry.record(ctx, card["id"], STAGE.get(role, role), role, name, model, time.monotonic() - started,
                             {"failed": "start"}, profile=prof)
            refuse("provider.failed", f"{name} could not start: {e.strerror or e}",
                   f"shrink the prompt, or `ade loop {card['id']}`")
        job = host.job_new(proc)  # Windows: the engine's tree lives in a Job Object, ended below (None elsewhere)
        if sys.stdout.isatty():  # a person at the terminal: the next line is minutes away, and silence reads as a hang
            print(f"{STAGE.get(role, role):<7} {name} is working; to follow it, in another terminal: ade watch {card['id']}", flush=True)
        # Besides the timeout, ade watches the lane log's size: no new byte for `stall` seconds (0 = off) is a silent engine.
        stall, begun, seen, grew, silent = spec.get("stall", 0), time.monotonic(), start, time.monotonic(), False
        scanned, bg = start, None  # opencode 2.x: a background_wait event means the answer is in and a moved job keeps the process alive
        try:
            while True:
                left = timeout - (time.monotonic() - begun)
                if left <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                try:
                    out, err = proc.communicate(stdin, timeout=min(left, 1) if stall or name == "opencode" else left)
                    break
                except subprocess.TimeoutExpired:
                    stdin = None  # communicate keeps what it was given
                    size = os.fstat(log.fileno()).st_size
                    if size != seen:
                        seen, grew = size, time.monotonic()
                        if name == "opencode":
                            bg, scanned = _background_wait(log_path(ctx, card["id"]), scanned)
                            if bg is not None:
                                break
                    elif stall and time.monotonic() - grew >= stall:
                        silent = True
                        raise
            if bg is not None:  # end the group now; what the model answered and edited stays
                host.end_tree(proc, job, True)
                job = None  # a job ends once
                proc.kill()
                out, err = proc.communicate()
                proc.returncode = 0
            r = subprocess.CompletedProcess(argv, proc.returncode, out, err)
            # A normal exit ends the group too: a leftover child would hold the lane's git lock.
            host.end_tree(proc, job, False)
        except subprocess.TimeoutExpired:
            host.end_tree(proc, job, True)  # no job: the old tree walk, on the timeout path only
            proc.kill()
            err = proc.communicate()[1]  # reap
            r = None
        except BaseException:  # ade is being stopped: the engine has a group of its own, so it would work on alone
            host.stop_tree(proc, job)
            telemetry.record(ctx, card["id"], STAGE.get(role, role), role, name, model, time.monotonic() - started,
                             {"failed": "stopped"}, profile=prof)
            raise
    if r is None:  # a hung engine is a stop like any failed call, never a traceback
        _keep_stderr(ctx, card, err)
        telemetry.record(ctx, card["id"], STAGE.get(role, role), role, name, model, time.monotonic() - started,
                         {"failed": "stall" if silent else "timeout"}, profile=prof)
        if silent:
            refuse("provider.failed", f"{name} was silent for {stall}s",
                   f"raise [providers.{name}] stall, or `ade loop {card['id']}`")
        refuse("provider.failed", f"{name} outlived its {timeout}s timeout",
               f"raise [providers.{name}] timeout, or `ade loop {card['id']}`")
    try:
        with open(log_path(ctx, card["id"]), "rb") as log:
            log.seek(start)
            r.stdout = log.read().decode("utf-8", "replace")
    except FileNotFoundError:  # another run's land moved the log away mid-call: a stop, never a traceback
        telemetry.record(ctx, card["id"], STAGE.get(role, role), role, name, model, time.monotonic() - started,
                         {"failed": "log missing"}, profile=prof)
        refuse("provider.failed", f"{name} finished but the lane log .ade/lanes/{card['id']}.log is gone (moved by another run's land?)",
               f"`ade loop {card['id']}`")
    if name == "pi":
        _trim_pi_log(log_path(ctx, card["id"]), start)
    _keep_stderr(ctx, card, r.stderr)  # after the read-back: telemetry and the capacity check read stdout alone
    _untrusted(name, r.stderr, argv)
    text, fields = telemetry.parse(r.stdout)
    if bg is not None and role == "builder":
        BACKGROUNDED[card["id"]] = bg
    if fields.get("failed") and not r.returncode:  # agy exits 0 on ERROR or an auto-denied tool; its reply says so
        r.returncode = 1
    _billed_to(spec, name, r.stdout)
    telemetry.note(ctx, "claude", "lane stream", fields.pop("limits", None))
    if name == "grok":  # grok's own per-session count; a meter row only if it reports one
        got, limits = telemetry.grok_usage(fields["session"], env, cwd) if fields.get("session") else ({}, None)
        fields.update(got)
        telemetry.note(ctx, "grok", "grok usage", limits)
    # A lane given CLAUDE_CODE_PROMPT_CACHE_TTL=1h (pass_env) writes 1-hour cache on purpose, so that is no sign.
    if name == "claude" and "ANTHROPIC_API_KEY" in spec.get("secrets", {}) and fields.get("cache_write_1h", 0) > 0 \
            and env.get("CLAUDE_CODE_PROMPT_CACHE_TTL") != "1h":
        fields["billing_suspect"] = True  # a key is set, yet 1-hour cache writes are what a plan login makes
        print("claude call wrote 1-hour cache with an API key set: the lane may have inherited a host's plan login "
              "(for example CLAUDE_CODE_REMOTE), so it may not be billing the key "
              "(see https://atlas-ade.dev/docs/run-lanes-on-api-credits/)", file=sys.stderr)
    # A failed call can still have spent; its row is written before the refusal, marked as failed.
    telemetry.record(ctx, card["id"], STAGE.get(role, role), role, name, model, time.monotonic() - started,
                     {"served_model": None, **fields, "effort": effort_level(ctx, role, name, card), **({"failed": r.returncode or "declined"} if r.returncode or "declined" in fields else {})}, profile=prof)
    if "declined" in fields:
        refuse("provider.failed", f"{name} declined the call ({fields['declined']}, model {fields.get('asked_model') or model})",
               f"set another model for that role, or `ade loop {card['id']} --model {role}={name}:MODEL`")
    if "switched" in fields:
        print(f"{role} on {card['id']}: asked {fields.get('asked_model') or model}, answered by {fields['served_model']} ({fields['switched']})", file=sys.stderr)
    # Claude Code starts in its default mode, where each edit waits for a person, when a company's settings forbid the mode asked for.
    asked = ctx.cfg["permissions"]["lane_mode"]
    if name == "claude" and role == "builder" and fields.get("denied") and asked != "default" and '"permissionMode":"default"' in r.stdout:
        refuse("provider.failed", f"Claude Code would not run this lane in {asked} mode (a company's settings can forbid it), so it refused {', '.join(fields['denied'])}",
               f'set [permissions] lane_mode = "{"acceptEdits" if asked == "auto" else "auto"}" in ade.toml, then `ade loop {card["id"]}`')
    # An engine at capacity can exit 0, its few lines then read as a finished answer: a stop of its own, whatever the exit code.
    # Only a short answer can be that report: a long one may quote the error while discussing it, so it is not scanned.
    # With no parsed answer (text is the raw stdout, as for codex's error events) the last raw lines are all there is.
    # `is` is deliberate: telemetry.parse returns its stdout argument itself when it found no report (see its docstring).
    answer = [l for l in text.lower().splitlines() if l.strip()]
    answer = answer[-3:] if text is r.stdout else answer if len(answer) <= 3 else []
    if _answered(r.stdout):  # the engine said it succeeded: its answer may quote a limit phrase, so only stderr is read
        answer = []
    key = next((k for k in AUTH_ENV["claude"] if name == "claude" and k in env and k not in spec.get("secrets", {})), None)  # a key the shell exports outranks the plan login
    if name == "claude" and any(CREDIT in line for line in answer):  # the answer alone: stderr noise must not hide or fake it
        refuse("provider.credit", f"claude: {CREDIT} ({f'{key} from your shell' if key else 'the key or account this lane bills'} is out of credit)",
               (f"unset {key} to use your Claude login instead, or top that key up" if key else "top it up") + f"; then `ade loop {card['id']}`")
    own = _last_error_event(r.stdout) if r.returncode else ""  # a failed call's own words; a codex run that recovered keeps its error events
    last = answer + [own.lower()] + (r.stderr or "").strip().lower().splitlines()[-3:]
    hit = next((m[0] for line in last if (m := CAPACITY.search(line))), "")
    if hit or re.match(r"429\b", own) or any(_is_429(line) for line in last + r.stdout.lower().splitlines()[-1:]):  # Pi's words start with the HTTP status; claude's last line is its result event, which holds it
        said = own or next((l.strip() for l in answer if "reset" in l), hit or "http 429")  # the engine's words: when the allowance is back, or where to raise it
        refuse("provider.capacity", f"{name} is at capacity: {_trim_error(said)}", f"wait, then `ade loop {card['id']}`" + (f"; or `{_switch(there, card['id'])}` runs it there now" if (there := _on_path(ctx, name)) else ""))
    if r.returncode:
        tail = [own] if own else (r.stderr or r.stdout).strip().splitlines()[-1:] or ["no output"]
        cure = f"read the lane at {cwd}, then `ade loop {card['id']}`"
        low = tail[0].lower()
        if "model" in low and any(w in low for w in ("not supported", "unsupported", "unknown", "not found", "does not exist", "invalid model", "model unavailable")):
            cure = (f"update the {name} CLI (older versions do not know the newest model ids) or set [roles.{role}] models.{name} "
                    f"in ade.toml to a model it lists, then `ade loop {card['id']}`")
        if any(p in low for p in ("failed to authenticate", "oauth session expired", "not logged in", "/login", "not signed in")):
            step = "`claude auth login`" if name == "claude" else "sign it in again"
            cure = f"{name} is signed out: {step}, then `ade loop {card['id']}`"
        if key and "invalid api key" in low:
            cure = f"unset {key} to use your Claude login instead, or fix that key; then `ade loop {card['id']}`"
        refuse("provider.failed", f"{name} exited {r.returncode}: {_trim_error(tail[0])}", cure)  # trimmed after the cures read the full text
    return text


BILLED = []  # one apiKeySource warning per process


def _billed_to(spec, name, out):
    # Claude Code's init event names what it bills; a key it found while ADE expects a plan login is worth one line.
    if name != "claude" or "ANTHROPIC_API_KEY" in spec.get("secrets", {}) or BILLED:
        return
    for line in out.splitlines():
        if '"apiKeySource"' in line and '"init"' in line:
            try:
                src = json.loads(line).get("apiKeySource")
            except ValueError:
                continue
            if src and src != "none":
                if src in os.environ and not _scrubbed(spec, src, name):
                    return  # the loop's billing line already names this host key
                BILLED.append(src)
                print(f"claude lanes: Claude Code billed this call to {src}, not your login; check whether claude -p still runs "
                      "on a plan login (https://code.claude.com/docs/en/headless)", file=sys.stderr)
                return


KEYED = set()  # engines already warned about a host key, once per process


def _host_key(spec, name, env):
    # Codex and OpenCode report no key source, so a host key that survives the scrub is named before the call; pass_env or secrets is the person's choice.
    if name == "claude" or name in KEYED:
        return
    for var in AUTH_ENV.get(name, ()):
        if var in env and var not in spec.get("secrets", {}) and var not in spec.get("pass_env", []):
            KEYED.add(name)
            print(f"{name} lanes: {var} reaches this lane from the host, so {name} may bill that key, not your login; "
                  f"if the key is meant, declare it in [providers.{name}] secrets, else unset {var} before ade runs", file=sys.stderr)
            return


UNTRUSTED = []  # one untrusted-folder warning per process


def _untrusted(name, err, argv=()):
    # Claude Code ignores the project's allow list in a folder the person has not trusted; trusting stays their step.
    if name != "claude" or UNTRUSTED or "workspace has not been trusted" not in (err or "").lower():
        return
    if "--settings" in argv:  # Claude Code honours an allow list given by --settings in an untrusted folder
        return
    UNTRUSTED.append(1)
    print("claude lane: Claude Code says this workspace has not been trusted, so the lane's .claude/settings.json allow list "
          "was ignored and the builder may be refused Bash; lane folders are new for every card, so trusting each is no cure; "
          "the lasting fix is [providers.claude] lane_settings = true in ade.toml", file=sys.stderr)


def _is_update(line):
    if b'"message_update"' not in line:
        return False
    try:
        return json.loads(line).get("type") == "message_update"
    except (ValueError, AttributeError):
        return False


def _trim_pi_log(path, start):
    """Pi's --mode json repeats the whole partial message in every message_update, so a long lane's log grows quadratically:
    once the call is read, rewrite its bytes (from start) without those lines; every other line stays, in order."""
    try:
        with open(path, "r+b") as f:
            f.seek(start)
            lines = f.read().splitlines(keepends=True)
            keep = [l for l in lines if not _is_update(l)]
            if len(keep) < len(lines):
                f.seek(start)
                f.write(b"".join(keep))
                f.truncate()
    except OSError:
        pass  # the log moved or is unwritable: the full log stays, nothing is lost


def _background_wait(path, offset):
    """(job, new offset): the job a `background_wait` JSON line (from offset on) names, else None."""
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return None, offset
    end = data.rfind(b"\n") + 1  # whole lines only
    for line in data[:end].decode("utf-8", "replace").splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "background_wait":
            names = [j.get("title") or j.get("id") for j in obj.get("jobs", []) if isinstance(j, dict)]
            return ", ".join(n for n in names if isinstance(n, str) and n) or "a command", offset + end
    return None, offset + end


def _fake(role, cwd, card, prompt=""):
    # What it was told leads, so the answer still ends as the role's own fake does (a builder's DONE stays last).
    saw = "".join(f"fake saw: {l}\n" for l in prompt.splitlines() if l.startswith("a question on this card was answered"))
    return saw + _fake_say(role, cwd, card, prompt)


def _fake_say(role, cwd, card, prompt):
    if role == "reviewer":
        return "APPROVE\nfake reviewer: no findings\n"
    if role == "pilot" and card["id"] == "draft":
        # The first file `ade card draft` lists (its 'path: what' lines), so the drafted card is valid.
        first = prompt.partition("The repo's files")[2].partition("\n")[2].splitlines()[0].partition(":")[0]
        return f"TITLE: {card['title']}\nPATH: {first}\nDONE: the fake pilot's draft lands\n"
    if role != "builder":
        return f"fake {role}: looked, changed nothing\n"
    # The fake builder makes one harmless, valid edit to the card's first literal path.
    target = next((p for p in card["paths"] if not any(c in p for c in "*?[")), None)
    if target is None:
        return "fake builder: no literal path to edit\nDONE\n"
    p = Path(cwd) / target
    p.parent.mkdir(parents=True, exist_ok=True)
    mark = "//" if p.suffix in (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs") else "#"
    # A new file gets the five-line header, as the brief asks of every builder, so a rehearsal can land it.
    head = "" if p.exists() else "".join(f"{mark} {k}: {v}\n" for k, v in (
        ("id", Path(target).with_suffix("").as_posix().replace("/", ".")), ("what", card["title"]),
        ("cmd", "-"), ("reads", "-"), ("writes", "-")))
    with host.opentext(p, "a") as f:
        f.write(f"{head}{mark} {card['title']}\n")
    return f"fake builder edited {target}\nDONE\n"
