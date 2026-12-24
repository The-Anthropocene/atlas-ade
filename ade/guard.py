# id: ade.guard
# what: the bash guard: refuse the named classes only (secret reads, destructive deletes, history rewrite, protected config writes)
# cmd: -
# reads: ade.toml [guards], [protected], git ls-files (tracked: secret_ok)
# writes: -
import os
import posixpath
import functools
import re
import shlex
import subprocess
import tempfile
from glob import glob as _wild

from ade.config import matches
from ade.refuse import refuse

OPS = {"&&", "||", ";", "|", "|&", "&", "\n", "(", ")"}
WRAPPERS = {"sudo", "env", "command", "nohup", "time", "xargs", "nice", "timeout", "exec", "stdbuf", "busybox", "watch"}
KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "{", "!"}
REDIRECT = {">", ">>", ">|", "&>", "&>>"}
SHELLS = {"bash": "-c", "sh": "-c", "zsh": "-c", "dash": "-c", "pwsh": "-c", "powershell": "-c", "cmd": "/c"}
# PowerShell and cmd forms, judged like rm / mv / redirection (command names compare lower-case, .exe dropped).
DELETERS = {"remove-item", "ri", "rm", "del", "erase", "rd", "rmdir", "unlink", "shred"}
MOVERS = {"move-item", "mi", "move", "mv"}
WRITERS = {"set-content", "sc", "add-content", "ac", "out-file", "new-item", "ni", "copy-item", "cp", "copy", "cpi",
           "tee-object", "tee", "clear-content", "clc", "rename-item", "rni", "ren", "rsync"}
COPIERS = {"cp", "copy", "cpi", "copy-item", "install", "rsync"}
RECURSIVE = {"-r", "-rec", "-recurse", "/s"}
# Deleting these loses what git and the records hold, whatever else the card owns.
KEEP = (".git", ".ade")
GIT_VALUED = {"-C", "-c"}


def segments(command):
    """Simple commands of a shell line, operators split off; a redirect target stays as `>` then the path."""
    command = re.sub(r"<<-?[ \t]*(['\"]?)(\w+)\1([^\n]*)\n(.*?)\n[ \t]*\2[ \t]*(?=\n|$)", lambda m: "<<" + m.group(2) + m.group(3), command, flags=re.S)  # a heredoc body is data
    lex = shlex.shlex(command, posix=True, punctuation_chars=";&|<>()\n")
    lex.whitespace_split = True
    lex.whitespace = " \t\r"  # a newline ends a command; only a quoted one stays inside its word
    lex.commenters = ""
    if os.name == "nt":
        lex.escape = ""  # backslashes are path separators there, not escapes
    out = []
    try:
        toks = list(lex)
    except ValueError:  # unbalanced quotes (a comment like `# what's`): split on newlines and `;` only
        out, toks = [piece.split() for piece in re.split(r"[;\n]", command)], []
    cur = []
    for t in (p for t in toks for p in (re.findall(r"&>>?|[<>]+[&|]?|&&|\|[|&]?|[;&()\n]", t) if t and t[0] in ";&|<>()\n" else [t])):  # a glued run (`);`, `&&(`, `|&`) is several tokens
        if t in OPS:
            out.append(cur)
            cur = []
        else:
            cur.append(t)
    if toks:
        out.append(cur)
    words = []
    for seg in out:
        while seg:
            if seg[0] in KEYWORDS or "=" in seg[0] and not seg[0].startswith("-"):
                seg = seg[1:]  # `then cat`, `{ cat`, `env X=1 cat`: judge the command underneath
            elif seg[0] == "for":
                seg = []  # a `for x in a b` head runs nothing
            elif seg[0] in WRAPPERS:
                w, seg = seg[0], seg[1:]  # `sudo rm`, `timeout 5 cat`: skip the wrapper and its options
                while seg and seg[0].startswith("-"):
                    seg = seg[1:]
                if w == "timeout" and seg:
                    seg = seg[1:]
            else:
                break
        if seg:
            words.append(seg)
    return words


def _name(tok):
    return posixpath.basename(tok.replace("\\", "/"))


def _cmd(tok):
    return _name(tok).lower().removesuffix(".exe")


def _join(cwd, tok):
    # Join onto cwd unless the token is absolute: posix, drive (C:/x) or UNC (//host/share), on every platform.
    t, c = tok.replace("\\", "/"), cwd.replace("\\", "/")
    if len(t) > 1 and t[1] == ":" and t[0].isalpha() or t.startswith("//"):
        return posixpath.normpath(t)
    return posixpath.normpath(posixpath.join(c, t))


