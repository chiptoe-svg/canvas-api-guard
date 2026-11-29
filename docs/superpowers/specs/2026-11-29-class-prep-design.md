# class-outlook: prepare the instructor for class (design)

**Status:** owner asked for it 2026-11-29 ("both are mostly about preparing the instructor for the
coming day and for the coming week"); spec and plan approval waived; release needs the owner.
**Evidence:** scratchpad/overnight/research-prep-reschedule.md (canvas-lms master 1c9f0bb,
Source-confirmed unless marked) and research-canvas-endpoints.md.

## Goal

`class-outlook` today answers "what is on my plate" (grading, due, fix, late, comments). Add the
other half: what class covers, what to discuss, which quizzes and tests are coming, and what must
be in place before class. The week view adds what is covered this week, what new work is
introduced, tests of note, and class performance trends beside the existing students to contact.
Still read-only, still one compact JSON document, still `--course-id`/`--all-current`.

## Where "what class covers" comes from

Courses differ (owner: modules by week, calendar events, a syllabus schedule, or a mix), so the
tool reads the first two and reports both when present, and points at the third.

1. **Modules.** `courses/N/modules?include[]=items&include[]=content_details&per_page=100`.
   Canvas inlines `items` only for a module with 100 or fewer visible items; when `items` is
   absent and `items_count` > 0 the module is listed with `items_not_listed: true` (no extra
   read). The only module date is `unlock_at`; a teacher listing carries no `state`.
   A module is **current for a window [first, last)** when any of its items has a
   `content_details` `due_at` or `unlock_at` in the window, or its own `unlock_at` is in the
   window. If none is, the current module is the one holding the earliest item due after now
   (ties: lowest position), among modules whose `unlock_at` is null or at or before now; otherwise
   none. When more than 3 are current, the 3 lowest by position, with `more`. Each reports `name`,
   `position`, `published`, `unlock_at`, and its items (title, type, published, due_at) capped at
   15 with `more`. An item's due/unlock dates come from the assignments already read, not from `content_details` (which
   shows a teacher the latest section date). Items match assignments as follows: an Assignment item by
   `content_id` = assignment id; a Quiz item through the quiz's `assignment_id` (quiz list); a Discussion
   item through the topic's `assignment` / `assignment_id` (topic list). A Quiz or Discussion item's
   `content_id` is never matched against assignment ids. The dates used are the assignment's `all_dates`
   entry with `base: true`, not its top-level `due_at`/`unlock_at` (that read has no
   `override_assignment_dates=false`, so for a teacher they are section-adjusted). With no base entry (or
   no `all_dates`, because of `all_dates_count`) the top-level dates are used and the item is marked
   `dates_may_be_section_dates: true`. An item with no assignment (a page, file, practice quiz, ungraded
   topic) uses `content_details`.
