# course-reschedule: holidays and the new meeting time (design, rev 2)

**Status:** owner asked 2026-11-29: course copy should plan around holidays (a dates list the
instructor supplies) and the new class meeting days and time. Spec and plan approval waived;
release needs the owner. Rev 2 applies the hostile spec review
(scratchpad/overnight/review-specs-prep-reschedule-ag.md, R1-R13).
**Evidence:** scratchpad/overnight/research-prep-reschedule.md and the review (canvas-lms master).

## Why a separate operation, after the copy

Canvas's copy shifts dates proportionally and remaps weekdays (`day_substitutions`, already in
`course-copy`); it knows nothing of holidays or class times. `course-reschedule` works on the dates
Canvas holds in one course: right after a copy (its main use), or mid-term for a snow day or a
changed class time, where rule 0 protects everything already past. `course-copy` output and the
skill point to it as the next step.

## Command

`course-reschedule --course-id N --definition schedule.json --dry-run | --expect-plan DIGEST --yes`
(prompted, `OPERATION_PROMPTS`).

```json
{"meetings": {"days": [2, 4], "start": "09:30", "end": "10:45"},
 "from_time": {"start": "10:10", "end": "11:00"},
 "holidays": [{"start": "2027-03-15", "end": "2027-03-19", "name": "Spring break"},
              {"start": "2027-04-02", "end": "2027-04-02", "name": "Good Friday"}]}
```

- `meetings` (required): new class days (0 = Sunday … 6, non-empty), start and end local `HH:MM`,
  start before end, neither `00:00` (Canvas bumps a midnight due/lock to 23:59:59, which would never
  read back equal).
- `from_time` (optional): the OLD class start/end, `HH:MM`.
- `holidays` (optional, at most 40): inclusive local date ranges, start <= end, with a name.
- At least one of `from_time` and `holidays`. Any other field is refused.
- Local means `instructor_zone` (as class-outlook and course-copy). "Equal time" means hour and
  minute equal in that zone, seconds ignored; a new time is written with seconds :00.

## What it reads

Course with term (bounds via `term_bounds`, as course-check; no bounds → refused with its message);
assignments `include[]=all_dates&include[]=checkpoints&override_assignment_dates=false`; quizzes;
discussion topics (announcements are not listed and not checked: say so); modules. No calendar
events, no blackout dates (the skill tells Codex it can read `courses/N/blackout_dates` with a
guard `get` to suggest holidays).

## Rules (in the instructor's zone, evaluated in this order)

0. **Never touch the past.** "Now" is read once at the start. A date is written only if its
   current value AND its new value are after now. A date already at or before now is left unchanged
   and never blocks the item (rule 3 shifts only the item's future dates; rule 4 checks order with
   the past date in place). A date whose new value would be at or before now is flagged "would move
   into the past". An assignment with `has_submitted_submissions: true` may have its due_at and
   lock_at moved LATER only (that can only turn a late submission on time); any earlier move is
   flagged "has submissions, not moved earlier".
1. **Skipped and flagged, never written** (one fixed reason each):
   - an assignment or ungraded quiz with any non-`base` `all_dates` entry or `all_dates_count`, an
     assignment with `only_visible_to_overrides: true`, or an ungraded topic with a non-empty
     `ungraded_discussion_overrides`: "has section or student dates: change them in Assign To";
   - `in_paced_course: true` (any item): the whole run is refused, "this course uses course pacing";
   - `in_closed_grading_period: true`: "in a closed grading period";
   - `has_sub_assignments: true`: "checkpoint dates not moved";
   - `restricted_by_master_course: true`: "locked by a blueprint";
   - graded topic whose own `delayed_post_at` or `lock_at` is non-null: "topic has its own dates";
   - a New Quiz (`is_quiz_lti_assignment`) that would move is moved, and listed once in `notes`:
     "New Quizzes may keep their own dates inside the quiz: check them".
2. **Time.** Only on a day in `meetings.days`: a date whose local time equals `from_time.start`
   moves to `meetings.start`, equal to `from_time.end` moves to `meetings.end`, same day. A date at
   `from_time` on any other day is not moved and is flagged "at the old class time on a day that is
   not a new class day".
3. **Holiday.** An item whose `due_at` (after rule 2) falls on a holiday date moves to the first
   meeting day after the holiday range: due_at keeps its local time; `unlock_at` and `lock_at` move by
   the same number of days (local time kept). A module whose `unlock_at` falls on a holiday moves the
   same way. An `unlock_at` or `lock_at` alone on a holiday (due not on one) is flagged, not moved.
   A date that rule 3 moves onto a meeting day and whose local time equals `from_time.start`/`.end`
   takes `meetings.start`/`.end` there; rule 2's "not a new class day" flag does not apply to a date
   rule 3 moves.
