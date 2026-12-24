# Atlas ADE

The meta-harness for your agentic workflows. It makes long-horizon programming with agents work.

People discover coding agents, become dramatically more productive, start running several, encounter coordination problems, build their own machinery, and eventually find themselves maintaining that machinery. Atlas ADE makes it work: agents run in parallel, landings queue one at a time, and the project holds together over weeks instead of drifting.

## What makes it ADE

- **Cards, not chats.** Each change is a card with its files and a done line. `ade card add` writes one; `ade cockpit` shows them all.
- **One loop per card.** Lane, build, review, test, land, each card in its own git worktree. Landings queue one at a time and are undone if main goes red, and a crashed lane is caught and named.
- **Built for long-horizon work.** A scripted, deterministic conductor runs the routine steps and wakes an agent only for building, reviewing and the stops that need judgement. The same stop twice goes to you, so a model never loops on its own mistake.
- **Agents don't mark their own homework.** Every card gets a review from a separate seat that can send the work back. Opposite-engine review goes further: Codex reviews what Claude Code built, and Claude Code reviews what Codex built.
- **Rulings.** A decision made once is recorded and put in front of every agent that works on the files it governs.
- **Facts don't live in chat.** Records, rulings, generated handovers and briefs live in the repository, so a new session starts from what is known instead of re-deriving it.
- **Hooks on every agent call.** A guard that catches the common mistakes (use the sandbox for real isolation), a briefing before the first edit of a file, and just-in-time graph notes delivered to even your grepiest agent.
- **Tool output shrunk.** Long output is kept whole in a local SQLite store; the agent gets its head, tail and errors, with a handle to the rest.
- **A graph of your code.** Each lane gets a briefing on just the files its card touches, and each change runs only the tests it reaches, so agents stop re-reading the whole repo.
- **Usage per card.** `ade telemetry` shows what each card cost, per engine, every week.
- **One setup across your harnesses.** Claude Code, Codex, OpenCode, Pi, Grok Build and Antigravity, on the sign-in you already have.
- **Small on purpose.** The core is capped at 20,000 lines and 8 hooks, and `ade budget` prints where it stands. Small cards keep each diff, review and fix small.

Needs git, Python 3.11 (or uv) and one of those engines signed in.

![You ask in Claude Code; your pilot cards it and flies it to landed with ade](https://raw.githubusercontent.com/The-Anthropocene/atlas-ade/main/demo.gif)

<table>
<tr>
<td width="40%"><b>Watch every card fly.</b> A band above the Claude Code prompt ticks each card through lane, build, review, test and land.</td>
<td><img src="https://raw.githubusercontent.com/The-Anthropocene/atlas-ade/main/assets/flight-band.gif" alt="flight-band"></td>
</tr>
<tr>
<td width="40%"><b>A cockpit beside your agent.</b> <code>ade cockpit</code> opens next to Claude Code and shows your open cards and the decisions waiting on you.</td>
<td><img src="https://raw.githubusercontent.com/The-Anthropocene/atlas-ade/main/assets/cockpit.gif" alt="cockpit"></td>
</tr>
<tr>
<td width="40%"><b>Works where you already work.</b> Run your pilot inside Orca or herdr, and ADE's status line comes with it.</td>
<td><img src="https://raw.githubusercontent.com/The-Anthropocene/atlas-ade/main/assets/orca.gif" alt="orca"></td>
</tr>
</table>

![How a card flies through ADE: you set the work, the pilot (the agent driving ADE) files cards, and the conductor flies each card through lane, build, review, test, land and push, with six hooks on every agent call](https://atlas-ade.dev/assets/flight-deck.png)

## Install

```sh
uv tool install atlas-ade    # or: pipx install atlas-ade
```

No uv yet? `curl -LsSf https://astral.sh/uv/install.sh | sh` (macOS and Linux), then open a new terminal. Windows and the release folders: [Install](https://atlas-ade.dev/docs/install/).

```sh
ade init            # in an empty folder: writes a starter card, c1
ade loop c1         # lane, build, review, test, land
ade card show c1    # what landed, and its proof
```

Run `ade` on its own and it shows you around:

![ade on its own: the engines it found and every verb, grouped Start, Work, Look, Decide and Tools](https://atlas-ade.dev/assets/ade-welcome.png)

In a repository you already have, start with `ade init --dry-run` to see what it would change, then `ade init`. Add a card with `ade card add "say hello" --path hello.py --done "it prints hello"` then fly it with `ade loop <id>`, using the id that command prints.

You need git and one of Claude Code, Codex, OpenCode, Pi, Grok Build or Antigravity, installed and signed in. To try it without spending anything, run `ade rehearse` in a normal terminal: inside a sandboxed agent, such as Codex's sandbox, it stops with `lane.sandboxed` by design.

By default each landing pushes your trunk and an `ade-records` branch (cards and decisions) to `origin`. On a shared or protected repo, set `[git] push = "pr"` in ade.toml to get a pull request instead, or `"manual"` to push only when you run `ade push`.

No account, no dependencies, nothing phones home. Python 3.11+ and the standard library.

ADE runs each vendor's own unmodified CLI under your login. It never reads or stores that login, and it can run on an API key instead.

## Where this came from

We built the big version first: about 400,000 lines of tooling, most of it machinery guarding the work, about 1,400 ways to refuse it, and only about one commit in ten touching the product. It fought itself until progress stalled under its own weight. Atlas ADE is what we built from its embers: the few pieces that really kept agents building, cut down and made to work together.

It was built in private first, by Connor Roberts at Practice Atlas Ltd, using ADE itself. Public history starts here, and each release lands as one public commit.

The full story of the cut: [I tore down my 400k line agent setup and rebuilt it](https://www.reddit.com/r/ClaudeCode/comments/1y7n8lv/) (r/ClaudeCode, 28 Nov 2026).

## More

- Any issues? [Open an issue on GitHub][issues], or email support@atlas-ade.dev.
- Work with me: I can set ADE up in your repo, port your existing agent workflow onto it, or work contract days on agent tooling. Email support@atlas-ade.dev.
- Docs: https://atlas-ade.dev/docs/ (install, quickstart, the verbs)
- How the loop works: [ARCHITECTURE.md](https://github.com/The-Anthropocene/atlas-ade/blob/main/ARCHITECTURE.md)
- Contributing: [CONTRIBUTING.md](https://github.com/The-Anthropocene/atlas-ade/blob/main/CONTRIBUTING.md)
- Licence: MIT, see [LICENSE][licence]. The Atlas ADE name and logo are not part of the licence.

[issues]: https://github.com/The-Anthropocene/atlas-ade/issues
[licence]: https://github.com/The-Anthropocene/atlas-ade/blob/main/LICENSE
