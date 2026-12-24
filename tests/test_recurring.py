# id: tests.test_recurring
# what: a recurring card rests after it lands and opens again on its due date; a snooze moves that date, and the next landing resets it; its next round never adopts the old round's remote branch, only its own held one
# cmd: python3 -m unittest tests/test_recurring.py
# reads: tests/fixture_repo
# writes: temporary directories only
import json
from datetime import datetime, timedelta, timezone

from ade import config, records, stages
from ade.stages import lane
from tests.helpers import FixtureCase


class RecurringTest(FixtureCase):
    def setUp(self):
        super().setUp()
        self.install()
        code, out = self.ade("card", "add", "re-check the published burn numbers against the live meter", "--path", "app/calc.py", "--done", "the meter table is dated this week",
                             "--every", "7")
        self.assertEqual(code, 0, out)
        self.ctx = config.load(self.repo)

    def status(self, days=0):
        return records.merged(self.ctx, "card", records.today() + timedelta(days=days))["c1"]["status"]

    def land(self):
        records.append(self.ctx, "card", {"id": "c1", "status": "landed", "commit": "abc"})

    # Guards the contract: a recurring card is open until it lands, rests for `every` days, then is open by itself.
    def test_a_landed_recurring_card_rests_then_opens_on_its_due_date(self):
        self.assertEqual(self.status(), "open")
        self.land()
        self.assertEqual(self.status(), "landed")
        self.assertEqual(self.status(6), "landed")
        self.assertEqual(self.status(7), "open")

    # Guards the contract: a lane adopts the remote's ade/<card> only for a card that never landed; a later round starts from trunk unless it was held.
    def test_a_lane_adopts_the_remote_branch_only_before_the_first_landing(self):
        bare, two = self.tmp / "remote.git", self.tmp / "two"
        self.git("init", "-q", "--bare", "-b", "main", str(bare))
        self.git("remote", "add", "origin", str(bare))
        self.git("push", "-q", "origin", "main")
        self.git("clone", "-q", str(bare), str(two))
        self.git("-C", str(two), "commit", "-q", "--allow-empty", "-m", "the other clone's round")
        self.git("-C", str(two), "push", "-q", "origin", "HEAD:refs/heads/ade/c1")
        theirs, trunk = self.git("-C", str(two), "rev-parse", "HEAD"), self.git("rev-parse", "main")
        lp = stages.lane_path(self.ctx, "c1")

        def fly():
            note = lane.run(self.ctx, stages.card(self.ctx, "c1")).note
            return note, self.git("-C", str(lp), "rev-parse", "HEAD")

        note, head = fly()
        self.assertEqual(head, theirs)
        self.assertNotIn("ignored", note)
        for tracked in (True, False):  # the old round's tracking ref still here, then only on the remote
            self.git("worktree", "remove", "--force", str(lp))
            self.git("branch", "-D", "ade/c1")
            if not tracked:
                self.git("update-ref", "-d", "refs/remotes/origin/ade/c1")
            self.land()
            records.append(self.ctx, "card", {"id": "c1", "due": records.today().isoformat()})
            note, head = fly()
            self.assertEqual(head, trunk)
            self.assertIn("ignored origin/ade/c1", note)
            self.assertNotIn("ignored", fly()[0])  # said once
        self.assertEqual(self.git("for-each-ref", "refs/remotes/origin/ade"), "")  # and never fetched

        # Guards the exception: a round held for review since the landing is adopted, but only if its branch is newer than that landing.
        def hold(landed, held):
            self.git("worktree", "remove", "--force", str(lp))
            self.git("branch", "-D", "ade/c1")
            at = lambda h: (datetime.now(timezone.utc) + timedelta(hours=h)).isoformat(timespec="seconds")
            rows = [r for r in records.read(self.ctx) if not (r["type"] == "card" and r.get("status") == "landed") and not r.get("builder")]
            (self.ctx.state / "records.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
            records.append(self.ctx, "card", {"id": "c1", "status": "landed", "commit": "abc", "at": at(landed)})
            records.append(self.ctx, "card", {"id": "c1", "due": records.today().isoformat()})
            records.append(self.ctx, "decision", {"text": "c1 held", "paths": [], "kind": "question", "card": "c1", "builder": "claude", "at": at(held)}, prefix="d")
            return fly()

        note, head = hold(-2, -1)
        self.assertEqual(head, theirs)
        self.assertNotIn("ignored", note)
        for landed, held in ((-1, -2), (1, 2)):  # landed after the hold; held, but the push never replaced the old branch
            note, head = hold(landed, held)
            self.assertEqual(head, trunk)
            self.assertIn("ignored origin/ade/c1", note)

    # Guards the contract: a snooze only delays the card, and a later landing counts from itself, not from the snooze.
    def test_a_snooze_delays_it_the_next_landing_resets_the_date_and_a_one_off_cannot_be_snoozed(self):
        code, out = self.ade("card", "snooze", "c1", "--until", "3d")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.status(2), "landed")
        self.assertEqual(self.status(3), "open")
        self.ade("card", "snooze", "c1", "--until", "30d")
        self.land()
        self.assertEqual(self.status(7), "open")
        # Guards the contract: only a recurring card rests; a one-off card cannot be snoozed out of sight.
        self.ade("card", "add", "one off", "--path", "app/calc.py", "--done", "done")
        code, out = self.ade("card", "snooze", "c2", "--until", "3d")
        self.assertNotEqual(code, 0)
        self.assertIn("card.snooze", out)
        self.assertEqual(records.merged(self.ctx, "card")["c2"]["status"], "open")