4. **Whole item or nothing.** Any date flagged under rules 0, 2 or 3 stops the whole item: nothing
   of it is written, and every reason is listed. Otherwise an item moves only if every date this run
   would write is inside the term, `unlock_at <= due_at <= lock_at` holds where present (past dates
   in place), and no `show_correct_answers_at` or `peer_reviews_assign_at` would end up earlier than
   the new due_at or lock_at (for a graded quiz, `show_correct_answers_at` is read from the quiz-list
   entry whose `assignment_id` is the assignment); otherwise nothing of it is written and it is
   flagged with the reason.
5. An item whose dates do not change produces no write.

## Writes (one approval, one step per object)

- Assignment (including graded classic quiz, graded discussion, New Quiz: Canvas syncs the quiz and
  topic, source `Quiz#update_assignment`, `Assignment#update_submittable`; a graded classic quiz is
  written once, via its assignment, never via the quiz): `PUT courses/N/assignments/A`
  `{"assignment": {<changed date fields>}}`. Rule 1 has already excluded every assignment with
  overrides or `only_visible_to_overrides`, so the guard's read-back returns base dates and the
  `only_visible_to_overrides` reset cannot fire.
- Ungraded classic quiz (`quiz_type` practice_quiz or survey, no assignment_id):
  `PUT courses/N/quizzes/Q` `{"quiz": {<changed dates>}}`.
- Ungraded discussion: `PUT courses/N/discussion_topics/T` with the changed `delayed_post_at` /
  `lock_at` AND `"published": <current value, JSON boolean>` (a date change sets an unpublished topic
  active; `process_published_parameters` runs after and restores it; source
  DiscussionTopicsController#process_future_date_parameters, #process_published_parameters). The
  guard's read-back then proves `published`.
- Module: `PUT courses/N/modules/M` `{"module": {"unlock_at": ...}}` only, never `published`.
- Dates are sent as UTC `...Z`. Calendar events and announcements are never written.
- Executor: the run-plan loop is moved into one helper that takes an already validated step list
  (run-plan keeps its 50-step limit in `plan_steps`; no behaviour change). course-reschedule's own
  limit is 200 steps: over that is refused with the count ("a holiday-only run can be split by
  holidays; a time change over 200 objects cannot and is refused"). It stops at the first uncertain
  write and reports which steps ran; never retried.

## Notifications (said before approval)

Canvas emails students "due date changed" for each published assignment whose due_at changes while
the course is published and in term (source: broadcast_policies/assignment_policy.rb
#should_dispatch_assignment_due_date_changed?; `notify_of_update` does not stop it). The dry run
carries `notifications`: either "course published and in term: students get a due-date-changed
notice for each of these N published assignments" (with N) or "course not published: nobody is
notified".

## Output and binding

Dry run: `plan_digest`, `time_zone`, `meetings`, `holidays`, `moves` (each: type, id, name, field,
from and to in local time and UTC, rule), `flagged` (type, id, name, reason), `notes`,
`notifications`, `counts`, `steps`. `plan_digest` covers all of these except the phase; the `--yes`
run re-reads Canvas, recomputes it and refuses before any write when it differs (`bind`). After the
writes, `course_check` of the course runs (reuse); if it cannot run, the result says "check not
run: <reason>", never a failed reschedule. Exit codes as every write: 2 nothing sent, 3 sent and
unproved.

## Tests (fake Canvas, red-proofed)

Rule 0: an open item with a past unlock_at still gets its holiday move, a move into the past is
flagged, an item with submissions moves later but is flagged for an earlier move; override dates
flagged on an assignment, an ungraded quiz and an ungraded topic; a flagged date stops the whole
item; old class time on a holiday moved by rule 3 takes the new class time; each rule-1 skip; pacing refuses; time mapping on a meeting
day and flagged on another day; holiday move across a weekend and a week-long break with window
shape kept; unlock-only/lock-only on a holiday flagged; rule 4 term-end, order, show_correct_answers_at
and peer_reviews_assign_at; graded quiz written via assignment once; ungraded quiz via quiz; ungraded
discussion body carries `published` (red-proof by removing it); module body has only unlock_at;
00:00 refused; DST: a holiday move across the DST change keeps local time; notifications both texts;
digest changes when a flagged item or the course's published state changes; 200 cap; stop at first
uncertain; run-plan's existing tests unchanged.

## Docs

level2/SKILL.md (main use right after a copy; ask for holidays from the academic calendar and the
meeting days and times; Canvas blackout dates can be read to suggest holidays; show `moves`, always
say what `flagged` and `notifications` say); course-copy paragraph points to it; README, IT-REVIEW,
rules (`OPERATION_PROMPTS`), canvas-api-authoring references (date PUT per object, the discussion
publish trap, the override read-back, midnight bump, due-date notifications) with sources.md entries.
