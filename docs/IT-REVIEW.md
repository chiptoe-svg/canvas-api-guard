# Review guide: canvas-api-guard API Only and optional Specialized Functions

## Purpose

This guide is for anyone who wants to review a Codex-only deployment of `canvas-api-guard`, a
local transport for an instructor's existing Canvas API token. It describes what such a review
would cover; it does not record that a review has happened. The deployment needs no additional
Canvas permissions, shared service account, MCP server, or ChatGPT Work integration.

## Review boundary

The runtime and installation boundary consists of:

| File | Responsibility |
|---|---|
| `canvas_api_guard.py` | credential retrieval, host/path validation, HTTP, audit, confirmation, and evidence |
| `install.sh` | no-network plan and root-owned installation |
| `install-from-github.sh` | immutable-commit download and visible macOS Terminal launcher |
| `codex/canvas-api-guard.rules` | installed-path reads and drafts allowed; installed-path writes prompt; known credential reads forbidden |
| `codex/config.toml` | recommended Codex sandbox and human-review settings |
| `codex/skills/canvas-api-guard/SKILL.md` | operating procedure and data-handling instructions |
| `test_canvas_api_guard.py` | offline API Only security and behavior tests, plus the rules and skill coverage tests |
| `test_canvas_api_operations.py` | offline Specialized Functions behavior tests |
| `level2/` | optional Specialized Functions, installed with `--profile specialized-functions` |


## Intended data flow

```text
Instructor request
  -> Codex skill and execution rules
  -> root-owned /usr/local/libexec/canvas_api_guard.py
  -> user Keychain or Secret Service token lookup
  -> fixed https://<installed Canvas host>/api/v1/...
  -> Canvas response
  -> Codex result in the institution-approved ChatGPT Edu account

Submitted-file review (the one flow that leaves the pinned API host)
  -> pinned https://<installed Canvas host>/api/v1/files/<id> (authenticated) for the file URL;
     on a 500/502/503/504, retried once, then falls back once to the pinned, authenticated
     https://<installed Canvas host>/api/v1/files/<id>/public_url?submission_id=<id>
  -> that URL, then any HTTPS redirect Canvas issues, with no Authorization, no Cookie,
     no forwarded Host, and no system proxy
  -> ~/.canvas-api-guard/submission-reviews/ (0700 directory, 0600 files)

Local evidence
  -> fixed ~/.canvas-api-guard/audit.jsonl (0700 directory, 0600 file)
```

The bearer token is read only by the installed process and placed only in the Authorization
header for the fixed host. It is never accepted through argv, environment, or file input and
is never printed or logged.

## Deployment assumptions

1. The user authenticates to Canvas with an individually issued token carrying only their
   existing Canvas permissions.
2. Canvas content is processed only in the institution-approved ChatGPT Edu account.
   The repository does not independently prove the institution's contractual or policy
   approval; deployment owners must verify the effective account and workspace.
3. The workstation is managed and the local audit log is handled as confidential education
   data because it can contain names, grades, and before/after changes.
4. `approvals_reviewer = "user"` remains effective, so a person—not an automated reviewer—
   answers Codex prompts for Canvas writes.
5. The installed script and system configuration remain root-owned and unmodified.

## Security objectives and implementation

### Keep the token out of agent-controlled storage

- macOS uses the fixed `/usr/bin/security` executable. The guard reads the token with a hidden
  prompt, refuses an empty entry, and writes it to `security` over stdin (password and retype);
  the stored item is read back and must equal what was typed. The token does not enter argv, a
  file, or an environment variable. (Earlier, `security` prompted on the terminal itself; it
  discards input typed before its prompt appears, so a quick paste stored an empty token.)
- Linux accepts only a fixed, root-owned, non-group/world-writable `secret-tool` executable
  at `/usr/bin/secret-tool` or `/usr/local/bin/secret-tool`.
- Account selection uses the effective UID's password-database entry rather than `USER` or
  `LOGNAME` environment variables.
- Dry-runs and refused non-TTY writes do not read the token.
- Before any token read, the guard requires its own real path, the fixed configuration file,
  and every ancestor directory to be owned by root and not writable by group or others, naming
  the first component that fails. This runs only after the configuration is found and read, so
  on a machine with no installed configuration a source-tree copy is refused earlier, with "no
  Canvas configuration"; on a machine that does have the configuration installed, that same copy
  is refused here instead, because its own path is not root-owned. The check stands down only
  when the configuration path has been redirected by the offline test seam, which the installed
  guard never does. It reads ownership and mode bits only - a POSIX ACL granting extra write
  access is invisible to it - and it proves the path of a copy launched as a program, not an
  already-running process with forged globals; the Codex rules' absolute-path match is the layer
  that stops those.
