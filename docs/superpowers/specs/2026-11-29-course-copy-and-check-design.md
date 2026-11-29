# course-copy with date shifting, and course-check

Status: written 2026-11-29 for the overnight run; the owner asked for it and waived approval.
Evidence: scratchpad `research-canvas-endpoints.md` and `research-github.md`. The date-shift
behaviour comes from canvas-lms source `app/models/importers/course_content_importer.rb`
(`shift_date`, `adjust_dates`). Check every parameter against them, and add what's new to the
canvas-api-authoring references with citations.

## Why it's an operation

Copying last term's course and moving its dates is a single Canvas request. But that request
fails quietly in several ways:
- if any of the four dates is missing, nothing is shifted;
- omitted dates default to the destination course's dates;
- section and student due-date overrides aren't copied at all;
- a failed date step still ends "completed" with only a warning.

So the operation's worth is the validation before the copy and the verification after it. The
verification is also useful on its own, before any term starts, as `course-check`.

## course-check (read-only)

    canvas_api_operations.py course-check --course-id N [--term-start DATE --term-end DATE]

- Term dates default to the course's term (or course start/end); if neither exists and none are
  given, refuse with the flag names. DATE is `YYYY-MM-DD`, read in the instructor's zone (from
  the profile, as in class-outlook).
- It reads assignments (`include[]=all_dates`), quizzes, discussion topics, announcements,
  calendar events (`context_codes[]=course_N`, `all_events=true`), modules and pages. Then it
  flags each object whose dates are:
  - **outside the term**: any due, lock, unlock, delayed-post or todo date before term start or
    after term end;
  - **out of order**: unlock after due, lock before due;
  - **due and unpublished in the first two weeks of term**: published items aren't flagged.
- It lists what it can't check: dates typed into page and syllabus text, and New Quizzes and LTI
  tool dates.
- Output: counts per object type, `problems` (object type, id, name, field, value, problem; capped at
  50 with `more`), and `not_checked`.
- Classified with the other reads in `OPERATION_READS`.

## course-copy (a write)

    canvas_api_operations.py course-copy --course-id TARGET --definition copy.json (--dry-run | --yes --expect-plan DIGEST)

The definition is an exact object:

    {"source_course_id": 123,
     "old_start": "2026-01-12", "old_end": "2026-05-08",
     "new_start": "2026-08-19", "new_end": "2026-12-11",
     "day_substitutions": {"1": "2"},   // optional: Monday→Tuesday, Canvas weekday numbers 0-6
     "into_nonempty": false}            // optional

**Validation, all before any write:**
- All four dates are required and must parse, with each end after its start. Their absence is
  exactly the silent no-shift case, so there are no defaults.
- The source and target must differ, and both must be readable.
- The target must be empty: no assignments, quizzes, discussions, pages or modules. Otherwise
  the copy is refused unless `into_nonempty` is true, because a copy never clears what's there
  and can duplicate it. The dry run reports the counts either way.
- Day substitutions take weekday keys and values 0-6.

**Dry run** prints: the source and target names and terms; the four dates and the zone; the
substitutions; the target's current counts; and the source's assignments with section or student
overrides (`has_overrides`), listed by name. The heading says these won't be copied and must be
re-created. It also prints a few sample shifted dates computed with Canvas's formula: the
proportional scaling, then weekday kept or substituted, as in `shift_date`. And it prints the
`plan_digest`, as in the bind-approval spec. Approval is then bound to it.

**--yes**:
1. Calls `bind` (the digest is recomputed from the same reads), then makes ONE guard `post` to
   `courses/TARGET/content_migrations` with `migration_type: course_copy_importer`,
   `settings[source_course_id]`, and `date_shift_options` (`shift_dates: true`, the four dates,
   `day_substitutions`, `time_zone`). Before writing this, read the guard's POST read-back rule
   (`do_post`, `compare_fields`) and Canvas's content-migration JSON
   (`lib/api/v1/content_migration.rb`). The guard must be able to prove at least one requested
   field and must find none contradicted. If the body shape can't be proved, use the guard's
   `--created-id` flag or narrow the body. Never weaken the guard to make it pass.
2. Polls the migration's `progress_url` path through the guard's `get` every 10 s, for up to 15
   minutes. `completed` → step 3. `failed` → exit 3 with the migration issues. Still running at
   the limit → exit 3: "the copy was started and is still running; run course-check when Canvas
   shows it finished". An unknown state is never treated as success.
3. Reads `content_migrations/:id/migration_issues`. Any issue of type `error` → exit 3, with the
   issues. Warnings are reported.
4. Runs course-check on the target with `new_start`/`new_end` as the term, and includes its
   result. If course-check problems remain after a completed copy, exit 0 with the problems listed:
   the copy itself succeeded, and the listed problems are the instructor's to fix.

The write is one post, so a failure before it sends nothing (exit 2). Once it's sent, anything
that can't be proved is exit 3. A completed copy is never retried.

Classified with the prompted operations in `OPERATION_PROMPTS`.

## Tests

- Validation: each refusal sends nothing.
- The digest binds the definition and the target's counts.
- The post body is exact.
- Polling: completed, failed, unknown and timeout, using a fake clock. The real wait goes through
  a module-level `time.sleep` the tests patch.
- Error issues → 3.
- course-check flags:
  - each problem kind;
  - a quiz unlock date outside the term;
  - an announcement's delayed_post_at;
  - a calendar event;
  - a module unlock_at.
- The shift-sample formula matches Canvas's: a Monday in the old term lands on a Monday, scaled
  proportionally, and a substitution moves it.

## Docs

- `level2/SKILL.md`: when to use each, and the warning about overrides.
- `level2/README.md`: rows.
- `docs/IT-REVIEW.md`: one line each.
- The canvas-api-authoring references: content migrations, the date-shift options, and the fields
  that are and aren't shifted, with citations.
