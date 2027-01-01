# Withdrawn timetables

Resources UWI has published in the past and has since removed from
`finder.xml`. **They cannot be re-downloaded**, which is why they are kept
here rather than deleted.

This directory is deliberately a sibling of `downloaded_pdfs/` rather than a
subdirectory of it. `validate_corpus.py` and `database.cli load` both scan
`downloaded_pdfs` and would otherwise read these files, which is exactly the
failure that put them here.

## Why they matter

`sync pull` walks the links in the current `finder.xml`, so a resource UWI
withdraws is never re-fetched and never deleted. It simply stays on disk,
frozen at the last version pulled, and the next load reads it as though it
were still published.

On the 14 August 2026 republish that meant 1,638 PDFs on disk against a
1,630-entry registry. The eight strays still carried the previous semester
label (`Semester_1_TT2026_2027` against the new `Semester_I_2026_2027`), and
`validate_corpus.py` failed on their course codes being absent from the
registry — which is the gate doing its job.

## What is here

### Withdrawn between the publications of 18 December and 23 December 2026

| File | Was |
|---|---|
| `staff/s25173.pdf` | LALLA, Terrence |
| `staff/s3918.pdf` | GRIFFITH-CHARLES, Charisse |
| `staff/s4185.pdf` | PUN, Kit Fai |
| `staff/s88881.pdf` | EBEBE, E. |
| `staff/s94047.pdf` | RODRIGUEZ, Ricardo |

### Withdrawn between the publications of 6 November and 12 November 2026

| File | Was |
|---|---|
| `rooms/r3536.pdf` | FFA Lawrence A Wilson Food Biology Lab |

### Withdrawn between the publications of 27 October and 6 November 2026

| File | Was |
|---|---|
| `m112097.pdf` | TOUR 6102, Tourism Product & Experience Management |
| `m112099.pdf` | TOUR 6106, Strategic Tourism Project Management |
| `m112498.pdf` | MDSC 3401, Applied Paraclinical Sciences I |
| `rooms/r3483.pdf` | FHE SOE South Block SCI LAB |
| `rooms/r64253.pdf` | Law Tutorial Room 2 |

Swept on 9 Nov 2026, before loading. The registry went 1,622 to 1,618; this
batch removed 5 and added 1, `m115007.pdf`, published as "CLL DELE". The
registry-against-disk name diff was empty both ways after the move.

### Withdrawn between the publications of 19 October and 23 October 2026

| File | Was |
|---|---|
| `m75962.pdf` | COCR 1050, The Basics of Steelpan |
| `rooms/r3478.pdf` | FHE SOE N 11 |
| `staff/s25178.pdf` | KING, Graham |

Swept on 24 Oct 2026, before loading. The registry went 1,625 to 1,622 with
nothing added. N 11 joins N 12 and N 13, its neighbours in the School of
Education. The registry-against-disk name diff was empty both ways after the
move.

### Withdrawn between the publications of 9 October and 19 October 2026

| File | Was |
|---|---|
| `m75445.pdf` | COMP 1126, Introduction to Computing I |
| `m111704.pdf` | EDHI 12\*\*, Structure and History of Education in Trinidad and Tobago |
| `m41484.pdf` | PENG 6006, Advanced Well Test Analysis |
| `rooms/r3479-2026-10-12.pdf` | FHE SOE N 12 |
| `rooms/r3480.pdf` | FHE SOE N 13 |

Swept on 20 Oct 2026, before loading. The registry went 1,629 to 1,625 while
the corpus stood at 1,630 against it; this batch removed 5 and added 1,
`m113531.pdf`, published as "TEST 1001, TEST 1001" by the Timetable Unit.
COMP 1126 is not a mistake: it ran weeks 1-6 only, and COMP 1127 follows it.
N 12 and N 13 are withdrawn for the third time; N 12's 12 Oct copy carries a
date because its 17 Sep copy is already in `rooms/`. The registry-against-disk
name diff was empty both ways after the move.

