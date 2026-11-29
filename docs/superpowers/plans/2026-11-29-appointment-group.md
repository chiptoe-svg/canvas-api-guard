# appointment-group: implementation plan

**Spec:** docs/superpowers/specs/2026-11-29-appointment-group-design.md (accepted by a hostile review
with fixes applied)
**Evidence:** /private/tmp/claude-501/-Users-admin-projects-canvas-apiguard/7354a6f7-5b71-4668-8f0a-bb2a8b7d75f8/scratchpad/overnight/research-appointment-groups.md
(it holds a paste-ready "Appointment groups (Scheduler)" reference section and sources.md entries),
review-specs-prep-reschedule-ag.md (appointment-group sections), and probe-ag/probe_ag.py (the
guard's observed read-back on these writes), all in the same directory.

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

## Task 1: definition and slot expansion

- Parser; `create`/`duplicate`/`edit` validation; block expansion in the instructor's zone with
  DST refusals; overlap/past/cap checks; `who` resolution (sections, group set) with names.

## Task 2: dry run

- The plan document per the spec (calendar, who, limits in words, slots, notifications, warnings,
  steps), the step simulation, the digest including existing slots' child_events_count.

## Task 3: --yes

- Writes in the specified order, the final GET comparison (sets), publish last and its own
  read; exit codes.

## Task 4: docs

- level2/SKILL.md (ask for the critical fields every time; publishing cannot be undone and who is
  notified; listing and deleting through the guard with a JSON body), README, IT-REVIEW, rules,
  the reference section and sources.md.
