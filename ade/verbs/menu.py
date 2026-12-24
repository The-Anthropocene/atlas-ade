# id: ade.verbs.menu
# what: a read-only menu of the board, rulings and open questions, each row showing its CLI twin; a second door for people, never the only way
# cmd: ade menu
# reads: nothing itself; the screen is ade/menu.py, imported only when run
# writes: -
def add(p):
    pass


def run(args, cwd):
    from ade import menu  # here, not at the top: a broken screen module must leave ade --help, cockpit and decide working

    return menu.run(cwd)
