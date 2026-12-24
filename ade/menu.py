# id: ade.menu
# what: the screen of `ade menu`: a short summary (card counts, each card that needs a person), then rows that each run one existing verb
# cmd: -
# reads: .ade/records.jsonl (cards and decisions), through conduct.holding
# writes: -
import shlex
import sys
from collections import Counter

from ade import cli, config, records
from ade.verbs import conduct

SHOWN = 3  # held cards listed before "+N more": the first screen must fit 80x24 with the prompt


def held(ctx):
    """(card, question) for every open card that waits on a person."""
    out = []
    for c in records.merged(ctx, "card").values():
        if c["status"] == "open" and (q := conduct.holding(ctx, c)):
            out.append((c, q))
    return out


def rows(waiting):
    """(label, argv): each row is the twin of an existing verb; inspect leads when a question waits."""
    r = []
    if waiting:
        r.append((f"inspect {waiting[0][1]['id']}", ["decide", "--show", waiting[0][1]["id"]]))
    return r + [("all cards", ["cockpit", "--mode", "cli"]), ("open questions", ["decide", "--queue"]),
                ("rulings", ["decide", "--rulings"])]


def show(ctx):
    cards = records.merged(ctx, "card").values()
    n = Counter(c["status"] for c in cards)
    waiting = held(ctx)
    print(f"ADE menu · {ctx.root.name}")
    print("browsing makes no decision, changes no card or setting, starts no work, and keeps no menu state of its own"
          " (normal record recovery by the verbs it runs still applies)")
    print(f"{n['open']} open ({len(waiting)} held), {n['landed']} landed, {n['closed']} closed")
    for c, q in waiting[:SHOWN]:
        print(f"  {c['id']} {q['id']}: {' '.join(str(q.get('text', '')).split())}"[:100])
    if len(waiting) > SHOWN:
        print(f"  +{len(waiting) - SHOWN} more")
    table = rows(waiting)
    for i, (label, argv) in enumerate(table, 1):
        print(f"  {i}  {label.ljust(16)}ade {shlex.join(argv)}")
    print("  q  quit")
    return table


def run(cwd):
    ctx = config.load(cwd)
    table = show(ctx)
    if not (sys.stdin.isatty() and sys.stdout.isatty()):  # the setup picker's test
        return 0
    while True:
        try:
            pick = input("pick> ").strip()
        except EOFError:
            return 0
        if pick == "q":
            return 0
        if pick.isdigit() and 1 <= int(pick) <= len(table):
            try:
                cli.main(table[int(pick) - 1][1], cwd)
            except SystemExit as e:
                if e.code not in (0, None):
                    print(f"  exit {e.code}")
            table = show(config.load(cwd))
        else:
            print(f"  pick 1-{len(table)} or q")
