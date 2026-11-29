# course-copy and course-check: implementation plan

**Spec:** docs/superpowers/specs/2026-11-29-course-copy-and-check-design.md
**Evidence:** /private/tmp/claude-501/-Users-admin-projects-canvas-apiguard/7354a6f7-5b71-4668-8f0a-bb2a8b7d75f8/scratchpad/overnight/research-canvas-endpoints.md,
research-github.md, and the copied Canvas source under src/ in that directory.

## Global constraints

- Standard library only; Python 3.9. No new modules. Don't change `canvas_api_guard.py` (the
  trust root). If the guard can't verify the content-migration POST as it is, stop and report
  rather than change it.
- Compact and reviewable: aim for about 250 lines of code or less across both operations;
  justify going over.
- Reuse the existing helpers: `guard_get`, `all_items`, `guard_write`, `definition_file`,
  `exact_object`, `bind`/`plan_digest` (from the bind-approval change already on this branch),
  `local_zone` (from class-outlook already on this branch).
- Exit codes: 2 when nothing was sent; 3 once the post is sent and anything is unproved.
- Every Canvas parameter is cited in the canvas-api-authoring references, with new ones added
  there and in sources.md; `python3 -m unittest discover -s tools` passes.
- Tests: `python3 -m unittest` passes in full; red-proof every new test.
- Polling uses `time.sleep` through a module-level name the tests patch. No real waits in tests.

## Task 1: course-check

- The parser, term-date resolution, the reads per object type, the problem rules, `not_checked`,
  the caps.
- Rules: `OPERATION_READS`.
- Tests per the spec.

## Task 2: shift formula and course-copy dry run

- `shifted(date, old_start, old_end, new_start, new_end, substitutions)` mirroring Canvas's
  `shift_date`. Read `app/models/importers/course_content_importer.rb` (copied under src/ or
  fetched raw from instructure/canvas-lms master) and cite it.
- Definition validation, target emptiness, the overrides list, the samples, the digest.
- Rules: `OPERATION_PROMPTS`.

## Task 3: course-copy --yes

- `bind`, the post, polling, migration issues, then course-check, with the exit codes per the spec.

## Task 4: docs and references

- level2/SKILL.md, level2/README.md, docs/IT-REVIEW.md, and the canvas-api-authoring
  references (content migrations: options, what is and isn't shifted, the overrides caveat).

Commit after each task, ending with:

    Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
    Claude-Session: https://claude.ai/code/session_018Sg4JytXUDBceJk8aRCqFp
