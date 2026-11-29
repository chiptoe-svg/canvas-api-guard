# appointment-group: create, duplicate and edit Scheduler groups (design)

**Status:** owner asked 2026-11-29 ("create, duplicate and edit calendar appointment groups, and
understand which critical fields - how many students per appointment, which calendar it applies
to - are key"); owner agreed to a named operation. Spec/plan approval waived; release needs the
owner.
**Evidence:** scratchpad/overnight/research-appointment-groups.md (docs + canvas-lms master,
appointment_groups_api_spec.rb). Probe of the current guard (scratchpad/overnight/probe-ag/):
a create passes verification with the slots and `publish` unproved (`match: null`); a PUT that
only adds slots always exits 3, even when Canvas stored them.

## Why a named operation

The slots are the point of a group and the guard's read-back cannot see them (POST/PUT return
the group without slots); `publish` and `sub_context_codes` on a PUT are silently ignored with a
200; duplicating is read-then-create with shifted times and per-slot limits re-set. That is
computation across calls and validation of structured input.

## Command

`appointment-group --course-id N --definition group.json --dry-run | --expect-plan DIGEST --yes`
(prompted, `OPERATION_PROMPTS`). The group's calendar is course N (`context_codes` is always
exactly `["course_N"]`). Exactly one of `create`, `duplicate`, `edit` in the definition.

### create

```json
{"create": {"title": "Office hours", "location_name": "Lab 214",
  "who": {"sections": [7012, 7013]},
  "participants_per_appointment": 1, "max_appointments_per_participant": 1,
  "slots": [{"date": "2027-01-12", "from": "10:00", "to": "12:00", "minutes": 15}],
  "publish": false}}
```

- Required: `title`, `participants_per_appointment` (integer >= 1, or null = unlimited),
  `max_appointments_per_participant` (integer >= 1, or null = unlimited), `slots`, `publish`.
  They are required so the instructor decides the critical fields, never a default.
- `who`: omitted = everyone in the course; `{"sections": [ids]}` (each must be a section of
  course N); or `{"group_category_id": id}` (a group set of course N: groups sign up, not
  students). Never both.
- Optional: `description`, `location_name`, `location_address`,
  `min_appointments_per_participant` (>= 0, <= max), `participant_visibility`
  (`private` default, or `protected`: students see who else signed up).
- `slots`: blocks `{date, from, to, minutes}` (local, the instructor's zone; `minutes` optional =
  one slot for the whole block) and/or single `{date, from, to}`. Expanded into consecutive slots;
  a block whose length is not a multiple of `minutes` is refused; a local time that does not exist
  or is ambiguous on a DST change day is refused; overlapping, zero-length or past slots refused;
  total at most 200.

### duplicate

```json
{"duplicate": {"source_id": 543, "shift_days": 7, "title": "Office hours (week 2)", "publish": false}}
```

- Reads the source with its slots (`GET appointment_groups/543`, which includes `appointments`);
  the source must be a group of course N. Carries title (unless given), description, location,
  all three limits, visibility and `who`. Slots move by `shift_days` (integer, may be negative)
  keeping LOCAL time across DST. Optional `who` replaces the source's (needed to sign up different
  sections). Reservations and per-slot limits are never carried: a source slot with its own limit is
  named in `warnings` ("slot <time> had its own limit N; the copy uses the group limit"). If any
  resulting slot is at or before now the whole duplicate is refused, naming those slots.

### edit

```json
{"edit": {"id": 543, "set": {"participants_per_appointment": 2, "location_name": "Lab 216"},
  "add_slots": [{"date": "2027-01-19", "from": "10:00", "to": "11:00", "minutes": 15}],
  "remove_slots": [9002], "cancel_reason": "Room unavailable", "publish": true}}
```

- `set` may hold title, description, location_name, location_address, the three limits,
  participant_visibility. `who`/`sub_context_codes` is refused: "who can sign up cannot be changed
  after creation (Canvas ignores it); duplicate the group with a new `who` instead".
- `publish: true` publishes a pending group (sent as `"1"`: a PUT ignores a JSON true). It cannot
  be undone; `publish: false` on an active group is refused; `publish: true` on an active group
  sends no publish write and is noted.
- There is no slot move: Canvas moves a booked student's appointment silently (locked child events
  updated with `update_all`; `event_date_changed` skips Scheduler slots). A change of time is a
  removal (which notifies the booked students with `cancel_reason`) plus an add.