- The same bar applies to the interpreter running the guard, not only the guard file: both
  `canvas_api_guard.py` and the Specialized Functions program pin an absolute
  `#!/usr/bin/python3` shebang, and before any credential use the guard additionally requires
  `sys.executable` itself to resolve to a root-owned, non-group-writable regular file - because
  `python3 canvas_api_guard.py` runs whatever `python3` the caller's `PATH` supplies, and that
  process is the one that reads the keychain. `install.sh` refuses to install without a
  root-owned `/usr/bin/python3`.

### Keep the token on one destination

- `/usr/local/etc/canvas-api-guard/config.json` is the only host configuration.
- At the installed path, the file and every ancestor directory must be owned by root and not
  writable by group or others; the installer creates it as root-owned `0644`. "Owned by root or
  the current user" is the offline test seam's rule for a redirected config, never the installed
  guard's.
- There is no production `--host` option.
- The URL builder forces HTTPS and rejects paths containing a scheme, host, traversal,
  whitespace, or backslash. It also rejects any literal `%` in the path portion of every request
  regardless of destination, not just the two prefixes just below; percent-encoding is still
  accepted in the query string, after `?`.
- Two path prefixes a faculty pilot never needs are refused for every verb, reads included:
  `/api/v1/accounts/...` (account administration) and `/api/v1/developer_keys/...`. This is
  deliberately not a list of "dangerous" operations - such a list invites the belief that what is
  missing from it is safe. Every other write is still gated the ordinary way, by a person seeing
  the URL and the changed fields and confirming.
- Every redirect on an authenticated API request is refused, including a same-host redirect.
- A submitted-file download does follow Canvas's HTTPS redirects, and no hop carries the token,
  a cookie, a forwarded Host header, or proxy credentials - the first hop already carries none.
  On a 500/502/503/504, the file-URL fetch is retried once, then Canvas's submission-authorized
  `public_url` endpoint is tried once; nothing else retries. Each attempt's `download`/
  `download-response` audit pair records its route and, on failure, whether it will retry and
  the next route, plus each hop's status and hostname - never the signed URL.
- Pagination links are returned only when their host matches; they are never followed
  automatically.
- One path outside `/api/v1/` is reachable: `POST /api/graphql`, sent only by the `post-policy`
  verb with one mutation string embedded in the program (`POST_POLICY_MUTATION`) and two
  validated variables, an assignment id and a boolean. The caller supplies no query text, and
  the ordinary `post` verb cannot address that path, because every path it takes is prefixed
  `/api/v1/`. The result is read back through the REST assignment object. A GraphQL error is
  treated as a refusal (exit 2, a refusal record); a read-back that does not show the requested
  policy is exit 3.
- The same path is sent by the `hide-grades` verb, with a second embedded mutation
  (`HIDE_GRADES_MUTATION`) and validated variables: an assignment id and 1-50 student ids. It
  hides those students' posted grades; Canvas runs it as a background job, so the read-back
  polls each student's `posted_at` on the REST submissions list until it is null, and exit 3 if
  it is not after about 15 seconds.

### Require and record write approval

- `POST`, `PUT`, `PATCH`, and `DELETE` require a TTY confirmation or explicit `--yes`.
- A non-TTY write without `--yes` is refused before credential or network access.
- The Codex rules authorize only `/usr/local/libexec/canvas_api_guard.py`.
- Installed-path reads are allowed; installed-path writes prompt the user. The `draft` verb is
  allowed too: it is a write the guard refuses unless it can prove no student can see the result
  (Publishing, below).
- Source-tree copies, interpreter invocations, aliases, and wrappers match no allow rule.
- Known direct Keychain/Secret Service read commands are forbidden by the rules file.

`--yes` is evidence that the user approved in Codex's prompt; it is not cryptographic proof
of identity. The local audit, Codex transcript, and Canvas server record provide separate
correlation sources.

### Fail closed after consequential writes

- `POST`/`PUT`/`PATCH`: one rule. Every requested leaf field the read-back object exposes must
  match it. A requested field the object does not expose is reported with `match: null` and
  cannot fail, because it proves nothing either way; a write whose read-back proved none of the
  requested fields is uncertain. Numbers match within Canvas's two-decimal rounding; a
  timezone-aware timestamp matches when it names the same instant (Canvas returns UTC, a request
  may carry an offset); everything else matches as case-insensitive text.
