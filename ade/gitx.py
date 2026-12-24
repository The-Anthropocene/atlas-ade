# id: ade.gitx
# what: run git, turning a failure into a refusal that quotes git's own words
# cmd: -
# reads: git repository
# writes: git repository
import os
import subprocess
import textwrap

from ade.refuse import refuse


def msg(ctx, text, body=""):
    """A commit message with [git] commit_prefix in front of its first line (for repos whose commit-msg hook demands a format),
    BODY below it. With a prefix, no line passes 100 characters: commitlint's stock rules refuse a longer one."""
    line = ctx.cfg["git"].get("commit_prefix", "") + text
    if line != text:
        line = line if len(line) <= 100 else line[:97].rstrip() + "..."  # plain ASCII: a shell hook may count bytes
        body = "\n".join(textwrap.fill(x, 100, break_long_words=False, break_on_hyphens=False) for x in body.splitlines())
    return f"{line}\n\n{body}" if body else line


def git(cwd, *args, check=True, input=None, env=None, timeout=None):
    # Bytes in and out: text mode on Windows would turn the input's LF into CRLF, which mktree reads as part of a name.
    try:
        r = subprocess.run(["git", "-c", "core.quotePath=false", *args], cwd=cwd, capture_output=True, input=None if input is None else input.encode(),
                           env={**os.environ, **env} if env else None, timeout=timeout)
    except FileNotFoundError:
        refuse("git.failed", "git is not on PATH", "install git or put it on PATH, then rerun the same ade command")
    r.stdout, r.stderr = (b.decode("utf-8", "replace") for b in (r.stdout, r.stderr))
    if check and r.returncode != 0:
        said = " ".join(x for x in (r.stderr.strip() or r.stdout.strip()).splitlines() if not x.startswith("hint:")) or "no output"
        said = said if len(said) < 300 else f"{said[:150]} ... {said[-150:]}"
        cure = "fix the repository state git names, then rerun the same ade command"
        if os.environ.get("CODEX_SANDBOX"):  # same wording as lane.sandboxed
            cure = ("this session runs in Codex's sandbox, which makes .git read-only; rerun from a plain terminal, "
                    "or start Codex with --sandbox danger-full-access")
        refuse("git.failed", f"git {args[0]} failed in {cwd}: {said}", cure)
    return r.stdout.strip() if check else r
