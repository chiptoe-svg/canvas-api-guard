# Specialized Functions

Specialized Functions are additive over API Only, not another credential or HTTP client. They
supply the operations that compute across several Canvas calls or validate structured input.
An operation that would be a single documented API call is deliberately absent: API Only does
those, with the Canvas documentation, and does them as well.

## Boundary

- `canvas_api_operations.py` has no Canvas token logic and no network library.
- It calls only the installed API Only executable at `/usr/local/libexec/canvas_api_guard.py`.
- Consequently, every Canvas request uses API Only's pinned host, token isolation, and audit log.
- The guard's exit status is the contract: 0 done and verified, 2 refused or failed, 3 sent but
  unverified. A 3 propagates out of these operations unchanged and is never retried.

## Operations

| Operation | Why it is not a single API call |
| --- | --- |
| `student-attention` | joins analytics summaries with a name lookup for only the flagged students; transparent signals, not a risk score or a roster dump |
| `class-outlook` | one read-only report across the instructor's chosen courses: today's prep (what class covers from modules and calendar events, what to discuss, tests coming, what must be ready) and to-do (grading waiting, what is due, what to fix before it is due, late work, student comments) or last week's wrap-up and this week ahead (covering, newly introduced work, tests, class trends), in the instructor's own time zone |
| `course-check` | reads seven kinds of course object and checks every date against the term: outside it, out of order (opens after due, closes before due), or due unpublished in the first two weeks; lists what it cannot check |
| `prepare-submission-review` | resolves one submission, deduplicates files across attempts, downloads each through API Only, reports provenance and SHA-256 |
| `download-assignment-submissions` | the same across one assignment, up to 500 files and 5 GiB (500 MiB per file), with file/student/attempt provenance and no submission text |
| `run-plan` | an ordered list of writes shown as one dry run and approved once; each step is its own audited, read-back write; a post may capture a field of what it created for later steps' `{name}` placeholders; stops at the first uncertain result and reports which steps ran; up to 50 steps |
| `create-rubric` | converts a flat criteria list into Canvas's indexed shape and reads every criterion back; with `--assignment-id`, the same write attaches it to that assignment with "use this rubric for grading" off, proven by reading the assignment back |
| `grade-with-rubric` | reads the live rubric, rejects criterion IDs absent from it, switches an automatic-posting assignment to manual posting through the guard's `post-policy` verb, hides any grade a student in the run can already see (`hide-grades`), then writes each student's criteria and comments - and the stated grade, when the entry carries one - as an individually audited write the guard proves criterion by criterion; up to 50 students; then switches the assignment back to automatic, which posts nothing held; releasing the grades is the instructor's Post grades click, never the tool's |
| `grade-batch` | writes one points grade per student (1-100, `--max-rows`) from `{"grades": [{"student_id", "grade"}]}`: refuses a duplicate, a missing submission, a bad or too-high grade, a non-points or group assignment; the dry run shows the class mean, stdev, min and max before and after, and each name, current score, new grade and markers (extra, entered by a person, excused, already); rows already in place are skipped; one read-back PUT per row, bound to the dry run |
| `course-copy` | checks all four term dates and an empty target before the one write Canvas would otherwise run with silent defaults, lists the source's section and student due dates a copy drops, previews shifted dates with Canvas's own formula, then watches the copy finish, reads its issues and runs `course-check` on the new term |
| `course-reschedule` | moves dates for holidays and a new class meeting time: reads every assignment, quiz, ungraded discussion and module, leaves past dates alone, moves each item whole or not at all, lists what it will not touch and who Canvas will email, then one PUT per object bound to the dry run and a `course-check` |
| `regrade-quiz-question` | rewrites a classic quiz question's answer key and rescores every completed attempt of that question: one write for the key, then one audited, individually read-back write per attempt, with the attempt's score read at ?attempt=N because the assignment submission's history lags it; the digest also covers the answer key as written |
| `appointment-group` | creates, duplicates or edits a Scheduler group of one course: expands blocks of time into slots in the instructor's zone, refuses overlaps, past slots and daylight-saving guesses, shows who can sign up, the limits in words and who is notified, and proves the slots, the limits and the publish with its own read after the writes, because the guard's read-back cannot see them |
| `set-published` | reads the assignment before one PUT of its published state, and refuses to publish once the due date has passed; Canvas itself refuses to unpublish one with submissions |
| `post-announcement` | checks a title and a plain-text message (no invisible characters, a length limit), escapes the message into paragraphs, then one POST that posts at once to everyone in the course |
| `create-assignment` | checks the name, points, due date, submission types and group, reads the course's assignments to refuse a name already there, then one POST of an assignment that is always unpublished |
| `edit-assignment-instructions` | reads the assignment and binds its current text and published state into the plan, refuses text already in place, then one PUT replacing the instructions with plain text; a change since the dry run refuses |
| `create-calendar-event` | reads the calendar's time zone, refuses a past start or a daylight-saving guess, then one POST on a course calendar or the instructor's own; takes no `--course-id`, the course is in the definition |
| `edit-calendar-event` | reads the event and refuses assignment dates, Scheduler slots, repeating and per-section events and other people's calendars, then one PUT of only the fields given |
| `delete-calendar-event` | reads the event and refuses the same kinds, then one DELETE; Canvas notifies no one, and the plan says so |

The read operations are open; the two download operations and every write require the same Codex
prompt, dry-run, explicit approval, and API Only read-back evidence. Every write that takes a
`--definition` prints a `plan_digest` in its dry run, and `--yes` needs it as `--expect-plan
DIGEST`: the approval names the dry run, and a changed definition or Canvas is refused with
nothing sent. `grade-with-rubric` never replaces an excusal, an assessment, or a score a person
entered unless `--replace-existing` is passed, and never an excusal at all. See `SKILL.md` for the
operator workflow.