- The same rule applies one level deeper when a write body carries a list or an object: it is
  compared member by member, a member the read-back does not expose is unknown and disproves
  nothing, and the value counts as proved when at least one comparable member is proved and none
  is disproved. For a quiz-submission score write this means the guard's `verification: passed`
  proves only that the named attempt number was accepted, not the score itself; the Level 2
  regrade operation proves each score by its own read-back of the resulting attempt.
- Three corrections, each found on a live sandbox where a correct write ended uncertain (1.24.0).
  After a POST the evidence object is the whole created object under `-o json` (a terminal still
  prints ten keys), so a plan can capture a quiz's `id`; the audit log still records no object.
  The group-category, group and late-policy creates are read where Canvas serves them (a fixed,
  anchored table in `post_read_path`, built from the POST path and the validated id, never from
  response URLs). A body wrapped in one key, `{"late_policy": {...}}`, is compared with the
  read-back's single inner object of that same key.
- Clearing a grade (1.25.1, found live). `posted_grade` of `""` clears it and Canvas then returns `entered_grade` and `grade` as null, which an exact comparison called a mismatch, so a correct clear always ended exit 3. An empty requested value now matches a null or empty read-back; a clear Canvas ignored leaves the old grade and still mismatches.
- Rich-text read-backs (1.25.0, found live). Canvas adds the account's mobile overrides to the
  rich-text fields it returns over the API: one `<link rel="stylesheet" href=...>` per override
  stylesheet in front and one `<script src=...></script>` per override script behind
  (`lib/api/html/content.rb`, `add_overrides_to_html`). They are never stored, yet an exact
  comparison made every correct rich-text write uncertain. The comparison now sets those two exact
  shapes aside from the READ-BACK only, at its start and end, and only for the fields
  `description`, `message`, `body`, `question_text`, `syllabus_body`, `html` and the three
  `*_comments_html` (a member of a structured value by its own key). Every other field, such as a
  name or title, is compared exactly. This is safe because Canvas's sanitizer
  (`canvas_sanitize.rb`) allows neither `<link>` nor `<script>` in rich text, so such a tag there
  can only be the injected one; the remainder is compared by the usual rule and any other difference
  still fails. The field is matched by name, so a few plain-text fields that share a name (a
  group's or appointment group's `description`, a rubric criterion's `description`) get the same
  treatment; there it could pass a write Canvas acknowledged but did not apply only if the stored
  value already began with that exact tag. Accepted as negligible (review of 1.25.0).
  A page create is read back at `courses/N/pages/page_id:<page_id>`, since a page
  response carries `page_id` and `url`, no `id`.
- For a rubric grading write the guard proves each criterion at `rubric_assessment.<id>`: a
  criterion the returned assessment omits is disproved, and only an assessment Canvas does not
  return at all is unknown. The grade itself is proved through `score`; the Level 2 grading
  operation additionally refuses to count a student as written unless that `posted_grade` row
  proved, so one proved criterion can never carry an unproved grade.
- A submission comment (`comment[text_comment]` on a submission `PUT`) is read with
  `include[]=submission_comments`, which returns each comment as plain text (Canvas stores it
  stripped and HTML-sanitized), and is proved only when one more comment with exactly the
  requested text exists than before the write. Text with real markup reads back without its tags
  and stays unproved. An empty comment is refused: Canvas answers 200 and creates none.
- A Classic quiz extension `POST` answers with no id at a path with no read, so it is proved from
  the quiz's submission list, which holds each student's `extra_time`, `extra_attempts` and
  `manually_unlocked`; a student missing from that list disproves the write. Keys Canvas ignores
  and values it would silently change (negative, over its caps, a non-boolean unlock) are refused,
  so one proved value cannot carry a dropped one. `extend_from_*`, which cannot be read back, goes
  alone and ends unproved. Reading that list makes Canvas grade the quiz's overdue attempts, as it
  does whenever a teacher lists them.
- `POST` must locate the created object first, in this order: the response field named by
  `--created-id`, which defaults to the response's own top-level `id`; then, only when
  `--created-id` was not given and no `id` came back, a usable same-host `Location` header. An
  explicit `--created-id` that does not resolve is `WRITE STATUS UNCERTAIN` and never falls
  back to `Location`.
- `DELETE`: the read-back must return HTTP 404.
- Any mismatch, unprovable write, read-back failure, missing created-object location, or
  still-present delete target is `WRITE STATUS UNCERTAIN` and is never retried automatically. So is a write whose
  own request timed out, failed in transport, or returned 5xx: Canvas may have applied it.
  A 4xx on the write itself is Canvas answering that it did not apply the change, so that is
  an ordinary failure; Canvas's stated reason from the error body (its `errors` messages, at most
  300 characters) is shown to the person on stderr and is not written to the log, and a read's
  4xx keeps the bare status line because a read-back failure can become a logged note.
  Submission-file downloads retry separately, on their own schedule.
