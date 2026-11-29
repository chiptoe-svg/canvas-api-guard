# class-outlook: implementation plan

**Spec:** docs/superpowers/specs/2026-11-29-class-outlook-design.md
**Evidence:** /private/tmp/claude-501/-Users-admin-projects-canvas-apiguard/7354a6f7-5b71-4668-8f0a-bb2a8b7d75f8/scratchpad/overnight/research-canvas-endpoints.md
and research-github.md (same directory).

## Global constraints

- Standard library only; Python 3.9 (`/usr/bin/python3`); `zoneinfo` is available. No new modules or
  files except tests in `test_canvas_api_operations.py` and the docs named in the spec.
- Read-only: only `guard_get` and `all_items` (existing helpers) reach Canvas. Never call a write
  helper.
- Compact and reviewable. The repo's owner values a small, legible diff over flexibility: no
  config files, no plug-in registries, no classes where functions do. Aim for roughly 250 lines of
  code or less; justify going over.
- Output: one compact JSON document (`separators=(",", ":")`, `sort_keys=True`), returned from
  the operation function so `main` prints it.
- Every Canvas parameter used must appear in the canvas-api-authoring references or the
  research notes with a citation. Add any new ones to the matching reference file and to
  `.claude/skills/canvas-api-authoring/sources.md`, in its format; run
  `python3 -m unittest discover -s tools` afterwards.
- Tests: `python3 -m unittest` passes in full. Red-proof each new test (revert its fix, see it
  fail, restore). The replay-probe test needs a clean tree.

## Task 1: time and course selection

- `local_zone()`: profile `time_zone`, then course `time_zone`, then UTC, with the source named.
- `day_window(zone, now, period)`.
- `current_teacher_courses()`.
- Parser: `class-outlook` with `--period {today,week}`, repeatable `--course-id`, `--all-current`,
  exactly one required, at most 10 courses.
- Rules: add `class-outlook` to `OPERATION_READS` in `codex/canvas-api-guard.rules`, with a
  `match` example. The rules tests read the parser and the lists.
- Tests: the boundaries in a non-UTC zone, the fallback chain, term filtering, the flag rules.

## Task 2: the per-course reads and the today sections

- Reads 1-4 as in the spec, with submissions chunked at 50 assignment ids.
- `to_grade`, `due`, `fix_before_due`, `late_since_yesterday`, `comments_waiting`; the caps with
  `more`; `courses_skipped`.
- Tests per the spec's list.

## Task 3: the week sections

- `closed_last_week`, `students_to_contact` (reasons with value and threshold, `thresholds`
  printed once, the plain-words note), `this_week`.
- Tests: missing excludes excused; no activity data is never "inactive"; the sort order; the caps.

## Task 4: docs

- level2/SKILL.md, level2/README.md and docs/IT-REVIEW.md as in the spec. Bump Level 2's minor
  version only if the branch hasn't already bumped it past 0.19.0; check `git log` and the
  USER_AGENT.

Commit after each task in the repo's style, ending with:

    Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
    Claude-Session: https://claude.ai/code/session_018Sg4JytXUDBceJk8aRCqFp