def _forms(tok, root, cwd):
    # The basename, the repo-relative path and the absolute path: [guards] globs may name any of them.
    t = os.path.expanduser(tok) if tok.startswith("~/") else tok
    return [f for f in (_name(tok), _rel(tok, root, cwd), _join(cwd, t)) if f]


def _any(forms, globs):
    home = os.path.expanduser("~").replace("\\", "/").rstrip("/")
    return any(matches(f, [home + g[1:] if g.startswith("~/") else g for g in globs]) for f in forms)


PATTERNS = {"grep", "egrep", "rg", "sed", "awk", "jq", "yq"}


VALUED = {"-A", "-B", "-C", "-m", "-t", "-T", "-g", "--context", "--max-count", "--type", "--type-not", "--glob",
          "--include", "--exclude", "--exclude-dir"}  # grep/rg flags taking a value
GREPS = {"grep", "egrep", "fgrep"}
TREE_CAP = 20000  # files a recursive grep's walk looks at before it gives up quietly


def _files(cmd, args):
    # A grep/sed/awk pattern or script is not a path: the first operand is one unless -e/-f supplied it.
    skip = VALUED if cmd.lower() in ("grep", "egrep", "rg") else ()
    ops = [a for i, a in enumerate(args) if not a.startswith("-") and not (i and args[i - 1] in skip)]
    given = any(a in ("-e", "-f", "--regexp", "--file", "--expression") for a in args)
    return ops[1:] if cmd.lower() in PATTERNS and not given else ops


TRACKED = "tracked:"  # a secret_ok glob written 'tracked:GLOB' allows a match back only while git tracks the file


@functools.lru_cache(maxsize=None)
def tracked(root):
    """Repo-relative posix paths git tracks under root, listed once per call; empty when git is unavailable (fail closed)."""
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return frozenset()
    return frozenset(n for n in out.decode("utf-8", "replace").split("\0") if n)


def secret_ok(globs, forms, root, rel):
    """Whether a path (its match forms and repo-relative rel) is allowed back by secret_ok: a plain glob, or a tracked: glob
    while git tracks it."""
    plain = [g for g in globs if not g.startswith(TRACKED)]
    only = [g[len(TRACKED):] for g in globs if g.startswith(TRACKED)]
    return _any(forms, plain) or bool(only and rel in tracked(root) and _any(forms, only))


def secret(cfg, tok, root, cwd):
    g = cfg["guards"]
    forms = _forms(tok, root, cwd)
    hit = next(((f, x) for x in g["secrets"] for f in forms if _any([f], [x])), None)
    ok = hit and (secret_ok(g["secret_ok"], forms, root, _rel(tok, root, cwd)) or _cert(_join(cwd, os.path.expanduser(tok))))
    return None if ok else hit  # (word, glob) or None


def _expanded(cfg, tok, root, cwd):
    """secret() of a word as the shell hands it on: each file a wildcard (.env*) matches; when it matches none, the word
    itself and any [guards] secrets glob the wildcard covers (fail closed)."""
    if "$" in tok or "`" in tok or not re.search(r"[*?\[]", tok):
        return secret(cfg, tok, root, cwd)
    found = sorted(_wild(os.path.expanduser(tok) if tok.startswith("~/") else tok, root_dir=cwd))
    if found:
        return next(filter(None, (secret(cfg, f, root, cwd) for f in found)), None)
    return secret(cfg, tok, root, cwd) or next(((tok, x) for x in cfg["guards"]["secrets"] if matches(x, [_name(tok)])), None)


def _opt(args, name):
    # Values of an option written `--name=V` or `--name V`.
    return [a.split("=", 1)[1] for a in args if a.startswith(name + "=")] + [args[i + 1] for i, a in enumerate(args[:-1]) if a == name]