- Exit codes: `0` completed, and any write verified; `2` refused or failed with nothing
  applied; `3` a write may have been applied and could not be verified (`WRITE STATUS
  UNCERTAIN`).
- Every single response body read from Canvas is bounded at 8 MiB. An oversized plain read is
  refused outright (exit `2`) before it reaches the model; an oversized read-back required after
  a write is `WRITE STATUS UNCERTAIN` (exit `3`) instead, because the write itself was already
  sent and only its confirmation is unreadable. `--all-pages` is bounded separately, by its own
  200-page cap; each page underneath that cap is still subject to the 8 MiB limit.

### Produce useful, protected audit evidence

- The fixed log path has no command-line override.
- The directory must be owned by the current user and mode `0700`.
- The file is opened with append and no-follow semantics where supported and must be a
  regular user-owned `0600` file.
- A write's request event is flushed and fsynced before network I/O.
- Response bodies and credentials are excluded.
- A read is one line, written after the response: verb, path, status, and byte count. A write
  is three: the request before it is sent, the response after it, and the evidence - plus the
  pre-read and read-back each add their own `read` line, so a `put` command produces five audit
  lines in total.
- Write evidence includes the Canvas user ID and student name when Canvas returns the user
  object, plus requested/before/after fields and the verification result. String values in those
  fields, and in the request record's body, are cut at 200 characters with an explicit
  `...[truncated]` marker; the instructor's own output carries the whole value.
- Every record carries a per-run correlation id, assigned once when the process starts so no
  two runs can race to create it, letting a request, its evidence, and its refusal be read as
  belonging to the same run even when a reused process ID would not distinguish them. Each
  record is written with a single `os.write` on the append-mode descriptor, so a record from one
  concurrently running guard cannot be split apart by a write from another; this removes
  interleaving between two runs, it does not order them.

The audit log is not protected from root. It has no automatic retention, forwarding, or
rotation policy. `audit prune --older-than DAYS` gives an operator a manual way to remove
records older than a window - it keeps any line whose timestamp it cannot read, never deletes
the log file itself, and logs its own run - and the guard documents 180 days as the pilot
retention default, but nothing in the guard invokes prune automatically. Scheduling it, and
forwarding or rotating the log, remain deployment controls. Prune re-reads the log for records
appended after its own first pass and carries them into the replacement, but a record appended
in the instant between that final read and the atomic swap can still be lost; prune should not
be run while another guard may be active.

## Installation controls

The bootstrap `install-from-github.sh` has two modes with one code path. Run from a terminal
(a person pasting `curl ... | sh`), it opens `/dev/tty` and runs the launcher in that window,
stdin from the terminal, so the plan review, the administrator password and the token entry
happen where the person is. Run without a terminal (Codex), `/dev/tty` cannot be opened and
it opens a macOS Terminal window for the same launcher, printing a non-secret status file for
Codex to watch. Host and profile default to this repository's institution and the
Specialized Functions profile; `--host` and `--profile` override.

`install.sh --uninstall` reverses the installation for the invoking user: the two root-owned
programs (clearing the optional immutable flag first), the config directory, the Codex rules
and skills with their backups, the settings block the installer appended to
`~/.codex/config.toml` (only under the installer's own marker line, and only those three
values, so a pre-existing setting is never removed), and `installed-commit`. The audit log and
submission downloads are kept, as confidential records and audit evidence, unless
`--purge-data` is given; the Keychain item is removed only when run as the person, since root
cannot reach their login keychain, and the token itself must be deleted in Canvas, which the
uninstaller names. `--plan --uninstall` lists all of this and changes nothing. The bootstrap
passes `--uninstall` through, so a faculty member uses the same one-line command.

`install.sh --plan --host <host>` runs without root and changes nothing. It reports:

