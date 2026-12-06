# Handoff notes

Context for whoever picks this up. The README tells you how to *run* CalShoot;
this file tells you what you need to know before *changing* it — the reasoning
behind the odd-looking parts, and the things that cost real debugging to find.

Read this once before touching the code. Most of it is not discoverable from
reading the source.

---

## What this is, and who it serves

A charter business in Miami runs its boat bookings in **TimeTree** — one
calendar per boat, shared with the owner of each boat. TimeTree is where the
bookings actually get made, and that will not change.

CalShoot mirrors those bookings **one way** into Google Calendar, so the
business can see availability in a tool that integrates with everything else.
TimeTree is the source of truth. Google is a read-only reflection of it.

Three separate TimeTree accounts are in play (`luxury`, `party`, `prime`) —
different sets of boats, no overlap. Each is a "profile" with its own session
and sync state. They all feed one Google account.

---

## Current state, as of 2026-11-24

- **21 calendars linked**: luxury 7, party 5, prime 9
- **Running unattended** via a launchd agent every 30 minutes, 180 runs in,
  last exit code 0
- **204 tests**, none of which need credentials
- **~3,000 lines**, of which 755 are the CLI
- Python 3.10 in a venv at `.venv/`

The owner deliberately started with a subset of each account's boats rather
than all of them, to keep the first months understandable. Adding more is
`calshoot link`.

---

## Start here

Read each file next to its test file — the tests are the real documentation.
Easy to hard:

| File | Lines | What it is |
| --- | --- | --- |
| `calshoot/config.py` | 269 | Paths, profiles, calendar naming, log trimming. Mostly declarative. |
| `calshoot/timetree/models.py` | 147 | What a TimeTree booking looks like as data. |
| `calshoot/canary.py` | 125 | Detection for silent API breakage. Pure functions. |
| `calshoot/schedule.py` | 150 | Turning the launchd job on and off, and reading its state. |
| `calshoot/mapping.py` | 266 | Booking → Google event. Timezones, all-day, recurrence. No network. |
| `calshoot/state.py` | 275 | SQLite: links, high-water marks, event id map. |
| `calshoot/timetree/client.py` | 244 | The reverse-engineered API, including the paging trap below. |
| `calshoot/gcal/client.py` | 255 | Google writes, with retry and quota handling. |
| `calshoot/sync.py` | 430 | The engine: what to create, update, delete, skip. |
| `calshoot/cli.py` | 755 | Biggest but shallowest. Command wiring and guards. |

Nothing imports `cli.py` — it is a leaf. The other 2,240 lines have zero CLI
coupling, so a different front end would not require touching them.

---

## Five things that will bite you

These are in rough order of how much time they cost to find.

### 1. TimeTree's `since` parameter means "updated *before*"

`/calendar/<id>/events/sync?since=<ms>` looks like a "changed after" cursor. It
is not. The feed is ordered **newest first**, `since` pages *backwards* into
history, and the `since` value in each response is the **oldest** record in
that batch.

Feed that value back as a change cursor and you get **zero events, forever**.
The first sync looks perfect and every subsequent one silently does nothing.

CalShoot therefore keeps its own high-water mark on `updated_at` and walks
backwards until it crosses it — one request per calendar in the steady state.
See `TimeTreeClient.changed_since` and `tests/test_timetree_client.py`. Do not
"simplify" this back into a cursor.

### 2. Google refresh tokens die in 7 days while the app is in "Testing"

An OAuth consent screen left in **Testing** publishing status issues refresh
tokens that expire after exactly seven days. A scheduled sync then fails every
run with `invalid_grant`.

The fix is a console setting, not code: Google Auth Platform → Audience →
**Publish app**. Publishing does *not* repair an already-issued token, so
re-run `calshoot google-login` afterwards. The "unverified app" warning at
consent time is cosmetic and permanent; formal verification is for apps
serving the public and is not needed here.

### 3. Google caps calendar *creation*, not event writes

Creating calendars hits an undocumented anti-abuse limit — about 38 in one day
before `Calendar usage limits exceeded`, reasons `quotaExceeded`. Event writes
are effectively unlimited by comparison: 1,246 in the same afternoon went
through untouched.

Bulk linking therefore stops partway on a large fleet. That is handled —
`calshoot link --all` skips what is already linked, so re-running the next day
resumes. Do not add retry logic for `quotaExceeded`; waiting seconds does not
help and `GoogleQuotaError` exists to say so.

A sync where nothing changed makes **zero** Google API calls.

### 4. macOS will not run a scheduled job from `~/Documents`

Privacy protection blocks launchd agents from executing anything in
`~/Documents`, `~/Desktop` or `~/Downloads`. The command works perfectly from
a terminal and fails under launchd with `Operation not permitted` — *before*
the tool starts, so the failure notification never fires either.

That is why this lives at `~/Projects/calshoot`. Do not move it back.

A second launchd trap, in the same area: because the plist sits in
`~/Library/LaunchAgents`, launchd loads it again at **every login**. So
`launchctl bootout` stops the job only until the next login — a persistent off
also needs `launchctl disable`, and turning it back on needs `enable` before
`bootstrap`. `calshoot pause` and `calshoot resume` do both halves; see
`schedule.py` and `tests/test_schedule.py`.