### Withdrawn between the publications of 29 September and 9 October 2026

| File | Was |
|---|---|
| `m111695.pdf` | EDLA 11\*\*\*, Teaching Language Arts in the Primary School |
| `m80307.pdf` | SLIN 6000, Graduate Success Workshop (Management Studies) |
| `staff/s4054.pdf` | MATHISON, Natasha (School of Education) |
| `staff/s4168.pdf` | PHILLIP, Sharon (School of Education) |

Swept on 12 Oct 2026, before loading. The registry went 1,631 to 1,629 while
the corpus stood at 1,633 against it; this batch removed 4 and added 2, and
**both additions are reinstatements**: `rooms/r3479.pdf` (FHE SOE N 12,
withdrawn 29 Sep) and `rooms/r3480.pdf` (FHE SOE N 13, withdrawn 17 Sep).
N 12's old copy stays in `rooms/` here; N 13's 17 Sep copy was never put
here, despite STATUS.md saying so. `pull` fetched fresh copies of both into
`downloaded_pdfs`. The four strays were the only files `pull` did not rewrite,
and the registry-against-disk name diff was empty both ways after the move.

### Withdrawn between the publications of 17 September and 29 September 2026

| File | Was |
|---|---|
| `m49214.pdf` | FSTF 1000, Study Skills for the Sciences |
| `m6792.pdf` | HIST 2008, Colonial Latin America |
| `rooms/r3479.pdf` | FHE SOE N 12 |
| `rooms/r3517.pdf` | FST Chemistry Computer Laboratory |
| `rooms/r48519.pdf` | TLC Postgraduate Lounge |

Swept on 30 Sep 2026, before loading. The registry went 1,634 to 1,631 while
the corpus stood at 1,636 against it; this batch removed 5 and added 2
(`rooms/r64253.pdf`, Law Tutorial Room 2, and `staff/s25178.pdf`, KING,
Graham). The registry-against-disk name diff was empty both ways after the
move. The strays were last pulled on 17 Sep and still read `(Wks W3-W12)`.

### Withdrawn between the publications of 4 September and 11 September 2026

| File | Was |
|---|---|
| `m112677.pdf` | NURS 1110, Biochemistry |
| `m2271.pdf` | HIST 2201, History of the U.S.A to 1865 |
| `m2298.pdf` | HIST 3613, Modern Indian Diaspora |

**All three are course PDFs, which is the kind the gate catches.** Had step 3
been skipped, `validate_corpus.py` would have exited 1 on `NURS 1110`,
`HIST 2201` and `HIST 3613` rather than passing. It exited 0 because the sweep
ran first — the same order, and the same reason, as the 28 August batch.

The warehouse diff agrees independently: publication 8 records exactly three
`course_dropped` entries, and they are these three. Filenames against the
registry and sessions against the previous publication are computed from
different sources, and naming the same three courses is the strongest
confirmation the sweep was complete.

This batch removed 3 and added 1 — `m99788.pdf` (ENGR 3002, Engineering
Internship). The registry went 1,642 to 1,640 while the corpus stood at 1,643
against it, so `disk - registry = 3` gave the withdrawal count exactly.

The addition is not a rename of any withdrawal: `ENGR 3002` is an engineering
internship against a Biochemistry course and two History ones. `HIST 2201` and
`HIST 3613` share `dept="20" faculty="5077"`; `NURS 1110` and the added
`ENGR 3002` both carry `dept="0" faculty="0"`, which is the registry's
placeholder rather than a shared department.

### Withdrawn between the publications of 28 August and 2 September 2026

| File | Was |
|---|---|
| `m1937.pdf` | EDLA 3111, Principles, Approaches & Methods in Teaching Standard Engl (School of Education) |
| `m2232.pdf` | GOVT 6002, Methods of Political Research (Behavioural Sciences) |

