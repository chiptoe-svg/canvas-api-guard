# Sandbox checks for linda-pi (Chip's agent)

Run these through the NanoClaw Canvas tools, once the edge carries guard 1.24.0 and Level 2 0.22.0.
They replace running docs/superpowers/2026-11-29-live-checks.md by hand; each step names the
check numbers it covers.

## Rules for the whole run

- **Two courses only.**
  - **Sandbox 317708** (S2701-GC-4510-003, Spring 2027, unpublished, no students). Build anything
    here. Keep a log of every object you create (type, id, name). At the end, delete all of it and
    show Chip the log and the empty course.
  - **Copy target 307846** (S2701-GC-1010-001, Spring 2027 GC 1010, unpublished, 8 students
    enrolled). **Never publish it**, and never change its publish state. Copy into it from 288066
    (Fall 2026 GC 1010). Read 288066 only; never write to it.
- **Every write is a dry run first.** Show Chip the dry run on Telegram, and send `--yes` only with
  his approval and the dry run's `--expect-plan` digest.
- **If a write ends uncertain (exit 3), or a command is cut off after `--yes`, never send it again.**
  Read the object back and tell Chip.
- **Reports.** For each check, report PASS or FAIL with what Canvas returned (field names and
  values). Never include student names, ids, grades or submission content. Chip passes the
  PASS/FAIL list on.

## A. Reads on the copy source and target (checks 6, 9, 10, 12, 13, 14, 15, 35)

1. `class-outlook --period today --course-id 288066`, then `--period week`. It reports teacher
   courses; Canvas must return `enrollments[].type "teacher"` with state `active` (6). The
   unread-message count must arrive as a number (10).
2. `course-check --course-id 288066`. It reads assignments with base dates (12), graded quizzes
   carrying `assignment_id` (14), and modules, pages and calendar events (15). Note any assignment
   with more than 25 section dates: `all_dates_count` set, no list (9). A student-date title must
   be a count, not names (13).
3. Read `courses/288066?include[]=syllabus_body` and confirm `syllabus_body` comes back (35).

## B. Course copy into the spring shell (checks 16–22)

1. Read the content-migration list for 307846: there are no unfinished imports. If one is stuck,
   the copy must refuse with the Settings > Import Course Content message (22).
2. Ask Chip for the old term's first and last days (Fall 2026) and the new term's (Spring 2027),
   and whether class days change (`day_substitutions`).
3. Dry run `course-copy --course-id 307846` with `source_course_id: 288066`. Show Chip `samples`,
   `not_copied_overrides` and any `warning`. On approval, `--yes`.
4. After the copy:
   - the shifted dates match the dry run's `samples` (18);
   - section and student dates were not copied, matching `not_copied_overrides` (17);
   - the migration shows `date_shift_options` and ends `completed` (19, 20);
   - the final `course_check` reached you.
5. **307846 is still unpublished.** Read `workflow_state`: it must be `unpublished`.
6. (16, 21) Skip unless Chip has a concluded source course and wants the missing-date warning
   tested.

## C. Reschedule the spring shell (checks 24–28, on 307846)

1. Ask Chip for the Spring 2027 holidays (from Clemson's academic calendar) and the class meeting
   days and times, old and new. Optionally read `courses/307846/blackout_dates` to suggest some.
2. Dry run `course-reschedule --course-id 307846 --term-start 2027-01-06 --term-end 2027-04-30` (Canvas holds
   no dates for this course; use Chip's spring term days). The course is unpublished, so `notifications`
   must say nobody is notified. Show Chip `moves` and every `flagged` reason. On approval, `--yes`.
3. Check:
   - moved assignments read back their new base dates;
   - no due or lock time is at 00:00;
   - a graded classic quiz's dates followed its assignment (26);
   - the run finished in time, or reported exactly which steps ran (28).
4. Notification check (27) needs a published course with a student, so do it in section D instead.

## D. Build and check in the sandbox 317708 (checks 2, 3, 4, 24, 25, 29–34, 36)

Log every object you create.

1. **Content:** two modules ("Week 1", "Week 2"), an assignment due this week, a classic quiz,
   an exam-named assignment, an unpublished ungraded discussion with a future post date, and a
   discussion you close for comments (`locked: true`). Add a calendar event today.
2. **Outlook (34, 36):** `class-outlook --period today --course-id 317708` and `--period week`:
   - `covering` names the right module, with `basis`;
   - with modules removed, it falls back to the calendar event, then `syllabus_has_text`;
   - a New Quiz, if you can make one, is recognised;
   - section events appear once;
   - no Scheduler slots appear.
3. **Reschedule traps (24, 25):** dry run `course-reschedule --course-id 317708` with a holiday on
   the discussion's post date.
   - The unpublished discussion moves and stays unpublished (24). Check again after the old post
     time passes: it must still be unpublished.
   - The closed discussion is flagged, not moved (25).
4. **Test Student:** read `courses/317708/student_view_student` (Canvas creates it). Then:
   - group assignment: create a group set with one group, plus a group assignment; read
     `group_category_id` and `grade_group_students_individually` (3);
   - missing-work zero: an assignment due in the past with a late policy and no submission; once
     Canvas marks it missing, `grader_id` is null or 0 or less (2);
   - rubric: create one with two criteria, grade the Test Student with both, then send an
     assessment with only one; the other criterion is gone (4).
5. **Appointment groups (29–33):**
   - create with two sections, unpublished, 15-minute slots. The new group's id comes back, and
     the sections read back in the order sent (29);
   - book one slot for the Test Student, a teacher booking on the student's behalf;
   - edit: remove the booked slot with a `cancel_reason`, add a new one. The removed slot reads
     back `deleted` (31, Canvas side);
   - duplicate with `shift_days: 7` across the March daylight-saving date: local times unchanged
     (32);
   - create a group-set sign-up: `participant_type` is `Group` (33);
   - publish one group last: `workflow_state` becomes `active` (30, Canvas side).
6. **Clean up:** delete every logged object, appointment groups first (with a `cancel_reason`),
   then content, sections and group sets. Show Chip the log and the empty course.

## E. Needs Chip in person (checks 1, 5, 7, 8, 11, 23, 27, 30, 31)

- **Student actions in Student View (1, 5, 8),** about 10 minutes. As Test Student in 317708:
  submit an assignment, have it graded, then resubmit; take a classic quiz, then regrade a
  question. Then the agent reads the shapes.
- **Received notifications (27, 30, 31)** need a second real account enrolled in 317708, and
  someone checking its inbox. Optional: skip and accept these as unverified.
- **Real courses (7, 11):** `class-outlook --all-current` across all current courses, and the
  response size on the largest. Reads real student records inside the agent's approved account.
  Chip's go only.
- **Long runs (23, 28):** a course copy and a 200-step reschedule both need to fit the edge's
  worker time limit. GC_Agent is planning this.