- Removing every slot is refused (Canvas deletes the group when its last slot goes; deleting a
  group is one guard `delete` with `cancel_reason`, in the skill). A removed slot that has
  reservations requires `cancel_reason` and the dry run names how many students are notified.
- Never send `context_codes` on an edit (Canvas adds contexts); omit `new_appointments` when there
  are no adds (an empty one notifies everyone on an active group).
- Lowering a limit below existing reservations is allowed but warned: nobody is removed, new
  sign-ups are refused.

## Writes and proof

- create / duplicate: `POST appointment_groups` with `context_codes`, `sub_context_codes`, the
  fields and `new_appointments` (`{"0": [startZ, endZ], ...}`, UTC), never `publish`: the group is
  created pending.
- edit: removals of UNRESERVED slots that a new slot would overlap run first, as
  `DELETE calendar_events/:slot` with `{"cancel_reason": "..."}` as the body (a reason in the path
  would be refused for its spaces); then one `PUT appointment_groups/:id` carrying `set` and
  `add_slots` as `new_appointments`, plus the current `title` only when `set` is empty (so the guard
  has a field to compare), sent only when `set` or `add_slots` is non-empty; then the remaining
  removals. The dry run simulates the slot set after every step and refuses, naming the pair, if any
  step would overlap or leave no slot; a new slot overlapping a RESERVED slot being removed is refused
  with "remove the booked slot in one run, then add the new one in a second".
- The guard's pass on these writes proves only the `set` fields: the proof of slots and publish is
  one `GET appointment_groups/:id` after the writes, comparing `workflow_state`, every `set` field,
  the limits, `sub_context_codes` (as a set) and the exact set of slot (start_at, end_at) instants
  expected. Any difference is exit 3 (GuardUncertain) naming it; never retried.
- Publish is always the LAST write, only after that comparison passes:
  `PUT appointment_groups/:id {"appointment_group": {"publish": "1", "title": <current>}}`, then one
  more read proving `workflow_state: active`. Exit 2 means nothing sent. All writes go through
  `guard_write`.
- Bound by `plan_digest`: the definition, resolved slots in UTC, the source or current group as read
  including each existing slot's `child_events_count` (a booking made after the dry run refuses the
  `--yes` run), and the `notifications` text.

## Dry run (what the instructor approves)

`plan_digest`; `calendar` (course id and name); `who` in words with names ("Sections: 001, 002" /
"Group set: Lab teams (groups sign up)" / "everyone in the course"); `limits` in words ("1 student
per slot; each student books at most 1, at least 0"), `visibility`; `slots` (each: weekday, local
date, from–to, UTC, and for edit `reserved`); `notifications`: publishing notifies every eligible
student; adding slots to a published group notifies them; a removed reserved slot notifies its N
students with the cancel_reason; a pending group notifies nobody; editing title or limits notifies
nobody; nobody at all while the course is unpublished; `warnings`; `steps`.

Section names: `GET courses/N/sections`; group set: `GET group_categories/:id` (must belong to
course N); time zone: `instructor_zone`. Refuse a concluded course (Canvas refuses a create; an
edit is not checked by Canvas, so check here).

## Tests (fake Canvas, red-proofed)

Block expansion, remainder refused, DST nonexistent/ambiguous refused, DST shift keeps local time;
overlap/zero-length/past/over-200 refused; required critical fields; sections not in the course
refused; group set of another course refused; sections+group set refused; create body exact and has
no publish; publish is the last write and only after the comparison passes (red-proof: a failed
comparison sends no publish); duplicate carries fields, warns about per-slot limits, refuses past
slots and a source of another course, replaces `who`; edit sends title only with empty `set`,
never `context_codes`, no empty `new_appointments`; publish false on active refused; `who`
refused; remove-all refused; reserved removal needs cancel_reason in the body and names the count;
the step simulation orders an overlapping change and refuses an impossible one; the post-write read
catches a missing slot and an ignored limit (exit 3); a new booking after the dry run changes the
digest; concluded course refused.

## Docs

level2/SKILL.md (ask for the critical fields every time: which course and who signs up, students
per slot, slots per student; say publishing cannot be undone and who is notified; list groups with
`get "appointment_groups?scope=manageable&context_codes[]=course_N&include_past_appointments=true&per_page=100"`;
delete with a guard `delete appointment_groups/N -d '{"cancel_reason": "..."}'`); README, IT-REVIEW, rules;
canvas-api-authoring references/course-content.md "Appointment groups (Scheduler)" section and
sources.md entries from the research file (omit `calendar_event[participants_per_appointment]`
from sources.md: Source-only).
