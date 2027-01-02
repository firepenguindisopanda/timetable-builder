# CELCAT Timetable Extraction

This FastAPI server exposes timetable extraction, download, evaluation, and **LLM-powered calibration** workflows as HTTP endpoints.

> **Coming back to this project?** Read [STATUS.md](STATUS.md) first. It records
> what is deployed, what was last verified, and what to do when UWI next
> republishes the timetable. This file is the reference manual.

## Running the Application

Start the server with Uvicorn:

```bash
uv run uvicorn main:app --reload --port 8000
```

## Interactive API Docs

Once running, view the interactive documentation at:
- Swagger UI: http://localhost:8000/docs
- ReDoc: http://localhost:8000/redoc

---

## Configuration

Only one setting is needed to serve the timetable. The rest belong to the
optional LLM calibration feature and can be left out of a deployment that does
not use it.

| Variable | Needed for | Required? |
|----------|-----------|-----------|
| `DATABASE_URL` | Everything: the explorer, the warehouse, the CLI | **Yes** |
| `LOG_LEVEL`, `LOG_FORMAT` | Logging verbosity and JSON output | No, defaults are sane |
| `CORS_ALLOW_ORIGINS` | Comma-separated list of other sites allowed to call the API from a browser; none by default | No |
| `HIDDEN_TERMS` | Term slugs to keep off the site while loaded, e.g. `2026-27-s2` (see [Terms and sources](#terms-and-sources)) | No |
| `HIDDEN_PAGES` | Explorer sections to take off the site; `clashes` is the only one (see [Keeping the database asleep](#keeping-the-database-asleep)) | No |
| `ADMIN_API_KEY` | Unlocking the admin endpoints | Only if you want them |
| `MONGODB_URI`, `MONGODB_DB_NAME` | Storing LLM-generated per-course extraction configs | Only for calibration |
| `NVIDIA_API_KEY`, `NVIDIA_BASE_URL`, `NVIDIA_MODEL` | The vision model that generates those configs | Only for calibration |

### Why MongoDB and NVIDIA are in `.env.example`

They serve the **calibration** workflow only, which is an admin tool for
teaching the deterministic extractor about an awkward PDF layout. Nothing on
the student-facing path touches either one:

- **NVIDIA NIM** is called from `/admin/calibrate` and the calibration CLI, and
  nowhere else. Its imports are inside those endpoints, so the module is never
  loaded unless you call them.
- **MongoDB** stores the configs calibration produces. The extractor reads one
  only when a `course_code` is passed to `extract_timetable()`, and neither the
  warehouse loader nor the explorer passes one. The client is also lazy, so
  importing the app does not open a connection.

A deployment that serves `/explore` and loads the warehouse therefore needs
`DATABASE_URL` and nothing else. Leaving the Mongo and NVIDIA values unset is
safe; the calibration endpoints will fail cleanly if called, and no other route
is affected.

### What is public and what is not

Everything under `/explore` is public, read-only and safe to expose. So is the
`/extract` upload, which parses a PDF the caller supplies and keeps nothing.

These take a path on the server or make it fetch from UWI, so they require
`X-API-Key`:

| Endpoint | Why it is guarded |
|----------|-------------------|
| `POST /extract/batch` | Reads a directory the caller names |
| `POST /evaluate` | Reads a directory the caller names |
| `POST /download` | Makes the server pull up to 1,600 files from UWI |
| `POST /admin/*` | Calibration and config management |

**Leaving `ADMIN_API_KEY` unset closes them rather than opening them.** They
answer `503` with a message naming the missing setting, which is what a
deployment serving only the public timetable should do: those workflows need
the PDF corpus and write access anyway, so they cannot work in the cloud.

CORS allows cross-origin reads by default (the timetable is public data) but
never with credentials. Nothing authenticates by cookie, so a credentialed
cross-origin request is neither needed nor safe. Narrow it with
`CORS_ALLOW_ORIGINS=https://one.example,https://two.example`.

### Connection pooling

The explorer holds a small read-only pool that validates a connection before
lending it out (`check=ConnectionPool.check_connection`), and retires
connections after 120s idle. Managed Postgres services (Neon, Supabase, RDS
behind a proxy) close idle connections without notifying the client, so without
that check the first page view after a quiet spell fails with
`SSL connection has been closed unexpectedly` and then works on refresh.

---

## Validating a New Semester

CELCAT's layout and text conventions drift between semesters, and the failures
are usually silent - a whole day of classes landing on the wrong row - rather
than a crash. After each semester's PDFs are published, download them and run
the corpus validator:

```bash
# Fetch every course PDF for the new semester
uv run python -m timetable_extractor.download --all

# Extract all of them and check the results
uv run python validate_corpus.py
```

The validator cross-references extracted rooms and course codes against the
authoritative lists in `finder.xml` (downloaded automatically) and reports:

- files that crashed or produced no entries
- per-field coverage, flagging `day` / `start_time` / `end_time` as required
- sanity checks: invalid days, malformed or inverted times, blocks that merged
  two sessions together, and courses whose code doesn't match the PDF's module
- **course codes that the registry doesn't publish** - a code invented out of
  stray text creates a phantom course and splits a real course's timetable in
  two. Codes that resolve only after repair (wrapped mid-word, or with a staff
  name glued on) are reported separately as a warning, since the loader snaps
  those back onto the published code
- rooms that don't appear in the official room registry

Add `--include-subdirs` to validate the staff and room PDFs too, which is the
same corpus the database loads, and `--source NAME` to validate a source
other than the root one (see [Terms and sources](#terms-and-sources)).

It also checks the term. The index title must name one (`term_unparsed`
otherwise) and no PDF's heading may name another (`term_mismatch`); both fail
the gate. A term missing from the calendar (`term_not_in_calendar`) or a class
past its teaching weeks (`week_beyond_term`) is reported for you to judge.

It exits non-zero when a required field drops below `--fail-under` (default
99%) or any sanity check fails, so it can gate CI:

```bash
uv run python validate_corpus.py --fail-under 99 --json report.json
```

Run `uv run pytest` alongside it - the unit tests pin the PDF text conventions
(week formats, day labels, room names, activity types) that tend to shift.

---

## Timetable Warehouse (Postgres)

The site publishes three views of the same timetable - one PDF per course, per
room and per staff member. Loading all three and merging them yields a far
richer dataset than any single view: course PDFs name the room, room PDFs name
the teacher, and a session confirmed by several PDFs is more trustworthy than
one seen once.

Set `DATABASE_URL` in `.env`, then:

```bash
# Download every resource type (1,082 courses + 336 staff + 210 rooms)
uv run python -m timetable_extractor.download --all
uv run python -m timetable_extractor.download --all --type staff --out-dir downloaded_pdfs/staff
uv run python -m timetable_extractor.download --all --type room  --out-dir downloaded_pdfs/rooms

uv run python -m timetable_extractor.database.cli init   # create schema
uv run python -m timetable_extractor.database.cli load   # extract + load
uv run python -m timetable_extractor.database.cli stats
```

### Querying

```bash
uv run python -m timetable_extractor.database.cli course COMP2601
uv run python -m timetable_extractor.database.cli room "Daaga Auditorium"
uv run python -m timetable_extractor.database.cli free-rooms Monday 10:00 12:00 --week 3
uv run python -m timetable_extractor.database.cli clashes "COMP 2605" "COMP 2611"
uv run python -m timetable_extractor.database.cli staff-load
```

Clash detection is week-aware. Two classes only collide if they overlap in
time *and* share a teaching week, so a lecture in W1-W6,W8-W12 and its W7
relocation are correctly reported as clashing in different weeks.

### Schema

`timetable_extractor/database/schema.sql`, with the reasoning in comments.

| Table | Holds |
|-------|-------|
| `publications` | One row per republish of the site, keyed by the XML's hash |
| `sync_runs` | Every update check, including no-ops - the update history |
| `resources` | The finder.xml index (courses, staff, rooms) |
| `courses` / `staff` / `rooms` | Normalised entities |
| `pdf_files` | Per-file ETag, Last-Modified and content hash |
| `sessions` | The fact table, one row per class per publication |
| `session_staff` / `session_sources` | Who teaches it; which PDFs confirmed it |

Sessions are stored *per publication* rather than overwritten, so successive
loads accumulate history and republishes can be diffed. Each publication
carries its term (`academic_year`, `semester`) and a `stage`, `inspection` or
`final`. The `term_publication` view is each term's current publication (a
final timetable outranks an inspection copy, then the newest wins), and
`term_sessions` flattens it for everyday queries. `current_sessions` and
`latest_publication` predate terms and stay pinned to semester 1 2026/27;
nothing outside the schema reads them.

### Terms and sources

A **term** is an academic year and a semester, written as a slug in URLs:
`2026-27-s1`, `2026-27-s2`. The loader reads it from the index title
(`Semester_I_2026_2027`, `Inspection_Sem_2_2026_2027`), not from the date, and
a title starting `Inspection` makes the publication an inspection copy, a draft
UWI publishes for checking. Each term's dates are typed in from UWI's academic
calendar as a row of `TERMS` in `timetable_extractor/database/weeks.py`: week
1's Monday, the number of teaching weeks (12 for semester 1 2026/27, 13 for
semester 2), the last teaching day and the exams. A new term needs its row
before its first publication.

A **source** is one CELCAT publication address with its own `finder.xml`, in
`constants.SOURCES`. `root` is the live timetable and keeps the original
paths (`downloaded_pdfs/`, `finder.xml`, `withdrawn_pdfs/`). `s2-inspection`
is UWI's semester 2 inspection copy, at an address of its own, kept under
`sources/s2-inspection/`. The two share hundreds of PDF names with different
contents, which is why each source has its own folder.

```bash
uv run python -m timetable_extractor.sync pull --source s2-inspection
uv run python validate_corpus.py --source s2-inspection --include-subdirs
uv run python -m timetable_extractor.database.cli load --source s2-inspection
uv run python -m timetable_extractor.database.cli course "COMP 2601" --term 2026-27-s2
```

`--source` defaults to `root`. Read commands take `--term` and default, as the
site does, to the earliest held term whose teaching has not ended, else the
newest. The CLI does not read `HIDDEN_TERMS`, so on a machine holding semester
2 it defaults to semester 2 even while the site hides it. A load's diff and its carried weeks come from the previous
publication **of the same term**, so the final semester 2 timetable is diffed
against its inspection copy and never against semester 1.

`HIDDEN_TERMS` keeps a loaded term off the site: it is not in the switch,
cannot be the default, `?term=` to it is a 404, and the comparison does not
offer it. Production hid semester 2 this way while it was a draft, and has not
set the variable since 22 December 2026. The republish runbook in `STATUS.md` covers a sync per source, adding a
term, and retiring a source.

### Keeping the database asleep

Neon bills for the time the database is awake, and it sleeps after five idle
minutes. Pages already in memory are served without it, and the site asks
whether the timetable has changed at most every six hours. After a load, tell
the live site to look again, or the new timetable can take that long to show:

```powershell
Invoke-RestMethod -Method Post -Uri "https://celcat-timetable-extraction.fastapicloud.dev/admin/refresh" -Headers @{ "X-API-Key" = $env:ADMIN_API_KEY }
```

`HIDDEN_PAGES=clashes` takes the clash pages and every link to them off the
site. They answer 404 without reading the database, and the log names the
User-Agent that asked. Unset it to bring them back.

---

## Observability

### The failure this is built around

CELCAT layout drift does not crash the extractor, it moves classes. The worked
example is `deW`: `Wed` reversed was missing from `REVERSED_DAYS`, so in about
one PDF in five no Wednesday row was built. `y_to_day` then fell back to the
nearest band above and filed that day's classes under **Tuesday**. Nothing
raised, no field was empty, every PDF looked individually fine. The only
symptom was a corpus-wide day histogram reading Tuesday 1,294 / Wednesday 567.

So the questions the telemetry answers are:

1. Did this extraction silently misfile anything?
2. Which PDFs produced nothing, or dropped a page?
3. Is the published layout drifting from what the parser expects?
4. For the explorer: is a page slow, and is it the database or the render?

### Extraction findings

`extract_timetable()` returns a `diagnostics` block alongside the entries and
logs one warning per finding. The four in `CORRUPTING_FINDINGS` mean a class
may be on the wrong day:

| Finding | Meaning |
|---------|---------|
| `day_label_unmatched` | A left-column word that looks like a day label but is not in the table. **This is the signal that catches the next `deW`.** |
| `day_band_missing` | A row-sized gap between two day bands: a day nobody claimed |
| `day_fallback_used` | A block sat in no row and was placed by proximity instead |
| `day_unknown` | No day bands at all on the page |
| `day_bands_without_rules` | No grid lines, so every block is positioned by guesswork (not corrupting on its own) |
| `time_header_missing` | A page was skipped entirely - every class on it was dropped |
| `no_entries` | The PDF parsed but yielded nothing |

`validate_corpus.py` aggregates these across the corpus, prints samples, and
**exits non-zero** on any corrupting finding - so the CI gate that already
guards field coverage now also guards day placement.

It also computes the weekday skew directly: if the busiest weekday carries more
than `DAY_SKEW_THRESHOLD` (1.8x) the median weekday's classes, the run fails.
That single number is what the `deW` bug looked like from the outside.

### Structured logs

`timetable_extractor/observability.py` provides JSON logging with a correlation
id on every line.

```bash
LOG_FORMAT=json LOG_LEVEL=info uv run uvicorn main:app --port 8000
```

```json
{"ts":"2026-08-09T20:14:02.881Z","level":"warning","logger":"timetable_extractor.extract",
 "event":"extract.day_label_unmatched","correlation_id":"3f9c1a2b4d5e",
 "source":"m104178.pdf","count":1,"samples":[{"text":"deW","y":275.4}]}
```

Every HTTP request gets an id (honouring an inbound `X-Request-ID`, echoed on
the response), and is logged with its route template, status and duration.
Static assets log at debug so they do not bury anything. Explorer queries log
their duration, at info once past `SLOW_QUERY_MS`.

Set `LOG_FORMAT=json` in production and leave it unset for readable CLI output.
Each `request` line then also says what the visitor calls itself
(`user_agent`) and how many database reads the page took (`db_reads`, `db_ms`).

### What woke the database

FastAPI Cloud keeps about a day of logs and returns at most 1,000 lines at a
time. This saves them under `logs/` and reports each visit that woke Neon, the
busiest pages and likely scrapers. It reads logs only, so running it does not
wake the database. It needs `uv run fastapi login`, and at least one run a day
to miss nothing.

```bash
uv run python -m timetable_extractor.site_logs            # fetch and report on the last day
uv run python -m timetable_extractor.site_logs --days 7   # report on a week
uv run python -m timetable_extractor.site_logs --no-fetch --find /explore/staff
```

`logs/` holds visitors' IP addresses: git ignores it, and files older than 30
days are deleted.

### Data health endpoint

`GET /explore/ops.json` - aggregates only, no credentials needed:

```json
{
  "status": "degraded",
  "problems": ["Tuesday has 2.28x the median weekday's classes, which usually
                means a day label was not recognised..."],
  "freshness": {"status": "current", "...": "..."},
  "day_distribution": {"skew_ratio": 2.28, "skewed": true, "...": "..."},
  "cache": {"courses": {"hits": 41, "misses": 1, "hit_rate": 0.976}}
}
```

`status` is `ok` or `degraded`. It is symptom-based on purpose: it reports
"classes are probably on the wrong day" and "the data is stale", both of which
a student would feel, rather than CPU or pool internals.

### After changing the extractor

Sessions are keyed on their content, so a parser fix that moves a class to a
different day inserts a corrected row **without** removing the wrong one,
leaving the class on both days. Re-load with `--replace`:

```bash
uv run python -m timetable_extractor.database.cli load --replace
```

The old sessions are cleared in the same transaction as the insert, so the live
site keeps serving them until the re-extraction commits.

### Weeks that have passed

CELCAT exports each timetable from the current teaching week on, and says so in
every PDF title: `(Wks W2-W12)` in week 2. `load` reads that horizon and takes
each session's earlier weeks back from the term's previous publication's
sitting in the same slot, so a W1-W12 class stays W1-W12 all semester instead of losing a
week per republish. It prints what it did:

```
Weeks from   : W2  (past weeks carried onto 2790 sessions)
```

A class with no earlier sitting in its slot — new, or moved — keeps what the
PDF prints. `past_weeks_ambiguous` is logged when several earlier sittings
could be the source and none matches exactly; those are left as printed.
`export_horizon_mixed` means the PDFs in one pull disagree on the horizon.
The logic and its reasons are in `timetable_extractor/database/horizon.py`.

---

## The Timetable Explorer

`/explore` is the student-facing, read-only view of the warehouse. It writes
nothing and reads only `term_sessions` and `term_publication`, so it is safe to
expose while the extraction tools stay behind the admin key.

Every page reads one term. With no `?term=` it is the default term, and
links carry `?term=` only when the reader chose another, so the default
term's addresses never change. While more than one term is held, a strip
under the rail switches term, and says once when the term shown is an
inspection copy. An unknown or hidden term is a 404, never the default term
passed off as the one asked for.

| Path | Shows |
|------|-------|
| `/explore` | Campus heat grid, search over every course, room and lecturer |
| `/explore/course/{code}` | One course: its week grid and every session |
| `/explore/rooms`, `/explore/room/{code}` | Rooms and what is booked in them |
| `/explore/staff`, `/explore/staff/{name}` | Lecturers and their teaching week |
| `/explore/free-rooms?day=&start=&end=&week=` | Rooms with no class timetabled in a window, by building, and until when |
| `/explore/changes` | What moved in the term's latest republish |
| `/explore/compare?a=&b=&at=` | Two terms side by side (`at` is `first` or `current`): how busy each is, when, and how the mix differs. Linked from the heat card and the term switch while two terms are held |

Course codes are normalised, so `/explore/course/comp2601` and
`/explore/course/COMP%202601` both resolve.

### Free rooms

Opens on the hour starting now in the current teaching week (evenings roll to
8am the next day). "Free" means **no class is timetabled**, never that the
room is open, and the page says so. `timetable_extractor/database/free_rooms.py`
narrows the rooms to ones a student could use:

| Rule | Why |
|---|---|
| Only rooms in the current registry | Only those have a room PDF of their own, so a complete list of bookings. A room named only in course PDFs looks free whenever we hold no course that books it |
| Only rooms with at least one class this publication | 7 registry rooms are never timetabled (the ENG Undercroft, the Pan Theatre). Not ones we can vouch for |
| No placeholders, no `Remote Teaching` | Not places anyone can sit |
| Codes compared with whitespace collapsed | The registry writes `FHE CLL  Room  9`, the bookings `FHE CLL Room 9`; exact matching dropped 22 rooms, most of them CLL |
| Couva Teaching Facility listed last, apart, and not counted in the headline | It is off campus |
| A booking that only touches the window does not make a room busy | A class ending at 10 leaves the room free from 10 |
| Cached per day and week | At most 7 x 12 entries, whatever windows are asked for |

"My week" in the builder links each gap of two hours or more to this page for
that day, time and week.

The CLI's `free-rooms` command (`queries.free_rooms`) predates these rules and
still lists every room.

### Freshness

Every page carries a provenance rail showing three separate timestamps, because
they answer different questions:

* **UWI published** - `publications.published_at`, the date on the source
* **Imported** - `publications.discovered_at`, when we loaded it
* **Checked** - the most recent `sync_runs.started_at`, when we last asked

Showing only the first cannot distinguish "UWI has not changed it" from "we
stopped looking three weeks ago". The rail turns amber when the last check is
over two days old, and calls out the case where a check *detected* a change
that has not been imported yet - the one situation where the page is knowingly
behind. That state clears once `sync pull` and `database.cli load` have run.

### Teaching weeks

The explorer is built around the week band. A class is not "Monday 09:00" but
"Monday 09:00, weeks 2, 4, 6, 8, 10, 12", and the meter beside every session shows
exactly that, one segment per teaching week of the term (12 in semester 1
2026/27, 13 in semester 2) - fortnightly labs read as a comb, a one-week
relocation as a single mark. The same segments are the week filter on the
landing page.

### Caching and load

The course index (about 1,100 rows) is served once as JSON and filtered in the
browser, so typing costs no requests; it gzips to roughly 44 KB. Aggregate
queries sit behind a 5-minute in-process cache, and the explorer holds its own
small read-only connection pool. After reloading the warehouse, call
`explore_router.clear_cache()` or restart the server to publish the new data
immediately.

---

## The Timetable Builder

`/calendar` builds a student's timetable, and there are two ways in. Both stay,
because they answer different problems.

| Mode | For | Source |
|------|-----|--------|
| **Pick your courses** | Anyone on the published timetable | The warehouse, via the API below |
| **Upload timetable PDFs** | A course UWI has not published, a draft PDF, or no network at all | `POST /extract` |

Both produce the same in-memory shape, so a student can pick five courses and
upload a PDF for a sixth, and everything downstream (dragging to another
stream, the conflict panel, undo and redo, persistence) treats them alike. The
chooser appears only while the calendar is empty; after that the two become
"Add courses" and "Add a PDF".

The picker needs the network. Upload does not, and neither does a saved
timetable: loading one issues no request to the warehouse at all.

Courses can be added one at a time, by ticking several in the search results,
or by pasting a list. However many arrive, a batch is **one operation**: one
Ctrl+Z takes the whole thing back.

### Reading a pasted list

A student has their courses off a registration screenshot or a WhatsApp
message, so the separators are whatever they were that day. Commas, semicolons
and newlines split first. Whitespace cannot, because `CAPE BIOL` and
`FOUN 1001 (FULL & PART-TIME)` are single published codes with spaces in them,
so a line without separators is walked greedily against the published index,
longest match first. The lookahead comes from the data: the longest published
code is five words.

Anything unrecognised is shown rather than dropped, with consecutive stray
words reported as the run they came from, so a sentence at the top of a list is
one complaint and not one per word.

### What counts as one class

**A student attends one lecture, one lab and one tutorial per course per
week.** Every sitting CELCAT publishes under an activity type is therefore a
choice, not an obligation, and a course puts one block per type on the grid.

That rule is institutional and is not visible in the data. Nothing in the
publication distinguishes "the same lecture offered five times" from "five
different lectures", and both readings are internally consistent, so
`assets/js/option-groups.js` states the rule rather than inferring one. An
earlier version tried to infer it from stream labels and time overlaps, and put
17 blocks on a five-course timetable that should hold 10.

A course that genuinely runs more than one of a type in a week is the
exception, and the student splits the group to say so. The correction is saved
per course.

A placement the student made by hand is **pinned**, and nothing moves a pinned
placement afterwards: not adding a course, not the bulk pass, not
"Re-optimise".

### Clashes

Two classes collide only if they overlap in time **and** share a teaching week,
so a lecture in weeks 2 to 12 and its week 10 relocation are not a clash. The
panel splits what it finds, because the two kinds ask different things:

* **Can be fixed** offers a button naming where the class would go. A fix is
  offered only when moving one side lowers the *total* number of clashes, and
  never by moving something pinned. Applying one pins the result.
* **Cannot be avoided** says why: nothing else is published, every alternative
  runs into something else, or both sides are where the student put them.

### One term per page

The builder holds one term at a time: `/calendar?term=2026-27-s2`. Every
request it makes carries the term, and a switch under the title moves to the
other one while two are held. Saved state (`celcat_timetable_v4`) keeps one
timetable per term, so building semester 2 leaves semester 1 as it was. A page
opened with no term moves a returning student to the term they last used,
which is why the switch's links always name their term. A v3 timetable from
before terms migrates into the term of its publication.

### Sharing, and a republished timetable

"Share" copies `/calendar?codes=COMP%201601,BIOL%201262`. Only the codes
travel, so the recipient's copy is placed against current data rather than
against a snapshot of someone else's week. Uploaded courses cannot be shared
this way, since the PDF is on the sender's machine.

A saved timetable records the publication it was built against. On load it asks
`/explore/ops.json` which publication is current, and offers to update if they
differ. Every republish gives every session a new row id, so updating matches
each placement to its class by **slot** (type, day, times, room, stream,
weeks; `assets/js/slot-identity.js`) rather than by id. A class whose room or
weeks changed, or that moved when it was the only one of its type to move, is
followed and keeps its pin. One that cannot be told apart is placed again and
counted as moved. A course the new publication no longer carries is kept,
marked stale rather than deleted.

### Calendar subscription

"Add to calendar" offers a subscription link as well as the `.ics` download:

```
GET /api/timetable/calendar.ics?t=<token>
```

Nothing is stored server-side. The token is the timetable: `base64url` of
`1|<publicationId>|<code>:<slot hash>,...[!<removed type>,...];...`, made by
`assets/js/subscription-link.js` and read by
`timetable_extractor/subscription.py` (SUBSCRIPTION-FEED-SPEC.md). Each fetch
resolves the choices against the current publication with the browser's own
slot rules, reading the token's own publication to follow a class that moved.
What cannot be resolved becomes an all-day note in the calendar rather than a
guess. Every exam on the courses is included, so new exams arrive by themselves.

| Behaviour | Why |
|---|---|
| Same rules as the browser, held to `tests/fixtures/slot_resolution.json` | A phone and a browser must not disagree about which lab a student takes |
| Calendar text matches the download byte for byte (`tests/fixtures/ics_golden.ics`) | `timetable_extractor/ics.py` ports `ics-export.js`, since calendar servers run no JavaScript |
| `DTSTAMP` is the publication's time; `ETag` is the body's hash | The same publication always gives the same bytes, so `If-None-Match` gets a 304 |
| `REFRESH-INTERVAL` and `Cache-Control` are 6 hours | UWI republished ten times in nine weeks; Google takes 8 to 24 hours whatever it is told |
| A bad token is a plain-text 400; unknown dates or no database is a 503 | Calendar apps keep their last good copy through a 503 |
| Only publications the warehouse holds are read | A token cannot make the server query arbitrary ids |
| The token is redacted from uvicorn's access log | It is a course list, logged next to an IP address (`RedactPrivateQueries`) |

The link changes when the timetable does, so the page remembers what the
student subscribed to (`subscribedBody` in v3 saved state) and says when the
timetable has moved on from it. A republish the feed can follow does not count.

### The API it reads

A public, read-only endpoint, which lives in `explore_router.py` alongside the
explorer so that both share a single connection pool and cache.

```
GET /api/timetable/sessions?codes=COMP%201601,COMP%202601
```

```json
{
  "publicationId": 1,
  "courses": [{
    "code": "COMP 1601",
    "title": "Computer Programming I",
    "faculty": "Science & Technology",
    "department": "DCIT",
    "sessions": [{
      "sessionId": 19171, "type": "Lab", "day": "Monday",
      "startTime": "10:00", "endTime": "12:00", "room": "FST CSL1",
      "staff": [], "streamLabel": "L1",
      "weeks": [1,2,3,4,5,6,7,8,9,10,11,12], "weeksRaw": "W1-W12",
      "sourceCount": 2
    }]
  }],
  "notFound": []
}
```

Session field names are camelCase, unlike the rest of the database layer,
because these rows are handed to the browser's `computeStreamId` unchanged. A
class picked from the warehouse and the same class extracted from a PDF have to
compute the same stream id or they become two courses.

| Behaviour | Why |
|---|---|
| One class held in several rooms comes back as **one session** whose `room` lists them all (`"ENG MD3; JFK AUD"`) | The warehouse stores a session per room, and the builder offered them as alternatives. Only rooms from the same PDF block merge: parallel groups published as separate blocks stay separate sessions (`merge_block_rooms`) |
| Codes are separated by **commas only** | `CAPE BIOL` and `FOUN 1001 (FULL & PART-TIME)` contain spaces of their own |
| An unknown code lands in `notFound`, not a 404 | A list pasted off a registration screenshot is expected to be mixed, and the codes that did resolve are still worth having |
| At most **40 codes** per request | A semester is six or seven. The cap makes a pasted list of hundreds the caller's job to batch |
| Sessions cached **per course** | Adding a seventh course issues one query for that course, not seven |
| `weeks` is the expanded array | The conflict engine intersects teaching weeks, so a bitmask would not do |
| `publicationId` is returned | A saved timetable can tell that the warehouse was reloaded underneath it |

### Course codes are resolved, not normalised

`normalise_course_code` assumes every code is the `SUBJ 1234` shape, and
several published codes are not. It turns the hyphen in
`FOUN 1001 (FULL & PART-TIME)` into a space, and splits `WW101` and `GW101` at
the first digit. None of those results is a code the university publishes, so
matching on that output alone reports real courses as missing.

Resolution therefore tries what the caller wrote first, ignoring case and
spacing, and only falls back to the normalised form, which is what still
accepts the hyphen-separated `comp-2601` the explorer's URLs allow. All 1,082
published codes round-trip.

Both live in `timetable_extractor/database/courses.py`, next to the code
repair that runs during extraction, in two forms:

| Function | For |
|----------|-----|
| `resolve_published_code(raw, index)` | Bulk. Matches against an index built once, which is what the timetable API uses for up to 40 codes at a time |
| `find_published_code(cursor, raw)` | One at a time. Matches in SQL, so a single course page does not pull all 1,082 codes across to build an index it uses once |

`/explore/course/{code}` and the `cli course` command both go through the
second one. Before they did, `/explore/course/WW101` answered 404 and
`cli course COMP2601` printed nothing, which is the spelling this README
uses.

---

## Detecting Updates

UWI republishes the whole site in one batch. The server sends `Last-Modified`
and `ETag` on every file and honours conditional requests, so checking costs
one `304` per file instead of a download.

```bash
uv run python -m timetable_extractor.sync check     # has any source changed?
uv run python -m timetable_extractor.sync pull      # re-download only what changed (root)
uv run python -m timetable_extractor.sync history   # what we have observed
```

`check` with no `--source` checks every source, prints a block for each, and
exits `10` when any was republished and `0` when none was. A source whose
`finder.xml` is a 404 is reported as `GONE`, not as a failure. `pull` and
`load` act on one source at a time, so a scheduler checks each by name:

```bash
# Every morning: pull and reload each source that changed.
for source in root s2-inspection; do
  uv run python -m timetable_extractor.sync check --source "$source" --quiet
  if [ $? -eq 10 ]; then
    uv run python -m timetable_extractor.sync pull --source "$source" &&
    uv run python -m timetable_extractor.database.cli load --source "$source"
  fi
done
```

This skips the gate and the withdrawn sweep, which the runbook in `STATUS.md`
does by hand; read it before automating a load.

The server exposes only its *current* `Last-Modified` - there is no history
endpoint - so `sync_runs` and `publications` are the only place a record of
past updates can accumulate. Run the check on a schedule and the history
builds itself.

---

## LLM Calibration Module

The calibration module uses an LLM (NVIDIA NIM vision models) as an **admin calibration tool** to analyze CELCAT timetable PDFs and generate course-specific extraction configurations. These configs are stored in MongoDB and loaded by the deterministic extractor for improved accuracy on subsequent extractions.


### Prerequisites

1. **MongoDB Atlas** - Create a free cluster and get your connection URI
2. **NVIDIA API Key** - Get a free API key from [NVIDIA NIM](https://build.nvidia.com/explore/discover)
3. **Environment setup** - Copy `.env.example` to `.env` and fill in:

```bash
# MongoDB Atlas
MONGODB_URI=mongodb+srv://<user>:<pass>@cluster0.jiwv0.mongodb.net/
MONGODB_DB_NAME=timetable_calibration

# LLM Provider (NVIDIA NIM)
NVIDIA_API_KEY=nvapi-<your-key>
NVIDIA_BASE_URL=https://ai.api.nvidia.com/v1/gr/meta/llama-3.2-90b-vision-instruct/chat/completions
NVIDIA_MODEL=meta/llama-3.2-90b-vision-instruct

# Admin Auth
ADMIN_API_KEY=<generate-a-random-key>
```

### CLI Usage

The calibration module provides a CLI accessible via `uv run python -m timetable_extractor.calibration.cli`:

```bash
# Run calibration on a PDF (extraction -> config generation -> report)
uv run python -m timetable_extractor.calibration.cli calibrate \
    --pdf path/to/timetable.pdf \
    --course-code COSC1111

# List calibration sessions
uv run python -m timetable_extractor.calibration.cli list-sessions

# View session details
uv run python -m timetable_extractor.calibration.cli get-session <session-id>

# List generated configs
uv run python -m timetable_extractor.calibration.cli list-configs

# Promote a draft config to active (so the deterministic extractor uses it)
uv run python -m timetable_extractor.calibration.cli activate-config <config-id>
```

### Admin API Endpoints

All admin endpoints require an `X-API-Key` header matching your `ADMIN_API_KEY` env var.

| Method | Path | Description |
|--------|------|-------------|
| POST | `/admin/calibrate` | Upload a PDF and run calibration (multipart: `file` + `course_code`) |
| GET | `/admin/sessions` | List calibration sessions (optional `course_code` filter) |
| GET | `/admin/sessions/{id}` | Get session details and report |
| GET | `/admin/configs` | List course configs (filter by `status`/`course_code`) |
| POST | `/admin/configs/{id}/activate` | Promote a draft config to active |

### How It Works

1. **Admin** uploads or provides a PDF of a CELCAT timetable for a specific course
2. **LLM Provider** (default: NVIDIA NIM vision model) analyzes the PDF in two phases:
   - **Phase 1 - Extraction**: The LLM extracts timetable entries (course name, day, time, room, activity type) from the PDF
   - **Phase 2 - Config Generation**: The LLM analyzes the layout structure (day columns, time slots, page regions, text patterns) and generates a structured configuration
3. **Config Generator** saves the configuration to MongoDB as a `draft` config
4. **Report Generator** produces a markdown report including pattern discovery, anomalies, and recommendations
5. **Admin** reviews the report and promotes the config to `active` via CLI or API
6. **Deterministic Extractor** automatically loads the active config when processing PDFs for that course code

### Provider System

The LLM provider is swappable. Implement the `LLMProvider` protocol (defined in `timetable_extractor/calibration/providers/base.py`) with two methods:

- `extract_timetable(pdf_path: str) -> dict` - Extract timetable data from the PDF
- `generate_config(pdf_path: str, extraction: dict) -> dict` - Generate config from extraction
