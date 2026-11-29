# Bind approvals, protect assessments: implementation plan

**Spec:** docs/superpowers/specs/2026-11-29-bind-approval-and-protect-assessments-design.md

**Goal:** a Level 2 `--yes` run does only what its dry run showed, and grade-with-rubric never
replaces a person's grade, an assessment or an excusal unasked.

## Global constraints

- Standard library only; Python 3.9 (`/usr/bin/python3` on macOS). No new files beyond tests already
  in `test_canvas_api_operations.py`; no new modules.
- Compact and reviewable: the smallest change that meets the spec. Match the file's style: short
  docstrings that say why, error messages that name the next command, `%` formatting.
- JSON output stays compact (`separators=(",", ":")`, `sort_keys=True`), one document per line.
- Exit codes: 2 when nothing was sent, 3 (GuardUncertain) only once a write may have happened.
- Tests: `python3 -m unittest` from the repo root must pass, all of it (the replay-probe test
  needs a clean tree, so commit before the final run). Every new test is red-proofed: revert only
  its fix, watch it fail, restore.
- `codex/canvas-api-guard.rules` classifies subcommands, not flags; a new flag needs no rule change,
  but run the rules tests.

## Task 1: generic plan digest and the required `--expect-plan`

- Replace the regrade-only `plan_digest(changed)` with `plan_digest(document)` (canonical JSON,
  sort_keys, compact separators, default=str, top-level `phase` removed, SHA-256 hex), and add
  `bind(args, digest)`: on `--yes`, refuse (OperationError) when `--expect-plan` is missing or
  differs; on `--dry-run`, do nothing.
- Move `--expect-plan` from the regrade subparser to the shared `write` parent parser.
- `--yes` without `--expect-plan` is refused in `main` or `bind`, but before ANY Canvas read or
  write. Prefer the earliest point: check it right after parsing.
- Each operation builds its plan document, computes the digest, includes `plan_digest` in the
  document it prints first, and calls `bind` before its first write:
  - regrade: the digest covers the rows (submission_id, attempt, new_points) AND the answer key
    (question id, correct answer ids).
  - run-plan: the steps as printed.
  - create-rubric: the target and the body (`write_plan` prints them; compute the digest there or
    beside it).
  - grade-with-rubric: the plan document minus phase. bind() must run before `guard_post_policy`
    and `guard_hide_grades`.
- Tests: per the spec's test list for binding.

## Task 2: protection and `--replace-existing`

- `stale_score()`: a score a person entered is never stale. Person = `grader_id` is an int, not a
  bool, and > 0.
- `grade_with_rubric`: compute per row whether existing data is protected (excused; non-empty
  rubric_assessment; a score that isn't Canvas-entered-and-stale). Collect every protected row
  first. Without `--replace-existing`, refuse listing them all and naming the flag. With it, write
  them, and the row carries `replaces` (score, grade, graded_at, entered_by_person, assessment).
  Excused is refused regardless. Keep the existing `replaces_score` label for the
  Canvas-entered stale case. Remove the old single-student "already has score" refusal; the new
  check covers it. Its message pointed at a raw guard put, so keep that hint in the new refusal
  as the alternative for changing one grade.
- Update the two existing tests whose behaviour the spec deliberately changes:
  `test_a_person_entered_score_before_a_resubmission_is_labelled_as_such` and anything asserting the
  old refusal text. Don't weaken any other test.
- Tests: per the spec's protection list.

## Task 3: docs

- `level2/SKILL.md`, `level2/README.md`, `codex/skills/canvas-api-guard/SKILL.md`: every Level 2
  `--yes` example gains `--expect-plan DIGEST`; one plain sentence on why (the approval names the
  dry run); grade-with-rubric's replacement rule and `--replace-existing`.
- `docs/IT-REVIEW.md`: where it explains what an approval of a Level 2 operation covers.
- Bump Level 2's version where USER_AGENT is defined (minor).

Commit after each task with a message in the repo's style (see `git log`), ending with:

    Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
    Claude-Session: https://claude.ai/code/session_018Sg4JytXUDBceJk8aRCqFp