- source Git revision and whether tracked files differ;
- SHA-256 of the exact guard, Codex rule, and skill sources;
- Canvas host;
- every destination, owner, and mode, each marked `[same]`, `[differs]`, `[missing]`,
  `[link]`, or `[perms]`: `[same]` means the installed file's SHA-256 matches the reviewed
  source (the generated config included) and, for root-owned files, that it is root-owned and
  not group/other-writable; `[perms]` is matching content with wrong owner or mode;
- an explicit statement that it performs no Canvas or credential operation.

It exits 0 when a root-owned file would change, 4 when only the user-owned Codex rules,
skills, or settings would change, 3 when every file is already `[same]`, and 5 when the files
are current but the Codex settings need a person (see below). The macOS bootstrap uses those
statuses to skip the privileged step: on 4 it reruns the installer as the user, which replaces
only the user-owned files and refuses if a root-owned file differs. After any install it runs
the plan again and fails unless it reports 3 or 5; a 5 is carried into the completion-status
file as `"codex_settings":"attention"`.

Actual installation:

- requires root for any root-owned file; without root it replaces only the user-owned Codex
  rules and skills, and only when every root-owned file is already installed correctly;
- refuses a tracked, modified Git checkout unless `--allow-dirty` is explicit;
- installs the executable and host configuration as root-owned;
- backs up differing executable, config, Codex rule, and skill files;
- adds any of the three top-level Codex settings in `codex/config.toml` that
  `~/.codex/config.toml` lacks, ahead of the first `[table]`, after backing the file up. Only
  a file of single-line values is edited: one with a triple-quoted string or a multi-line
  array is reported and left byte-identical, with the lines to add. A setting present with
  another value, or set again inside a `[table]` (a profile's value overrides the top level),
  is reported in the plan and the report and never changed;
- refuses symbolic-link destinations and preserves existing Codex directory modes;
- verifies the installed guard, rule, and skill hashes against the reviewed sources;
- creates but never populates the credential store;
- makes no network call.

The user separately enters the token through hidden terminal input after installation.

### Publishing

A write that would publish a quiz or assignment in the same call that creates it is refused,
as is publishing a quiz whose pre-read shows no questions; both are logged refusals
(`refused-premature-publish`) before confirmation. Seen live: a quiz published before its
questions existed was a 0-point quiz students could take.

Nothing a student can see changes without a person's approval; building something they cannot
see yet does not need one. `draft post|put|patch|delete <path>` performs the ordinary write with
the confirmation recorded as `draft` instead of asked for, after three checks that all precede
the request: the path is exactly a quiz, assignment, page or discussion topic under a course,
one item of one, or that item's `questions`, `groups`, `reorder` or `overrides` (never a
submission; no empty segment, no query string, since Canvas reads parameters there too); the
body never sets `published` or `is_announcement` to anything but `false` at any depth (nor
`hide_from_students` to anything but `true`), and a create states `"published": false` where
Canvas reads it for that kind, because Canvas publishes pages and discussions by default; and an
existing object, or the parent of a nested path, reads back `published: false` at that moment.
Any failed check, including a proof read that fails, is a logged refusal (`refused-not-draft`)
and nothing is sent. Unpublishing a live object is not a draft: students would see it vanish. Publishing remains an ordinary write with the
prompt: the final chance to stop it, rather than a prompt at every building step.

`draft delete` additionally refuses to delete a top-level quiz, assignment, page or discussion
topic - unpublished work is still faculty work, and deleting it is not reversible without a
person's confirmation. Draft may still delete the `questions`, `groups`, `reorder` and
`overrides` nested under one of those objects. Deleting the top-level object itself remains
available, as an ordinary write with the usual confirmation prompt.

### Edge seam

The API opener now disables environment proxies (`ProxyHandler({})`), as attachment downloads
already did: the pinned host is reached directly or not at all. The importable edge seam is six
named module attributes; the host path never branches on them, and the replay probe pins the
stock audit format.

### Gateway mode

Gateway mode keeps the token in a local credential gateway instead of the keychain, for a machine
where such a gateway already holds credentials. It is off unless the root-owned configuration holds
`"gateway": {"address": "127.0.0.1:PORT", "ca_bundle": "/absolute/path"}`. The installed
configuration holds the bundle to the same root-owned bar as the guard and its configuration.

When it is on:
- No token is read and `--set-token` is refused, also when the gateway configuration is broken.
- Pinned API requests go through the gateway, which adds the person's token at the TLS boundary.
- TLS trusts only the configured bundle.
- Redirects are still refused.
- Attachment downloads stay direct and carry no credential.

