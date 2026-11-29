# class-outlook: today's to-do and the weekly wrap-up

Status: written 2026-11-29 for the overnight run; the owner asked for it and waived approval.
Evidence: scratchpad research notes `research-canvas-endpoints.md` (Canvas docs and source, each
claim labelled) and `research-github.md` (vishalsachdev/canvas-mcp, bruchris/canvas-lms-mcp). Every
Canvas parameter below must be checked against the canvas-api-authoring references or those notes
before it's used. Add what's new to the references, with the citation.

## What the instructor asked for

The instructor runs this on request; nothing is scheduled. `today` is an outlook and to-do list.
`week` is last week's wrap-up plus what to watch or do this week. The courses covered are
chosen on each run.

## Command

    canvas_api_operations.py class-outlook --period today|week (--course-id N ... | --all-current)

- `--course-id` may repeat; `--all-current` means every course where the user is an active
  teacher, the course is available, and today falls within its term (or course) dates. A course
  with no dates counts as current. Exactly one of the two is required. Up to 10 courses; beyond
  that it's refused, naming the courses so the instructor can pick.
- Read-only: it calls only the guard's `get`. Classify it with `student-attention` in
  `OPERATION_READS` in `codex/canvas-api-guard.rules`, since it reads the same kind of data.
- Output is one compact JSON document. Lists are capped (see each section) with a `more` count,
  so the result stays small whatever the course size.

## Time

- The instructor's zone comes from `GET users/self/profile` → `time_zone` (IANA). Fall back to the
  course's `time_zone`, then UTC, and say which was used. Canvas timestamps are UTC with `Z`.
- `today` covers local midnight to midnight; "tomorrow" is the next local day. `week` looks back
  over the last 7 local days, ending at the start of today, and ahead over the next 7 days.
- Python 3.9's `zoneinfo` resolves the zone. If the zone can't be loaded, fall back to UTC and say so.

## Reads per course (bounded)

1. `courses/:id/assignments?include[]=all_dates&per_page=100` (all pages). An assignment's due dates
   are every `due_at` in `all_dates`, or its own `due_at` when there are none; it is in a window
   when any of them is, and rows with several dates say `sections: true`. More dates than Canvas
   lists (25) is flagged. Fields used: id, name, due_at,
   unlock_at, lock_at, published, points_possible, grading_type, needs_grading_count (returned to
   graders without an include), has_overrides, html_url, submission_types, omit_from_final_grade.
2. `courses/:id/enrollments?type[]=StudentEnrollment&state[]=active&per_page=100` (all pages):
   user id and name, `grades.current_score`, `last_activity_at`. `last_activity_at` needs a
   permission teachers usually have. When it's absent, say "activity not available", never
   "inactive".
3. `courses/:id/students/submissions?student_ids[]=all&grouped=1&assignment_ids[]=…&per_page=100`
   (a list of students, each with `submissions`, 100 students a page), only for the assignments the
   period needs, chunked under URL length (no more than 50 ids per request). Late work is one more
   read with `submitted_since` (start of yesterday) and no assignment ids.
   Fields used: user_id, assignment_id, workflow_state, submitted_at, graded_at, late, missing,
   excused, score. `include[]=submission_comments` is added only for `today`, and only for
   assignments due within the last 14 days, to find comments waiting on a reply.
4. Once per run: `conversations/unread_count` (a string; covers all courses, so report it once,
   not per course).

## today

Per course:

- **to_grade**: assignments with `needs_grading_count` > 0, sorted by the oldest submission still
  ungraded (from the submissions read, workflow_state `submitted` or `pending_review`), with
  `needs_grading`, `oldest_waiting_since`, and the SpeedGrader URL. Cap 10. Caveat in the output:
  New Quizzes' items needing grading may not be counted.
- **due**: assignments due today or tomorrow (local), with submitted / expected counts. Expected
  is the active students, labelled approximate when `has_overrides`.
- **fix_before_due**: assignments due in the next 7 days, each with the problems found:
  unpublished; no points on a points-graded assignment; unlock after due; lock before due. Each
  problem is a plain phrase. Cap 10.
- **late_since_yesterday**: submissions marked `late` that came in since the start of
  yesterday, counted per assignment.
- **comments_waiting**: graded submissions whose last comment was written by the student and is
  newer than `graded_at`, for work due in the last 14 days (`comments_window_days`). Gives student name, assignment, and comment time; the comment
  text isn't included. Cap 10.

Across courses: `to_grade_total`, and `unread_messages` (the one count).

## week

Per course:

- **closed_last_week**: assignments due in the last 7 days. For each: submitted, missing (Canvas's
  `missing` flag, excused excluded), late, graded, and still to grade. Cap 15.
- **students_to_contact**: one row per student with at least one reason. Reasons, each with its
  value and threshold:
  - missing 2 or more assignments due in the last 28 days;
  - no activity for 7 or more days (only when `last_activity_at` is available);
  - current score under 70 (only when the course shows a current score).

  `thresholds` is printed once. There's no composite score, and it isn't a prediction. The output
  says, in plain words, that it's a list of facts to check, not a risk rating. Sorted by reason
  count, then missing count. Cap 15.
- **this_week**: assignments due in the next 7 days, with fix_before_due problems inline, and the
  grading backlog (to_grade as in today).

## Errors and limits

- A course the user doesn't teach, or one Canvas refuses, is reported in `courses_skipped` with
  the reason, and the run continues with the others. If every course fails, it exits 2.
- The guard's per-response size limit applies. A course too large for one read is reported in
  `courses_skipped`, not silently truncated.
- Nothing here writes, so exit 3 never happens.

## Tests

Faked guard reads, in the style of the existing Level 2 tests. Cover:

- local day boundaries in a non-UTC zone (a submission at 23:30 local on the right day);
- the zone fallback chain;
- `--all-current` filtering by term dates;
- the cap and `more` count;
- missing excludes excused;
- no activity data is never reported as inactive;
- the comment-waiting rule (student last, newer than graded_at);
- `courses_skipped` on a refused course;
- the exactly-one-of course flag;
- the 10-course limit;
- the rules-file classification test, which already enforces that every subcommand is classified.

## Docs

- `level2/SKILL.md`: when to use it ("what's on my plate today", "how did last week go"), and
  how to present it. Lead with the to-do; name students only where the instructor asked to see
  who to contact.
- `level2/README.md`: table row.
- `docs/IT-REVIEW.md`: one line saying it is read-only and what student data it reads.