**The first course withdrawals in three republishes** — the 21-to-27 August
batch was staff only and the 27-to-28 August one was staff and a room — and the
first batch that is *only* courses. That matters for the gate: a withdrawn
course PDF is the one kind the unknown-code check catches, so had step 3 been
skipped, `validate_corpus.py` would have exited 1 on `EDLA 3111` and
`GOVT 6002` rather than passing silently. It exited 0 here because the sweep
ran first, which is the runbook's order and the reason to keep it.

The warehouse diff agrees independently: publication 6 records exactly two
`course_dropped` entries, `EDLA 3111` and `GOVT 6002`. Two checks computed from
different sources — filenames against the registry, sessions against the
previous publication — naming the same two courses is the strongest
confirmation the sweep was complete.

This batch removed 2 and added 5: `m3033.pdf` (SPMA 5000, Management in
Sports) and four rooms — `r3478.pdf`, `r3479.pdf` and `r3480.pdf`
(FHE SOE N 11, N 12 and N 13, School of Education) and `r3529.pdf`
(FST CSL3). The registry went 1,640 to 1,643 and the corpus stood at 1,645
against it, so `disk - registry = 2` gave the withdrawal count exactly.

Neither withdrawal is a rename. `EDLA 3111` is School of Education and
`GOVT 6002` Behavioural Sciences, against one Social Sciences module and four
rooms added; the School of Education appears on both sides of this batch, but
as three added *rooms*, not a re-keyed course. The rename that did happen this
republish — `EDFL 11 **` to `EDFL 1145` — is not here, for the same reason
`EDMA 11**` was not: the resource is still published and was re-downloaded
normally.

### Withdrawn between the publications of 27 August and 28 August 2026

| File | Was |
|---|---|
| `rooms/r76085.pdf` | UWI SPEC RM# 77 (Sports & Physical Education) |
| `staff/s105463.pdf` | SOOKRAM, Sheldon (Law) |
| `staff/s99343.pdf` | CHIN, Tricia (Law) |

**The first withdrawn `room` resource.** Every earlier batch was modules and
staff, which is why `withdrawn_pdfs/` had no `rooms/` subdirectory until this
one. A withdrawn room is the same failure as a withdrawn staff PDF and not the
one the gate catches: the room's PDF carries the courses that met there, all of
which are still published, so every code in it resolves and the gate passes.

The two staff resources are both Law, both `dept="6397" faculty="5079"`.

This batch removed 3 and added 3 — `m112498.pdf` (MDSC 3401, Applied
Paraclinical Sciences I), `m112499.pdf` (MDSC 3402, Applied Paraclinical
Sciences II) and `m6792.pdf` (HIST 2008, Colonial Latin America). The registry
count was therefore **1,640 both before and after**, an unchanged total across a
republish that changed six resources. Nothing about the registry size hints
that anything moved.

None of the three additions is a rename of a withdrawal: two are Medical
Sciences modules and one is History, against two Law staff and a Sports &
Physical Education room.

### Withdrawn between the publications of 21 August and 27 August 2026

| File | Was |
|---|---|
| `staff/s104423.pdf` | RAGBIR, Adrianna |
| `staff/s104424.pdf` | HARRIS, Shemwyn |
| `staff/s98195.pdf` | GUNAKALA, Rao |

All three are `staff` resources from one department, and all three had been
published since publication 1. None still teaches in publication 4: they held
1, 6 and 2 sessions respectively in publication 3 and none in 4, so these are
people leaving the timetable rather than a staff page being withdrawn from
under someone still teaching.

**This batch is the reason neither existing check is sufficient.** The same
republish added 13 resources while removing these 3, so the corpus stood at
1,643 against a 1,640-entry registry — a mismatch, but one that an addition of
exactly 3 would have cancelled out silently.