Two environment variables choose whose credential is used:
- `CANVAS_GUARD_IDENTITY`: the gateway's `user:token`.
- `CANVAS_GUARD_GROUP`: which per-group log and review folder under the user's
  `~/.canvas-api-guard/groups/` is used. The base folder and `groups/` must be private
  (owned by the user, mode `0700`, not links) before a group folder is made.

The installer sets it up: `install.sh --gateway 127.0.0.1:PORT --gateway-ca /path/ca.pem`, or the same two
flags on the bootstrap. It copies the CA to `/usr/local/etc/canvas-api-guard/gateway-ca.pem`, owned by root
and mode `0644`, writes the `gateway` object, and skips the token step. An update run without the flags
keeps an installed gateway, and refuses to run if its CA has gone.

Outside gateway mode, either variable is refused, so a caller whose configuration lost its
gateway object cannot fall back to the account's own keychain token. The tunnel to the gateway
is made by the guard itself, not by urllib's proxy handler, so `no_proxy` and the system's proxy
exceptions cannot route around it. A transport error in this mode shows its type, not the
gateway's message, which could echo the identity.

Both must be plain tokens of unreserved characters, so neither can name or change a host. A
missing or malformed one is refused before anything is sent. The identity is never logged or
printed.

### Optional macOS GitHub bootstrap

`install-from-github.sh` requires a full 40-character commit SHA and the Canvas host. It clones
that exact commit into a private `/private/tmp` directory, verifies the checked-out SHA and clean
state, then creates a mode-`0700`, token-free `.command` launcher. It opens that launcher with
the explicit system application path `/System/Applications/Utilities/Terminal.app`, avoiding
dependence on an application-name lookup or `.command` file association. The test suite and
installation plan run there, and the workflow waits for Return between the plan's summary
(the version and which files change; the full plan is in a file whose path is printed, or on
screen with `--verbose`) and `sudo`, so a person can stop before the privileged step rather
than watch it scroll past.
`sudo` then requests the user's administrator password. After a successful installation, the
guard itself requests the Canvas token with hidden input and stores it in Keychain. The
launcher deletes only itself; the reviewed checkout remains available for inspection. No
Canvas API request is made.

The bootstrap is fetched from the `release` branch, whose only difference from `main` is one
commit that writes the reviewed commit's hash into the bootstrap's `RELEASE_REF` default; the
bootstrap refuses to run without a full commit hash from that default or `--ref`, verifies
the checkout matches it, and never resolves a branch name. The fetch of the bootstrap is a
branch fetch, so the trust root of the fixed command is whoever can push to `release`: the
same people who can push to `main`, and the branch should carry the same protection.
`tools/release.sh` advances the branch and refuses a commit that is not on `origin/main`;
that check is a convention of the tool, not a server-side control.

Codex's ordinary filesystem sandbox cannot launch macOS applications. Therefore, Codex must run
the exact bootstrap command with scoped host/GUI execution permission. Without that
permission, Launch Services may return `kLSNoExecutableErr` even when Terminal and its executable
are present.

After local installation succeeds, Terminal suggests the separate read-only Codex request
`In Canvas, what are my current classes?`. Keeping that authenticated smoke test outside the
installer preserves a clear review boundary: installation makes no Canvas request, while the
user's subsequent question explicitly authorizes the first audited Canvas read.

The raw bootstrap URL should use the same immutable commit supplied to `--ref`. A mutable branch
URL such as `main` is not the reviewed installation contract.

### Cross-platform reviewed-checkout alternative

The README also supplies a terminal copy/paste workflow for macOS and Linux. It clones a full
immutable commit, checks out detached HEAD, verifies the resulting SHA, runs the offline tests
and installation plan, then invokes the same root installer through the terminal's `sudo`.
After installation, the guard requests the token through hidden input in that same terminal.

This alternative does not open Terminal or use a generated launcher. On Linux it requires a
working user Secret Service session and the trusted `secret-tool` path enforced by the guard.
The checkout remains in the system temporary directory for review rather than being deleted
automatically.

## API Only versus optional Specialized Functions

API Only intentionally permits every supported method and path allowed by the Canvas token.
Its security improvement over `.env` plus direct API use is credential isolation, destination
pinning, fixed audit, explicit write approval, and verified evidence.

`get` is the only read verb. `--all-pages` follows only pagination links that pass the same
pinned-host validation, refuses a page it has already read, and stops at 200 pages, and
`--list-key` reads a list Canvas wraps in one key the same way; `--fields`
projects each returned object to named dot-paths, so a total or a narrow list needs no
agent-created shell pipeline or repeated tool calls. Codex rules allow those reads, and prompt
for every write verb and for `download-submission-file`, which copies student work to disk.

