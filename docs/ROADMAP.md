# Roadmap

The forward-looking plan. What has shipped is in the git history and RELEASE.md on the `release` branch.

## Planned

- **One task list for every install (1.28.0).** Named Level 2 operations for tasks a host service
  carries today and faculty in Codex lack: excusing an absence, removing a late penalty, changing
  dates, publishing, posting an announcement, creating an assignment, editing its instructions, and
  calendar events. Every plan digest is the literal ordered request list. The same release adds
  `quiz_id` to `regrade-quiz-question`'s digest, and checks that only the id slot is filled when
  `run-plan` and `appointment-group` resolve an id Canvas returned.

## Possible

- **Further prompt-injection protections.** The skills already say that student text is data, and
  to read as little of it as the task needs. Further steps:
  - an approval prompt that shows the full text of every write students can see, and how many
    students it touches;
  - an extra confirmation for bulk writes and deletes above a set size;
  - the guard marking student-authored fields in its output as data, not instructions (a
    trust-root change);
  - limiting the agent's own network access, so an injected agent cannot send what it read
    elsewhere. This is outside the guard: Codex approval settings, or a host service's container
    egress.
- **A write allowlist the guard enforces** ("operations only"), opt-in per install.

## Decisions pending

- Whether to build the write allowlist, and whether it is all-or-nothing or a list of named
  operations.
- Whether a digest of the rows a write is built from, rather than each request as sent, is enough
  for an unattended host service's approval (`grade-batch`, `grade-with-rubric`).
