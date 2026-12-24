---
name: verify
description: Check a change to The Form Analyst really works before saying it is done. Runs the tests safely, opens the changed pages on a phone and a desktop with a made-up race card, checks order, blanks and sums, and checks the live site after a deploy. Use after any change to the site's code or pages, before telling the owner it is finished and before putting it live.
---

# Verify

Never tell the owner a change is done until this has been run on the final
code. Passing tests are not enough: the owner once had to point out that a 22%
first starter sat at the bottom of the table while every test passed.

Never run the app or the tests outside `safe.sh`. The cloud environment can hold
the live `DATABASE_URL`. The scripts swap it for a throwaway database, and the
preview refuses every outside call (Ladbrokes prices are made up).

## 1. Look at the pages

```
.claude/skills/verify/scripts/check.sh                       # both race pages and Best Bets
.claude/skills/verify/scripts/check.sh /ml-data '/results/{past}'   # the pages you changed
```

About 30 seconds. The first run also installs Python packages. `{today}` and
`{past}` stand for a meeting still to run and one from yesterday with results.

It fails on: a horse sitting below one with a smaller win chance, a blank score,
price or win %, win chances that do not add up, odds that do not match the win
%, words like `None` or `NaN`, a page that scrolls sideways, script errors and
server errors.

Then **open the pictures and look**, phone first: the owner uses an iPhone. The
"Next to go" bar floats over the middle of some pictures; that is normal. Ask:

- Would a punter understand it at a glance? Is anything crowded, cut off or pointless?
- Does the top of the table make sense next to the Ladbrokes prices?
- Does the page agree with other places that show the same number (Best Bets
  page, its graph, Telegram, ML Data)?

If the made-up card in `scripts/preview.py` does not show your change, add a
race that does. Cover the awkward cases: a scratching, a first starter, nobody
raced before, no price yet, a missing jockey, a big field. Undo a fix for a
moment to see the check fail; a check that cannot fail proves nothing.

The preview uses SQLite. Postgres-only queries come back empty there, so a page
that relies on them needs a read-only check of the real data (`audit/`).

## 2. Run the tests

```
.claude/skills/verify/scripts/tests.sh                                          # all of them, in the background
.claude/skills/verify/scripts/safe.sh python -m pytest tests/test_x.py -q       # one file
```

All of them takes several minutes. Run them on the final code. Add a test for what you changed. Never skip
or weaken a test to get a pass.

## 3. Decide whether it can go live

Follow "Going live" in `CLAUDE.md`.

## 4. After it is live

- Wait until Railway says the web service's new deployment succeeded.
- Check `https://www.theformanalyst.com/login` answers 200 and the logs show no
  new errors. Pages behind the login cannot be opened from here: say so.
- If a scheduled job changed, check its next run did what it should.

## 5. Tell the owner

Short, plain words: what changed, what was checked, what could not be checked.
Send a phone picture when the look changed. If a check failed or was skipped,
say so first.