Specialized Functions are optional rather than a replacement for API Only. Their installed
program contains no token logic and no HTTP client; it invokes only the installed API Only guard,
so every underlying Canvas request keeps API Only's host pinning and audit. The read
operations are `student-attention`, an activity signal, not verified attendance, `class-outlook`
and `course-check`. `class-outlook` only calls the guard's `get`, and reads the instructor's
courses, assignments, modules, classic quizzes, discussion topics, the course's calendar events, its
syllabus text only when nothing else says what class covers (reported as present or absent, never
printed), the active student roster (names, current score, last activity),
submission states, grades and times, and submission comments, plus the instructor's
unread-message count. Module and item titles, event titles and locations, and up to 300 characters
of each event description (instructor-written text, not student text) reach the output. Every submissions read asks Canvas to leave out each submission's text
body, attachments, preview URL and discussion entries (`exclude_response_fields[]`), so student
work does not pass through. Comment text does pass through the guard to the program, which
outputs only each comment's author and time, never the text. If a Canvas deployment ignored
that parameter, those fields would reach the program but still never the output. It writes
nothing.
`course-check` also only calls `get`: it reads one course's assignments, quizzes, discussions,
announcements, calendar events, modules and pages and reports their dates against the term; it
writes nothing. It reads course content, not submissions, grades or the roster, but it does read
and print the titles of section and student date overrides, and an instructor may have named one
after a student. `class-outlook`, `course-check`, `course-copy`, `course-reschedule` and `appointment-group` also read the instructor's own
profile (`users/self/profile`) and use only its time zone.