def _tree(cfg, args, flags, root, cwd):
    """A recursive grep reads every file under its folders: the first secret there that its --include/--exclude let in."""
    if not ("r" in flags.lower() or {"--recursive", "--dereference-recursive"} & set(args)
            or "recurse" in _opt(args, "--directories") + _opt(args, "-d")):
        return None
    skip, only, skipdir = _opt(args, "--exclude"), _opt(args, "--include"), _opt(args, "--exclude-dir")
    seen = 0
    for top in _files("grep", args) or ["."]:
        start = _join(cwd, os.path.expanduser(top))
        if not os.path.isdir(start):
            continue
        for d, dirs, files in os.walk(start):
            dirs[:] = [x for x in dirs if x != ".git" and not matches(x, skipdir)]
            for f in files:
                if matches(f, skip) or only and not matches(f, only):
                    continue
                hit = secret(cfg, posixpath.join(d.replace("\\", "/"), f), root, cwd)
                if hit:
                    return hit
            seen += len(files)
            if seen > TREE_CAP:
                return None
    return None


def _cert(path):
    # A .pem holding only certificates is public: it exists, is small, and has no PRIVATE KEY block.
    try:
        with open(path, errors="replace") as f:
            text = f.read(65536)
    except OSError:
        return False
    return path.endswith(".pem") and "BEGIN CERTIFICATE" in text and "PRIVATE KEY" not in text


def _rel(tok, root, cwd):
    # Repo-relative posix path of a token, so [protected] globs apply to `./ade.toml` and absolute paths alike.
    p, r = _join(cwd, tok), root.replace("\\", "/").rstrip("/") + "/"
    if len(p) > 1 and p[1] == ":":  # drive letters compare case-insensitively
        p, r = p[0].lower() + p[1:], r[0].lower() + r[1:]
    return p[len(r):] if p.startswith(r) else None


def _kept(a, root, cwd):
    rel = _rel(a, root, cwd)
    return rel is not None and rel != ".git/index.lock" and any(rel == k or rel.startswith(k + "/") for k in KEEP)


def _temp(a, cwd):
    # Strictly inside the system temp folder (gettempdir, /tmp /private/tmp /var/tmp on POSIX).
    a = re.sub(r"\$(?:\{(TMPDIR|TMP|TEMP)\}|(TMPDIR|TMP|TEMP)\b)", lambda m: os.environ.get(m[1] or m[2]) or m[0], a)
    if "$" in a or "`" in a or a == "*" or a.endswith("/*"):
        return a, False
    bases = {tempfile.gettempdir()} | {os.environ[v] for v in ("TMPDIR", "TMP", "TEMP") if os.environ.get(v)} | ({"/tmp", "/private/tmp", "/var/tmp"} if os.name == "posix" else set())
    full = _join(cwd, a)
    low = lambda s: s[:2].lower() + s[2:] if s[1:2] == ":" else s  # drive letters compare case-insensitively
    return a, any(low(full).startswith(low(posixpath.normpath(b.replace("\\", "/"))) + "/") for b in bases)


def _wide(a, root, cwd, scratch=()):
    for v in scratch:  # a variable set from mktemp holds a scratch folder
        a = re.sub(r"\$\{%s\}|\$%s\b" % (v, v), tempfile.gettempdir().replace("\\", "/") + "/" + v, a)
    a = re.sub(r"^\$\{?HOME\}?(?=/)", "~", a)
    if a.endswith("/*") and _wide(a[:-2] or "/", root, cwd, scratch):
        return True  # every entry of a folder too wide to delete (./*, ~/*) is as wide as the folder
    if re.fullmatch(r"~/\.[^/*?\[]+(/[^/*?\[]+)+", a) and ".." not in a.split("/"):  # inside a home dot-folder (~/.cache/pip), never the folder itself
        return (root.replace("\\", "/").rstrip("/") + "/").startswith(_join(cwd, os.path.expanduser(a)) + "/")
    a, inside = _temp(a, cwd)
    if inside and _rel(a, root, cwd) is None and not (posixpath.normpath(root.replace("\\", "/")) + "/").startswith(_join(cwd, a) + "/"):
        return False  # the repo itself, or a folder holding it, is never scratch
    if a in ("/", ".", "..", "*") or a.startswith("~") or "$" in a or "`" in a:
        return True  # root, home or anything under it (`~/x`), the repo itself, or a target the guard cannot resolve: fail closed
    return _rel(a, root, cwd) in (None, "", ".")


def cure(cfg, rel):
    # The cure for a refused protected path: the first matching [protected] cures entry, else the default.
    for glob, text in cfg["protected"].get("cures", {}).items():
        if matches(rel, [glob]):
            return text
    if "kit" in cfg["protected"] and not matches(rel, cfg["protected"]["kit"]):
        return "this path is protected in this project: leave it unchanged and tell the person the change it needs"
    return "change it by hand (ade.toml), then rerun `ade init` to regenerate the rest"


