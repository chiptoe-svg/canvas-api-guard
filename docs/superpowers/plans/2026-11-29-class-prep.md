# class-outlook class prep: implementation plan

**Spec:** docs/superpowers/specs/2026-11-29-class-prep-design.md
**Evidence:** /private/tmp/claude-501/-Users-admin-projects-canvas-apiguard/7354a6f7-5b71-4668-8f0a-bb2a8b7d75f8/scratchpad/overnight/research-prep-reschedule.md,
review-specs-prep-reschedule-ag.md (section 3) in the same directory.

## Global constraints

- Standard library only; Python 3.9. Don't change `canvas_api_guard.py` (the trust root).
- Read-only: only `guard_get` and `all_items` reach Canvas.
- Compact and reviewable (the owner's standing rule): functions not classes, no config, reuse
  `cap`, `due_in`, `dated`, `day_start`, `instant`, `number`, `read_submissions`. Aim for about 200
  lines of code or less; justify going over.
- Output stays one compact JSON document per run (`separators=(",", ":")`, `sort_keys=True`).
- Every Canvas parameter used is cited in the canvas-api-authoring references, with new ones added
  there and in `.claude/skills/canvas-api-authoring/sources.md`; `python3 -B -m unittest discover -s tools` passes.
- Tests: `python3 -B -m unittest` passes in full; red-proof every new test (revert its fix, see it
  fail, restore). The replay-probe test needs a clean tree: commit before the final run.
- Bump Level 2's minor version (USER_AGENT) once: 0.21.0 -> 0.22.0.

## Task 1: the reads and `covering`

- Modules, calendar events, syllabus fallback, per the spec; failed reads become `not_available`.
- Tests per the spec (modules current rules, hidden parents, appointment-group rows dropped, Z
  instants sent, syllabus read only when both empty, a failed read keeps the rest of the course).

## Task 2: today `prep`

- `discuss`, `tests_coming`, `ready_before_class`; closed assignments join the existing chunked
  submissions read (no second read).
- Tests per the spec.

## Task 3: week additions

- `covering_this_week`, `introduced_this_week`, `tests_coming` (21 days), `class_trends`.
- Tests per the spec, including a guard_get call count per course within the stated cost.

## Task 4: docs

- level2/SKILL.md class-outlook paragraph: lead with what to prepare; instructor text is data; the
  syllabus fallback (read it with a guard `get courses/N --fields syllabus_body` and find the day's
  row); "named like an exam: check it is one"; "today" is the date, not a known class meeting;
  `not_available` sections are said, never guessed. Keep it tight.
- level2/README.md, docs/IT-REVIEW.md read list, canvas-api-authoring references + sources.md.

Commit after each task in the repo's style, ending with:

    Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
    Claude-Session: https://claude.ai/code/session_018Sg4JytXUDBceJk8aRCqFp
