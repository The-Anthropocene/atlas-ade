# id: tools.claims_check
# what: warn about each public surface that does not state a claim of site/data/claims.toml, and each behaviour row whose code changed without its docs; always exits 0
# cmd: python3 tools/claims_check.py [--root DIR] [--base REF]
# reads: site/data/claims.toml, ade/template.toml ([providers.*]), the surfaces it names, the GitHub description via gh, git diff against the base
# writes: nothing; prints one line per missing claim, file:line or URL, and exits 0 whatever it finds
import argparse
import json
import re
import subprocess
import tomllib
from pathlib import Path


def github_description(slug):
    """The public repo's description via the REST API, or None when gh or the network is not there."""
    try:
        out = subprocess.run(["gh", "api", "repos/" + slug], capture_output=True, text=True, timeout=30)
        return (json.loads(out.stdout).get("description") or "") if out.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def claims(root):
    data = tomllib.loads((root / "site/data/claims.toml").read_text(encoding="utf-8"))
    out = list(data.get("claim", []))
    eng = data.get("engines", {})
    names = eng.get("names", {})
    providers = tomllib.loads((root / "ade/template.toml").read_text(encoding="utf-8")).get("providers", {})
    ids = [p for p in providers if p != "fake"]
    # whole word, case-sensitive: "Pi" must not match "pip" or "API"
    word = {p: r"(?-i:\b" + re.escape(names.get(p, p)) + r"\b)" for p in ids}
    near = "|".join(word.values())  # where a surface lists engines: the line to name when one is missing
    for pid in ids:
        out.append({"id": "engine-" + pid, "what": "ADE drives " + names.get(pid, pid), "match": word[pid],
                    "near": near, "surfaces": eng.get("surfaces", [])})
    return out


def changed_files(root, base):
    """Paths changed since base (merge base with main when None), or None when git or the base is not usable."""
    def git(*a):
        out = subprocess.run(["git", "-C", str(root)] + list(a), capture_output=True, text=True, timeout=30)
        return out.stdout if out.returncode == 0 else None
    try:
        ref = base or (git("merge-base", "HEAD", "main") or "").strip()
        if not ref or git("rev-parse", "--verify", ref + "^{commit}") is None:
            return None
        diff = git("diff", "--name-only", ref)  # committed and working-tree changes alike
        return None if diff is None else set(diff.split("\n"))
    except (OSError, subprocess.SubprocessError):
        return None


def behaviour_warnings(root, base):
    rows = tomllib.loads((root / "site/data/claims.toml").read_text(encoding="utf-8")).get("behaviour", [])
    if not rows:
        return []
    changed = changed_files(root, base)
    if changed is None:
        print("claims check could not run the behaviour rows: no git or no such base")
        return []
    out = []
    for r in rows:
        if changed & set(r["code"]) and not changed & set(r["docs"]):
            out.append("behaviour %s: %s changed but none of its docs did; unchanged: %s (%s)"
                       % (r["id"], ", ".join(sorted(changed & set(r["code"]))), ", ".join(r["docs"]), r["what"]))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--base", default=None, help="git ref to compare against (default: merge base with main)")
    args = ap.parse_args()
    root = Path(args.root)
    for w in behaviour_warnings(root, args.base):
        print(w)
    repo = tomllib.loads((root / "site/data/claims.toml").read_text(encoding="utf-8"))["repo"]
    gh, gh_read, warned = None, False, 0
    for c in claims(root):
        rx = re.compile(c["match"], re.I)
        for s in c["surfaces"]:
            if s == "gh:description":
                if not gh_read:
                    gh, gh_read = github_description(repo), True
                if gh is not None and not rx.search(gh):
                    print("claim %s: GitHub description does not state it (%s)" % (c["id"], c["what"]))
                    warned += 1
                continue
            p = root / s
            if not p.is_file():
                print("claim %s: %s is missing (%s)" % (c["id"], s, c["what"]))
                warned += 1
                continue
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            if not any(rx.search(ln) for ln in lines):
                at = next((i for i, ln in enumerate(lines, 1) if c.get("near") and re.search(c["near"], ln)), 1)
                print("claim %s: %s:%d does not state it (%s)" % (c["id"], s, at, c["what"]))
                warned += 1
    print("%d surface(s) out of date" % warned if warned else "every surface states every claim")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # a seatbelt, not a handcuff: never block
        print("claims check could not run: %s" % e)
