# Bind every approval to its dry run; protect existing assessments

Status: written 2026-11-29 for the overnight run; the owner waived approval before
implementation. Covers two changes to `level2/canvas_api_operations.py`.

## 1. A `--yes` run names the dry run it approves

### The gap

Every Level 2 write operation reads its instructions from a file (`--definition grades.json`).
Codex's rule prompts the instructor with the command line, and the command line shows only the
file name. Between the dry run the instructor read and the `--yes` run they approve, the file can
be edited, or Canvas can change underneath it (a TA grades a student, a new quiz attempt
arrives). The `--yes` run then does something nobody reviewed. `regrade-quiz-question` already
closes this with `--expect-plan DIGEST`, but only optionally and only for itself.

### The rule

Every operation that takes `--definition` (`create-rubric`, `grade-with-rubric`, `run-plan`,
`regrade-quiz-question`):

- The dry run prints `plan_digest`: the SHA-256 of a canonical JSON encoding of exactly what the
  run would do and the live state it decided from. See below for what each operation includes.
- `--yes` requires `--expect-plan DIGEST`. Without it the run is refused before anything is
  read or sent: "run the dry run and pass its plan_digest as --expect-plan".
- The `--yes` run recomputes the digest from the same inputs, re-read live, BEFORE its first
  write (that includes any post-policy switch or hide), and refuses on any difference, naming
  both digests' first 12 characters. A refusal here sends nothing, so it is exit 2, not 3.
- The digest never includes `phase`, timestamps of this run, or anything else that differs
  between a dry run and a `--yes` run of the same plan.

### What each digest covers

- `regrade-quiz-question`: the rows (submission, attempt, new points), plus the
  answer key being written (question id and the correct answer ids).
- `run-plan`: the parsed steps (index, verb, path, body, capture) exactly as printed.
- `create-rubric`: the target path and the exact body.
- `grade-with-rubric`: the printed plan document without `phase`: every row (student, criteria,
  grade, comment, the existing data each row would replace), the post-policy decision, and the
  students to hide first. Because the rows carry the live score, assessment and `posted_at`, a
  grade entered between the dry run and the approval changes the digest.

### Shape

One helper, `plan_digest(document)`: canonical JSON (`sort_keys=True`, compact separators,
`default=str`), with `phase` removed at the top level, hashed with SHA-256. Regrade's digest now also
covers the answer key, because an edited key can change what's written without changing any
row. A digest printed before this change therefore no longer matches, which only means rerunning
the dry run. One helper, `bind(args, digest)`, does the refusal. Every operation prints
`plan_digest` in its first (plan) document, in the dry run and the `--yes` run alike.

## 2. Existing grades and assessments are never replaced unasked

### The gap

`grade-with-rubric` refuses a stated grade over an existing score, but:

- An entry with criteria and no grade replaces an existing rubric assessment (criteria points and
  comments a person entered) without asking. `existing_assessment: true` appears in the row,
  and that's all.
- `stale_score()` treats any score with `grade_matches_current_submission: false` as
  replaceable, including a grade a person entered before the student resubmitted. A hostile
  review of the matching upstream change (vishalsachdev/canvas-mcp#613) rejected exactly that.
- An excused submission (score null) isn't recognised as existing data.

### The rule

A row's existing data is protected when any of these holds:

- the submission is excused;
- it has a non-empty `rubric_assessment`;
- it has a score that isn't replaceable. A score is replaceable only when Canvas entered it
  (`grader_id` null or ≤ 0; only a positive integer that isn't a bool is a person) AND it's stale
  by the existing test (Canvas says it doesn't match the current submission, or it's a zero
  recorded before a late submission arrived).

The rule covers every entry, with or without a grade. One case stays allowed: an entry without a
grade on a student who has a score but no assessment adds criteria and leaves the score alone, so
it replaces nothing.

New flag `--replace-existing` on `grade-with-rubric`:

- Without it, a run where any row is protected is refused before any write. The refusal lists
  every protected student with what they hold: excused, a score and who entered it, or an
  assessment with its criterion count. It names the flag.
- With it, protected rows are written. Each row carries `replaces`: score, grade, `graded_at`,
  whether a person entered it, and the existing assessment (criterion id → points and comments).
  The instructor approves that in the dry run, and the digest binds it.
- Excused is refused even with the flag: the instructor un-excuses in Canvas first. Writing a
  grade over an excusal is an unusual change that Canvas's UI makes explicit, so the tool doesn't
  do it as a side effect.
- A replaceable Canvas-entered score still needs no flag, and is labelled as now (`replaces_score`
  with why).

`stale_score()` gains the person check, so `prepare-submission-review` also reports a person's
grade before a resubmission as already graded, and to ask the instructor first.

## Docs

`level2/SKILL.md`, `level2/README.md` and `codex/skills/canvas-api-guard/SKILL.md` wherever they
show a Level 2 `--yes` line or describe grade replacement; `docs/IT-REVIEW.md` where it describes
what an approval covers. Keep wording plain and short.

## Tests (each red-proofed by reverting only its fix)

- For each of the four operations: `--yes` without `--expect-plan` is refused with nothing read
  or sent; a matching digest proceeds; a definition file edited after the dry run is refused
  with nothing sent; for grade-with-rubric, a score that appears live between the dry run and
  `--yes` is refused before the post-policy switch.
- The digest is identical between a dry run and a `--yes` run of the same inputs.
- Protection: a criteria-only entry over an existing assessment is refused; with
  `--replace-existing` it's written and `replaces` shows the old criteria; a person's grade
  before a resubmission is refused, and with the flag it's replaced; a Canvas missing-work zero
  before late work is replaced without the flag; excused is refused with and without the flag;
  a criteria-only entry on a scored student with no assessment is allowed; grader_id of
  `True`, `"42"`, `-17` and null are not a person.