It also provides named rubric, rubric-grading, and submission-review workflows. Each accepts
only an allowlisted JSON definition, resolves the live Canvas target before acting, requires a
reviewed `--dry-run` before `--yes`, binds the `--yes` run to that dry run, and delegates the write
and its read-back to API Only. The dry run prints a `plan_digest`; `--yes` is refused without it as
`--expect-plan`, and the plan is read again live before the first write, so a changed definition
file or a changed Canvas is refused with nothing sent.
Rubric creates name the created rubric's ID in the create response (`--created-id rubric.id`)
so the read-back is the rubric itself; rubric grading writes each student's criteria and comments and, only where the instructor
stated one, a grade, rejecting stale or invented criterion IDs, and refusing to replace an excusal,
an assessment or a score a person entered unless the instructor passes `--replace-existing` (an
excusal never); a run first switches an
automatic-posting assignment to manual posting so nothing it writes is visible to a student
whose submission is not already posted (the dry run reports each submission's `posted_at`),
and releasing grades is the instructor's own Post grades click in Canvas, never a request from
this program; batches are capped at 50 students and are individually audited
and read back rather than sent through an opaque asynchronous bulk endpoint. `course-copy` is the
one exception to that last rule, because a course copy has no other API: one guard `post` creates
a Canvas content migration into an empty course with no import or copy still under way (refused otherwise,
unless the definition allows a non-empty course), proved by its `migration_type`; the operation
then reads back the source and date options Canvas stored, watches the migration for up to 15
minutes, and checks the copied dates. A failure, an error issue, a mismatch or a time-out after
the post is exit 3. The date options are proved where Canvas shows them (`audit_info`); when Canvas
does not show them the run can still exit 0, and its output says `date_shift_options: "not shown by
this Canvas; the course-check below is the only check of the dates"`. Codex rules prompt
for each Specialized Functions write and for each of the two operations that download student
work. An API Only exit status of 3 - a write that was sent and could not be verified -
propagates out of these operations unchanged and is never retried.

- `grade-batch` writes only a points grade per student (up to 100, one audited and read-back PUT each),
  bound to its dry run by digest, and never rewrites a row already holding that score.

`course-reschedule` changes dates students see, so it is written to move less rather than more. It
reads one course (assignments, quizzes, ungraded discussions, modules; never submissions, grades
or the roster), computes every new date locally, and sends one guard `put` per changed object,
each read back by the guard. It never writes a date that is already past, never writes an item
with section or student dates, a closed grading period, checkpoints or a blueprint lock, and
moves an item whole or not at all. Its dry run lists what it will not touch and whether Canvas
will email students; `--yes` is refused unless `--expect-plan` is the digest of that dry run, run
again against live Canvas first, so a changed course or definition is refused with nothing sent.
Its writes are at most 200 objects, and an uncertain one stops the run, is reported with the
steps already made, and is never retried. It reuses the `run-plan` executor.

`appointment-group` creates, duplicates or edits one course's Scheduler group through the guard's
`post`, `put` and `delete`. The guard cannot match a group's slots or whether it was published: its
read-back does include them, but under other names (`appointments`, `workflow_state`) than the
fields sent (`new_appointments`, `publish`), so after the writes the operation reads the group once
and compares its state, settings, sign-up limits, sub-contexts and the exact set of slot times with
what it sent. A group is always created pending; the publish, which Canvas cannot undo and which
notifies the course's students, is the last write and is sent only when that comparison passes,
then proved by a further read. Any difference, or a refused write after the first, is exit 3 and
nothing is retried. The dry run names who is notified; each write is bound to it by the digest,
which includes every slot's current booking count, so a booking made after the dry run refuses
the `--yes` run. It reads the course's section names or a group set's name, and the group it
changes or copies, with its slots and booking counts; no student is named.

## Residual risks

- This is not a mandatory network proxy. Users and sufficiently privileged approved processes
  can bypass it with another Canvas client.
- API Only does not reduce the Canvas token's privileges or restrict write endpoints.
- Codex rules are prefix decisions and cannot enumerate every possible OS-level bypass.
- A user-approved process outside the sandbox may be able to access that user's credential
  store.
- Read data is returned to the model. Correct use of the approved institutional account is an
  external identity and policy control.
- A malicious root user can replace the executable/configuration or alter the audit.
- The local audit can grow without bound until deployment schedules `audit prune`, or adds
  rotation and forwarding of its own; nothing in the guard runs prune automatically.
- Submission review writes copies of student work to `~/.canvas-api-guard/submission-reviews/`
  (user-owned, mode 0700). Those files are education records, they are not deleted
  automatically, and no retention policy is enforced here; deployment owns their lifetime.
- Before/after comparison is generic and compares requested leaf fields to same-named fields
  in the returned Canvas object; unusual endpoints may need endpoint-specific verification in
  Specialized Functions.

## Reviewer commands

Run from a clean checkout. The tests do not contact Canvas or a real credential store.

```sh
git status --short --branch
git rev-parse HEAD
shasum -a 256 canvas_api_guard.py codex/canvas-api-guard.rules \
  codex/skills/canvas-api-guard/SKILL.md       # macOS
python3 -m py_compile canvas_api_guard.py test_canvas_api_guard.py
python3 -m unittest -v
sh -n install.sh
sh -n install-from-github.sh
./install-from-github.sh --help
./install.sh --plan --host school.instructure.com
rg -n "urlopen\(|build_opener|\.open\(" canvas_api_guard.py
rg -n "read_token\(\)" canvas_api_guard.py
codex execpolicy check --rules codex/canvas-api-guard.rules -- \
  /usr/local/libexec/canvas_api_guard.py get courses
codex execpolicy check --rules codex/canvas-api-guard.rules -- \
  /usr/local/libexec/canvas_api_guard.py put courses/1 -d '{}' --yes
codex execpolicy check --rules codex/canvas-api-guard.rules -- \
  /usr/local/libexec/canvas_api_guard.py draft post courses/1/quizzes -d '{}'
```

Expected policy decisions are `allow` for the installed read and draft and `prompt` for the
installed write. A source-tree command such as `./canvas_api_guard.py get courses` should have no rule.

## Pilot acceptance checks

1. Confirm the effective ChatGPT Edu account and relevant workspace controls.
2. Review the no-change installation plan and source hashes.
3. Install with the institution's exact Canvas hostname.
4. Verify executable/config ownership and audit modes.
5. Enter a purpose-created instructor token through hidden input.
6. Run one harmless `GET users/self/profile` and verify the resulting `read` audit line.
7. Run a write dry-run and confirm that Codex prompts while Canvas remains unchanged.
8. On a test object, approve one write and verify target identity, before/after fields, and
   `verification: passed` in the audit.
9. Induce or mock a read-back failure and verify exit `3` (`WRITE STATUS UNCERTAIN`) behavior.
10. Verify on a test course whether `courses/<id>/rubric_associations/<id>` reads back. Canvas
    documents no `GET` for a single rubric association, so the guard may report `WRITE STATUS
    UNCERTAIN` (exit `3`) for that one create even though it succeeded; if it does not read
    back, the note in `level2/SKILL.md` stands and the attachment is confirmed instead from
    the assignment's `rubric_settings`.
11. Establish local audit retention and incident-review ownership before broader use.