### 5. Error code `-426` means access was removed, not a glitch

A calendar returning HTTP 400 with `{"error":{"code":-426,...,"kicked_by":N}}`
means the account was removed from that calendar by its owner — a boat sold or
moved to a different manager. It is permanent, and it repeats every run until
the calendar is unlinked.

Happened in November with two `party` boats. The fix is
`calshoot unlink --profile party <id>`. The error message for this is still
generic; making it name the boat and print the unlink command is an open
improvement (see below).

Minor relative: **XML comments cannot contain two consecutive dashes**, so
flags in `com.calshoot.sync.plist` comments are written without leading
dashes. Validate any edit with `plutil -lint` before loading.

---

## Design decisions worth not undoing

**Google event ids are derived from TimeTree uuids.** Every write is therefore
idempotent: the same booking always produces the same Google event id, so a
second sync updates rather than duplicates. This is what makes the SQLite
database an *optimisation* rather than the source of truth — delete it and the
next run costs a full re-scan but cannot create a single duplicate. Keep this
property.

**The high-water mark only advances on a clean run.** A partial failure is
re-read next time rather than silently skipped. Cheap, because unchanged
events are detected by content hash and cost no Google calls.

**The TimeTree password is never stored.** It is read from a prompt, exchanged
once for a session cookie, and dropped. `login(email, password)` is a plain
function; only `obtain_session()` prompts. This is a deliberate constraint, not
an oversight — see "needs a human" below for what it costs.

**`reset` has four independent guards.** It deletes a Google calendar only if
it still exists, is not the primary calendar, is owned by you, *and* was
created by CalShoot (recorded in the database, or matching the naming
template). There is also a last-resort refusal at the client level, because
`calendars().delete('primary')` does not delete a calendar — it wipes every
event in the account's main one. Do not loosen any of this.

**Path resolution never creates a profile.** `profile_home()` is read-only;
writers call `ensure_profile_home()`. Resolving a path used to `mkdir`, which
meant any command run without `--profile` resurrected an empty `default`
profile forever.

---

## Deliberately not done

**Two-way sync.** Hard to do correctly — conflict resolution, update loops,
delete semantics — and unnecessary, since TimeTree stays the source of truth.
A *warning* when someone edits a synced event in Google would capture most of
the real value for a fraction of the work, and is not built.

**A GUI.** The CLI is fine for the actual usage pattern: setup once, then the
scheduled job does everything. The friction is visibility, not typing.

**Running on a server.** Discussed and deferred. The workload tolerates
downtime almost perfectly (incremental and idempotent — a day offline costs
nothing), so datacenter uptime buys little. A Raspberry Pi was the preferred
option if it ever moves off the Mac, mainly so credentials stay on hardware
the owner controls and the traffic keeps a residential IP.

---

## Working on it safely

```bash
.venv/bin/python -m pytest -q          # 204 tests, no credentials needed
calshoot sync --future-only --dry-run  # reports changes, writes nothing
calshoot doctor                        # reads everything, writes nothing
```

`--dry-run` and `doctor` are the two commands that cannot damage anything.
Reach for them first.

Every destructive path is guarded: `reset` previews unless given `--yes`,
`unlink` never touches Google, and `--full` is safe because deterministic ids
mean a re-scan converges rather than duplicates.

The mapping layer (`mapping.py`) is pure and has the densest tests. If you are
changing how bookings translate to events, that is where to work, and
`tests/test_mapping.py` will tell you immediately if you break a timezone or
an all-day boundary.

---

## What needs a human, forever

**The TimeTree session expires.** Google's token refreshes itself indefinitely
once the app is published; TimeTree's session cookie does not, and renewing it
means typing a password. When it dies, the scheduled run fails into the log and
posts a macOS notification; the fix is `calshoot login`.

The only way to automate this is to store the password somewhere the tool can
read it. That was a deliberate decision not to, because that account holds
three businesses' worth of customer bookings. If the project ever moves to a
server, this is the decision that has to be revisited, and it should be a
conscious one.

---

## Ideas not yet built

Roughly in order of value:

1. **A clearer `-426` message** — name the boat, print the unlink command.
   Small, and the situation recurs as boats change managers.
2. **Sharing calendars with staff** — the Google calendars currently live only
   in the owner's account. Google's ACL API would let `calshoot share` grant
   read access across every linked calendar at once. This is the biggest
   unrealised business value.
3. **Field control** — if calendars get shared, booking notes may contain
   customer names, phone numbers and prices. "Sync title and time only" should
   land alongside sharing, not after it.
4. **A `calshoot health` command** — one answer to "is this working?", rather
   than inferring it from log output.
5. **Recovery notifications** — you are told when it breaks, not when it
   recovers.

---

## A standing caution

This depends on endpoints TimeTree does not document or support. The official
API was shut down on 2023-12-22 and `developers.timetreeapp.com` now redirects
to the termination notice, so there is no supported alternative — this was
checked, not assumed.

Those endpoints can change without warning. `canary.py` exists for exactly
that: it verifies payload shape on every sync and refuses a calendar rather
than writing nonsense, and it warns if nothing changes anywhere for three days
on the theory that total silence is how a broken scraper presents itself.

Treat a canary warning as real until proven otherwise.