**A withdrawn `staff` PDF is invisible to the gate, and a withdrawn `course`
PDF is not.** This asymmetry is the part worth knowing, and it is why the two
earlier batches were caught by `validate_corpus.py` while this one was not. A
withdrawn course PDF carries a course code that is no longer in the registry,
so the gate's unknown-code check fails and exits 1. A withdrawn staff PDF
carries the *courses that lecturer taught* — `s104424.pdf` yields six entries
across `MATH 1115` and `MATH 1194` — and both are still published, so every
code in it resolves cleanly and the gate sees nothing wrong. The staff stray is
invisible because it is plausible, not because it is empty.

Loading `s104424.pdf` into publication 4 would have done two things:

- **Re-attached a departed lecturer.** Five of its six classes still exist in
  publication 4, so they would merge rather than duplicate — but each would
  gain HARRIS,Shemwyn as staff. Publication 4 currently attributes those
  MATH 1115 classes to ALEXANDER,Rhea, DYAANAND,Kiran and LATCHMAN,Gyshan, and
  has no link to HARRIS at all.
- **Resurrected a class that moved.** The MATH 1194 Lab ran Monday 13:00-15:00
  in publication 3 and runs Monday 16:00-18:00 in publication 4. The stale file
  would have reinserted the 13:00 sitting *alongside* the real 16:00 one, which
  is precisely the "moved classes insert alongside their old rows" failure the
  stale-registry rule in the project guide describes — reached here through a stale
  *file* rather than a stale registry. A student would see two labs and no way
  to tell which is real, and the stale entry would also raise the session's
  cross-confirmation count, making the phantom look better attested.

They were found by diffing the registry's `link=` attributes against the
filenames on disk, which is the check STATUS.md now prescribes. That diff is
the only one of the three that catches a staff withdrawal.

### Withdrawn between the publications of 14 August and 21 August 2026

| File | Was |
|---|---|
| `m1668.pdf` | COMS 2202, Principles of Mass Communication |
| `m2413.pdf` | LING 2006, Speech & Hearing Science |
| `m2439.pdf` | LING 6105, Principles & Approaches in TESOL |
| `m2480.pdf` | LITS 6007, Modern Cultural & Critical Theory |
| `m2485.pdf` | LITS 6201, Women's Writing & Feminist Theory |
| `m34166.pdf` | LING 6804, Language Acquisition in Creole Contexts |
| `m69565.pdf` | CLL DELE PREP, CLL DELE PREP |
| `staff/s105482.pdf` | RAMSAROOP, Rabindranath |
| `staff/s105939.pdf` | WHITTIER, Simone |
| `staff/s97914.pdf` | HAQUE, Shirin |

None of these is a rename. The same republish added nine module resources
(COMP 6104, COMP 6801, LITS 6005, LITS 6691, MGMT 8014 and GEOG 0101-0104)
and one staff resource, and no added course code matches a withdrawn one.
`m2479.pdf`/`m2480.pdf` and `m2413.pdf`/`m62936.pdf` share a department and
faculty id and look like re-keyings, but they carry different courses.

### Withdrawn between the publications of 6 August and 14 August 2026

| File | Was |
|---|---|
| `m110817.pdf` | BEDP 22XX, Teaching Mathematics I |
| `m111714.pdf` | EDTL 12**, Clinical Teaching: Theory and Practice of Teaching |
| `m2417.pdf` | LING 2304, Language Situations in the Modern World |
| `m62787.pdf` | MENG 6509, Introduction to Operations Research |
| `m7106.pdf` | PLAN 6011, Planning in the Coastal Zone |
| `staff/s105461.pdf` | CLARKE, Grace |
| `staff/s89900.pdf` | BALWANT, Paul |
| `staff/s99429.pdf` | JOHN, Kara |

`EDMA 11**` (`m111688.pdf`) is *not* here. It was renamed to `EDMA 1142` in
the same republish, so its resource is still published and was re-downloaded
normally.

The sessions these files produced are not lost either way: each batch belongs
to the last publication that carried it — publication 1 for the 6-to-14 August
withdrawals, publication 2 for the 14-to-21 August ones, publication 3 for the
21-to-27 August ones — and every publication stays queryable in the warehouse.
