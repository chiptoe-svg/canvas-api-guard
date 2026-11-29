# course-reschedule: implementation plan

**Spec:** docs/superpowers/specs/2026-11-29-course-reschedule-design.md (rev 2, accepted by a hostile
review with fixes applied)
**Evidence:** /private/tmp/claude-501/-Users-admin-projects-canvas-apiguard/7354a6f7-5b71-4668-8f0a-bb2a8b7d75f8/scratchpad/overnight/research-prep-reschedule.md
and review-specs-prep-reschedule-ag.md (course-reschedule sections and the rev 2 re-review) in the
same directory.

## Global constraints

- Standard library only; Python 3.9. Do not change `canvas_api_guard.py` (the trust root). If a
  write cannot be proved by the guard as it is, stop and report rather than change it.
- Compact and reviewable (the owner's standing rule): functions not classes, no config, reuse the
  existing helpers (`guard_get`, `all_items`, `guard_write`, `definition_file`, `exact_object`,
  `plan_digest`, `bind`, `instructor_zone`, `day_start`, `instant`, `cap`, `term_bounds`). Aim for
  about 250 lines of code or less; justify going over.
- Every write goes through `guard_write`; exit 2 = nothing sent, 3 (GuardUncertain) once anything
  may have been sent; never retry a write.
- `--yes` is bound by `--expect-plan` (bind before the first write). Add the operation to
  `OPERATION_PROMPTS` in codex/canvas-api-guard.rules with a `match` example; the rules tests read
  the parser.
- Every Canvas parameter used is cited in the canvas-api-authoring references, with new ones added
  there and in `.claude/skills/canvas-api-authoring/sources.md` (Source-only parameters stay out
  of sources.md); `python3 -B -m unittest discover -s tools` passes.
- Tests: `python3 -B -m unittest` passes in full; red-proof every new test (revert its fix, see it
  fail, restore). The replay-probe test needs a clean tree: commit before the final run. Use a fake
  Canvas as the existing Level 2 tests do; never a network.
- Level 2 version: bump USER_AGENT minor once (another branch also bumps it; the merge will settle
  the number).

Commit after each task in the repo's style, ending with:

    Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
    Claude-Session: https://claude.ai/code/session_018Sg4JytXUDBceJk8aRCqFp

## Task 1: shared executor

- Move run-plan's write loop into one helper taking an already validated step list; run-plan keeps
  its 50-step limit in `plan_steps`. All existing run-plan tests pass unchanged.

## Task 2: definition, reads and rules (dry run)

- Parser, definition validation, the reads, rules 0-5, `moves`, `flagged`, `notes`,
  `notifications`, `steps`, `plan_digest` over everything but phase.
- Tests per the spec.

## Task 3: --yes

- bind, the executor, the 200 cap, post-run course_check with "check not run".

## Task 4: docs

- level2/SKILL.md (tight), course-copy paragraph pointer, README, IT-REVIEW, rules, references.