def _inert(command):
    """The command with single-quoted text and quoted-heredoc bodies emptied: the shell never runs a substitution there."""
    command = re.sub(r"(<<-?[ \t]*(['\"]?)\\?(\w+)\2[^\n]*\n)(.*?)(\n[ \t]*\3[ \t]*(?=\n|$))", lambda m: m.group(1) + m.group(5) if m.group(2) == "'" else m.group(0), command, flags=re.S)
    return re.sub(r"""(\\.|"(?:\\.|[^"\\])*")|'[^']*'""", lambda m: m.group(1) or "''", command, flags=re.S)


def check(cfg, command, root, cwd, branch):
    """Refuse the first named class the command falls in; return quietly otherwise."""
    for tick, sub in re.findall(r"(?<!\\)`([^`]*)(?<!\\)`|\$\(([^()]*)\)", _inert(command)):
        check(cfg, tick or sub, root, cwd, branch)  # a backtick or $(...) body runs as a line of its own
    for seg in segments(command):
        cmd, args = _cmd(seg[0]), seg[1:]
        if cmd == "cd" and args and not args[0].startswith("-"):
            cwd = _join(cwd, args[0])  # a `cd X &&` in the chain moves where later relative paths land
        if cmd == "eval" and args:
            check(cfg, " ".join(args), root, cwd, branch)
        flag = SHELLS.get(cmd)
        if flag:
            hits = [i for i, a in enumerate(args[:-1]) if a.lower() == flag.lower() or (flag == "-c" and re.fullmatch(r"-[a-z]+c", a))]  # the word after -c is a line to judge in turn
            if hits:
                check(cfg, args[hits[0] + 1], root, cwd, branch)
        if cmd == "ade" and args[:2] == ["q", "run"]:
            # `ade q run -- CMD` runs CMD for the agent: judge CMD, or the store becomes a way round the guard.
            rest = args[2:]
            rest = rest[1:] if rest[:1] == ["--"] else rest
            if rest:
                check(cfg, rest[0] if len(rest) == 1 else shlex.join(rest), root, cwd, branch)
        flags = "".join(a.lstrip("-") for a in args if a.startswith("-") and not a.startswith("--"))
        reader = cmd in map(str.lower, cfg["guards"]["readers"])
        hit = next(filter(None, (_expanded(cfg, a, root, cwd) for a in _files(cmd, args))), None) if reader else None
        if hit:
            refuse("guard.secret", f"`{shlex.join(seg)}` would read a secret file: `{hit[0]}` matches [guards] secrets glob `{hit[1]}`",
                   "pass the file by path to the tool that needs it (`--env-file .env`); never print it; if it is not a secret, list it in [guards] secret_ok")
        hit = _tree(cfg, args, flags, root, cwd) if reader and cmd in GREPS else None
        if hit:
            refuse("guard.secret", f"`{shlex.join(seg)}` searches every file under its folder, the secret `{hit[0]}` among them ([guards] secrets glob `{hit[1]}`)",
                   f"add `--exclude={hit[1]}` (or `--exclude-dir`), name the files to search, or use rg, which skips hidden and ignored files; never print secrets")
        if cmd in ("cp", "rsync", "scp"):
            sources = _files(cmd, args)[:-1]
            hit = next(filter(None, (_expanded(cfg, a, root, cwd) for a in sources)), None)
            if hit:
                refuse("guard.secret", f"`{shlex.join(seg)}` would copy a secret file out: `{hit[0]}` matches [guards] secrets glob `{hit[1]}`",
                       "pass the file by path to the tool that needs it (`--env-file .env`); never copy it; if it is not a secret, list it in [guards] secret_ok")
        paths = [a for a in args if not a.startswith("-") and not re.fullmatch(r"/[a-z?]", a, re.I)]
        keep = [a for a in paths if _kept(a, root, cwd)]
        if (cmd in DELETERS or cmd in MOVERS) and keep:
            refuse("guard.destructive", f"`{shlex.join(seg)}` removes {keep[0]}, which holds git history or the records",
                   "leave .git and .ade to git and the ade verbs")
        if cmd in DELETERS and (cmd == "rm" and "r" in flags.lower() or "--recursive" in args
                                or any(a.lower() in RECURSIVE for a in args)):
            scratch = re.findall(r"\b(\w+)=[\"']?(?:\$\(|`)\s*mktemp\b", command)
            wide = [a for a in paths if _wide(a, root, cwd, scratch)]
            if wide:
                refuse("guard.destructive", f"`{shlex.join(seg)}` deletes {wide[0]}, beyond anything one card owns",
                       "delete the specific paths inside the repository instead")
        if cmd == "git":
            while args and args[0].startswith("-"):  # git's global options come before the subcommand
                args = args[2:] if args[0] in GIT_VALUED else args[1:]
        if cmd == "git" and args:
            sub, rest = args[0], args[1:]
            force = sub == "push" and any(a == "-f" or a.startswith(("--force", "+")) for a in rest)
            trunk = cfg["git"]["main"]
            names = [a for a in rest if not a.startswith("-")]
            for a in names if sub in ("show", "cat-file") else ():
                rev, colon, path = a.partition(":")  # REV:path names a file from the root; ./ or ../ from cwd
                path = re.sub(r"^[0-3]:", "", path) if not rev else path  # :N:path, a merge stage
                hit = colon and path and secret(cfg, path, root, cwd if path.startswith(("./", "../")) else root)
                if hit:
                    refuse("guard.secret", f"`{shlex.join(seg)}` would print a secret file from git: `{hit[0]}` matches [guards] secrets glob `{hit[1]}`",
                           "pass the file by path to the tool that needs it; never print it; if it is not a secret, list it in [guards] secret_ok")
            deleting = any(a in ("--delete", "-d", "-D") for a in rest)
            gone = (sub in ("push", "branch") and deleting and trunk in names
                    or sub == "push" and any(a.lstrip("+") in (":" + trunk, ":refs/heads/" + trunk) for a in names))
            on_main = branch == trunk and (
                sub == "commit" and "--amend" in rest or sub == "reset" and "--hard" in rest and not set(names) <= {"HEAD", "origin/" + trunk})
            if sub == "clean" and any(a.startswith("-") and not a.startswith("--") and "x" in a.lower() for a in rest):
                refuse("guard.destructive", f"`{shlex.join(seg)}` also deletes ignored files, .ade/ records among them",
                       "drop -x/-X, or delete the specific ignored paths")
            if force or gone or sub in ("filter-branch", "filter-repo") or on_main:
                refuse("guard.history", f"`{shlex.join(seg)}` rewrites history",
                       "add a new commit that undoes or fixes the change instead")
            if sub in ("switch", "checkout") and trunk in names:
                branch = trunk  # later segments of a chain may run on trunk; path checkouts never clear it
        targets = _targets(cfg, cmd, args)
        hit = [t for t in targets if (_rel(t, root, cwd) or "") and matches(_rel(t, root, cwd), cfg["protected"]["paths"])]
        if hit:
            refuse("guard.protected", f"`{shlex.join(seg)}` would change {hit[0]}, {'protected config' if matches(_rel(hit[0], root, cwd), cfg['protected'].get('kit', cfg['protected']['paths'])) else 'protected in this project'}",
                   cure(cfg, _rel(hit[0], root, cwd)))