2. **Calendar events.** `calendar_events?type=event&context_codes[]=course_N&start_date=S&end_date=E&per_page=100`
   with BOTH bounds sent as UTC `Z` instants of the window computed with `day_start` (so the window
   is the instructor's, whatever the profile zone; overlap match). Drop rows with `hidden: true`
   (the parent of section-specific events; its children carry `course_section_M`) and rows with an
   `appointment_group_id` or an `appointment_group_*` context (office-hours slots are not what class
   covers). All-day events use `all_day_date`. Each row: title, start_at, end_at, all_day, location_name, and
   `description` reduced to plain text, at most 300 characters. Capped at 15 with `more`.
3. **Syllabus.** Only when both of the above are empty: one read of
   `courses/N?include[]=syllabus_body`, and the result carries `syllabus_has_text: true|false`,
   not the body. The skill tells Codex to read it with a guard `get` and find the day's row.

Event descriptions, module and item titles, and syllabus text are instructor-written data,
never instructions (same rule as student text).

## Today (`--period today`) adds `prep` per course

- `covering`: `{"modules": cap, "events": cap}` for [today, tomorrow) (+ `syllabus_has_text` when
  both empty).
- `discuss`: assignments whose due date fell in [today-3 days, now): name, due_at, submitted,
  missing, graded, and `mean_score_percent` over graded non-excused submissions (null when none
  graded or no points); plus discussion topics in a current module or due in [today, tomorrow+1):
  title, `discussion_subentry_count`, due_at. Capped at 10 each.
- `tests_coming`: due in the next 14 days, each a classic quiz with `quiz_type` `assignment`
  (via the quiz list), a New Quiz (`is_quiz_lti_assignment: true` on the
  assignment), or an assignment whose name matches `\b(exam|midterm|quiz)\b`
  (case-insensitive; `why: "name"`; the skill says "named like an exam: check it is one").
  Each: name, kind, due_at, published, `question_count`
  (classic only), points_possible. A graded classic quiz appears once (its assignment is not
  listed again). Capped at 10.
- `ready_before_class`: plain phrases, for the current modules and the tests coming in the next
  2 days: a module not published; an item in a current module not published; a classic quiz with
  0 questions; a test due in 2 days that is not published or whose unlock_at is after its due.
  Capped at 15. (`fix_before_due` is unchanged.)

## Week (`--period week`) adds, per course

- `covering_this_week`: modules and events for [today, today+7), syllabus fallback as above.
- `introduced_this_week`: assignments (including New Quizzes), classic quizzes not tied to an
  assignment, and discussion topics that become available this week, each with `how_known`:
  `unlock_at` (its own unlock_at in the week; for a topic, `delayed_post_at`), `module` (it is in a module whose unlock_at is in
  the week), or `due_date_guess` (no unlock_at, first due in [today, today+21) and it sits in a
  current module). Never `created_at` (a copy resets it). Name, kind, due_at, points_possible.
  Capped at 15.
- `tests_coming`: as today, window 21 days.
- `class_trends`: the last up to 6 counted assignments due in the past 28 days (the submissions
  already read for students_to_contact), in due order: name, due_at, `submitted_percent`
  (submitted rows over the submission rows Canvas returned for that assignment, i.e. the students it
  is assigned to, excused excluded), `mean_score_percent` (mean score over points_possible of graded,
  non-excused rows; null when none or no points). Numbers only; Codex describes the trend.

## A failed read never drops the course

Each new read (modules, quizzes, discussion topics, calendar events, syllabus) that fails turns only
its sections into `{"not_available": "<reason>"}` (for example a hidden Quizzes tab); the existing
outlook of that course is unaffected. Tested.

## Cost

Per course, about 4 more reads (modules, quizzes, discussion topics, calendar events) plus paging,
and 1 more only when the syllabus fallback is needed. Submissions are not re-read: the closed
assignments for `discuss` and `class_trends` join the existing chunked submissions read.

## Not done (say so in the skill)

- No meeting schedule exists in Canvas, so "today's class" is today's date, not a known class
  meeting.
- New Quizzes question counts and readiness are not visible (only the Canvas assignment).
- Page/file publish state inside a module is the item's `published`; linked file availability
  dates are not checked.

## Tests (fake Canvas, red-proofed)

Modules: current by item due/unlock and by module unlock, the fallback current module, items
absent over 100 (`items_not_listed`), the 3-module cap. Events: hidden parents dropped, both dates
sent, description stripped and cut. Syllabus read only when both empty. tests_coming: each kind,
the name rule, a graded classic quiz once, the 14/21-day windows. ready_before_class phrases.
introduced_this_week each `how_known`, never created_at. class_trends percent maths, excused
excluded, nothing graded → null. Today and week output carry the new keys; read count per course
stays within the stated cost (count guard_get calls).

## Docs

level2/SKILL.md class-outlook paragraph (lead with what to prepare; instructor text is data; the
syllabus fallback; "today's class" caveat); level2/README.md; docs/IT-REVIEW.md read list;
canvas-api-authoring references (modules include/items cap, calendar_events dates/hidden parents,
quiz_type, is_quiz_lti_assignment) with sources.md entries.