def _targets(cfg, cmd, args):
    # Tokens a segment writes: redirect targets and the args of [guards] writers (a copy writes only its last).
    targets = [args[i + 1] for i, a in enumerate(args[:-1]) if a in REDIRECT]
    if cmd in cfg["guards"]["writers"] or cmd in WRITERS:
        words = [a for a in args if not a.startswith("-")]
        targets += words[-1:] if cmd in COPIERS else words
    if cmd == "dd":
        targets += [a[3:] for a in args if a.startswith("of=")]
    if cmd == "sed" and any(a.startswith(("-i", "--in-place")) for a in args):
        targets += _files(cmd, [a for i, a in enumerate(args) if not (i and args[i - 1] in ("-e", "-f"))])
    return targets


def writes(cfg, command, root, cwd):
    """Repo-relative paths the command writes, in order, each once."""
    out = []
    for seg in segments(command):
        if _cmd(seg[0]) == "cd" and seg[1:2] and not seg[1].startswith("-"):
            cwd = _join(cwd, seg[1])  # a `cd X &&` in the chain moves where later relative paths land
        for t in _targets(cfg, _cmd(seg[0]), seg[1:]):
            rel = _rel(t, root, cwd)
            if rel and not rel.startswith("..") and rel not in out:
                out.append(rel)
    return out
