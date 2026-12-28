#!/usr/bin/python3
"""Specialized Canvas instructor operations.

This program never reads a Canvas credential and never opens a network connection.  It calls
the installed API Only guard at its fixed path, so every underlying Canvas request keeps the
same credential isolation, host pinning, and audit record.
"""

import argparse
import datetime
import hashlib
import html
import json
import math
import os
import re
import stat
import statistics
import subprocess
import sys
import time
import unicodedata
import zoneinfo

GUARD = "/usr/local/libexec/canvas_api_guard.py"
USER_AGENT = "canvas-api-operations/0.24.0"
MAX_REVIEW_ATTACHMENTS = 500
MAX_REVIEW_BYTES = 5 * 1024 ** 3   # one assignment download, by the sizes Canvas reports
MAX_FILE_BYTES = 500 * 1024 ** 2   # API Only's per-attachment limit (MAX_DOWNLOAD_BYTES)
SCORE_TOLERANCE = 0.005        # API Only's own tolerance: Canvas rounds a score to two decimals


NEEDS_PLAN = "run the dry run and pass its plan_digest as --expect-plan; --yes is refused without it"


class OperationError(Exception):
    pass


class GuardUncertain(OperationError):
    """API Only sent a write and could not prove it (exit 3). It is never retried here."""


def canvas_id(value, label):
    # ASCII only ("\u00b2" is a digit to isdigit and not to int), and 19 digits is Canvas's 64-bit ceiling
    if not value.isascii() or not value.isdigit() or not 1 <= int(value) < 10 ** 19:
        raise OperationError("%s must be a positive Canvas numeric ID" % label)
    return value


def id_type(label):
    """An argparse type for an ID option: a bad ID is a usage error (exit 2), not a traceback."""
    def parse(value):
        try:
            return canvas_id(value, label)
        except OperationError as err:
            raise argparse.ArgumentTypeError(str(err))
    return parse


def guard_failure(stderr):
    """The guard's own `canvas-api-guard:` line is the LAST non-empty line of its stderr;
    under -o json everything before it is the confirmation preamble, which would repeat the
    request body. A failure reported here stays one line."""
    lines = [line for line in (stderr or "").splitlines() if line.strip()]
    return lines[-1].strip() if lines else ""


def guard_get(path):
    """Ask API Only for one JSON response; Specialized Functions have no token or HTTP client."""
    result = subprocess.run([GUARD, "get", path, "-o", "json"], text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        raise OperationError("API Only guard failed: %s" % guard_failure(result.stderr))
    try:
        response = json.loads(result.stdout)
    except ValueError as err:
        raise OperationError("API Only guard did not return JSON: %s" % err)
    if not isinstance(response, dict):
        raise OperationError("API Only guard returned an unexpected response")
    return response


WRITE_STARTED = False      # a --yes write command has run in this process; main then never exits 2


def guard_command(command, phase):
    """Run one API Only write command and enforce its exit-status contract; Specialized
    Functions never get a token or HTTP client."""
    global WRITE_STARTED
    command = list(command) + ["-o", "json", "--dry-run" if phase == "dry-run" else "--yes"]
    result = subprocess.run(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if phase != "dry-run":
        WRITE_STARTED = True       # counted once the guard has answered: from here the write may be in Canvas
    if result.stdout:
        print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
    if result.returncode == 3:
        raise GuardUncertain("the write was sent and API Only could not verify it; inspect "
                             "Canvas and the audit log rather than running this again: %s"
                             % guard_failure(result.stderr))
    if result.returncode:
        raise OperationError("API Only guard failed: %s" % guard_failure(result.stderr))
    if phase == "dry-run":            # a dry run proves nothing; only JSON that is not an object is refused
        try:
            if not isinstance(json.loads(result.stdout), dict):
                raise OperationError("API Only guard returned JSON that is not an object: %.80s" % result.stdout.strip())
        except ValueError:
            pass
        return None
    # exit 0 means the request was sent, so from here a failure to prove it is exit 3, not a refusal
    try:
        evidence = json.loads(result.stdout)
    except ValueError as err:
        raise GuardUncertain("API Only sent the write but did not return write evidence: %s" % err)
    # "passed" means every requested leaf API Only could see matched, and at least one was
    # checked. It does not promise a PARTICULAR field was proved: a leaf the read-back object
    # does not expose is reported null. A caller that needs a specific field proved reads it
    # back itself - create_rubric does.
    if not isinstance(evidence, dict):
        raise GuardUncertain("API Only sent the write but returned evidence that is not an object")
    if evidence.get("verification") != "passed":
        raise GuardUncertain("API Only sent the write but did not prove it; inspect Canvas and the "
                             "audit log rather than running this again")
    return evidence


def guard_write(verb, path, body, phase, extra=None):
    """Delegate a reviewed write to API Only."""
    return guard_command([GUARD, verb, path, "-d", json.dumps(body, sort_keys=True)] + list(extra or []),
                         phase)


def guard_post_policy(course_id, assignment_id, policy, phase):
    """Set an assignment's grade post policy through API Only's post-policy verb: one fixed
    mutation in the guard, read back through the REST assignment object."""
    return guard_command([GUARD, "post-policy", "--course-id", str(course_id),
                          "--assignment-id", str(assignment_id), policy], phase)


def guard_hide_grades(course_id, assignment_id, student_ids, phase):
    """Hide named students' posted grades through API Only's hide-grades verb: one fixed
    mutation in the guard, read back through each student's posted_at."""
    command = [GUARD, "hide-grades", "--course-id", str(course_id), "--assignment-id", str(assignment_id)]
    for student_id in student_ids:
        command += ["--student-id", str(student_id)]
    return guard_command(command, phase)


def attachment_suffix(attachment):
    extension = os.path.splitext(os.path.basename(str(attachment.get("display_name") or "")))[1]
    return extension.lower() if re.fullmatch(r"\.[A-Za-z0-9]{1,16}", extension or "") else ".bin"


def guard_download_attachment(course_id, file_id, submission_id, suffix):
    """Ask API Only to retrieve one authorized attachment; this layer never opens a connection."""
    result = subprocess.run([GUARD, "download-submission-file", "--course-id", str(course_id), "--file-id", str(file_id),
                             "--submission-id", str(submission_id), "--suffix", suffix, "-o", "json"], text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        raise OperationError("API Only guard failed: %s" % result.stderr.strip())
    try:
        response = json.loads(result.stdout)
        return response["object"]
    except (ValueError, KeyError, TypeError) as err:
        raise OperationError("API Only guard did not return attachment review evidence: %s" % err)


def definition_file(path):
    """Load one bounded, regular JSON definition. It is content, never executable code."""
    try:
        info = os.lstat(path)
    except OSError as err:
        raise OperationError("cannot read definition file: %s" % err)
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise OperationError("definition must be a regular file, not a link")
    if info.st_size > 1024 * 1024:
        raise OperationError("definition is larger than 1 MiB")
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError) as err:
        raise OperationError("definition is not valid JSON: %s" % err)
    if not isinstance(value, dict):
        raise OperationError("definition must be a JSON object")
    return value


def exact_object(value, required, optional=()):
    if not isinstance(value, dict):
        raise OperationError("definition section must be a JSON object")
    unknown = set(value) - set(required) - set(optional)
    missing = set(required) - set(value)
    if unknown:
        raise OperationError("definition has unsupported field(s): %s" % ", ".join(sorted(unknown)))
    if missing:
        raise OperationError("definition is missing required field(s): %s" % ", ".join(sorted(missing)))
    return value


def text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise OperationError("%s must be a non-empty string" % label)
    return value


def nonnegative(value, label):
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
        raise OperationError("%s must be a non-negative number" % label)
    return value


def operation_phase(args):
    return "dry-run" if args.dry_run else "yes"


def plan_digest(document):
    """SHA-256 of a plan document's canonical JSON, without its phase, so a dry run and the --yes
    run of the same plan name the same digest."""
    document = {key: value for key, value in document.items() if key != "phase"}
    return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":"),
                                     default=str).encode("utf-8")).hexdigest()


def bind(args, digest):
    """A --yes run does only what the dry run it names showed: refuse, before any write, unless
    --expect-plan is the digest just recomputed from live state. A dry run is never bound."""
    if operation_phase(args) == "dry-run":
        return
    expected = getattr(args, "expect_plan", None)
    if not expected:
        raise OperationError(NEEDS_PLAN)
    if expected != digest:
        raise OperationError("this is not the plan that was approved (plan %s, approved %s): the "
                             "definition or Canvas changed since the dry run; run the dry run again "
                             "and approve that plan" % (digest[:12], expected[:12]))


def write_plan(operation, args, target, body, digest=None):
    """Read the course first, then show the exact specialized write before API Only sends it."""
    guard_get("courses/%s" % args.course_id)
    document = {"operation": operation, "phase": operation_phase(args),
                "course_id": args.course_id, "target": target, "body": body}
    if digest:
        document["plan_digest"] = digest
    print(json.dumps(document, separators=(",", ":"), sort_keys=True))


def criterion(value):
    definition = exact_object(value, ("description", "points", "ratings"), ("long_description",))
    text(definition["description"], "criterion description")
    nonnegative(definition["points"], "criterion points")
    if not isinstance(definition["ratings"], list) or not definition["ratings"]:
        raise OperationError("criterion ratings must be a non-empty array")
    ratings = []
    for rating in definition["ratings"]:
        rating = exact_object(rating, ("description", "points"), ("long_description",))
        text(rating["description"], "rating description")
        nonnegative(rating["points"], "rating points")
        if rating["points"] > definition["points"]:
            raise OperationError("rating points cannot exceed criterion points")
        ratings.append(rating)
    # Canvas wants ratings, like criteria, as an index-keyed hash: rubric[criteria][0][ratings][1]
    # [points]. An array here is what canvas-cli's live-tested encoder avoids, and a bare
    # HTTP 500 is how Canvas answers the wrong shape.
    return dict(definition, ratings={str(index): rating for index, rating in enumerate(ratings)})


def rubric_body(value):
    definition = exact_object(value, ("title", "criteria"), ("free_form_criterion_comments",))
    text(definition["title"], "rubric title")
    if not isinstance(definition["criteria"], list) or not definition["criteria"]:
        raise OperationError("rubric criteria must be a non-empty array")
    criteria = {str(index): criterion(item) for index, item in enumerate(definition["criteria"])}
    rubric = {"title": definition["title"], "criteria": criteria}
    # Sent only when true: Canvas stores false as null, which API Only's strict read-back of
    # an exposed field would report as a mismatch (seen live, rubric 138355).
    if definition.get("free_form_criterion_comments"):
        rubric["free_form_criterion_comments"] = True
    return {"rubric": rubric,
            # a bookmark on the course is what lists the rubric on the course's Rubrics page
            "rubric_association": {"association_type": "Course", "purpose": "bookmark"}}


def create_rubric(args):
    """One write. With --assignment-id, Canvas's create call also attaches the new rubric to
    that assignment, with "use this rubric for grading" OFF: a rubric assessment saved on an
    association with use_for_grading false stores criteria and comments and returns before
    touching the grade (source: app/models/rubric_assessment.rb#update_artifact), which is what
    lets grade-with-rubric write criteria for a student and no grade. The assignment is then
    read back to prove it."""
    body = rubric_body(definition_file(args.definition))
    assignment_id = getattr(args, "assignment_id", None)
    if assignment_id:
        attached = (guard_get("courses/%s/assignments/%s" % (args.course_id, assignment_id)).get("object") or {}
                    ).get("rubric_settings") or {}
        if attached.get("id") is not None:
            raise OperationError("assignment %s already has rubric %s attached for grading; detach it in Canvas "
                                 "first, or create this rubric without --assignment-id" % (assignment_id, attached["id"]))
        body["rubric_association"] = {"association_type": "Assignment", "association_id": int(assignment_id),
                                      "purpose": "grading", "use_for_grading": False}
    else:
        body["rubric_association"]["association_id"] = int(args.course_id)
    path = "courses/%s/rubrics" % args.course_id
    digest = plan_digest({"operation": "create-rubric", "course_id": args.course_id,
                          "target": path, "body": body})
    bind(args, digest)
    write_plan("create-rubric", args, path, body, digest)
    evidence = guard_write("post", path, body, operation_phase(args),
                           ["--created-id", "rubric.id"])
    if evidence:
        try:
            return created_rubric_result(args, body, assignment_id, evidence)
        except GuardUncertain:
            raise
        except OperationError as err:         # the write was sent: this is not a refusal
            raise GuardUncertain("WRITE STATUS UNCERTAIN: the rubric was created but could not be "
                                 "read back; inspect Canvas rather than running this again: %s" % err)


def created_rubric_result(args, body, assignment_id, evidence):
    """Read the created rubric (and, with --assignment-id, the assignment) back and compare."""
    rubric_id = (evidence.get("object") or {}).get("id")
    if rubric_id is None:
        raise OperationError("Canvas created a rubric but did not return its ID for validation")
    created = guard_get("courses/%s/rubrics/%s" % (args.course_id, rubric_id)).get("object") or {}
    actual = created.get("data") or []
    expected = list(body["rubric"]["criteria"].values())
    if len(actual) != len(expected):
        raise GuardUncertain("WRITE STATUS UNCERTAIN: rubric criterion count did not read back")
    for expected_row, actual_row in zip(expected, actual):
        if (actual_row.get("description") != expected_row["description"]
                or number(actual_row.get("points")) != expected_row["points"]):
            raise GuardUncertain("WRITE STATUS UNCERTAIN: rubric criterion did not read back")
        wanted = list(expected_row["ratings"].values())
        got = actual_row.get("ratings") or []
        if len(got) != len(wanted) or any(
                row.get("description") != want["description"] or number(row.get("points")) != want["points"]
                for row, want in zip(got, wanted)):
            raise GuardUncertain("WRITE STATUS UNCERTAIN: rubric ratings did not read back")
    result = {"rubric_id": rubric_id, "assignment_id": assignment_id, "speedgrader_url": None}
    if assignment_id:
        assignment = guard_get("courses/%s/assignments/%s" % (args.course_id, assignment_id)).get("object") or {}
        if str((assignment.get("rubric_settings") or {}).get("id")) != str(rubric_id):
            raise GuardUncertain("WRITE STATUS UNCERTAIN: assignment %s did not read back rubric %s"
                                 % (assignment_id, rubric_id))
        result["speedgrader_url"] = speedgrader_url(assignment)
    return {"result": result}


def read_assignment(args):
    return guard_get("courses/%s/assignments/%s" % (args.course_id, args.assignment_id)).get("object") or {}


def read_submission(args, student_id, includes):
    """One student's submission, and the path a write to it must use so the read-back proves it."""
    path = submission_path(args, student_id, includes)
    return path, guard_get(path).get("object") or {}


def emit_plan(args, document):
    """Digest the plan, refuse a --yes that is not the approved one, then print it."""
    digest = plan_digest(document)
    bind(args, digest)
    print(json.dumps(dict(document, plan_digest=digest), separators=(",", ":"), sort_keys=True))


def run_writes(writes, phase, stopped, sent_before=False):
    """One guard PUT per (path, body); a grade must read back proved. After the first failure
    stopped(written, err) words the exit-3 report; None re-raises err as it is."""
    written = 0
    try:
        for path, body in writes:
            evidence = guard_write("put", path, body, phase)
            if phase != "dry-run" and "submission" in body:
                rows_by_field = {row.get("field"): row for row in (evidence or {}).get("changes") or []}
                if (rows_by_field.get("posted_grade") or {}).get("match") is not True:
                    raise GuardUncertain("WRITE STATUS UNCERTAIN: the grade for student %s was sent "
                                         "but the read-back did not prove it; %d of %d students "
                                         "written; inspect Canvas and the audit log rather than "
                                         "running this again"
                                         % (path.split("/submissions/")[1].split("?")[0],
                                            written, len(writes)))
            written += 1
    except OperationError as err:         # GuardUncertain included: an unproved write ends here too
        message = None if phase == "dry-run" else stopped(written, err)
        if message is None or (not isinstance(err, GuardUncertain) and not (written or sent_before)):
            raise                         # a dry run, its own message, or nothing was sent
        raise GuardUncertain(message)
    return written


def live_rubric(args):
    """The assignment object carries its attached rubric's criteria (ids, points and the
    ignore_for_scoring flag Canvas sets on outcome-linked rows; source: lib/api/v1/assignment.rb
    line 344) in `rubric`, plus use_rubric_for_grading and post_manually. One read is the whole
    preflight; Canvas exposes no read for the association itself."""
    assignment = read_assignment(args)
    criteria = assignment.get("rubric")
    if not isinstance(criteria, list) or not criteria:
        raise OperationError("assignment has no attached Canvas rubric; attach a rubric first")
    return assignment, {"data": criteria}


def criterion_limits(rubric):
    """id -> (maximum points, ignore_for_scoring) from the assignment's live rubric rows."""
    return {str(row.get("id")): (number(row.get("points")), bool(row.get("ignore_for_scoring")))
            for row in rubric.get("data") or []}


def grade_entry(value, limits):
    """One entry -> (student_id, criteria exactly as they will be sent, the total Canvas would
    compute, the ids excluded from it, the stated grade or None). The total skips
    ignore_for_scoring criteria, matching Canvas (source:
    app/models/rubric_association.rb#assess); the flag changes the arithmetic, never what is
    stored. A missing or null grade means criteria only: the instructor's own marker."""
    definition = exact_object(value, ("student_id", "criteria"), ("grade",))
    student_id = canvas_id(str(definition["student_id"]), "student ID")
    grade = definition.get("grade")
    if grade is not None:
        grade = nonnegative(grade, "grade")
    criteria = definition["criteria"]
    if not isinstance(criteria, dict) or not criteria:
        raise OperationError("criteria must be a non-empty object keyed by live criterion ID")
    unknown = sorted(set(map(str, criteria)) - set(limits))
    if unknown:
        raise OperationError("criteria name %s, which the assignment's live rubric does not have"
                             % ", ".join(unknown))
    normalized, total, excluded = {}, 0, []
    for criterion_id, score in criteria.items():
        score = exact_object(score, ("points",), ("comments", "rating_id"))
        points = nonnegative(score["points"], "rubric points")
        maximum, ignored = limits[str(criterion_id)]
        if points > maximum:
            raise OperationError("criterion %s: %s points exceeds the live maximum %s"
                                 % (criterion_id, points, maximum))
        normalized[str(criterion_id)] = score
        if ignored:
            excluded.append(str(criterion_id))
        else:
            total += points
    return student_id, normalized, total, sorted(excluded), grade


def grade_list(definition):
    """The {"grades": [...]} envelope: 1-50 entries, no student twice. The old single-student
    shape is named so a pinned caller fails loudly rather than confusingly."""
    if isinstance(definition, dict) and "student_id" in definition and "grades" not in definition:
        raise OperationError('grade-with-rubric now takes {"grades": [...]}: wrap this entry in '
                             "that list (a grade per entry is optional)")
    definition = exact_object(definition, ("grades",), ())
    grades = definition["grades"]
    if not isinstance(grades, list) or not grades:
        raise OperationError("grades must be a non-empty array")
    if len(grades) > 50:
        raise OperationError("grade-with-rubric is limited to 50 students per reviewed batch")
    seen = set()
    for index, entry in enumerate(grades):
        student_id = str(entry.get("student_id")) if isinstance(entry, dict) else ""
        if student_id in seen:
            raise OperationError("entry %d repeats student ID %s" % (index + 1, student_id))
        seen.add(student_id)
    return grades


def submission_path(args, student_id, includes):
    return "courses/%s/assignments/%s/submissions/%s?%s" % (
        args.course_id, args.assignment_id, student_id,
        "&".join("include[]=%s" % include for include in includes))


def submission_attachments(submission):
    """Return each file once, retaining the earliest submission attempt that introduced it."""
    seen, result = set(), []

    def add(attempt, rows):
        for attachment in rows or []:
            file_id = str(attachment.get("id", "")) if isinstance(attachment, dict) else ""
            if not file_id.isdigit() or file_id in seen:
                continue
            seen.add(file_id)
            result.append({"attempt": attempt, "attachment": attachment})

    for historical in submission.get("submission_history") or []:
        if isinstance(historical, dict):
            add(historical.get("attempt"), historical.get("attachments"))
    add(submission.get("attempt"), submission.get("attachments"))
    return result


def reported_size(attachment):
    """The byte size Canvas reports for an attachment, or None when it is not a usable count."""
    size = attachment.get("size")
    return size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else None


def download_submission_attachments(course_id, submission, limit):
    """Download an attachment set through API Only; this program never opens a connection."""
    submission_id = canvas_id(str(submission.get("id", "")), "submission ID")
    attachments = submission_attachments(submission)
    if len(attachments) > limit:
        raise OperationError("submission review refuses more than %s distinct attachments" % limit)
    downloaded = []
    for item in attachments:
        attachment = item["attachment"]
        size = reported_size(attachment)
        if size is not None and size > MAX_FILE_BYTES:      # API Only would refuse it anyway
            downloaded.append({"file_id": attachment.get("id"), "display_name": attachment.get("display_name"),
                               "content_type": attachment.get("content-type"), "attempt": item["attempt"],
                               "size": size, "skipped": "over the %d MiB review limit; open it in "
                               "SpeedGrader" % (MAX_FILE_BYTES // 1024 ** 2)})
            continue
        evidence = guard_download_attachment(course_id, attachment["id"], submission_id, attachment_suffix(attachment))
        downloaded.append({"file_id": attachment.get("id"), "display_name": attachment.get("display_name"),
                           "content_type": attachment.get("content-type"), "attempt": item["attempt"],
                           "local_review_copy": evidence})
    return downloaded


def speedgrader_url(assignment, student_id=None):
    """The instructor's SpeedGrader page for this assignment, and for one student when given,
    built from the assignment's own html_url so the host is Canvas's; None without one."""
    match = re.match(r"(https://[^/]+)/courses/(\d+)/assignments/(\d+)$", str(assignment.get("html_url") or ""))
    if not match:
        return None
    url = "%s/courses/%s/gradebook/speed_grader?assignment_id=%s" % match.groups()
    return url if student_id is None else url + "&student_id=%s" % student_id


def current_grade(submission):
    """What Canvas already holds for this submission, so an already-graded one is never
    re-reviewed or regraded by accident."""
    return {key: submission.get(key) for key in ("workflow_state", "score", "grade", "graded_at",
                                                 "submitted_at", "late",
                                                 "grade_matches_current_submission", "grader_id")}


def instant(value):
    """A Canvas ISO 8601 timestamp as an aware datetime, or None."""
    try:
        parsed = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def is_person(grader_id):
    """Fail closed: a score is Canvas's own only when grader_id is null or a number (not a bool)
    that is zero or negative, which is how Canvas marks its automatic entries. Anything else,
    including a value of a type Canvas never sends, is treated as a person's."""
    canvas = grader_id is None or (isinstance(grader_id, (int, float))
                                   and not isinstance(grader_id, bool) and grader_id <= 0)
    return not canvas


def stale_score(submission):
    """A score Canvas entered that predates the work now submitted, so the work is still to be
    graded: one Canvas itself says does not match the current submission (an automatic
    missing-work zero; source: app/models/submission.rb #needs_grading_conditions), or a zero on
    a late submission recorded before it arrived. A zero entered after the work arrived is a real
    grade, and so is anything a person entered, whatever came after it."""
    if submission.get("score") is None or submission.get("excused") or is_person(submission.get("grader_id")):
        return False
    if submission.get("grade_matches_current_submission") is False:
        return True
    graded, submitted = instant(submission.get("graded_at")), instant(submission.get("submitted_at"))
    return (submission.get("score") == 0 and submission.get("late") is True
            and graded is not None and submitted is not None and graded < submitted)


def prepare_submission_review(args):
    """Resolve one submission and locally retrieve every distinct attachment across its attempts."""
    assignment = guard_get("courses/%s/assignments/%s" % (args.course_id, args.assignment_id)).get("object") or {}
    submission = guard_get("courses/%s/assignments/%s/submissions/%s?include[]=user&include[]=submission_history" %
                           (args.course_id, args.assignment_id, args.student_id)).get("object") or {}
    if str(submission.get("user_id")) != args.student_id:
        raise OperationError("Canvas submission did not belong to the requested student")
    attachments = submission_attachments(submission)
    if not attachments:
        raise OperationError("submission review requires at least one Canvas file attachment")
    downloaded = download_submission_attachments(args.course_id, submission, 20)
    grade = current_grade(submission)
    # a resubmission leaves a person's score with workflow_state "submitted", so the score decides
    if grade["score"] is not None and not stale_score(submission):
        next_step = ("Already graded %s at %s: ask the instructor before reviewing or regrading; "
                     "no grade has been written." % (grade["grade"], grade["graded_at"]))
    else:
        next_step = "Review the local attachment set against the live rubric; no grade has been written."
    skipped = sum(1 for record in downloaded if "skipped" in record)
    if skipped:
        next_step += (" %d file(s) over the %d MiB review limit were not downloaded: open them in "
                      "SpeedGrader." % (skipped, MAX_FILE_BYTES // 1024 ** 2))
    return {"operation": "prepare-submission-review", "course_id": args.course_id,
            "assignment": {"assignment_id": assignment.get("id"), "title": assignment.get("name")},
            "student": {"student_id": submission.get("user_id"), "name": (submission.get("user") or {}).get("name")},
            "submission_id": int(canvas_id(str(submission.get("id", "")), "submission ID")), "attachments": downloaded,
            "current_grade": grade, "speedgrader_url": speedgrader_url(assignment, args.student_id),
            "next_step": next_step}


def download_assignment_submissions(args):
    """Retrieve every distinct attachment from every submission attempt in one assignment."""
    assignment = guard_get("courses/%s/assignments/%s" % (args.course_id, args.assignment_id)).get("object") or {}
    submissions = all_items("courses/%s/assignments/%s/submissions?include[]=submission_history&per_page=100" %
                            (args.course_id, args.assignment_id))
    planned = sum(len(submission_attachments(row)) for row in submissions if isinstance(row, dict))
    if planned > MAX_REVIEW_ATTACHMENTS:
        raise OperationError("assignment download has %s distinct attachments; the reviewed limit is %s" %
                             (planned, MAX_REVIEW_ATTACHMENTS))
    sizes = [reported_size(record.get("attachment") or {}) for row in submissions if isinstance(row, dict)
             for record in submission_attachments(row)]
    planned_bytes = sum(size for size in sizes if size is not None and size <= MAX_FILE_BYTES)
    if planned_bytes > MAX_REVIEW_BYTES:
        raise OperationError("assignment download is %.1f GiB by Canvas's reported sizes; the limit is %d GiB "
                             "per run - download students one at a time with prepare-submission-review" %
                             (planned_bytes / 1024 ** 3, MAX_REVIEW_BYTES // 1024 ** 3))
    files, no_attachment = [], 0
    for submission in submissions:
        if not isinstance(submission, dict):
            continue
        if not submission_attachments(submission):
            no_attachment += 1
            continue
        for record in download_submission_attachments(args.course_id, submission, MAX_REVIEW_ATTACHMENTS):
            record.update({"student_id": submission.get("user_id"), "submission_id": submission.get("id"),
                           "current_grade": current_grade(submission)})
            files.append(record)
    return {"operation": "download-assignment-submissions", "course_id": args.course_id,
            "assignment": {"assignment_id": assignment.get("id"), "title": assignment.get("name")},
            "submission_count": len(submissions), "no_attachment_submission_count": no_attachment,
            "downloaded_file_count": sum(1 for f in files if "skipped" not in f),
            "skipped_oversized_count": sum(1 for f in files if "skipped" in f), "files": files,
            "next_step": "Files are private local review copies. Review against the live rubric; no grade has been written."}


VISIBILITY = {
    "manual": "hidden from every student until you click Post grades in the gradebook",
    "automatic": "each grade, criterion and comment becomes visible to its student when written",
}


def refuse_auto_grading(args, assignment):
    """With use_for_grading on, Canvas re-derives the grade from the criteria the instant an
    assessment is saved: a stated grade is overridden and an entry without one is graded."""
    if not assignment.get("use_rubric_for_grading"):
        return
    rubric_id = (assignment.get("rubric_settings") or {}).get("id")
    raise OperationError(
        "assignment %s grades automatically from its rubric (use_rubric_for_grading is true), so "
        "a stated grade would be overridden and an entry without one would be graded; turn it off "
        "with two guard calls, then rerun:\n"
        "  get \"courses/%s/rubrics/%s?include[]=assignment_associations\"   # find the association id\n"
        "  put courses/%s/rubric_associations/<ID> -d '{\"rubric_association\": "
        "{\"use_for_grading\": false}}' --dry-run"
        % (args.assignment_id, args.course_id, rubric_id, args.course_id))


def refuse_group_grading(args, assignment):
    """On a group assignment that is not graded individually Canvas gives the grade, and the
    assessment, to every member of the group (source: app/models/abstract_assignment.rb#grade_student
    and app/models/rubric_association.rb#assess), and this run reads only the named student."""
    if assignment.get("group_category_id") and assignment.get("grade_group_students_individually") is not True:
        raise OperationError(
            "assignment %s is a group assignment that is not graded individually, so Canvas would "
            "give each grade and assessment to every member of the group, including members this "
            "run never read; grade it in SpeedGrader, or turn on \"Assign grades to each student "
            "individually\" in Canvas first" % args.assignment_id)


def refuse_dropping(dropped):
    """Canvas replaces the whole assessment, building it only from the criteria sent (source:
    app/models/rubric_association.rb#assess), so a criterion the entry leaves out is deleted."""
    if dropped:
        gone = [student_id for student_id, ids, stale in dropped if stale]
        if gone:
            raise OperationError(
                "the rubric changed since student %s was assessed: that assessment holds a criterion the "
                "live rubric no longer has, which this tool cannot name, so Canvas would delete it; "
                "grade that student in SpeedGrader" % ", ".join(map(str, gone)))
        raise OperationError(
            "%s; Canvas replaces the whole assessment, so each criterion an entry leaves out is "
            "deleted with its points and comments; name every criterion the student holds"
            % "; ".join("student %s would lose %s" % (student_id, ", ".join(ids))
                        for student_id, ids, _ in dropped))


def refuse_replacing(args, protected):
    """A grade, an assessment or an excusal a person may have entered is replaced only when the
    instructor asked (--replace-existing), and an excusal never: it is undone in Canvas first."""
    if not protected:
        return
    listing = "; ".join("student %s %s" % (student_id, " and ".join(held))
                        for student_id, _, held in protected)
    listing += ("; to leave them as they are, remove those students' entries from the definition and "
                "run the dry run again")
    if any(excused for _, excused, _ in protected):
        raise OperationError("%s; to grade an excused student, un-excuse them in Canvas first, because "
                             "--replace-existing does not replace an excusal" % listing)
    if not getattr(args, "replace_existing", False):
        raise OperationError(
            "%s; to replace what is listed, ask the instructor, then pass --replace-existing (the dry "
            "run then shows each replaced score and assessment); or change one grade with a guard call: put "
            "courses/%s/assignments/%s/submissions/%s -d '{\"submission\": {\"posted_grade\": N}}' "
            "--dry-run" % (listing, args.course_id, args.assignment_id, protected[0][0]))


def grade_with_rubric(args):
    """Write every criterion and comment for 1-50 students, and the stated grade for the
    entries that carry one. On an assignment that posts automatically the run first switches
    it to manual posting (unless --keep-post-policy), so nothing here is visible to a student
    until the instructor clicks Post grades. Everything is validated before anything is sent."""
    grades = grade_list(definition_file(args.definition))
    guard_get("courses/%s" % args.course_id)
    assignment, rubric = live_rubric(args)
    refuse_auto_grading(args, assignment)
    refuse_group_grading(args, assignment)
    limits = criterion_limits(rubric)
    before_policy = "manual" if assignment.get("post_manually") else "automatic"
    switch = before_policy == "automatic" and not getattr(args, "keep_post_policy", False)
    after_policy = "manual" if switch else before_policy
    rows, writes, protected, dropped = [], [], [], []
    for entry in grades:                                      # every entry, before any write
        student_id, criteria, total, excluded, grade = grade_entry(entry, limits)
        path, submission = read_submission(args, student_id, ("rubric_assessment", "user"))
        stored = submission.get("rubric_assessment")
        row = {"student_id": student_id,
               "student_name": (submission.get("user") or {}).get("name"),
               "criteria": criteria, "criterion_total": total, "excluded_from_total": excluded,
               "points_possible": assignment.get("points_possible"), "grade": grade,
               "current_grade": current_grade(submission), "posted_at": submission.get("posted_at"),
               "existing_assessment": isinstance(stored, dict) and bool(stored),
               "speedgrader_url": speedgrader_url(assignment, student_id)}
        if grade is not None and stale_score(submission):
            when = ("before the current submission"
                    if submission.get("grade_matches_current_submission") is False
                    else "as a zero before this late submission arrived")
            row["replaces_score"] = {"score": submission.get("score"), "graded_at": submission.get("graded_at"),
                                     "grader_id": submission.get("grader_id"),
                                     "why": "Canvas entered it automatically (e.g. missing work) %s" % when}
        held = []                       # what a person may have entered, which this row would replace
        if submission.get("excused"):
            held.append("is excused")
        if row["existing_assessment"]:
            held.append("already has a rubric assessment (%d criteria)" % len(stored))
        if grade is not None and submission.get("score") is not None and not stale_score(submission):
            held.append("already has score %s (grade %s, graded_at %s, entered by %s)"
                        % (submission.get("score"), submission.get("grade"), submission.get("graded_at"),
                           "a person" if is_person(submission.get("grader_id")) else "Canvas"))
        if held:
            protected.append((student_id, submission.get("excused"), held))
            lost = [str(key) for key in (stored or {}) if str(key) not in criteria]
            if lost:
                dropped.append((student_id, lost, any(key not in limits for key in lost)))
            row["replaces"] = {"score": submission.get("score"), "grade": submission.get("grade"),
                               "graded_at": submission.get("graded_at"),
                               "entered_by_person": is_person(submission.get("grader_id")),
                               "assessment": {str(key): {"points": value.get("points"), "comments": value.get("comments")}
                                              for key, value in (stored or {}).items() if isinstance(value, dict)}}
        if grade is not None and abs(grade - total) > SCORE_TOLERANCE:
            row["difference"] = grade - total
        rows.append(row)
        body = {"rubric_assessment": criteria}
        if grade is not None:
            body["submission"] = {"posted_grade": grade}
        writes.append((path, body))
    refuse_replacing(args, protected)
    refuse_dropping(dropped)
    phase = operation_phase(args)
    # Under manual posting a grade written to an already-posted submission is still visible, so
    # those students are hidden first; under automatic, grading posts it again regardless
    # (source: app/models/abstract_assignment.rb#grade_student), so nothing is hidden then.
    hide = [row["student_id"] for row in rows if row.get("posted_at")] if after_policy == "manual" else []
    # Back on automatic, Canvas hides an unposted submission only when it has a score (source:
    # app/models/submission.rb#graded_or_resubmitted_without_posting?), so an entry with criteria
    # and no grade would show its criteria and comments. Restore only when every entry is graded.
    ungraded = [row["student_id"] for row in rows if row["grade"] is None]
    restore = switch and not ungraded
    policy = {"before": before_policy, "during": after_policy, "switched_by_this_run": switch,
              "restored_after": restore}
    if switch and ungraded:
        policy["left_manual_because"] = ("%d entr%s carry criteria but no grade, which automatic "
                                         "posting would show" % (len(ungraded), "y" if len(ungraded) == 1 else "ies"))
    document = {"operation": "grade-with-rubric", "phase": phase,
                "course_id": args.course_id, "assignment_id": args.assignment_id,
                "post_policy": policy, "student_visibility": VISIBILITY[after_policy],
                "hidden_first": hide, "grades": rows}
    emit_plan(args, document)                 # binds before the switch, the hide and every write
    if switch:                                # before the first student; a refusal or an
        guard_post_policy(args.course_id, args.assignment_id, "manual", phase)   # uncertain ends it
    done = ["the assignment is now on manual posting"] if switch else []
    if hide:                                  # a failed hide ends it before any write
        try:
            guard_hide_grades(args.course_id, args.assignment_id, hide, phase)
        except GuardUncertain as err:
            if not done:
                raise
            raise GuardUncertain("%s, and the hide could not be verified; no grade was written: %s"
                                 % (done[0], err))
        except OperationError as err:
            if not done or phase == "dry-run":
                raise
            raise GuardUncertain("hiding grades failed after the switch was made, so %s and no "
                                 "grade was written: %s" % (done[0], err))
        done.append("%d previously visible grade(s) are now hidden" % len(hide))
    def stopped(written, err):
        if str(err).startswith("WRITE STATUS UNCERTAIN: the grade for student"):
            return None                # its own message already says how far it got
        if not written:
            return ("grade-with-rubric stopped after 0 of %d students%s: %s"
                    % (len(writes), ", but " + "; ".join(done) if done else "", err))
        return ("grade-with-rubric stopped after %d of %d students; the writes already made stand "
                "and are not retried%s: %s" % (written, len(writes), "; " + "; ".join(done) if done else "", err))
    written = run_writes(writes, phase, stopped, bool(done))
    if restore:                               # after every write: switching posts nothing hidden
        try:                                  # (source: set_assignment_post_policy.rb)
            guard_post_policy(args.course_id, args.assignment_id, "automatic", phase)
        except OperationError as err:         # GuardUncertain included
            if phase == "dry-run":
                raise
            raise GuardUncertain("all %d students were written and stay hidden, but switching the "
                                 "assignment back to automatic posting failed, so it is still "
                                 "manual: %s" % (written, err))
    if phase == "dry-run":
        return None
    graded = sum(1 for _, body in writes[:written] if "submission" in body)
    held = after_policy == "manual"           # every write of this run is held, assessments too
    hidden = graded if held else 0
    return {"operation": "grade-with-rubric", "phase": phase, "students_written": written,
            "grades_written": graded, "assessments_only": written - graded,
            "grades_not_yet_visible": hidden,
            "assessments_not_yet_visible": written - graded if held else 0, "post_policy": policy,
            "student_visibility": VISIBILITY[after_policy],
            "already_visible": graded - hidden if after_policy == "manual" else 0,
            "release": release_text(held, hidden, written - graded, restore, policy)}


def class_stats(scores):
    """Mean, population standard deviation (null under two scores), lowest and highest."""
    scores = list(scores)
    return {"graded": len(scores), "mean": round(statistics.mean(scores), 2) if scores else None,
            "stdev": round(statistics.pstdev(scores), 2) if len(scores) > 1 else None,
            "min": min(scores, default=None), "max": max(scores, default=None)}


def grade_batch(args):
    """Compare and show entered_score, the grade before any late penalty (score is after it);
    a row with only score is marked late_penalty_unknown.
    Write one points grade (null clears it) for each of up to 100 students (--max-rows). Every row is checked
    first and nothing is sent when one is refused; a row already holding its grade is skipped.
    The Test Student (user_summary's fake_student, from the Canvas source, not yet seen live) is
    ignored. After an exit 3 never rerun: read the submissions back, report, ask; a new dry run then
    shows the applied rows as already."""
    entries = exact_object(definition_file(args.definition), ("grades",))["grades"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= 100:
        raise OperationError("grades must be an array of 1 to 100 entries")
    if not 1 <= args.max_rows <= 100:
        raise OperationError("--max-rows must be between 1 and 100")
    if len(entries) > args.max_rows:
        raise OperationError("this run is limited to %d rows; split the grades into runs of at most %d"
                             % (args.max_rows, args.max_rows))
    assignment = read_assignment(args)
    refuse_group_grading(args, assignment)
    if assignment.get("grading_type") != "points":
        raise OperationError("grade-batch writes points only; this assignment's grading_type is %s"
                             % assignment.get("grading_type"))
    out_of = assignment.get("points_possible") or 0
    listed = {str(row.get("user_id")): row for row in all_items(       # Test Student left out
        "courses/%s/assignments/%s/submissions?include[]=user_summary&per_page=100"
        % (args.course_id, args.assignment_id)) if not (row.get("user") or {}).get("fake_student")}
    entered = {uid: row["entered_score"] if row.get("entered_score") is not None else row.get("score")
               for uid, row in listed.items()}      # never score: Canvas reports it after a late penalty
    problems, rows, writes, seen = [], [], [], set()
    for entry in entries:
        entry = exact_object(entry, ("student_id", "grade"))
        student_id, grade = canvas_id(str(entry["student_id"]), "student ID"), entry["grade"]
        if student_id in seen:
            problems.append("student %s is listed twice" % student_id)
            continue
        seen.add(student_id)
        if grade is not None and (not isinstance(grade, (int, float)) or isinstance(grade, bool)
                                  or grade < 0 or round(grade, 2) != grade):
            problems.append("student %s: grade %r is not a number of at least 0 with at most 2 decimals"
                            % (student_id, grade))
            continue
        if grade is not None and grade > (2 * out_of or 100):
            problems.append("student %s: grade %s is above the limit of %s (twice the %s points possible)"
                            % (student_id, grade, 2 * out_of or 100, out_of))
        if student_id not in listed:
            problems.append("student %s has no submission" % student_id)
            continue
        submission = listed[student_id]
        score, excused = entered[student_id], bool(submission.get("excused"))
        if grade is None and excused:
            problems.append("student %s is excused; un-excuse in Canvas first" % student_id)
            continue
        already = not excused and (score is None if grade is None
                                   else score is not None and abs(score - grade) <= SCORE_TOLERANCE)
        rows.append({"student_id": int(student_id), "name": (submission.get("user") or {}).get("display_name"),
                     "entered_score": score, "grade": grade, "out_of": out_of,
                     "markers": [m for m, on in (("cleared", grade is None), ("extra", grade is not None and grade > out_of),
                                                 ("entered_by_person", score is not None and is_person(submission.get("grader_id"))),
                                                 ("excused: will be un-excused", excused),
                                                 ("already", already),
                                                 ("late_penalty_unknown", submission.get("entered_score") is None
                                                  and submission.get("score") is not None)) if on]})
        if not already:
            writes.append((submission_path(args, student_id, ("user",)), {"submission": {"posted_grade": "" if grade is None else grade}}))
    if problems:
        raise OperationError("nothing was sent; " + "; ".join(problems))
    new = {str(row["student_id"]): row["grade"] for row in rows}
    after = [(new.get(uid, entered[uid]), row.get("excused") and uid not in new) for uid, row in listed.items()]
    phase = operation_phase(args)
    emit_plan(args, {"operation": "grade-batch", "phase": phase, "course_id": args.course_id,
                     "assignment_id": args.assignment_id, "rows": rows, "max_rows": args.max_rows,
                     "class": {"before": class_stats(entered[uid] for uid, r in listed.items()
                                                     if entered[uid] is not None and not r.get("excused")),
                               "after": class_stats(v for v, out in after if v is not None and not out),
                               "ungraded_after": sum(1 for v, out in after if v is None and not out)},
                     "visibility": ("hidden until the instructor posts grades" if assignment.get("post_manually")
                                    else "students see these scores as soon as they are written")})
    if not writes:
        return {"operation": "grade-batch", "phase": phase, "result": "ALREADY IN PLACE"}
    ids = [path.split("/submissions/")[1].split("?")[0] for path, _ in writes]
    def stopped(written, err):
        return ("grade-batch stopped; applied: %s; failed (uncertain): %s; not attempted: %s; %s"
                % (", ".join(ids[:written]) or "none", ids[written], ", ".join(ids[written + 1:]) or "none", err))
    written = run_writes(writes, phase, stopped)
    return None if phase == "dry-run" else {"operation": "grade-batch", "phase": phase, "rows_written": written,
                                            "already_in_place": len(rows) - written}


def release_text(held, grades, assessments, restored, policy):
    """What the instructor does next, from what this run left held."""
    if not held:
        return "posted automatically as written"
    parts = ["click Post grades, then Graded, in the gradebook to release these grades with their "
             "criteria and comments" if grades else
             "nothing is visible yet: grade each student in SpeedGrader, then click Post grades, "
             "then Graded"]
    if grades and assessments:
        parts.append("the %d entr%s with criteria and no grade stay held until graded"
                     % (assessments, "y" if assessments == 1 else "ies"))
    if restored:
        parts.append("the assignment is back on automatic posting, so a grade entered from now "
                     "on is visible as it is entered")
    elif policy.get("left_manual_because"):
        parts.append("the assignment stays on manual posting because %s - after you post, it can "
                     "be switched back to automatic" % policy["left_manual_because"])
    return "; ".join(parts)


QUIZ_REGRADE_LIMIT = 100       # attempts in one reviewed batch: one section, refused whole
QUIZ_PAGE_CAP = 10             # 100 per page; past this the batch cap has already refused
CLASSIC_QUESTION_TYPES = ("multiple_choice_question", "true_false_question")
# The update REPLACES the answer set, so every answer is sent back as Canvas returned it with
# only its weight changed. These are the fields canvas-cli round-trips (internal/api
# QuizAnswer); anything else Canvas returns is not sent back.
ANSWER_FIELDS = ("id", "text", "html", "comments", "comments_html")


def regrade_definition(value):
    """Answer IDs only: a Canvas answer's identity is its ID, its text is instructor HTML that
    is not unique and that this write has to round-trip untouched."""
    definition = exact_object(value, ("quiz_id", "question_id", "correct_answer_ids"), ())
    ids = definition["correct_answer_ids"]
    if not isinstance(ids, list) or not ids:
        raise OperationError("correct_answer_ids must be a non-empty array of Canvas answer IDs")
    answer_ids = [canvas_id(str(answer_id), "answer ID") for answer_id in ids]
    if len(set(answer_ids)) != len(answer_ids):
        raise OperationError("correct_answer_ids contains a duplicate answer ID")
    return (canvas_id(str(definition["quiz_id"]), "quiz ID"),
            canvas_id(str(definition["question_id"]), "question ID"), answer_ids)


def regrade_answer_key(question, answer_ids):
    """Canvas encodes correctness as weight: 100 correct, 0 wrong. Every answer not listed
    drops to 0, so a student who picked the old answer loses those points - the plan shows it."""
    if question.get("question_type") not in CLASSIC_QUESTION_TYPES:
        raise OperationError("regrade supports multiple_choice_question and true_false_question; "
                             "question %s is %s" % (question.get("id"),
                                                    question.get("question_type")))
    available = [str(answer.get("id")) for answer in question.get("answers") or []]
    missing = [answer_id for answer_id in answer_ids if answer_id not in available]
    if missing:
        raise OperationError("answer %s is not an answer of question %s (available: %s)"
                             % (", ".join(missing), question.get("id"), ", ".join(available)))
    answers = []
    for answer in question["answers"]:
        kept = dict((field, answer[field]) for field in ANSWER_FIELDS if field in answer)
        kept["weight"] = 100 if str(answer.get("id")) in answer_ids else 0
        answers.append(kept)
    return answers


def quiz_submissions(course_id, quiz_id):
    """Canvas answers this list in a {"quiz_submissions": [...]} envelope, not a JSON array, so
    API Only reports one object with no rel="next" and the pages are walked here. A short page
    is not the end - an admin can cap per_page below the request - but a page that adds no new
    submission is."""
    found, seen = [], set()
    for page in range(1, QUIZ_PAGE_CAP + 1):
        response = guard_get("courses/%s/quizzes/%s/submissions?page=%d&per_page=100"
                             % (course_id, quiz_id, page))
        rows = (response.get("object") or {}).get("quiz_submissions")
        if not isinstance(rows, list):
            raise OperationError("Canvas did not return a quiz_submissions list for quiz %s"
                                 % quiz_id)
        added = [row for row in rows if str(row.get("id")) not in seen]
        seen.update(str(row.get("id")) for row in added)
        found.extend(added)
        if not added:
            return found
    raise OperationError("quiz %s lists more submission pages than this operation reads" % quiz_id)


def selected_answer_id(value):
    """Canvas may deliver the selected answer id as a JSON number, a whole-number float, or a
    numeric string (surrounding whitespace stripped). Anything else - including None or a value
    <= 0 - means unanswered. Mirrors the live-tested Go decoder (canvas-cli's selectedAnswerID)."""
    if isinstance(value, bool):
        parsed = None
    elif isinstance(value, int):
        parsed = value
    elif isinstance(value, float):
        parsed = int(value) if value == int(value) else None
    elif isinstance(value, str):
        stripped = value.strip()
        parsed = int(stripped) if stripped.isdigit() else None
    else:
        parsed = None
    return str(parsed) if parsed is not None and parsed > 0 else None


def attempt_row(course_id, assignment_id, submission, question, answer_ids):
    """One attempt's before/after, from the assignment submission's history - the per-question
    record a grader can see. Only answer_id and points are trusted: Canvas does not recompute
    submission_data's "correct" flag when an answer key changes (canvas-cli observed correct:
    true with points 0 after a regrade), so correctness is always answer_id against the key."""
    row = {"submission_id": submission.get("id"), "user_id": submission.get("user_id"),
           "attempt": submission.get("attempt"), "old_score": number(submission.get("score")),
           "selected_answer_id": None, "old_points": None, "new_points": None, "delta": 0}
    history = guard_get("courses/%s/assignments/%s/submissions/%s?include[]=submission_history"
                        % (course_id, assignment_id, submission.get("user_id"))).get("object") or {}
    entry = next((item for item in reversed(history.get("submission_history") or [])
                  if item.get("attempt") == row["attempt"] and item.get("submission_data")), None)
    answered = next((item for item in (entry or {}).get("submission_data") or []
                     if str(item.get("question_id")) == str(question.get("id"))), None)
    selected = selected_answer_id((answered or {}).get("answer_id")) if answered else None
    if answered is None or selected is None:
        row["skipped"] = ("no graded answer record for attempt %s" % row["attempt"]
                          if entry is None else "the student did not answer this question")
        return row
    row["old_score"] = number(entry.get("score"))
    row["selected_answer_id"] = selected
    row["old_points"] = number(answered.get("points"))
    row["new_points"] = (number(question.get("points_possible"))
                         if row["selected_answer_id"] in answer_ids else 0.0)
    row["delta"] = row["new_points"] - row["old_points"]
    row["expected_score"] = row["old_score"] + row["delta"]
    return row


def regrade_plan(args):
    """Read everything the regrade depends on and work out, per attempt, what would change.
    Nothing is written here, and the cap refuses the whole batch rather than part of a class."""
    quiz_id, question_id, answer_ids = regrade_definition(definition_file(args.definition))
    quiz = guard_get("courses/%s/quizzes/%s" % (args.course_id, quiz_id)).get("object") or {}
    if quiz.get("quiz_type") != "assignment" or not quiz.get("assignment_id"):
        raise OperationError("quiz %s is quiz_type %s with assignment_id %s; only a graded "
                             "classic quiz can be regraded, and a New Quizzes quiz is not in "
                             "this API at all" % (quiz_id, quiz.get("quiz_type"),
                                                  quiz.get("assignment_id")))
    question = guard_get("courses/%s/quizzes/%s/questions/%s"
                         % (args.course_id, quiz_id, question_id)).get("object") or {}
    regrade_answer_key(question, answer_ids)        # refuse an unsupported question first
    rows = [attempt_row(args.course_id, quiz["assignment_id"], submission, question, answer_ids)
            for submission in quiz_submissions(args.course_id, quiz_id)
            if submission.get("workflow_state") == "complete"]
    changed = [row for row in rows if abs(row["delta"]) > SCORE_TOLERANCE]
    if len(changed) > QUIZ_REGRADE_LIMIT:
        raise OperationError("regrade refuses more than %s attempts in one reviewed batch; %s "
                             "attempts would change" % (QUIZ_REGRADE_LIMIT, len(changed)))
    identities = student_identities(args.course_id, [row["user_id"] for row in rows])
    for row in rows:
        row.update(identities.get(str(row["user_id"]), {}))
    return quiz_id, question_id, answer_ids, question, rows, changed


READ_BACK_READS = 3            # Canvas applies a quiz score asynchronously (canvas-cli, live)
READ_BACK_DELAY = 1.0


def verify_answer_key(course_id, quiz_id, question_id, answer_ids):
    """API Only proves the weights it sent, answer by answer. This checks the resulting KEY -
    the set of answers Canvas now treats as correct - so neither the order Canvas returns
    answers in nor an answer this write did not name can hide a wrong outcome."""
    question = guard_get("courses/%s/quizzes/%s/questions/%s"
                         % (course_id, quiz_id, question_id)).get("object") or {}
    correct = sorted(str(answer.get("id")) for answer in question.get("answers") or []
                     if number(answer.get("weight")) == 100)
    if correct != sorted(answer_ids):
        raise GuardUncertain("WRITE STATUS UNCERTAIN: question %s reports correct answer(s) %s, "
                             "not %s" % (question_id, ", ".join(correct) or "none",
                                         ", ".join(answer_ids)))


def read_back_attempt(path, row):
    """The attempt's own score, at ?attempt=N: the assignment submission's history lags this
    write and must not be used. Canvas can still return the previous value on an immediate
    read, so the read is repeated a bounded number of times before it is a mismatch."""
    for read in range(READ_BACK_READS):
        if read:
            time.sleep(READ_BACK_DELAY)
        found = (((guard_get("%s?attempt=%s" % (path, row["attempt"])).get("object") or {})
                  .get("quiz_submissions") or [{}])[0])
        row["new_score"] = number(found.get("score"))
        if abs(row["new_score"] - row["expected_score"]) <= SCORE_TOLERANCE:
            row["verified"] = True
            return
    raise GuardUncertain("WRITE STATUS UNCERTAIN: submission %s attempt %s read back score %s, "
                         "expected %s" % (row["submission_id"], row["attempt"],
                                          row["new_score"], row["expected_score"]))


def write_attempt_score(args, quiz_id, question_id, row):
    """One attempt's per-question score. canvas-cli sends attempt and questions[qid][score] and
    nothing else - no fudge_points, no comment - so neither is sent here."""
    path = "courses/%s/quizzes/%s/submissions/%s" % (args.course_id, quiz_id,
                                                     row["submission_id"])
    body = {"quiz_submissions": [{"attempt": row["attempt"],
                                  "questions": {str(question_id): {"score": row["new_points"]}}}]}
    guard_write("put", path, body, operation_phase(args))
    if operation_phase(args) != "dry-run":
        read_back_attempt(path, row)


def regrade_quiz_question(args):
    """Rewrite one classic-quiz question's answer key and rescore every completed attempt of
    that question: the answer key first, so a failure there touches no score, then one audited
    write per attempt, each read back at its own attempt number."""
    quiz_id, question_id, answer_ids, question, rows, changed = regrade_plan(args)
    path = "courses/%s/quizzes/%s/questions/%s" % (args.course_id, quiz_id, question_id)
    body = {"question": {"answers": regrade_answer_key(question, answer_ids)}}
    # the rows, and the answer key as it will be written: an edited key can change what is
    # written without changing any row
    digest = plan_digest({"operation": "regrade-quiz-question", "course_id": args.course_id,
                          "quiz_id": quiz_id, "key": {"question_id": question_id, "correct_answer_ids": sorted(answer_ids),
                                  "body": body},
                          "rows": sorted((str(row["submission_id"]), int(row["attempt"]),
                                          float(number(row["old_points"])),
                                          float(number(row["new_points"]))) for row in changed)})
    bind(args, digest)
    print(json.dumps({"operation": "regrade-quiz-question", "phase": operation_phase(args),
                      "course_id": args.course_id, "quiz_id": quiz_id,
                      "question_id": question_id, "question_type": question.get("question_type"),
                      "points_possible": number(question.get("points_possible")),
                      "correct_answer_ids": answer_ids, "attempts_considered": len(rows),
                      "attempts_changed": len(changed), "rows": rows, "plan_digest": digest,
                      "target": path, "body": body,
                      "warning": "every answer not listed is now worth 0; a student who picked "
                                 "one of those loses the points, shown as a negative delta"},
                     separators=(",", ":"), sort_keys=True))
    guard_write("put", path, body, operation_phase(args))
    written = []
    try:
        if operation_phase(args) != "dry-run":
            verify_answer_key(args.course_id, quiz_id, question_id, answer_ids)
        for row in changed:
            write_attempt_score(args, quiz_id, question_id, row)
            if operation_phase(args) != "dry-run":
                written.append(row["submission_id"])
    except OperationError as err:
        if operation_phase(args) == "dry-run":
            raise
        # the answer key is the first write, so from here nothing is an ordinary refusal
        raise GuardUncertain("regrade stopped after %d of %d attempts; the answer key was already "
                             "rewritten, and the scores already written stand and are not "
                             "retried: %s" % (len(written), len(changed), err))
    print(json.dumps({"operation": "regrade-quiz-question", "phase": operation_phase(args),
                      "attempts_written": len(written), "attempts_changed": len(changed),
                      "rows": changed}, separators=(",", ":"), sort_keys=True))


def all_items(path):
    """Follow only the same-host pagination paths already validated by API Only."""
    items, current, seen = [], path, set()
    while current:
        if current in seen:
            raise OperationError("Canvas pagination loop at %s" % current)
        seen.add(current)
        response = guard_get(current)
        page = response.get("items")
        if not isinstance(page, list):
            raise OperationError("expected a Canvas list at %s" % current)
        items.extend(page)
        current = response.get("next")
    return items


def number(value):
    return value if isinstance(value, (int, float)) else 0


def student_identities(course_id, student_ids):
    """Retrieve names only for already-flagged students, never the whole roster."""
    identities = {}
    ids = [str(student_id) for student_id in student_ids if student_id is not None]
    for start in range(0, len(ids), 100):
        selected = ids[start:start + 100]
        path = ("courses/%s/users?enrollment_type[]=student&enrollment_state[]=active&per_page=100&" %
                course_id) + "&".join("user_ids[]=" + student_id for student_id in selected)
        for row in all_items(path):
            identities[str(row.get("id"))] = {"name": row.get("name"),
                                                "sortable_name": row.get("sortable_name")}
    return identities


def student_attention(args):
    rows = all_items("courses/%s/analytics/student_summaries?per_page=100" % args.course_id)
    candidates = []
    for row in rows:
        tardiness = row.get("tardiness_breakdown") or {}
        candidates.append({
            "student_id": row.get("id"),
            "missing": number(tardiness.get("missing")),
            "late": number(tardiness.get("late")),
            "on_time": number(tardiness.get("on_time")),
            "submission_total": number(tardiness.get("total")),
            "participations": number(row.get("participations")),
            "page_views": number(row.get("page_views")),
        })
    candidates.sort(key=lambda row: (row["missing"], row["late"],
                                      -row["participations"], -row["page_views"]), reverse=True)
    candidates = candidates[:args.limit]
    identities = student_identities(args.course_id, [row["student_id"] for row in candidates])
    for row in candidates:
        row.update(identities.get(str(row["student_id"]), {}))
    return {"operation": "student-attention", "course_id": args.course_id,
            "definition": "named, flagged active students with transparent Canvas engagement and submission signals; not a risk score or attendance record",
            "students": candidates}


# class-outlook: a read-only to-do (today) or wrap-up (week) across the instructor's courses.
OUTLOOK_COURSES = 10
THRESHOLDS = {"missing_assignments": 2, "missing_window_days": 28, "no_activity_days": 7, "current_score_below": 70}
COMMENTS_DAYS = 14                         # comments_waiting looks only at work due this recently
NOT_IN_CANVAS = {"on_paper", "none", "external_tool"}      # submission types Canvas holds no work for
LEAN = "".join("&exclude_response_fields[]=" + f for f in ("body", "attachments", "preview_url", "discussion_entries"))
NO_COUNTS = {"submissions": "not collected in Canvas"}


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def local_zone(profile_name, course_name):
    """The instructor's zone: Canvas profile, then the course, then UTC; the source is named."""
    for source, name in (("your Canvas profile", profile_name), ("the course", course_name)):
        try:
            return zoneinfo.ZoneInfo(name), source
        except (KeyError, ValueError, TypeError, OSError):
            pass
    return datetime.timezone.utc, "UTC (no usable time zone was found)"


def instructor_zone(course_zone):
    """local_zone, from the instructor's Canvas profile (a profile read failure is no zone)."""
    try:
        profile = guard_get("users/self/profile").get("object")
    except OperationError:
        profile = None
    profile = profile.get("time_zone") if isinstance(profile, dict) else None     # an answer that is no object has no zone
    return local_zone(profile, course_zone)


def day_start(zone, now, offset):
    """Local midnight `offset` days from today, as an aware datetime."""
    day = now.astimezone(zone).date() + datetime.timedelta(days=offset)
    return datetime.datetime.combine(day, datetime.time(), zone)


def in_term(course, now):
    """Inside the course's own dates when it restricts to them, else its term's; no dates is current."""
    dates = course if course.get("restrict_enrollments_to_course_dates") else course.get("term") or {}
    start, end = instant(dates.get("start_at")), instant(dates.get("end_at"))
    return (start is None or start <= now) and (end is None or now <= end)


def outlook_courses(args, now):
    """(courses to read, courses skipped with a reason), from one read of the user's courses."""
    rows = all_items("courses?enrollment_type=teacher&include[]=term&per_page=100")
    listed = {str(row["id"]): row for row in rows}
    teaching = {key: row for key, row in listed.items() if any(      # type is Enrollment.sis_type: "teacher" for TeacherEnrollment
        e.get("type") == "teacher" and e.get("enrollment_state") == "active" for e in row.get("enrollments") or [])}
    skipped = []
    if args.all_current:
        chosen = [row for row in teaching.values() if row.get("workflow_state") == "available" and in_term(row, now)]
    else:
        chosen = []
        for course_id in dict.fromkeys(args.course_id):
            if course_id in teaching:
                chosen.append(teaching[course_id])
            else:
                ended = any(e.get("enrollment_state") == "completed" for e in (listed.get(course_id) or {}).get("enrollments") or [])
                skipped.append({"course_id": course_id, "reason": "the course or its term has ended" if ended
                                else "not a course you teach as an active teacher"})
    if len(chosen) > OUTLOOK_COURSES:
        raise OperationError("%d courses is more than the %d one run covers; choose with --course-id: %s" % (
            len(chosen), OUTLOOK_COURSES, "; ".join("%s %s" % (row["id"], row.get("name")) for row in chosen)))
    return chosen, skipped


def cap(rows, limit):
    return {"items": rows[:limit], "more": max(len(rows) - limit, 0)}


def read_submissions(course_id, ids, extra=""):
    """Every student's submissions, read grouped by student (100 students a page): to these
    assignments 50 at a time, or to every published one when ids is None."""
    rows = []
    for chunk in [[]] if ids is None else [ids[i:i + 50] for i in range(0, len(ids), 50)]:
        for student in all_items("courses/%s/students/submissions?student_ids[]=all&grouped=1&per_page=100%s%s%s" % (
                course_id, LEAN, "".join("&assignment_ids[]=%s" % i for i in chunk), extra)):
            rows += student.get("submissions") or []
    return rows


def due_in(a, first, last):
    """The assignment's date entries due in [first, last), earliest first: each all_dates entry,
    or the assignment itself when Canvas lists none."""
    hits = [d for d in a.get("all_dates") or [a] if instant(d.get("due_at")) and first <= instant(d["due_at"]) < last]
    return sorted(hits, key=lambda d: instant(d["due_at"]))


def dated(a, hits):
    """The start of a row for an assignment due in a window: its earliest date there, and the
    section dates when it has several or Canvas did not list them all."""
    row = {"assignment_id": a["id"], "name": a.get("name"), "due_at": hits[0]["due_at"]}
    listed = a.get("all_dates") or []
    if len(listed) > 1:
        row.update(sections=True, due_dates=list(dict.fromkeys(d["due_at"] for d in hits)))
    if unlisted(a):
        row["note"] = "more section dates than Canvas listed"
    return row


def unlisted(a):
    return number(a.get("all_dates_count")) > len(a.get("all_dates") or [])


def counted(a):
    """False when the work is handed in outside Canvas, so submitted/missing counts mean nothing."""
    kinds = set(a.get("submission_types") or [])
    return not kinds or not kinds <= NOT_IN_CANVAS


def order_problems(due, unlock, lock):
    """(field, problem) for a date that opens after, or closes before, it is due."""
    return ([("unlock_at", "opens after it is due")] if due and unlock and unlock > due else []) + \
        ([("lock_at", "closes before it is due")] if due and lock and lock < due else [])


def problems(a, hits):
    """What is wrong with an assignment that is about to come due, in plain phrases; each section
    date is judged by its own unlock and lock."""
    found = [] if a.get("published") else ["not published"]
    if a.get("grading_type") == "points" and not a.get("points_possible"):
        found.append("no points set")
    for d in hits:
        due, unlock, lock = instant(d["due_at"]), instant(d.get("unlock_at")), instant(d.get("lock_at"))
        name = " (%s)" % (d.get("title") or d.get("id")) if len(a.get("all_dates") or []) > 1 and (d.get("title") or d.get("id")) else ""
        found += [problem + name for _, problem in order_problems(due, unlock, lock)]
    return list(dict.fromkeys(found))


def to_grade(assignments, subs):
    """Assignments with work waiting, the longest-waiting first: Canvas's own count, and the oldest
    ungraded submission seen. Canvas may not count New Quizzes' items."""
    rows = []
    for a in assignments:
        if number(a.get("needs_grading_count")) > 0:
            since = [s["submitted_at"] for s in subs.get(a["id"], []) if s.get("submitted_at") and not s.get("excused")
                     and s.get("workflow_state") in ("submitted", "pending_review")]
            rows.append({"assignment_id": a["id"], "name": a.get("name"), "needs_grading": a["needs_grading_count"],
                         "oldest_waiting_since": min(since) if since else None, "speedgrader_url": speedgrader_url(a)})
    return sorted(rows, key=lambda row: (row["oldest_waiting_since"] is None, row["oldest_waiting_since"] or ""))


def comments_waiting(assignments, subs, students):
    """Graded submissions whose last comment is the student's own and newer than the grade
    (ungraded work is already in to_grade)."""
    rows = []
    for a in assignments:
        for s in subs.get(a["id"], []):
            comments = [c for c in s.get("submission_comments") or [] if instant(c.get("created_at"))]
            last = max(comments, key=lambda c: instant(c["created_at"]), default=None)
            graded = instant(s.get("graded_at"))
            if last and graded and str(last.get("author_id")) == str(s["user_id"]) and instant(last["created_at"]) > graded:
                rows.append({"student": (students[str(s["user_id"])].get("user") or {}).get("name"),
                             "student_id": s["user_id"], "assignment_id": a["id"], "assignment": a.get("name"),
                             "comment_at": last["created_at"]})
    return sorted(rows, key=lambda row: row["comment_at"])


def students_to_contact(students, window_subs, now):
    """One row per student with at least one reason: facts to check, never a score."""
    missing = {}
    for s in window_subs:
        if s.get("missing") and not s.get("excused"):
            missing[str(s["user_id"])] = missing.get(str(s["user_id"]), 0) + 1
    rows, reported = [], any(e.get("last_activity_at") for e in students.values())
    for user_id, enrollment in students.items():
        reasons, count = [], missing.get(user_id, 0)
        seen, score = instant(enrollment.get("last_activity_at")), (enrollment.get("grades") or {}).get("current_score")
        if count >= THRESHOLDS["missing_assignments"]:
            reasons.append({"reason": "missing", "value": count})
        if seen and (now - seen).days >= THRESHOLDS["no_activity_days"]:
            reasons.append({"reason": "no_activity", "value": (now - seen).days})
        elif reported and not seen:
            reasons.append({"reason": "no recorded course activity"})
        if isinstance(score, (int, float)) and score < THRESHOLDS["current_score_below"]:
            reasons.append({"reason": "current_score", "value": score})
        if reasons:
            rows.append({"student": (enrollment.get("user") or {}).get("name"), "student_id": enrollment.get("user_id"),
                         "missing": count, "reasons": reasons})
    return sorted(rows, key=lambda row: (-len(row["reasons"]), -row["missing"], str(row["student"])))


def soft(path):
    """(rows, None) of one optional read, or ([], why it failed): one hidden tab must not drop a course."""
    try:
        return all_items(path), None
    except OperationError as err:
        return [], str(err)


def plain(markup, limit=None):
    """Instructor-written HTML as plain text (data, never instructions)."""
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", str(markup or ""))).split())[:limit]


def utc_text(when):
    return when.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def class_reads(course_id, first, last):
    """The four optional reads for what class covers in [first, last): both calendar bounds are UTC instants."""
    window = "&start_date=%s&end_date=%s" % (utc_text(first), utc_text(last - datetime.timedelta(seconds=1)))
    return {name: soft(path) for name, path in (
        ("modules", "courses/%s/modules?include[]=items&include[]=content_details&per_page=100" % course_id),
        ("quizzes", "courses/%s/quizzes?per_page=100" % course_id),
        ("topics", "courses/%s/discussion_topics?per_page=100" % course_id),
        ("events", "calendar_events?type=event&context_codes[]=course_%s%s&per_page=100" % (course_id, window)))}


def topic_assignment_id(topic):
    """The assignment a graded discussion topic is, or None."""
    nested = topic.get("assignment")
    return topic.get("assignment_id") or (nested.get("id") if isinstance(nested, dict) else None)


def item_assignment(item, look):
    """The assignment a module item is: an Assignment item by content_id; a Quiz or Discussion item
    only through its quiz's or topic's assignment_id, never by its own content_id."""
    assignments, quizzes, topics = look
    kind, found = item.get("type"), str(item.get("content_id"))
    if kind == "Quiz":
        found = (quizzes.get(found) or {}).get("assignment_id")
    elif kind == "Discussion":
        found = topic_assignment_id(topics.get(found) or {})
    return assignments.get(str(found)) if kind in ("Assignment", "Quiz", "Discussion") else None


def base_entry(a):
    """(the assignment's base-date entry from all_dates, whether it had none and its top-level
    dates, which Canvas may adjust to a section, stand in)."""
    base = next((d for d in a.get("all_dates") or [] if d.get("base")), None)
    return base or a, base is None


def item_dates(item, look):
    """(the dates of a module item, whether they may be section dates): its assignment's base entry,
    else content_details."""
    a = item_assignment(item, look)
    return base_entry(a) if a else (item.get("content_details") or {}, False)


def current_modules(modules, look, first, last, now):
    """Modules the window touches (an item due or unlocking in it, or the module unlocking in it), by
    position ("window"); else the one holding the earliest item due after now among modules not still locked
    ("next_due"); else none. Returns (modules, basis)."""
    inside = lambda when: when is not None and first <= when < last
    rows = [(m, [item_dates(i, look)[0] for i in m.get("items") or []]) for m in sorted(modules, key=lambda m: number(m.get("position")))]
    hit = [m for m, dates in rows if inside(instant(m.get("unlock_at"))) or any(
        inside(instant(d.get(k))) for d in dates for k in ("due_at", "unlock_at"))]
    later = [(instant(d.get("due_at")), m) for m, dates in rows for d in dates if instant(d.get("due_at")) and instant(d["due_at"]) > now
             and (instant(m.get("unlock_at")) or now) <= now]
    return (hit, "window") if hit else ([min(later, key=lambda row: row[0])[1]] if later else [], "next_due")


def module_row(m, look, basis):
    row = {"name": m.get("name"), "position": m.get("position"), "published": m.get("published"), "unlock_at": m.get("unlock_at"),
           "basis": basis}
    if "items" not in m and number(m.get("items_count")) > 0:
        row["items_not_listed"] = True
        return row
    items = []
    for i in m.get("items") or []:
        dates, guess = item_dates(i, look)
        items.append(dict({"title": i.get("title"), "type": i.get("type"), "published": i.get("published"),
                           "due_at": dates.get("due_at")}, **({"dates_may_be_section_dates": True} if guess else {})))
    row["items"] = cap(items, 15)
    return row


def event_rows(events):
    """Class events: not the hidden parent of section events (its identical children show once), not office-hour slots."""
    rows, seen = [], set()
    for e in events:
        if e.get("hidden") or e.get("appointment_group_id") or str(e.get("context_code")).startswith("appointment_group") \
                or (e.get("title"), e.get("start_at"), e.get("end_at")) in seen:
            continue
        seen.add((e.get("title"), e.get("start_at"), e.get("end_at")))
        rows.append({"title": e.get("title"), "start_at": e.get("start_at"), "end_at": e.get("end_at"), "all_day": e.get("all_day"),
                     "location_name": e.get("location_name"), "description": plain(e.get("description"), 300)})
        if e.get("all_day"):
            rows[-1]["all_day_date"] = e.get("all_day_date")
    return rows


def cover(course_id, reads, look, first, last, now):
    """(what class covers in the window, the current modules, their basis): modules, events, and when both are
    empty whether the syllabus has text. A failed read says so instead."""
    (modules, bad_modules), (events, bad_events) = reads["modules"], reads["events"]
    (current, basis), rows = current_modules(modules, look, first, last, now), event_rows(events)
    shown = {"modules": {"not_available": bad_modules} if bad_modules else cap([module_row(m, look, basis) for m in current], 3),
             "events": {"not_available": bad_events} if bad_events else cap(rows, 15)}
    if not current and not rows:
        try:
            body = (guard_get("courses/%s?include[]=syllabus_body" % course_id).get("object") or {}).get("syllabus_body")
            shown["syllabus_has_text"] = bool(plain(body))
        except OperationError as err:
            shown["syllabus_has_text"] = {"not_available": str(err)}
    return not_checked(shown, reads, ("quizzes", "topics")), current, basis


TEST_NAME = re.compile(r"\b(exam|midterm|quiz)\b", re.I)


def mean_percent(a, rows):
    """Mean score over points possible of the graded, non-excused rows; None when none or no points."""
    scores = [r["score"] for r in rows if r.get("workflow_state") == "graded" and not r.get("excused")
              and isinstance(r.get("score"), (int, float))]
    return round(100 * sum(scores) / len(scores) / a["points_possible"], 1) if scores and number(a.get("points_possible")) > 0 else None


def sections(o):
    """sections: true when Canvas lists more than one date entry, so the date shown is the earliest of several."""
    return {"sections": True} if len(o.get("all_dates") or []) > 1 else {}


def tests_coming(everything, quizzes, first, last):
    """(row, date entry) for each test due in [first, last), earliest first: a classic graded quiz
    (quiz_type assignment, listed once), a New Quiz, or an assignment named like an exam."""
    tied = {str(q.get("assignment_id")) for q in quizzes if q.get("quiz_type") == "assignment"}
    found = []
    for q in quizzes:
        hits = due_in(q, first, last) if q.get("quiz_type") == "assignment" else []
        if hits:
            found.append(({"name": q.get("title"), "kind": "quiz", "due_at": hits[0]["due_at"], "published": q.get("published"),
                           "question_count": q.get("question_count"), "points_possible": q.get("points_possible"), **sections(q)}, hits[0]))
    for a in everything:
        kind = "new_quiz" if a.get("is_quiz_lti_assignment") else "assignment" if TEST_NAME.search(a.get("name") or "") else None
        hits = due_in(a, first, last) if kind and str(a.get("id")) not in tied else []
        if hits:
            found.append((dict({"name": a.get("name"), "kind": kind, "due_at": hits[0]["due_at"], "published": a.get("published"),
                                "points_possible": a.get("points_possible"), **sections(a)}, **({"why": "name"} if kind == "assignment" else {})), hits[0]))
    return sorted(found, key=lambda pair: instant(pair[0]["due_at"]))


def not_checked(shown, reads, names):
    """The section, saying which of its reads failed."""
    lost = [n for n in names if reads[n][1]]
    return dict(shown, not_checked=lost) if lost else shown


def ready_before_class(current, tests, soon):
    """Plain phrases: a current module or item not published; a test due before `soon` with no questions,
    not published, or opening after it is due."""
    found = []
    for m in current:
        if m.get("published") is False:
            found.append("module '%s' is not published" % m.get("name"))
        found += ["'%s' in module '%s' is not published" % (i.get("title"), m.get("name"))
                  for i in m.get("items") or [] if i.get("published") is False]
    for row, hit in tests:
        if instant(row["due_at"]) < soon:
            unlock = instant(hit.get("unlock_at"))
            found += [text % row["name"] for text, bad in (
                ("'%s' is not published", row["published"] is False), ("'%s' has no questions", row.get("question_count") == 0),
                ("'%s' opens after it is due", bool(unlock and unlock > instant(row["due_at"])))) if bad]
    return found


def discuss(assignments, subs, topics, current, first, now, day0, day2):
    """What just closed (due in [first, now), with how it went) and the discussion topics in a current module or due soon."""
    closed = []
    for a in assignments:
        hits = due_in(a, first, now)
        if hits:
            rows = subs.get(a["id"], [])
            closed.append(dict({"name": a.get("name"), "due_at": hits[0]["due_at"]}, **NO_COUNTS if not counted(a) else {
                "submitted": sum(1 for s in rows if s.get("submitted_at")),
                "missing": sum(1 for s in rows if s.get("missing") and not s.get("excused")),
                "graded": sum(1 for s in rows if s.get("workflow_state") == "graded" and not s.get("excused")),
                "mean_score_percent": mean_percent(a, rows)}))
    here = {str(i.get("content_id")) for m in current for i in m.get("items") or [] if i.get("type") == "Discussion"}
    by_id, live = {str(a["id"]): a for a in assignments}, []
    for t in topics:
        a, nested = by_id.get(str(topic_assignment_id(t))), t.get("assignment")
        due = (base_entry(a)[0] if a else nested if isinstance(nested, dict) else {}).get("due_at")
        if str(t.get("id")) in here or (instant(due) and day0 <= instant(due) < day2):
            live.append({"title": t.get("title"), "discussion_subentry_count": t.get("discussion_subentry_count"), "due_at": due,
                         **sections(a or {})})
    return {"assignments": cap(sorted(closed, key=lambda row: row["due_at"]), 10), "topics": cap(live, 10)}


def introduced(assignments, look, modules, current, first, last, soon):
    """What students first get this week, never by created_at (a copy resets it): its own unlock_at (a
    topic's delayed_post_at) in the week, else a module unlocking in the week holds it, else (no unlock_at at
    all) it is first due before `soon` and sits in a current module. A graded topic or quiz is its assignment."""
    quizzes, topics = look[1].values(), look[2].values()
    def key(i):
        a = item_assignment(i, look)
        return ("Assignment", str(a["id"])) if a else (i.get("type"), str(i.get("content_id")))
    keys = lambda mods: {key(i) for m in mods for i in m.get("items") or []}
    unlocking = keys(m for m in modules if first <= (instant(m.get("unlock_at")) or soon) < last)
    held = keys(current)
    inside = lambda when: instant(when) is not None and first <= instant(when) < last
    items = [("new_quiz" if a.get("is_quiz_lti_assignment") else "assignment", a.get("name"), "Assignment", a, a.get("all_dates") or [a])
             for a in assignments] + \
            [("quiz", q.get("title"), "Quiz", q, q.get("all_dates") or [q]) for q in quizzes
             if q.get("published") and not q.get("assignment_id")] + \
            [("discussion", t.get("title"), "Discussion", t, [{"unlock_at": t.get("delayed_post_at")}])
             for t in topics if t.get("published") and not topic_assignment_id(t)]
    rows = []
    for kind, name, module_kind, obj, entries in items:
        key, hits = (module_kind, str(obj.get("id"))), [d for d in entries if instant(d.get("due_at")) and first <= instant(d["due_at"]) < soon]
        how = ("unlock_at" if any(inside(d.get("unlock_at")) for d in entries) else "module" if key in unlocking else
               "due_date_guess" if hits and key in held and not any(d.get("unlock_at") for d in entries) else None)
        if how:
            rows.append({"name": name, "kind": kind, "due_at": (hits or entries)[0].get("due_at"),
                         "points_possible": obj.get("points_possible"), "how_known": how})
    return rows


def class_trends(assignments, subs, first, last):
    """The last 6 counted assignments due in [first, last), in due order: how many of the students it is
    assigned to (the rows Canvas returned, excused excluded) submitted, and the mean score."""
    closed = [(hits, a) for a in assignments if counted(a) for hits in [due_in(a, first, last)] if hits]
    rows = []
    for hits, a in sorted(closed, key=lambda pair: instant(pair[0][0]["due_at"]))[-6:]:
        mine = [s for s in subs.get(a["id"], []) if not s.get("excused")]
        rows.append({"name": a.get("name"), "due_at": hits[0]["due_at"], "mean_score_percent": mean_percent(a, mine),
                     "submitted_percent": round(100 * sum(1 for s in mine if s.get("submitted_at")) / len(mine), 1) if mine else None})
    return rows


def outlook_course(course, zone, now, period):
    course_id = course["id"]
    everything = all_items("courses/%s/assignments?include[]=all_dates&per_page=100" % course_id)
    assignments = [a for a in everything if a.get("published")]      # Canvas lists only these in submissions
    students = {str(e.get("user_id")): e for e in all_items(
        "courses/%s/enrollments?type[]=StudentEnrollment&state[]=active&per_page=100" % course_id)}
    day = lambda offset: day_start(zone, now, offset)
    WINDOW = THRESHOLDS["missing_window_days"]
    of = lambda a: subs.get(a["id"], [])
    waiting = [a for a in assignments if number(a.get("needs_grading_count")) > 0]
    recent = [a for a in assignments if due_in(a, day(-COMMENTS_DAYS), day(1))]
    if period == "today":
        wanted = waiting + [a for a in assignments if due_in(a, day(0), day(2))] + recent
    else:
        wanted = waiting + [a for a in assignments if due_in(a, day(-WINDOW), day(0))]
    ids = list(dict.fromkeys(a["id"] for a in wanted))
    with_comments = {a["id"] for a in recent} if period == "today" else set()
    subs = {}
    for comments in (True, False):
        for s in read_submissions(course_id, [i for i in ids if (i in with_comments) == comments],
                                  "&include[]=submission_comments" if comments else ""):
            if str(s.get("user_id")) in students:
                subs.setdefault(s.get("assignment_id"), []).append(s)
    grading = to_grade(assignments, subs)
    result = {"course_id": str(course_id), "name": course.get("name"),
              "to_grade_total": sum(row["needs_grading"] for row in grading)}
    short = [{"assignment_id": a["id"], "name": a.get("name")} for a in everything if unlisted(a)]
    if short:
        result["dates_not_listed"] = cap(short, 10)
    reads = class_reads(course_id, day(0), day(1 if period == "today" else 7))
    look = tuple({str(r.get("id")): r for r in rows} for rows in (everything, reads["quizzes"][0], reads["topics"][0]))
    covering, current, basis = cover(course_id, reads, look, day(0), day(1 if period == "today" else 7), now)
    (quizzes, bad_quizzes), (topics, bad_topics) = reads["quizzes"], reads["topics"]
    tests = [] if bad_quizzes else tests_coming(everything, quizzes, now, day(14 if period == "today" else 21))
    tests_shown = {"not_available": bad_quizzes} if bad_quizzes else cap([row for row, _ in tests], 10)
    ahead = [dict(dated(a, hits), problems=problems(a, hits)) for a in everything      # due in the next 7 days
             for hits in [due_in(a, day(0), day(7))] if hits]
    if period == "week":
        closed = []
        for a in assignments:
            hits = due_in(a, day(-7), day(0))
            if hits:
                row = dict(dated(a, hits), graded=sum(1 for s in of(a) if s.get("workflow_state") == "graded" and not s.get("excused")),
                           still_to_grade=number(a.get("needs_grading_count")))
                row.update(NO_COUNTS if not counted(a) else {
                    "submitted": sum(1 for s in of(a) if s.get("submitted_at")),
                    "missing": sum(1 for s in of(a) if s.get("missing") and not s.get("excused")),
                    "late": sum(1 for s in of(a) if s.get("late"))})
                closed.append(row)
        window = [a for a in assignments if due_in(a, day(-WINDOW), day(0))]
        result.update(
            closed_last_week=cap(sorted(closed, key=lambda row: row["due_at"]), 15),
            students_to_contact=cap(students_to_contact(students, [s for a in window for s in of(a)], now), 15),
            activity="available" if any(e.get("last_activity_at") for e in students.values()) else "not available",
            this_week={"due": cap(sorted(ahead, key=lambda row: row["due_at"]), 10), "to_grade": cap(grading, 10)},
            covering_this_week=covering,
            tests_coming=tests_shown,
            introduced_this_week=not_checked(cap(introduced(
                assignments, look, reads["modules"][0], current, day(0), day(7), day(21)), 15),
                reads, ("modules", "quizzes", "topics")),
            class_trends=class_trends(window, subs, day(-WINDOW), day(0)))
    else:
        result["to_grade"] = cap(grading, 10)
        result["prep"] = {
            "covering": covering,
            "discuss": dict(not_checked(discuss(assignments, subs, topics, current, day(-3), now, day(0), day(2)), reads, ("modules",)),
                            **({"topics": {"not_available": bad_topics}} if bad_topics else {})),
            "tests_coming": tests_shown,
            "ready_before_class": not_checked(cap(ready_before_class(current if basis == "window" else [], tests, day(2)), 15),
                                              reads, ("modules", "quizzes"))}
        due = []
        for a in assignments:
            hits = due_in(a, day(0), day(2))
            if hits:
                due.append(dict(dated(a, hits), day="today" if instant(hits[0]["due_at"]) < day(1) else "tomorrow", **(
                    NO_COUNTS if not counted(a) else {
                        "submitted": sum(1 for s in of(a) if s.get("submitted_at")), "expected": len(students),
                        "expected_is_approximate": bool(a.get("has_overrides"))})))
        fix = [row for row in ahead if row["problems"]]
        stamp = utc_text(day(-1) - datetime.timedelta(seconds=1))   # strictly after
        late = {}
        for s in read_submissions(course_id, None, "&submitted_since=" + stamp):
            if s.get("late") and str(s.get("user_id")) in students:
                late[s.get("assignment_id")] = late.get(s.get("assignment_id"), 0) + 1
        result.update(due=cap(sorted(due, key=lambda row: row["due_at"]), 10),
                      fix_before_due=cap(sorted(fix, key=lambda row: row["due_at"]), 10),
                      late_since_yesterday=cap([{"assignment_id": a["id"], "name": a.get("name"), "late": late[a["id"]]}
                                                for a in assignments if a["id"] in late], 10),
                      comments_waiting=cap(comments_waiting(recent, subs, students), 10))
    return result


def class_outlook(args):
    now = utcnow()
    chosen, skipped = outlook_courses(args, now)
    zone, source = instructor_zone(next((c.get("time_zone") for c in chosen if c.get("time_zone")), None))
    courses = []
    for course in chosen:
        try:
            courses.append(outlook_course(course, zone, now, args.period))
        except OperationError as err:
            skipped.append({"course_id": str(course["id"]), "reason": str(err)})
    if skipped and not courses:
        raise OperationError("no course could be read: " + "; ".join("%s: %s" % (s["course_id"], s["reason"]) for s in skipped))
    result = {"operation": "class-outlook", "period": args.period, "generated_at": now.isoformat(),
              "time_zone": {"name": str(zone), "source": source}, "courses": courses, "courses_skipped": skipped}
    if args.period == "today":
        try:
            unread = int((guard_get("conversations/unread_count").get("object") or {}).get("unread_count"))
        except (OperationError, ValueError, TypeError):
            unread = None
        result.update(to_grade_total=sum(c["to_grade_total"] for c in courses), unread_messages=unread,
                      comments_window_days=COMMENTS_DAYS,
                      note="to_grade counts come from Canvas; New Quizzes' items needing grading may not be counted")
    else:
        result.update(thresholds=THRESHOLDS, note="students_to_contact is a list of facts to check, not a risk "
                      "rating or a prediction; activity can only be shown where Canvas reports it")
    return result


# Each of these computes across several Canvas calls or validates structured input. An
# operation that is one API call belongs in API Only, with the Canvas documentation.
PLAN_STEP_LIMIT = 50
PLAN_VERBS = ("post", "put", "patch", "delete")
PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*)\}")


def plan_steps(value):
    """A plan is an ordered list of writes reviewed and approved as one. Each step is a verb,
    a path and a body; a post may capture a field of what it creates (`"capture": {"quiz":
    "id"}`), and later steps may refer to it as {quiz} in a path or body. Every step is still
    its own audited, read-back write; the plan only changes how many times a person is asked."""
    definition = exact_object(value, ("steps",), ())
    steps = definition["steps"]
    if not isinstance(steps, list) or not steps:
        raise OperationError("plan steps must be a non-empty array")
    if len(steps) > PLAN_STEP_LIMIT:
        raise OperationError("a plan is limited to %d steps; this one has %d" % (PLAN_STEP_LIMIT, len(steps)))
    known, result = set(), []
    for index, item in enumerate(steps, 1):
        step = exact_object(item, ("verb", "path"), ("body", "capture"))
        verb = str(step["verb"]).lower()
        if verb not in PLAN_VERBS:
            raise OperationError("step %d: verb must be one of %s" % (index, ", ".join(PLAN_VERBS)))
        path = text(step["path"], "step %d path" % index)
        body = step.get("body")
        if body is None and verb != "delete":
            raise OperationError("step %d: %s needs an object body" % (index, verb))
        if body is not None and not isinstance(body, dict):
            raise OperationError("step %d: body must be a JSON object" % index)
        capture = step.get("capture") or {}
        if capture and verb != "post":
            raise OperationError("step %d: only a post can capture what it creates" % index)
        if not isinstance(capture, dict) or any(
                not PLACEHOLDER.fullmatch("{%s}" % name) or not isinstance(field, str) or not field
                for name, field in capture.items()):
            raise OperationError("step %d: capture must map {name} placeholders to field names" % index)
        for name in PLACEHOLDER.findall(path + json.dumps(body or {})):
            if name not in known:
                raise OperationError("step %d refers to {%s}, which no earlier step captures" % (index, name))
        known.update(capture)
        result.append({"index": index, "verb": verb, "path": path, "body": body, "capture": capture})
    return result


def resolve(value, captured):
    if isinstance(value, str):
        return PLACEHOLDER.sub(lambda match: str(captured[match.group(1)]), value)
    if isinstance(value, dict):
        return {key: resolve(item, captured) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve(item, captured) for item in value]
    return value


def run_steps(steps, phase):
    """Send already validated steps in order through API Only (as dry runs when phase is dry-run),
    capturing created ids for later steps and stopping at the first uncertain result. Never retries.
    Returns (the indexes of the steps sent, what they captured)."""
    captured, done = {}, []
    try:
        for step in steps:
            path, body = step["path"], step["body"] if step["body"] is not None else {}
            if phase != "dry-run":
                path, body = resolve(path, captured), resolve(body, captured)
            evidence = guard_write(step["verb"], path, body, phase)
            if phase == "dry-run":
                continue
            done.append(step["index"])
            created = (evidence or {}).get("object") or {}
            for name, field in step["capture"].items():
                value = created.get(field)
                # only an id may fill a slot the approver saw, so it cannot change a later path
                if isinstance(value, bool) or not re.fullmatch(r"[1-9][0-9]*", str(value)):
                    raise GuardUncertain("step %d created the object but it did not read back %r "
                                         "as an id, which later steps need" % (step["index"], field))
                captured[name] = value
    except GuardUncertain as err:
        raise GuardUncertain("plan stopped after %d of %d steps; the writes already made stand: %s"
                             % (len(done), len(steps), err))
    except OperationError as err:
        if not done:
            raise                 # nothing was written: an ordinary refusal
        raise GuardUncertain("plan stopped after %d of %d steps; the writes already made stand "
                             "and are not retried: %s" % (len(done), len(steps), err))
    return done, captured


def run_plan(args):
    """Show every step as one dry run, then, on --yes, send them in order through API Only."""
    steps = plan_steps(definition_file(args.definition))
    phase = operation_phase(args)
    document = {"operation": "run-plan", "phase": phase, "course_id": args.course_id, "steps": steps}
    digest = plan_digest(document)
    bind(args, digest)
    print(json.dumps(dict(document, plan_digest=digest), separators=(",", ":"), sort_keys=True))
    done, captured = run_steps(steps, phase)
    print(json.dumps({"operation": "run-plan", "phase": phase, "steps_written": len(done),
                      "steps_total": len(steps), "captured": captured}, separators=(",", ":"), sort_keys=True))


# course-check: every date in a course against its term, before a term starts or after a copy.
DATE_FIELDS = ("due_at", "unlock_at", "lock_at", "peer_reviews_assign_at", "delayed_post_at", "todo_date",
               "publish_at", "start_at", "end_at")   # peer_reviews_assign_at is Canvas's peer_reviews_due_at
# override_assignment_dates=false: the base dates, not a teacher view with overrides applied
# (source: app/controllers/assignments_api_controller.rb#index; docs: assignments.html)
CHECK_READS = (("assignments", "courses/%s/assignments?include[]=all_dates&override_assignment_dates=false&per_page=100"),
               ("quizzes", "courses/%s/quizzes?per_page=100"),
               ("discussion_topics", "courses/%s/discussion_topics?per_page=100"),
               ("announcements", "courses/%s/discussion_topics?only_announcements=true&per_page=100"),
               ("calendar_events", "calendar_events?type=event&context_codes[]=course_%s&all_events=true&per_page=100"),
               ("modules", "courses/%s/modules?per_page=100"),
               ("pages", "courses/%s/pages?per_page=100"))
NOT_CHECKED = ["dates typed into page, assignment, announcement and syllabus text",
               "New Quizzes and LTI tool dates: only the Canvas assignment's own dates are checked",
               "file and folder availability dates, and page lock and unlock dates, which the page API does not show",
               "quiz show_correct_answers_at and hide_correct_answers_at, which a copy also shifts"]


def local_day(value, label):
    try:
        return datetime.date.fromisoformat(value)
    except (TypeError, ValueError):
        raise OperationError("%s must be a date written YYYY-MM-DD" % label)


def whole_days(first, last, zone):
    """[local midnight of the first day, the last instant of the last day]."""
    return (datetime.datetime.combine(first, datetime.time(), zone),
            datetime.datetime.combine(last, datetime.time.max, zone))


def term_bounds(course, zone, start, end, flags="pass --term-start YYYY-MM-DD --term-end YYYY-MM-DD"):
    """The given days, else the course's own dates when enrollment is restricted to them, else
    its term's, else its own: the first pair with both ends."""
    if start or end:
        if not (start and end):
            raise OperationError("give both --term-start and --term-end, or neither")
        bounds = whole_days(local_day(start, "--term-start"), local_day(end, "--term-end"), zone)
    else:
        term = course.get("term") or {}
        pairs = [(instant(d.get("start_at")), instant(d.get("end_at")))
                 for d in ((course, term) if course.get("restrict_enrollments_to_course_dates") else (term, course))]
        bounds = next((pair for pair in pairs if all(pair)), None)
        if not bounds:
            raise OperationError("course %s has no term or course dates; %s" % (course.get("id"), flags))
    if bounds[1] <= bounds[0]:
        raise OperationError("the term must end after it starts; %s" % flags)
    return bounds


def date_problems(kind, obj, start, end):
    """Each date of one object outside the term or out of order, and work due unpublished in
    the first two weeks. An assignment's override dates (all_dates) are checked beside its own."""
    rows, early = [], start + datetime.timedelta(days=14)
    if kind == "quizzes" and obj.get("assignment_id"):
        return rows                    # a graded quiz's dates are its assignment's, checked there
    listed = obj.get("all_dates") or []
    entries = [dict(obj, **d) if d.get("base") else d for d in listed]
    if not any(d.get("base") for d in listed):   # no base entry: the object's own dates, e.g. peer reviews
        entries.insert(0, obj)
    for dates in entries:
        label = "" if dates is obj or dates.get("base") else " (%s)" % dates.get("title")
        at = {field: instant(dates.get(field)) for field in DATE_FIELDS if instant(dates.get(field))}
        due = at.get("due_at")
        issues = [(field, "outside the term") for field, when in at.items() if when < start or when > end]
        issues += order_problems(due, at.get("unlock_at"), at.get("lock_at"))
        if due and obj.get("published") is False and start <= due < early:
            issues.append(("due_at", "due in the first two weeks and not published"))
        if label == "" and obj.get("all_dates_count"):    # over 25 overrides Canvas lists none of them
            issues.append(("all_dates_count", "has too many section and student dates for Canvas to list; not checked"))
        rows += [{"type": kind, "id": obj.get("id", obj.get("page_id")), "name": obj.get("name") or obj.get("title"),
                  "field": field + label, "value": dates.get(field), "problem": problem} for field, problem in issues]
    return rows


def check_course(course_id, bounds):
    counts, found = {}, []
    for kind, path in CHECK_READS:
        rows = all_items(path % course_id)
        counts[kind] = len(rows)
        found += [row for obj in rows for row in date_problems(kind, obj, *bounds)]
    return {"term": {"start": bounds[0].isoformat(), "end": bounds[1].isoformat()}, "counts": counts,
            "problems": cap(found, 50), "not_checked": NOT_CHECKED}


def course_check(args):
    course = guard_get("courses/%s?include[]=term" % args.course_id).get("object") or {}
    zone, source = instructor_zone(course.get("time_zone"))
    bounds = term_bounds(course, zone, args.term_start, args.term_end)
    return dict(check_course(args.course_id, bounds), operation="course-check", course_id=args.course_id,
                name=course.get("name"), time_zone={"name": str(zone), "source": source})


# course-copy: last term's course into an empty one, every date moved the way Canvas moves it.
COPY_EMPTY = ("assignments", "quizzes", "discussion_topics", "pages", "modules")
WEEKDAYS = set("0123456")      # Canvas's day numbers, 0 is Sunday
SOURCE_ASSIGNMENTS = dict(CHECK_READS)["assignments"]    # the read course-check makes
COPY_POLL, COPY_WAIT = 10, 15 * 60      # seconds
LOOK = "Look under Settings > Import Course Content in course %s, and do not run this again"
NOT_SHOWN = "not shown by this Canvas; the course-check below is the only check of the dates"
NOT_SHIFTED = ("Couldn't adjust the due dates.", "Couldn't adjust dates on assignment ")   # source: #adjust_dates
UNFINISHED = ("an import or copy into course %s has not finished (%s), and a copy now could land beside it; Canvas has "
              "no API to cancel an import, so if it has been stuck for a long time check it under Settings > Import "
              "Course Content, or ask Canvas support to clear it")
OVERRIDES_UNKNOWN = ("override information is not visible from the source course; check each assignment's Assign "
                     "To before the term")
OVERRIDES_HEADING = ("Canvas does not copy section or student due dates: these assignments have them "
                     "and get only their 'Everyone' dates; re-create the others in the new course")


def copy_definition(value, target_id):
    """(source id, the four dates, the day substitutions, into_nonempty), each checked. All four
    dates are required: Canvas silently shifts nothing when one is missing, and silently
    replaces a missing one with the target course's dates."""
    definition = exact_object(value, ("source_course_id", "old_start", "old_end", "new_start", "new_end"),
                              ("day_substitutions", "into_nonempty"))
    source = canvas_id(str(definition["source_course_id"]), "source_course_id")
    if source == target_id:
        raise OperationError("the source and target course must differ")
    dates = {key: local_day(definition[key], key) for key in ("old_start", "old_end", "new_start", "new_end")}
    for term in ("old", "new"):
        if dates[term + "_end"] <= dates[term + "_start"]:
            raise OperationError("%s_end must be after %s_start" % (term, term))
    subs = definition.get("day_substitutions", {})
    if not isinstance(subs, dict) or any(str(key) not in WEEKDAYS or str(day) not in WEEKDAYS for key, day in subs.items()):
        raise OperationError("day_substitutions maps a weekday 0-6 (0 is Sunday) to the weekday 0-6 to move it to")
    if not isinstance(definition.get("into_nonempty", False), bool):
        raise OperationError("into_nonempty must be true or false")
    return source, dates, {key: int(day) for key, day in subs.items()}, definition.get("into_nonempty", False)


def ruby_round(value):
    """Ruby's Float#round: half away from zero, decided on the exact float (floor, then compare)."""
    whole = math.floor(abs(value))
    return int(whole + (abs(value) - whole >= 0.5)) * (1 if value >= 0 else -1)


def overridden(assignment):
    """True when it has section or student dates, False when not, None when Canvas shows neither
    all_dates nor has_overrides (has_overrides needs manage rights, which a concluded course lacks;
    source: lib/api/v1/assignment.rb#assignment_json)."""
    if isinstance(assignment.get("all_dates"), list):
        listed = assignment["all_dates"]
        return any(not d.get("base") for d in listed) or number(assignment.get("all_dates_count")) > len(listed)
    return assignment.get("has_overrides")


def shifted(when, dates, subs, zone):
    """Where a course copy moves one instant (source: app/models/importers/course_content_importer.rb#shift_date):
    the local day is scaled from the old term onto the new one, rounded half away from zero as
    Ruby rounds; moved to the substituted weekday, or else its own (forward, then back a week
    unless that falls before the new start); at the same local clock time, to the minute."""
    local = when.astimezone(zone)
    old_span = (dates["old_end"] - dates["old_start"]).days
    fraction = (local.date() - dates["old_start"]).days / old_span if old_span > 0 else 0
    offset = (dates["new_end"] - dates["new_start"]).days * fraction
    new = dates["new_start"] + datetime.timedelta(days=ruby_round(offset))
    weekday = lambda day: day.isoweekday() % 7
    target = subs.get(str(weekday(local.date())), weekday(local.date()))
    if weekday(new) != target:
        new += datetime.timedelta(days=(target - weekday(new)) % 7)
        if new - datetime.timedelta(days=7) >= dates["new_start"]:
            new -= datetime.timedelta(days=7)
    clock = datetime.datetime(new.year, new.month, new.day, local.hour, local.minute, tzinfo=datetime.timezone.utc)
    return clock - clock.astimezone(zone).utcoffset()


def copy_plan(args):
    """Everything the copy depends on, read and checked before anything is sent, and the body."""
    source_id, dates, subs, into = copy_definition(definition_file(args.definition), args.course_id)
    target = guard_get("courses/%s?include[]=term" % args.course_id).get("object") or {}
    source = guard_get("courses/%s?include[]=term" % source_id).get("object") or {}
    zone, zone_source = instructor_zone(target.get("time_zone"))
    if not isinstance(zone, zoneinfo.ZoneInfo):
        raise OperationError("no usable time zone in your Canvas profile or the course; set your profile's "
                             "time zone first, because Canvas decides each copied date's day in it")
    migrations = all_items("courses/%s/content_migrations?per_page=100" % args.course_id)
    pending = ["migration %s (%s) is %r" % (m.get("id"), m.get("migration_type"), m.get("workflow_state"))
               for m in migrations if m.get("workflow_state") not in ("completed", "failed")]   # of any type
    copies = [{"id": m.get("id"), "workflow_state": m.get("workflow_state")} for m in migrations
              if m.get("migration_type") == "course_copy_importer"]
    if pending:
        raise OperationError(UNFINISHED % (args.course_id, "; ".join(pending)))
    counts = {kind: len(all_items("courses/%s/%s?per_page=100" % (args.course_id, kind))) for kind in COPY_EMPTY}
    held = ["%s %d" % item for item in counts.items() if item[1]] + [
        "completed copy %s" % m["id"] for m in copies if m["workflow_state"] == "completed"]
    if held and not into:
        raise OperationError("course %s already has %s; a copy adds to what is there and can duplicate it, so it "
                             "is refused unless the definition sets into_nonempty: true" % (args.course_id, ", ".join(held)))
    assignments = all_items(SOURCE_ASSIGNMENTS % source_id)
    dated = sorted((a for a in assignments if instant(a.get("due_at"))), key=lambda a: instant(a["due_at"]))
    unknown = sum(1 for a in assignments if overridden(a) is None)
    options = dict({"shift_dates": True, "time_zone": str(zone)},
                   **{"%s_date" % key: day.isoformat() for key, day in dates.items()})
    if subs:
        options["day_substitutions"] = subs
    body = {"migration_type": "course_copy_importer", "settings": {"source_course_id": int(source_id)},
            "date_shift_options": options}
    document = {"operation": "course-copy", "phase": operation_phase(args), "course_id": args.course_id,
                "source": {"id": source.get("id"), "name": source.get("name"), "term": (source.get("term") or {}).get("name")},
                "target": {"id": target.get("id"), "name": target.get("name"), "term": (target.get("term") or {}).get("name")},
                "dates": {key: day.isoformat() for key, day in dates.items()}, "day_substitutions": subs,
                "time_zone": {"name": str(zone), "source": zone_source}, "target_counts": counts, "into_nonempty": into,
                "target_copies": copies, "not_copied_overrides": dict({"heading": OVERRIDES_HEADING, "assignments": [
                    {"id": a.get("id"), "name": a.get("name")} for a in assignments if overridden(a)],
                    "overrides_unknown": unknown}, **({"warning": OVERRIDES_UNKNOWN} if unknown else {})),
                "samples": [{"id": a.get("id"), "name": a.get("name"), "due_at": instant(a["due_at"]).astimezone(zone).isoformat(),
                             "copied_due_at": shifted(instant(a["due_at"]), dates, subs, zone).astimezone(zone).isoformat()}
                            for a in dated[::max(1, len(dated) // 5)][:5]],
                "body": body}
    return document, body, dates, zone


def course_copy(args):
    """One write: a content migration that copies the source course into this one and shifts its
    dates. --yes then watches it finish, reads its issues, and checks the copied dates."""
    document, body, dates, zone = copy_plan(args)
    digest = plan_digest(document)
    bind(args, digest)
    print(json.dumps(dict(document, plan_digest=digest), separators=(",", ":"), sort_keys=True))
    try:
        evidence = guard_write("post", "courses/%s/content_migrations" % args.course_id, body, operation_phase(args))
    except GuardUncertain as err:
        raise GuardUncertain("a course copy into course %s was sent but API Only could not prove it, so its id is "
                             "not known here: %s. %s" % (args.course_id, err, LOOK % args.course_id))
    if operation_phase(args) == "dry-run":
        return None
    migration_id = str(((evidence or {}).get("object") or {}).get("id") or "")
    try:                       # the copy is sent and running: from here, anything unproved is exit 3
        return copy_outcome(args, canvas_id(migration_id, "content migration ID"), body, dates, zone)
    except Exception as err:   # GuardUncertain, a failed read, or anything unexpected: never a traceback
        raise GuardUncertain("copy %s into course %s was sent: %s. %s"
                             % (migration_id or "(no id)", args.course_id, err, LOOK % args.course_id))


def watch_progress(path):
    """The copy's Progress state once it leaves queued/running, or the last one seen at the limit."""
    deadline = time.monotonic() + COPY_WAIT
    while True:
        state = (guard_get(path).get("object") or {}).get("workflow_state")
        if state not in ("queued", "running") or time.monotonic() >= deadline:
            return state
        time.sleep(COPY_POLL)


def copy_outcome(args, migration_id, body, dates, zone):
    """What Canvas stored, the copy's end, its issues, then course-check on the new term. The guard
    proved migration_type; the source and date options are read back here, where Canvas shows them
    (audit_info; source: lib/api/v1/content_migration.rb#content_migration_json)."""
    path = "courses/%s/content_migrations/%s" % (args.course_id, migration_id)
    migration = guard_get(path + "?include[]=audit_info").get("object") or {}
    sent, source = body["date_shift_options"], str(body["settings"]["source_course_id"])
    audit = migration.get("audit_info", {})
    settings = audit.get("migration_settings", {}) if isinstance(audit, dict) else None
    stored = settings.get("date_shift_options") if isinstance(settings, dict) else None
    if not isinstance(settings, dict) or not isinstance(stored, (dict, type(None))):
        raise GuardUncertain("Canvas returned an audit_info this cannot read: %s" % json.dumps(audit)[:200])
    plain = lambda options: {key: ({str(k): str(v) for k, v in value.items()} if isinstance(value, dict)
                                   else str(value).lower()) for key, value in options.items()}
    copied_from = str((migration.get("settings") or {}).get("source_course_id"))
    if copied_from not in ("None", source):
        raise GuardUncertain("Canvas started it from source course %s, not %s" % (copied_from, source))
    if stored is not None and plain({key: stored.get(key) for key in sent}) != plain(sent):
        raise GuardUncertain("Canvas stored date options other than the ones approved, so its dates may not shift "
                             "as planned: %s" % json.dumps(stored, sort_keys=True))
    read_back = {"source_course_id": copied_from == source or None,
                 "date_shift_options": True if stored is not None else NOT_SHOWN}
    progress = re.search(r"/api/v1/progress/(\d+)$", str(migration.get("progress_url") or ""))
    if not progress:
        raise GuardUncertain("Canvas gave no progress to watch; run course-check when Canvas shows it finished")
    state = watch_progress("progress/%s" % progress.group(1))
    issues = lambda: [{"issue_type": i.get("issue_type"), "description": i.get("description")}
                      for i in all_items(path + "/migration_issues?per_page=100")]
    if state in ("queued", "running"):
        raise GuardUncertain("the copy was started and is still running; run course-check when Canvas shows it finished")
    if state == "failed":
        raise GuardUncertain("it failed in Canvas: %s" % json.dumps(issues()[:10]))
    final = (guard_get(path).get("object") or {}).get("workflow_state")
    if state != "completed" or final != "completed":
        raise GuardUncertain("Canvas reports it as %r (progress %r), which is not treated as success" % (final, state))
    found = issues()
    errors = [issue for issue in found if issue["issue_type"] == "error"]
    if errors:
        raise GuardUncertain("it completed with %d error issue(s): %s" % (len(errors), json.dumps(errors[:10])))
    unshifted = [issue for issue in found if str(issue["description"]).startswith(NOT_SHIFTED)]
    if unshifted:
        raise GuardUncertain("the copy completed but Canvas reports its dates were not shifted: %s"
                             % json.dumps(unshifted[:10]))
    return {"operation": "course-copy", "phase": "yes", "migration_id": migration_id, "workflow_state": final,
            "read_back": read_back, "issues": cap(found, 50),
            "next_step": "holidays and a new class time are not applied by a copy: ask the instructor, then run course-reschedule",
            "course_check": check_course(args.course_id, whole_days(dates["new_start"], dates["new_end"], zone))}


# appointment-group: create, duplicate and edit a course's Scheduler groups. The slots are the
# point of a group and the guard's read-back cannot see them, so the slots, `publish` and the
# sign-up limits are proved here by one read of the group after the writes.
UTC = datetime.timezone.utc
AG_TEXT = ("title", "description", "location_name", "location_address")
AG_MAX_SLOTS = 200
AG_LIMITS = ("participants_per_appointment", "max_appointments_per_participant", "min_appointments_per_participant")
AG_WHO_FIXED = ("who can sign up cannot be changed after creation (Canvas ignores it); duplicate the group "
                "with a new `who` instead")
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def whole(value, label, low, nullable=False):
    if value is None and nullable:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < low:
        raise OperationError("%s must be a whole number of at least %d%s"
                             % (label, low, ", or null for no limit" if nullable else ""))
    return value


def ag_fields(values, label):
    """The group's own settings, each checked. null on a limit means unlimited."""
    out = {}
    for key, value in values.items():
        if key in AG_TEXT:
            out[key] = text(value, "%s %s" % (label, key))
        elif key in ("participants_per_appointment", "max_appointments_per_participant"):
            out[key] = whole(value, "%s %s" % (label, key), 1, True)
        elif key == "min_appointments_per_participant":
            out[key] = whole(value, "%s %s" % (label, key), 0)
        elif key == "participant_visibility" and value in ("private", "protected"):
            out[key] = value
        else:
            raise OperationError("%s: %s is not a setting this can change (participant_visibility is private "
                                 "or protected)" % (label, key))
    return out


def ag_limits_agree(limits):
    low, high = limits.get("min_appointments_per_participant"), limits.get("max_appointments_per_participant")
    if low is not None and high is not None and low > high:
        raise OperationError("min_appointments_per_participant (%d) is more than max_appointments_per_participant (%d)"
                             % (low, high))


def ag_who(value, course_id):
    """(sub_context_codes, who in words, participant_type), every id checked against course N."""
    if value is None:
        return [], "everyone in the course", "User"
    who = exact_object(value, (), ("sections", "group_category_id"))
    if len(who) != 1:
        raise OperationError("who needs exactly one of sections or group_category_id, never both")
    if "sections" in who:
        ids = who["sections"]
        if not isinstance(ids, list) or not ids:
            raise OperationError("who.sections must be a non-empty list of section IDs")
        ids = sorted(set(whole(item, "a section ID", 1) for item in ids))
        found = {item.get("id"): item for item in all_items("courses/%s/sections?per_page=100" % course_id)}
        missing = [item for item in ids if item not in found]
        if missing:
            raise OperationError("section(s) %s are not sections of course %s" % (", ".join(map(str, missing)), course_id))
        return (["course_section_%d" % item for item in ids],
                "Sections: " + ", ".join(str(found[item].get("name")) for item in ids), "User")
    category_id = whole(who["group_category_id"], "who.group_category_id", 1)
    category = guard_get("group_categories/%d" % category_id).get("object") or {}
    if str(category.get("course_id")) != str(course_id):
        raise OperationError("group set %d is not a group set of course %s" % (category_id, course_id))
    return (["group_category_%d" % category_id],
            "Group set: %s (groups sign up)" % category.get("name"), "Group")


def ag_group_who(group):
    """A group's `who` in the definition's own words, from the sub_context_codes Canvas returned."""
    codes = group.get("sub_context_codes") or []
    if all(re.fullmatch(r"course_section_\d+", str(code)) for code in codes):
        return {"sections": [int(code.rsplit("_", 1)[1]) for code in codes]} if codes else None
    if len(codes) == 1 and re.fullmatch(r"group_category_\d+", str(codes[0])):
        return {"group_category_id": int(codes[0].rsplit("_", 1)[1])}
    raise OperationError("group %s has sign-up rules this cannot copy or describe: %s" % (group.get("id"), codes))


def ag_instant(naive, zone, label):
    """A wall-clock time in the instructor's zone as a UTC instant; one a daylight-saving change
    skips or repeats is refused, because the instant would be a guess."""
    early, late = naive.replace(tzinfo=zone, fold=0), naive.replace(tzinfo=zone, fold=1)
    if early.utcoffset() != late.utcoffset():
        raise OperationError("%s (%s) does not exist or happens twice on a daylight-saving change; choose "
                             "another time" % (label, naive.strftime("%Y-%m-%d %H:%M")))
    return early.astimezone(UTC)


def ag_slots(items, zone):
    """Blocks and single slots as (start, end) UTC pairs. {date, from, to, minutes}: the block is cut
    into consecutive slots and must divide exactly; without minutes it is one slot."""
    if not isinstance(items, list) or not items:
        raise OperationError("slots must be a non-empty list")
    slots = []
    for number_, item in enumerate(items, 1):
        item = exact_object(item, ("date", "from", "to"), ("minutes",))
        day = local_day(item["date"], "slot %d date" % number_)
        start, end = (datetime.datetime.combine(day, clock(item[key], "slot %d %s" % (number_, key))) for key in ("from", "to"))
        if end <= start:
            raise OperationError("slot %d: `to` must be after `from`" % number_)
        step = (end - start if "minutes" not in item
                else datetime.timedelta(minutes=whole(item["minutes"], "slot %d minutes" % number_, 1)))
        if (end - start) % step:
            raise OperationError("slot %d: %s to %s is not a whole number of %d-minute slots"
                                 % (number_, item["from"], item["to"], item["minutes"]))
        edges = [ag_instant(start + step * index, zone, "slot %d" % number_) for index in range((end - start) // step + 1)]
        slots += zip(edges, edges[1:])        # every boundary is checked, so a block over a clock change is refused
        if len(slots) > AG_MAX_SLOTS:         # refused here, before the rest of a huge definition is expanded
            raise OperationError("a group is limited to %d slots; this has more" % AG_MAX_SLOTS)
    return slots


def ag_when(slot, zone):
    start, end = slot[0].astimezone(zone), slot[1].astimezone(zone)
    return "%s %s-%s" % (DAYS[start.weekday()], start.strftime("%Y-%m-%d %H:%M"), end.strftime("%H:%M"))


def ag_valid(slots, now, zone):
    """Sorted slots, refused whole if any is empty, starts at or before now, or overlaps another."""
    slots = sorted(slots)
    if any(end <= start for start, end in slots):
        raise OperationError("a slot has no length")
    past = [ag_when(slot, zone) for slot in slots if slot[0] <= now]
    if past:
        raise OperationError("slots at or before now are refused (%d): %s" % (len(past), ", ".join(past[:10])))
    for first, second in zip(slots, slots[1:]):
        if second[0] < first[1]:
            raise OperationError("slots overlap: %s and %s" % (ag_when(first, zone), ag_when(second, zone)))
    if len(slots) > AG_MAX_SLOTS:
        raise OperationError("a group is limited to %d slots; this has %d" % (AG_MAX_SLOTS, len(slots)))
    return slots


def ag_group(group_id, course_id):
    """A group of course N alone, as Canvas shows it, and its slots with their bookings."""
    group = guard_get("appointment_groups/%s" % group_id).get("object") or {}
    if group.get("context_codes") != ["course_%s" % course_id]:
        raise OperationError("appointment group %s is not a group of course %s alone (its calendars: %s)"
                             % (group_id, course_id, group.get("context_codes")))
    if group.get("workflow_state") not in ("pending", "active"):
        raise OperationError("appointment group %s is %r" % (group_id, group.get("workflow_state")))
    if not isinstance(group.get("appointments"), list):
        raise OperationError("Canvas did not return the slots of appointment group %s" % group_id)
    slots = []
    for row in group["appointments"]:
        start, end = instant(row.get("start_at")), instant(row.get("end_at"))
        if start is None or end is None or not isinstance(row.get("id"), int) or not isinstance(row.get("child_events_count"), int):
            raise OperationError("Canvas returned a slot this cannot read: %.100s" % json.dumps(row, default=str))
        slots.append({"id": row["id"], "start": start.astimezone(UTC), "end": end.astimezone(UTC),
                      "reserved": row["child_events_count"], "limit": row.get("participants_per_appointment")})
    return group, sorted(slots, key=lambda row: (row["start"], row["id"]))


def ag_create(value, course_id, zone, now):
    """A new group: the critical fields are required, so the instructor decides them, never a default."""
    create = exact_object(value, ("title", "participants_per_appointment", "max_appointments_per_participant",
                                  "slots", "publish"),
                          ("who", "description", "location_name", "location_address",
                           "min_appointments_per_participant", "participant_visibility"))
    if not isinstance(create["publish"], bool):
        raise OperationError("publish must be true or false")
    fields = ag_fields({key: item for key, item in create.items() if key not in ("who", "slots", "publish")}, "create")
    fields.setdefault("participant_visibility", "private")
    return {"fields": fields, "who": ag_who(create.get("who"), course_id), "group": None, "warnings": [],
            "slots": ag_valid(ag_slots(create["slots"], zone), now, zone), "publish": create["publish"]}


def ag_duplicate(value, course_id, zone, now):
    """A copy of a group of this course, every slot moved by whole local days; bookings and per-slot
    limits are not carried (the latter are named in warnings)."""
    dup = exact_object(value, ("source_id", "shift_days"), ("title", "who", "publish"))
    days, publish = whole(dup["shift_days"], "shift_days", -10 ** 5), dup.get("publish", False)
    if not isinstance(publish, bool):
        raise OperationError("publish must be true or false")
    group, existing = ag_group(whole(dup["source_id"], "source_id", 1), course_id)
    if not existing:
        raise OperationError("group %s has no slots, so there is nothing to duplicate" % group["id"])
    fields = {key: group[key] for key in AG_TEXT + ("participants_per_appointment", "min_appointments_per_participant",
              "max_appointments_per_participant") if group.get(key) not in (None, "")}
    fields["participant_visibility"] = group.get("participant_visibility") or "private"
    fields["title"] = dup.get("title", fields.get("title"))
    fields = ag_fields(fields, "source")
    shift = datetime.timedelta(days=days)
    slots = [tuple(ag_instant(moment.astimezone(zone).replace(tzinfo=None) + shift, zone, "a shifted slot")
                   for moment in (row["start"], row["end"])) for row in existing]
    own = ["slot %s had its own limit %s; the copy uses the group limit"
           % (ag_when((row["start"], row["end"]), zone), row["limit"] if row["limit"] is not None else "none")
           for row in existing if row["limit"] != group.get("participants_per_appointment")]
    who = ag_who(dup["who"] if "who" in dup else ag_group_who(group), course_id)
    return {"fields": fields, "who": who, "group": (group, existing), "warnings": own,
            "slots": ag_valid(slots, now, zone), "publish": publish}


def ag_edit(value, course_id, zone, now):
    """Changes to one group: settings, slots to add, slots to remove, publishing. Slots are never moved."""
    edit = exact_object(value, ("id",), ("set", "add_slots", "remove_slots", "cancel_reason", "publish",
                                         "who", "sub_context_codes", "context_codes"))
    changes = edit.get("set", {})
    if not isinstance(changes, dict):
        raise OperationError("set must be a JSON object")
    if {"who", "sub_context_codes", "context_codes"} & (set(edit) | set(changes)):
        raise OperationError(AG_WHO_FIXED)
    fields = ag_fields(changes, "set")
    group, existing = ag_group(whole(edit["id"], "edit id", 1), course_id)
    adds = ag_valid(ag_slots(edit["add_slots"], zone), now, zone) if "add_slots" in edit else []
    removing = edit.get("remove_slots", [])
    if not isinstance(removing, list) or len(set(removing)) != len(removing):
        raise OperationError("remove_slots must be a list of distinct slot IDs")
    known = {row["id"]: row for row in existing}
    unknown = [item for item in removing if item not in known]
    if unknown:
        raise OperationError("slot(s) %s are not slots of group %s" % (", ".join(map(str, unknown)), group["id"]))
    booked = sum(known[item]["reserved"] for item in removing)
    reason = text(edit["cancel_reason"], "cancel_reason") if "cancel_reason" in edit else None
    if (booked or removing and group["workflow_state"] == "active") and not reason:
        raise OperationError("removing slots from a published group needs cancel_reason (%d booking(s)): Canvas tells "
                             "the booked students with that reason, and a booking can land after this was read" % booked)
    publish = edit.get("publish")
    if publish is not None and not isinstance(publish, bool):
        raise OperationError("publish must be true or false")
    if publish is False and group["workflow_state"] == "active":
        raise OperationError("group %s is published, and Canvas cannot unpublish a group" % group["id"])
    warnings = []
    if publish and group["workflow_state"] == "active":
        warnings.append("group %s is already published; no publish write is sent" % group["id"])
    top = fields.get("participants_per_appointment")
    for row in existing:
        if top is not None and row["reserved"] > top:
            warnings.append("slot %s has %d booked, above the new limit %d; nobody is removed, new sign-ups are refused"
                            % (ag_when((row["start"], row["end"]), zone), row["reserved"], top))
    if not (fields or adds or removing or (publish and group["workflow_state"] == "pending")):
        raise OperationError("the edit changes nothing")
    return {"fields": fields, "who": ag_who(ag_group_who(group), course_id), "group": (group, existing),
            "warnings": warnings, "slots": adds, "removing": removing, "reason": reason,
            "publish": bool(publish) and group["workflow_state"] == "pending"}


def ag_appointments(slots):
    return {str(index): [utc_text(start), utc_text(end)] for index, (start, end) in enumerate(slots)}


def ag_order(existing, removing, adds, zone):
    """(removals before the adds, removals after them). An unbooked slot a new one overlaps goes first
    (Canvas refuses overlapping slots); booked slots go last. Every step is simulated: an overlap, or a
    step that leaves the group with no slot (Canvas then deletes the group), is refused, naming it."""
    clash = lambda one, other: one[0] < other[1] and other[0] < one[1]
    span = lambda row: (row["start"], row["end"])
    by_id = {row["id"]: row for row in existing}
    first = [item for item in removing
             if by_id[item]["reserved"] == 0 and any(clash(span(by_id[item]), new) for new in adds)]
    left = [row for row in existing if row["id"] not in first]
    if existing and not left:
        raise OperationError("every old slot overlaps a new one, so they would all go first, and Canvas deletes a group "
                             "when its last slot goes. Keep one slot at every step: add a slot at another time first "
                             "(on a published group that notifies its students), then make this change, then remove "
                             "that extra slot; or create the group again")
    for new in adds:
        for row in left:
            if clash(span(row), new):
                raise OperationError("new slot %s overlaps slot %d (%s)%s" % (
                    ag_when(new, zone), row["id"], ag_when(span(row), zone),
                    ", which has bookings and is being removed: remove the booked slot in one run, then add the "
                    "new one in a second" if row["id"] in removing else ", which stays"))
    if len(left) + len(adds) > AG_MAX_SLOTS:
        raise OperationError("a group is limited to %d slots; this edit would hold %d" % (AG_MAX_SLOTS, len(left) + len(adds)))
    if removing and not adds and len(removing) == len(existing):
        raise OperationError("this would remove every slot, and Canvas deletes a group when its last slot goes; to "
                             "delete the group, use the guard's delete with a cancel_reason")
    return first, [item for item in removing if item not in first]


def ag_words(fields, unit):
    per, high, low = (fields.get(key) for key in ("participants_per_appointment", "max_appointments_per_participant",
                                                  "min_appointments_per_participant"))
    return "%s per slot; each %s books %s, at least %d" % (
        "any number of %ss" % unit if per is None else "%d %s%s" % (per, unit, "" if per == 1 else "s"), unit,
        "any number" if high is None else "at most %d" % high, low or 0)


def ag_notifications(course, active, adds, publishing, booked, reason, unit):
    lines = []
    if course.get("workflow_state") != "available":
        lines.append("nobody is notified about the group: the course is not published")
    else:
        if publishing:
            lines.append("publishing notifies every student who can sign up, and cannot be undone")
        if active and adds:
            lines.append("adding slots to a published group notifies every student who can sign up")
    if booked:
        lines.append("removing booked slots notifies their %d %s(s), with the reason: %s" % (booked, unit, reason))
    return lines or ["nobody is notified: a group that is not published, or a change of settings only, tells no student"]


def ag_plan(args):
    """Everything this depends on, read and checked; the document the instructor approves, its steps
    (the writes, in order, with their exact bodies), and what the group must read back as afterwards."""
    definition = exact_object(definition_file(args.definition), (), ("create", "duplicate", "edit"))
    if len(definition) != 1:
        raise OperationError("the definition needs exactly one of create, duplicate or edit")
    kind, value = next(iter(definition.items()))
    course = guard_get("courses/%s" % args.course_id).get("object") or {}
    if course.get("workflow_state") == "completed" or course.get("concluded") is True:
        raise OperationError("course %s is concluded; Canvas refuses a new group there, and an edit is not checked "
                             "by Canvas, so it is refused here" % args.course_id)
    zone, zone_source = instructor_zone(course.get("time_zone"))
    if not isinstance(zone, zoneinfo.ZoneInfo):
        raise OperationError("no usable time zone in your Canvas profile or the course; set your profile's time "
                             "zone first, because slot times are read in it")
    plan = {"create": ag_create, "duplicate": ag_duplicate, "edit": ag_edit}[kind](value, args.course_id, zone, utcnow())
    fields, (codes, who_words, kind_of_who), group = plan["fields"], plan["who"], plan["group"]
    existing, adds, removing = (group[1] if group else []), plan["slots"], plan.get("removing", [])
    current = group[0] if kind == "edit" else {}
    limits = dict.fromkeys(AG_LIMITS if kind == "edit" else AG_LIMITS[:2])      # an omitted minimum is not compared on a create
    limits.update({key: current.get(key) for key in limits}, **fields)
    ag_limits_agree(limits)
    state, title = current.get("workflow_state", "pending"), fields.get("title", current.get("title"))
    expected = dict(limits, workflow_state=state, context_codes=["course_%s" % args.course_id],
                    participant_type=kind_of_who, sub_context_codes=set(codes))
    if kind == "edit":
        first, last = ag_order(existing, removing, adds, zone)
        path = "appointment_groups/%s" % current["id"]
        put = dict(fields, **({"new_appointments": ag_appointments(adds)} if adds else {}))
        if put and not fields:         # the guard needs one field it can compare; the group read-back is the real proof
            put["title"] = title
        gone = lambda item: {"what": "remove slot %d" % item, "verb": "delete", "path": "calendar_events/%d" % item,
                             "body": {"cancel_reason": plan["reason"]} if plan["reason"] else {}}
        steps = [gone(item) for item in first]
        steps += [{"what": "edit group", "verb": "put", "path": path, "body": {"appointment_group": put}}] if put else []
        steps += [gone(item) for item in last]
        stored = {(row["start"], row["end"]) for row in existing if row["id"] not in removing} | set(adds)
    else:
        path = "appointment_groups/{id}"
        body = dict({key: item for key, item in fields.items() if item is not None},
                    context_codes=["course_%s" % args.course_id], new_appointments=ag_appointments(adds))
        if codes:
            body["sub_context_codes"] = codes
        steps = [{"what": "create group", "verb": "post", "path": "appointment_groups", "body": {"appointment_group": body}}]
        stored = set(adds)
    publish = [{"what": "publish group (cannot be undone)", "verb": "put", "path": path,
                "body": {"appointment_group": {"publish": "1", "title": title}}}] if plan["publish"] else []
    unit = "group" if kind_of_who == "Group" else "student"
    rows = sorted([{"id": row["id"], "when": ag_when((row["start"], row["end"]), zone), "start": utc_text(row["start"]),
                    "end": utc_text(row["end"]), "reserved": row["reserved"],
                    "change": "remove" if row["id"] in removing else "keep"} for row in existing if kind == "edit"]
                  + [{"id": None, "when": ag_when(slot, zone), "start": utc_text(slot[0]), "end": utc_text(slot[1]),
                      "reserved": 0, "change": "add" if kind == "edit" else "new"} for slot in adds],
                  key=lambda row: row["start"])
    booked = sum(row["reserved"] for row in rows if row["change"] == "remove")
    look = fields.get("participant_visibility") or (group[0].get("participant_visibility") if group else None) or "private"
    document = {"operation": "appointment-group", "phase": operation_phase(args), "course_id": args.course_id,
                "kind": kind, "calendar": {"id": course.get("id"), "name": course.get("name")}, "title": title,
                "who": who_words, "limits": ag_words(limits, unit),
                "visibility": "%s (%ss %s see who else signed up)" % (look, unit, "can" if look == "protected" else "cannot"),
                "time_zone": {"name": str(zone), "source": zone_source}, "slots": rows,
                "notifications": ag_notifications(course, state == "active", adds, plan["publish"], booked, plan.get("reason"), unit),
                "warnings": plan["warnings"], "steps": steps + publish,
                "group": {"id": group[0].get("id"), "title": group[0].get("title"), "workflow_state": group[0].get("workflow_state"),
                          "sub_context_codes": group[0].get("sub_context_codes"),
                          "slots": [{"id": row["id"], "start": utc_text(row["start"]), "end": utc_text(row["end"]),
                                     "reserved": row["reserved"], "limit": row["limit"]} for row in existing]} if group else None}
    return document, steps, publish, expected, stored, current.get("id")


def ag_check(group_id, expected, stored):
    """The proof the guard cannot give: one read of the group, compared with what it must hold. The
    guard's pass on these writes covers only the settings sent; the slots, publish and sign-up rules
    are proved here, the slots and sub_context_codes as sets."""
    group = guard_get("appointment_groups/%s" % group_id).get("object") or {}
    problems = []
    for key, want in sorted(expected.items()):
        got = set(group.get(key) or []) if isinstance(want, set) else group.get(key)
        if got != want:
            problems.append("%s reads %r, expected %r" % (key, sorted(got) if isinstance(got, set) else got,
                                                          sorted(want) if isinstance(want, set) else want))
    rows = group.get("appointments")
    have = {(instant(row.get("start_at")), instant(row.get("end_at"))) for row in rows} if isinstance(rows, list) else None
    if have != stored:
        shown = lambda slots: sorted(utc_text(slot[0]) if slot[0] else "?" for slot in slots or ())
        problems.append("the slots read back differently: missing %s, unexpected %s"
                        % (shown(stored - (have or set())), shown((have or set()) - stored)))
    if problems:
        error = OperationError("Canvas holds something other than what was sent: " + "; ".join(problems))
        error.state = group.get("workflow_state")       # what this read showed, for the exit-3 message
        raise error


def ag_uncertain(document, steps, publish, expected, sent, unproved, group_id, err):
    """The one exit-3 message: which steps were sent (the last unproved, when `unproved`), which were not,
    and what that leaves in Canvas. It claims only what this run sent and last read, never what Canvas holds."""
    done, todo = steps[:sent + unproved], steps[sent + unproved:]
    names = lambda items: ", ".join(step["what"] for step in items) or "nothing"
    seen = getattr(err, "state", None)
    if publish and publish[0] in done:
        state = "the publish %s, so the group may now be published and its students may have been notified" % (
            "could not be proved" if unproved and done[-1] is publish[0] else "was sent")
    else:
        state = "this run sent no publish; " + (
            "the last read showed workflow_state %r" % seen if seen else
            "the group was %s when the plan read it" % expected["workflow_state"] if document["kind"] == "edit" else
            "if the create went through it was created unpublished")
        if (seen or expected["workflow_state"]) == "active" and document["kind"] == "edit":
            state += ", so what was sent may be visible to its students"
    which = "group %s" % group_id if group_id else "a group, if it exists, whose id is not known here"
    title = document["group"]["title"] if document["kind"] == "edit" else document["title"]
    return GuardUncertain("%s. Sent: %s%s. Not sent or refused: %s. %s. Look for %s ('%s') on course %s, in its Calendar "
                          "(Scheduler); do not run this again"
                          % (err, names(done), " (the last could not be proved)" if unproved else "", names(todo), state,
                             which, title, document["course_id"]))


def appointment_group(args):
    document, writes, publish, expected, stored, group_id = ag_plan(args)
    digest = plan_digest(document)
    bind(args, digest)
    print(json.dumps(dict(document, plan_digest=digest), separators=(",", ":"), sort_keys=True))
    if operation_phase(args) == "dry-run":
        return None
    steps, sent = writes + publish, 0
    try:
        for step in writes:
            evidence = guard_write(step["verb"], step["path"], step["body"], "yes")
            sent += 1
            if step["verb"] == "post":
                group_id = ((evidence or {}).get("object") or {}).get("id")
                if isinstance(group_id, bool) or not isinstance(group_id, int) or group_id < 1:     # run-plan's slot rule
                    raise OperationError("Canvas created the group but its id did not come back")
        ag_check(group_id, expected, stored)           # before anything cannot be undone
        for step in publish:                           # the publish, always last
            guard_write(step["verb"], step["path"].replace("{id}", str(group_id)), step["body"], "yes")
            sent += 1
            ag_check(group_id, dict(expected, workflow_state="active"), stored)
    except GuardUncertain as err:      # the write after the `sent` proved ones was sent and not proved
        raise ag_uncertain(document, steps, publish, expected, sent, 1, group_id, err)
    except OperationError as err:
        if not sent:
            raise                  # nothing was sent: an ordinary refusal
        raise ag_uncertain(document, steps, publish, expected, sent, 0, group_id, err)
    return {"operation": "appointment-group", "phase": "yes", "group_id": group_id, "writes": sent,
            "workflow_state": "active" if publish else expected["workflow_state"], "slots": len(stored),
            "read_back": True}


# course-reschedule: holidays and a new meeting time, applied to the dates Canvas holds in one course.
RESCHEDULE_LIMIT = 200
RESCHEDULE_ASSIGNMENTS = ("courses/%s/assignments?include[]=all_dates&include[]=checkpoints"
                          "&override_assignment_dates=false&per_page=100")
KIND_DATES = {"assignment": ("due_at", "unlock_at", "lock_at"), "quiz": ("due_at", "unlock_at", "lock_at"),
              "discussion_topic": ("delayed_post_at", "lock_at"), "module": ("unlock_at",)}
SKIPS = (("in_closed_grading_period", "in a closed grading period"),
         ("has_sub_assignments", "checkpoint dates not moved"), ("restricted_by_master_course", "locked by a blueprint"))
OWN_DATES = "has section or student dates: change them in Assign To"
NEW_QUIZ_NOTE = "New Quizzes may keep their own dates inside the quiz: check them"
ANNOUNCEMENT_NOTE = "announcements and calendar events are not changed or checked"


def clock(value, label):
    match = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", value) if isinstance(value, str) else None
    if not match:
        raise OperationError("%s must be a time written HH:MM" % label)
    return datetime.time(int(match.group(1)), int(match.group(2)))


def reschedule_definition(value):
    """(class days, (new start, new end), (old start, old end) or None, holiday ranges), each checked."""
    definition = exact_object(value, ("meetings",), ("from_time", "holidays"))
    meetings = exact_object(definition["meetings"], ("days", "start", "end"))
    days = meetings["days"]
    if not isinstance(days, list) or not days or any(isinstance(d, bool) or not isinstance(d, int) or not 0 <= d <= 6
                                                     for d in days):
        raise OperationError("meetings.days must be a non-empty list of weekday numbers 0-6 (0 is Sunday)")
    new = (clock(meetings["start"], "meetings.start"), clock(meetings["end"], "meetings.end"))
    if not new[0] < new[1] or datetime.time() in new:     # Canvas bumps a due or lock time of 00:00 to 23:59:59
        raise OperationError("meetings must start before they end, and neither may be 00:00")
    old = None
    if "from_time" in definition:
        section = exact_object(definition["from_time"], ("start", "end"))
        old = (clock(section["start"], "from_time.start"), clock(section["end"], "from_time.end"))
        if not old[0] < old[1]:
            raise OperationError("from_time must start before it ends")
    holidays = definition.get("holidays", [])
    if not isinstance(holidays, list) or len(holidays) > 40:
        raise OperationError("holidays must be a list of at most 40")
    if not old and not holidays:
        raise OperationError("give from_time, holidays, or both")
    ranges = []
    for holiday in holidays:
        holiday = exact_object(holiday, ("start", "end", "name"))
        text(holiday["name"], "holiday name")
        first, last = local_day(holiday["start"], "holiday start"), local_day(holiday["end"], "holiday end")
        if last < first:
            raise OperationError("holiday %s ends before it starts" % holiday["name"])
        ranges.append((first, last))
    return sorted(set(days)), new, old, ranges


def landing(day, ranges, days):
    """None unless `day` is on a holiday; then the first class day after that holiday, skipping any
    holiday it meets (two breaks in a row)."""
    ends = [last for first, last in ranges if first <= day <= last]
    if not ends:
        return None
    after = max(ends) + datetime.timedelta(days=1)
    while after.isoweekday() % 7 not in days or any(first <= after <= last for first, last in ranges):
        after += datetime.timedelta(days=1)
    return after


def local_instant(day, at, zone):
    """The UTC instant of that local time, or None when the clocks skip it that day."""
    when = datetime.datetime.combine(day, at, zone).astimezone(datetime.timezone.utc)
    return when if when.astimezone(zone).time() == at else None


def reschedule_item(kind, item, plan, zone, now, bounds, dependent):
    """(the new instant of each date this run would write, the reasons it must not be written, the
    rule that moves it), by
    rules 0 to 5 of the design: only future dates move; a holiday moves the item's future dates by
    the same days; the old class time becomes the new on a class day; the item moves whole or not."""
    days, new_times, old_times, ranges = plan
    at = {f: instant(item.get(f)) for f in KIND_DATES[kind]}
    at = {f: v for f, v in at.items() if v}
    anchor = "unlock_at" if kind == "module" else "due_at"
    shift, new, why = None, {}, []
    if at.get(anchor) and at[anchor] > now:
        day = at[anchor].astimezone(zone).date()
        target = landing(day, ranges, days)
        shift = (target - day).days if target else None
    for field, when in at.items():
        if when <= now:
            continue                                # rule 0: a past date stays, and never blocks the item
        local = when.astimezone(zone)
        day, at_time = local.date(), local.time().replace(microsecond=0)
        minute = at_time.replace(second=0)
        if shift is not None:
            day += datetime.timedelta(days=shift)
        elif landing(day, ranges, days):
            why.append("%s is on a holiday and %s: change it by hand"
                       % (field, "its due date is not" if anchor in at else "the item has no due date to move it by"))
        if old_times and minute in old_times:
            if day.isoweekday() % 7 in days:
                at_time = new_times[old_times.index(minute)]
            elif shift is None:
                why.append("%s is at the old class time on a day that is not a new class day" % field)
        moved = local_instant(day, at_time, zone)
        if moved == when:
            continue                                # rule 5: nothing changes
        if moved is None:
            why.append("%s: that local time does not exist on %s (the clocks change)" % (field, day))
        elif moved <= now:
            why.append("%s would move into the past" % field)
        elif field in ("due_at", "lock_at") and moved.astimezone(zone).time() == datetime.time():
            why.append("%s would be at midnight, which Canvas changes to 23:59" % field)
        elif kind == "assignment" and item.get("has_submitted_submissions") is not False \
                and field in ("due_at", "lock_at") and moved < when:
            why.append("%s has submissions, not moved earlier" % field)
        else:
            new[field] = moved
    rule = "time" if shift is None else "holiday"
    if why or not new:
        return {}, why, rule
    final = dict(at, **new)
    why = ["%s is outside the term" % f for f, v in new.items() if not bounds[0] <= v <= bounds[1]]
    due, lock, unlock = final.get("due_at"), final.get("lock_at"), final.get("unlock_at") or final.get("delayed_post_at")
    why += ["%s %s" % row for row in order_problems(due, unlock, lock)]
    if not due and unlock and lock and unlock > lock:
        why.append("%s opens after it closes" % ("delayed_post_at" if "delayed_post_at" in final else "unlock_at"))
    for name, value in dependent.items():
        why += ["%s is before the new %s" % (name, f) for f in ("due_at", "lock_at")
                if f in new and instant(value) and instant(value) < new[f]]
    return ({}, why, rule) if why else (new, [], rule)


def reschedule_plan(args):
    """Everything the reschedule depends on, read now; the document that is shown, bound and sent."""
    definition = definition_file(args.definition)
    plan = reschedule_definition(definition)
    course = guard_get("courses/%s?include[]=term" % args.course_id).get("object") or {}
    zone, source = instructor_zone(course.get("time_zone"))
    if not isinstance(zone, zoneinfo.ZoneInfo):
        raise OperationError("no usable time zone in your Canvas profile or the course; set your profile's time zone first")
    bounds = term_bounds(course, zone, args.term_start, args.term_end,
                         "pass --term-start YYYY-MM-DD --term-end YYYY-MM-DD, or set the course's dates in Course Settings")
    now = utcnow()
    reads = dict(CHECK_READS)
    assignments, quizzes = all_items(RESCHEDULE_ASSIGNMENTS % args.course_id), all_items(reads["quizzes"] % args.course_id)
    topics, modules = all_items(reads["discussion_topics"] % args.course_id), all_items(reads["modules"] % args.course_id)
    if any(item.get("in_paced_course") for item in assignments + quizzes):
        raise OperationError("this course uses course pacing: change its dates in the course pace")
    quiz_answers = {q["assignment_id"]: q.get("show_correct_answers_at") for q in quizzes if q.get("assignment_id")}
    own = {t["assignment_id"] for t in topics if t.get("assignment_id") and (t.get("delayed_post_at") or t.get("lock_at"))}
    items = ([("assignment", a, "assignments", "assignment") for a in assignments]
             + [("quiz", q, "quizzes", "quiz") for q in quizzes if not q.get("assignment_id")]
             + [("discussion_topic", t, "discussion_topics", None) for t in topics if not t.get("assignment_id")]
             + [("module", m, "modules", "module") for m in modules])
    moves, flagged, steps, notes, notified = [], [], [], [ANNOUNCEMENT_NOTE], 0
    for kind, item, collection, wrapper in items:
        dependent = {name: item.get(name) for name in ("peer_reviews_assign_at", "show_correct_answers_at")}
        if kind == "assignment":
            dependent["show_correct_answers_at"] = quiz_answers.get(item.get("id"))
        new, why, rule = reschedule_item(kind, item, plan, zone, now, bounds, dependent)
        skips = [reason for key, reason in SKIPS if item.get(key)]
        if overridden(item) or item.get("only_visible_to_overrides") or item.get("ungraded_discussion_overrides"):
            skips.append(OWN_DATES)
        if item.get("id") in own:
            skips.append("topic has its own dates")
        if kind == "discussion_topic" and not isinstance(item.get("published"), bool):
            skips.append("published state not shown by Canvas")
        if kind == "discussion_topic" and item.get("locked"):
            skips.append("closed for comments: change its dates in Canvas")   # a date write reopens it
        if skips and (new or why or OWN_DATES in skips):
            new, why = {}, skips                     # rule 1: skipped and flagged, whatever else the rules found
        name = item.get("name") or item.get("title")
        identity = {"type": kind, "id": item.get("id"), "name": name}
        flagged += [dict(identity, reason=reason) for reason in why]
        if not new:
            continue
        shown = lambda when: {"local": when.astimezone(zone).isoformat(), "utc": utc_text(when)}
        moves += [dict(identity, field=f, rule=rule, **{"from": shown(instant(item[f])), "to": shown(v)})
                  for f, v in new.items()]
        body = {f: utc_text(v) for f, v in new.items()}
        body = dict(body, published=item["published"]) if wrapper is None else {wrapper: body}
        steps.append({"index": len(steps) + 1, "verb": "put", "capture": {}, "body": body,
                      "path": "courses/%s/%s/%s" % (args.course_id, collection, canvas_id(str(item.get("id")), "object ID"))})
        notified += kind == "assignment" and "due_at" in new and item.get("published") is True
        if item.get("is_quiz_lti_assignment") and NEW_QUIZ_NOTE not in notes:
            notes.append(NEW_QUIZ_NOTE)
    if len(steps) > RESCHEDULE_LIMIT:
        raise OperationError("this would change %d objects and the limit is %d; a holiday-only run can be split by "
                             "holidays, but a time change over %d objects cannot and is refused"
                             % (len(steps), RESCHEDULE_LIMIT, RESCHEDULE_LIMIT))
    if course.get("workflow_state") == "completed":
        notifications = "course concluded: nobody is notified"
    elif course.get("workflow_state") != "available":
        notifications = "course not published: nobody is notified"
    elif in_term(course, now):
        notifications = ("course published and current in Canvas: students get a due-date-changed notice for each of these "
                         "%d published assignments" % notified)
    else:
        notifications = "course published but past its Canvas dates: Canvas sends no due-date notices"
    document = {"operation": "course-reschedule", "phase": operation_phase(args), "course_id": args.course_id,
                "time_zone": {"name": str(zone), "source": source},
                "term": {"start": bounds[0].isoformat(), "end": bounds[1].isoformat()}, "meetings": definition["meetings"],
                "from_time": definition.get("from_time"), "holidays": definition.get("holidays", []),
                "moves": moves, "flagged": flagged, "notes": notes, "notifications": notifications,
                "counts": {"objects": len(steps), "dates": len(moves), "flagged": len(flagged)}, "steps": steps}
    return document, bounds


def course_reschedule(args):
    """One PUT per changed object, shown first, bound to the dry run, then checked against the term."""
    document, bounds = reschedule_plan(args)
    digest = plan_digest(document)
    bind(args, digest)
    print(json.dumps(dict(document, plan_digest=digest), separators=(",", ":"), sort_keys=True))
    if operation_phase(args) == "dry-run":
        return None
    done, _ = run_steps(document["steps"], "yes")
    try:
        check = check_course(args.course_id, bounds)
    except Exception as err:                 # the writes are proved; a check that cannot run is not a failed reschedule
        check = "check not run: %s" % err
    return {"operation": "course-reschedule", "phase": "yes", "steps_written": len(done),
            "steps_total": len(document["steps"]), "course_check": check}


# The named tasks: one reviewed definition becomes a literal list of requests, digested whole, so
# the --yes run sends exactly what the dry run showed and API Only reads each write back.
INSTRUCTIONS_MAX_CHARS = 1500      # what a person is shown before approving must be all of it
CANVAS_ISO = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})")


def definition_ids(definition, *names):
    """The canonical form of each named id in a definition, in the order given. A missing or blank
    id is named first; then each must be ASCII digits, >= 1, no leading zeros, so "5/sections/2"
    or "../../7" can never change the path a write goes to."""
    missing = [name for name in names if definition.get(name) is None or str(definition[name]).strip() == ""]
    if missing:
        raise OperationError("missing: " + ", ".join(missing))
    return [definition_id(definition[name], name) for name in names]


def definition_id(value, name):
    """One id inside a definition. isascii() first: str.isdigit() is true for "\u00b2" and "\u0663",
    which int() then rejects or reads as another number. A JSON number works (5 is "5")."""
    return str(int(canvas_id(str(value).strip(), name)))


BLANK_RENDERING = "\u034f\u115f\u1160\u3164\uffa0\u2800"      # category Lo/Mn, yet they draw nothing


def refuse_invisible(value, label):
    """Control, format, private-use and surrogate characters (bidi overrides, zero-widths) and the
    few that render blank are refused, not stripped: an approval would show text without them, and
    the students would get text with them. Variation selectors stay: emoji. A character this
    Python's Unicode tables do not know (Cn) is refused too, since it could be a newer invisible
    one; that includes some newer emoji, and the message says so."""
    for char in value:
        if unicodedata.category(char) == "Cn":
            raise OperationError("%s contains a character this program's Unicode tables do not know (U+%04X), "
                                 "possibly a newer emoji; send the text without it" % (label, ord(char)))
        if (unicodedata.category(char) in ("Cc", "Cf", "Co", "Cs") or char in BLANK_RENDERING) and char not in "\n\t":
            raise OperationError("%s contains an invisible control or formatting character (U+%04X); "
                                 "send plain text without it" % (label, ord(char)))


def iso_instant(raw):
    """An ISO 8601 string as a datetime. Python 3.9's fromisoformat reads only 3- or 6-digit
    fractions, so a shorter one is padded and a longer one truncated; ValueError if it is not a time."""
    fraction = re.search(r"\.([0-9]+)", raw)
    padded = raw.replace(fraction.group(0), "." + fraction.group(1)[:6].ljust(6, "0")) if fraction else raw
    return datetime.datetime.fromisoformat(padded.replace("Z", "+00:00"))


def canvas_iso(value, label):
    """A Canvas date: ISO 8601 with Z or an offset, a real time, a year from 2000 to 2100. Without
    an offset the string names no instant (Canvas would pick the zone), and the read-back could not
    prove it. Returned trimmed, sent exactly as given."""
    if value is None or (isinstance(value, str) and not value.strip()):
        raise OperationError("missing: %s" % label)
    shape = ("%s must be YYYY-MM-DDTHH:MM:SS with Z or an offset like -04:00, e.g. "
             "2026-10-30T23:59:00-04:00; got %r" % (label, value))
    if not isinstance(value, str) or not CANVAS_ISO.fullmatch(value.strip()):
        raise OperationError(shape)
    raw = value.strip()
    try:
        moment = iso_instant(raw)
    except ValueError:
        raise OperationError(shape)
    if int(raw[11:13]) > 23:    # newer Pythons read T24:00 as the next midnight, a day the person never wrote
        raise OperationError(shape)
    if not 2000 <= moment.year <= 2100:
        raise OperationError("%s year %d is out of range" % (label, moment.year))
    return raw


def due_has_passed(value):
    """True only if the value parses and is strictly before now. Blank or unparseable is False:
    this gate refuses a publish, and a gate must not refuse on a value it failed to understand.
    Instants are compared, never strings (a string compare put WRITE STATUS UNCERTAIN on a correct
    date change); a date with no zone is read as UTC, as Canvas's are."""
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        moment = iso_instant(value.strip())
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=datetime.timezone.utc)
        return moment < utcnow()
    except (ValueError, OverflowError):
        return False


def due_text(value):
    """A due date for a refusal, with its year (a 2020 deadline must not read like this week); the
    raw string when it cannot be shown."""
    try:
        return iso_instant(value.strip()).astimezone().strftime(
            "%a %-d %b %Y, %-I:%M %p")
    except (ValueError, OverflowError, OSError):
        return value


def instruction_paragraphs(text, label="instructions", task="edit-assignment-instructions"):
    """Plain text only, so what a person approves is what Canvas stores: a blank line starts a
    paragraph and a single newline is a line break. Invisible characters are refused, and so is
    text too long for the approver to read in full."""
    if not isinstance(text, str) or not text.strip():
        raise OperationError("%s must be non-empty plain text" % label)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ").strip()
    refuse_invisible(normalized, label)
    paragraphs = []
    for block in re.split(r"\n[ ]*\n", normalized):
        lines = [" ".join(line.split()) for line in block.split("\n")]
        lines = [line for line in lines if line]
        if lines:
            paragraphs.append(lines)
    length = len("\n\n".join("\n".join(lines) for lines in paragraphs))      # the text as the person reads it
    if length > INSTRUCTIONS_MAX_CHARS:
        raise OperationError("%s is too long for the approval card: %d characters where the limit is %d, and "
                             "the person must be able to read all of it before approving. Shorten it, or "
                             "split it into a shorter text now and a second %s call later."
                             % (label, length, INSTRUCTIONS_MAX_CHARS, task))
    return paragraphs


def instructions_html(paragraphs):
    """Only & < > are escaped, which is what Canvas's own HTML writes back, so the read-back
    compares like with like."""
    return "".join("<p>%s</p>" % "<br>".join(html.escape(line, quote=False) for line in lines)
                   for lines in paragraphs)


def task_plan(args, operation, requests, bound=None, context=None):
    """The literal plan: the ordered requests (and only what `bound` names) are digested, so the
    --yes run sends exactly what was approved; `context` is what a person needs to judge it and
    is shown, never bound. Prints the plan; on --yes sends each request through API Only."""
    phase = operation_phase(args)
    digested = {"operation": operation, "requests": requests}
    document = {"operation": operation, "phase": phase, "requests": requests}
    if bound is not None:
        digested["bound"] = document["bound"] = bound
    if context is not None:
        document["context"] = context
    document["plan_digest"] = plan_digest(digested)
    bind(args, document["plan_digest"])
    print(json.dumps(document, separators=(",", ":"), sort_keys=True))
    evidence = []
    for number, request in enumerate(requests):
        try:
            response = guard_write(request["method"], request["path"], request["body"], phase)
        except OperationError as err:
            # a dry run, or nothing sent yet, is a refusal; an unproved write was sent, as was any before it
            sent = number + isinstance(err, GuardUncertain)
            if phase == "dry-run" or not sent:
                raise
            raise GuardUncertain("WRITE STATUS UNCERTAIN: %d of %d requests were sent; inspect Canvas and "
                                 "the audit log rather than running this again: %s" % (sent, len(requests), err))
        if phase != "dry-run":
            evidence.append({"method": request["method"], "path": request["path"],
                             "verification": response.get("verification")})
    if phase != "dry-run":
        return {"operation": operation, "requests_sent": len(requests), "evidence": evidence}


def set_published(args):
    """`published` must be a real boolean: a toggle that infers its direction from a missing or
    stringy value eventually publishes something nobody asked for, and students see it at once.
    Publishing something already past due is refused, on both passes, so a plan approved before
    midnight refuses after it. Unpublishing reads nothing."""
    definition = exact_object(definition_file(args.definition), (), ("assignment_id", "published"))
    assignment_id, = definition_ids(definition, "assignment_id")
    published = definition.get("published")
    if not isinstance(published, bool):
        raise OperationError("published must be true or false")
    path = "courses/%s/assignments/%s" % (args.course_id, assignment_id)
    context = {"note": "Canvas refuses to unpublish an assignment with submissions (an HTTP 400 from API Only, exit 2)"}
    if published:
        try:
            current = guard_get(path)["object"]
        except (OperationError, KeyError):     # no answer, or one with no object: nothing was read
            raise OperationError("could not read the assignment, so its due date is not proved current - try again")
        # published is a boolean on every real assignment; anything else is not the object this gate
        # checks, and its null due_at must not read as "no due date, go ahead". isinstance, not
        # `in (True, False)`: 1 == True would wave an integer through.
        if not isinstance(current, dict) or not isinstance(current.get("published"), bool):
            raise OperationError("the response for this assignment was not an assignment (no published "
                                 "state), so its due date is not proved current")
        # A quiz is published as a quiz: Canvas syncs a classic quiz from its assignment, and a New Quiz
        # is its assignment, while the guard's empty-quiz check runs only on the quizzes/ path. Fields:
        # submission_types (assignments.md) and is_quiz_lti_assignment (course-content.md, fundamentals.md).
        types = current.get("submission_types")
        if not isinstance(types, list) or not all(isinstance(t, str) for t in types):
            raise OperationError("the assignment's submission types could not be read, so it is not proved "
                                 "not to be a quiz")
        if "online_quiz" in types:
            raise OperationError("won't publish: this assignment is a quiz; publish the quiz itself, where "
                                 "the guard checks it has questions")
        if current.get("is_quiz_lti_assignment"):
            raise OperationError("won't publish: this assignment is a New Quiz; publish it in Canvas")
        if due_has_passed(current.get("due_at")):
            raise OperationError("won't publish: the due date (%s) has already passed - change the date first"
                                 % due_text(current["due_at"]))
        context.update(name=current.get("name"), due_at=current.get("due_at"), published=current["published"])
    return task_plan(args, "set-published", [{"method": "put", "path": path,
                                              "body": {"assignment": {"published": published}}}], context=context)



SUBMISSION_TYPES = ("online_upload", "online_text_entry", "online_url", "media_recording", "on_paper", "none")
OFFLINE_SUBMISSION_TYPES = ("on_paper", "none")     # Canvas: only online types may be combined
POINTS_MAX = 999999999
NAME_MAX_CHARS = 255
MAX_EXTENSIONS = 10


def one_line(value, label):
    """A title or name: present, whitespace collapsed to one line, no invisible characters, at most
    255 characters."""
    if not isinstance(value, str) or not value.strip():
        raise OperationError("missing: %s" % label)
    value = " ".join(value.split())
    refuse_invisible(value, label)
    if len(value) > NAME_MAX_CHARS:
        raise OperationError("%s is longer than %d characters" % (label, NAME_MAX_CHARS))
    return value


def post_announcement(args):
    """Deliberately narrow: no delayed_post_at, so an announcement posts now or not at all. Plain
    text, like instructions: HTML a model writes would be sent to every student, and the approver
    could not be shown it as the students will read it."""
    definition = exact_object(definition_file(args.definition), (), ("title", "message"))
    if any(not isinstance(definition.get(key), str) or not definition[key].strip() for key in ("title", "message")):
        raise OperationError("missing: title, message")
    title = one_line(definition["title"], "title")
    message = instructions_html(instruction_paragraphs(definition["message"], "message", "post-announcement"))
    return task_plan(args, "post-announcement", [{"method": "post", "path": "courses/%s/discussion_topics" % args.course_id,
                                                  "body": {"title": title, "message": message, "is_announcement": True}}],
                     context={"effect": "posts immediately, and everyone in the course can see it"})


def require_points(value):
    """0 to 999,999,999 points with at most two decimals, sent as a JSON number. Plain ASCII digits
    only when given as text: float() accepts "1e3", "1_000" and Arabic-Indic digits, and the person
    would then approve a number nobody typed. Two decimals is what Canvas keeps."""
    if isinstance(value, bool) or value is None:
        raise OperationError("points must be a number")
    if isinstance(value, (int, float)):
        try:
            points = float(value)
        except OverflowError:
            raise OperationError("points must be between 0 and %d, got %s" % (POINTS_MAX, value))
        if points != points or points in (float("inf"), float("-inf")):
            raise OperationError("points must be a finite number, got %r" % value)
        if round(points, 2) != points:
            raise OperationError("points may have at most two decimals, got %r" % value)
    elif isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?", value.strip()):
        points = float(value.strip())
    else:
        raise OperationError("points must be a plain number like 20 or 12.5, got %r" % (value,))
    if not 0 <= points <= POINTS_MAX:
        raise OperationError("points must be between 0 and %d, got %s" % (POINTS_MAX, value))
    return int(points) if points == int(points) else points


def require_submission(definition):
    """submission_types (default a file upload) and allowed_extensions, as Canvas will store them."""
    types = definition.get("submission_types")
    if types is None:
        types = ["online_upload"]
    if not isinstance(types, list) or not types or not all(isinstance(kind, str) for kind in types):
        raise OperationError("submission_types must be a non-empty list")
    types = [kind.strip() for kind in types]
    unknown = [kind for kind in types if kind not in SUBMISSION_TYPES]
    if unknown:
        raise OperationError("submission_types may only be %s; got %s"
                             % (", ".join(SUBMISSION_TYPES), ", ".join(map(repr, unknown))))
    if len(set(types)) != len(types):
        raise OperationError("submission_types lists a type twice")
    if len(types) > 1 and any(kind in OFFLINE_SUBMISSION_TYPES for kind in types):
        raise OperationError("on_paper and none cannot be combined with other submission types")
    extensions = definition.get("allowed_extensions")
    if extensions is None:
        return types, []
    if not isinstance(extensions, list) or not extensions:
        raise OperationError('allowed_extensions must be a non-empty list, e.g. ["pdf"]')
    if len(extensions) > MAX_EXTENSIONS:
        raise OperationError("at most %d allowed extensions" % MAX_EXTENSIONS)
    if "online_upload" not in types:
        raise OperationError("allowed_extensions only applies to online_upload submissions")
    clean = []
    for extension in extensions:
        if not isinstance(extension, str):
            raise OperationError('each allowed extension must be text, e.g. "pdf"; got %r' % (extension,))
        token = extension.strip().lower()
        token = token[1:] if token.startswith(".") else token
        if not re.fullmatch(r"[a-z0-9]{1,10}", token):
            raise OperationError("each allowed extension must be letters or digits only, e.g. pdf; got %r" % extension)
        if token not in clean:
            clean.append(token)
    return types, clean


def name_key(value):
    """What a student would read as the same name: compatibility-normalised, invisible characters
    dropped, whitespace collapsed, case folded (a zero-width character, "POSTER  CRITIQUE", fullwidth
    letters). Look-alike letters from other scripts are not caught; this guards re-sends, not
    deliberate confusion."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = "".join(" " if unicodedata.category(char) == "Cc" else char for char in text
                   if unicodedata.category(char) != "Cf")
    return " ".join(text.split()).casefold()


def refuse_duplicate_name(course_id, name):
    """A create that comes back uncertain, or a request re-sent after one that worked, must not make
    a second assignment. Runs on both passes; a list that cannot be read refuses."""
    try:
        items = all_items("courses/%s/assignments?per_page=100" % course_id)
    except OperationError as err:
        raise OperationError("could not list this course's assignments, so a duplicate is not ruled out (%s). "
                             "Nothing was written - try again." % err)
    wanted = name_key(name)
    for item in items:
        if isinstance(item, dict) and name_key(item.get("name")) == wanted:
            raise OperationError("ALREADY IN PLACE: this course already has an assignment named %r (id %s). Nothing "
                                 "was written. If you created it earlier, it is done: do not call this tool again "
                                 "for it. To make a separate assignment, give it a different name."
                                 % (name, item.get("id")))


def make_assignment(args):
    """Always unpublished: publishing is a separate write (set-published), and a create is where a
    wrong date or wrong instructions are cheapest to catch, before any student sees it. There is no
    `published` key. Every check runs on both passes, so an assignment of the same name appearing
    between the dry run and the --yes refuses instead of making a second one."""
    definition = exact_object(definition_file(args.definition), (),
                              ("name", "points", "due_at", "instructions", "submission_types",
                               "allowed_extensions", "assignment_group_id"))
    name = one_line(definition.get("name"), "name")
    points = require_points(definition.get("points"))
    due_at = canvas_iso(definition.get("due_at"), "due_at")
    types, extensions = require_submission(definition)
    instructions = definition.get("instructions")
    description = None
    if instructions is not None and str(instructions).strip():
        description = instructions_html(instruction_paragraphs(instructions))
    group_id = definition.get("assignment_group_id")
    group_id = definition_id(group_id, "assignment_group_id") if group_id is not None and str(group_id).strip() else None
    group = None
    if group_id:
        # Canvas silently ignores a group from another course and files the assignment in the default
        # group, which the read-back would then report as uncertain AFTER the assignment exists.
        try:
            group = guard_get("courses/%s/assignment_groups/%s" % (args.course_id, group_id))["object"]
        except (OperationError, KeyError):
            group = None
        if not isinstance(group, dict) or group.get("id") is None:
            raise OperationError("assignment group %s could not be read in course %s, so the assignment would not "
                                 "land where asked. Nothing was written." % (group_id, args.course_id))
    refuse_duplicate_name(args.course_id, name)
    body = {"name": name, "points_possible": points, "due_at": due_at, "submission_types": types, "published": False}
    if extensions:
        body["allowed_extensions"] = extensions
    if group_id:
        body["assignment_group_id"] = int(group_id)
    if description is not None:
        body["description"] = description
    context = {"effect": "created unpublished: students cannot see it; publishing is a separate change",
               "group": (group.get("name") or "group %s" % group_id) if group_id else "the course's default group",
               "due_date_passed": due_has_passed(due_at)}
    return task_plan(args, "create-assignment", [{"method": "post", "path": "courses/%s/assignments" % args.course_id,
                                                  "body": {"assignment": body}}], context=context)


def edit_assignment_instructions(args):
    """Replace an assignment's whole instructions with plain text. The current text and published
    state are read on both passes and bound into the plan, so the --yes run refuses if either moved:
    the person never approves "replace THIS" and gets "replace something else". Text Canvas already
    holds is refused as ALREADY IN PLACE, by the guard's own rule for "same" (trimmed, case-insensitive)."""
    definition = exact_object(definition_file(args.definition), (), ("assignment_id", "instructions"))
    assignment_id, = definition_ids(definition, "assignment_id")
    description = instructions_html(instruction_paragraphs(definition.get("instructions")))
    path = "courses/%s/assignments/%s" % (args.course_id, assignment_id)
    try:
        current = guard_get(path)["object"]
    except (OperationError, KeyError):
        current = None
    if not isinstance(current, dict) or current.get("name") is None:
        raise OperationError("could not read assignment %s in course %s, so its current instructions cannot be "
                             "shown. Nothing was written." % (assignment_id, args.course_id))
    old = current.get("description") or ""
    if str(old).strip().lower() == description.strip().lower():
        raise OperationError("ALREADY IN PLACE: assignment %r already has exactly these instructions. Nothing was "
                             "written%s. If you made this change earlier, it is done: do not call this tool again "
                             "for it." % (current["name"], "" if args.dry_run
                                          else " (they were already in place when the approval was run)"))
    return task_plan(args, "edit-assignment-instructions",
                     [{"method": "put", "path": path, "body": {"assignment": {"description": description}}}],
                     bound={"current": {"description": old, "published": current.get("published")}},
                     context={"name": current["name"], "published": current.get("published"), "description": old})


# Calendar events. A time given without an offset is the instructor's wall clock in the zone of the
# calendar the event is on (their Canvas profile, then the course), never a fixed zone; when no zone
# is known only an explicit offset is accepted. A kept boundary is resent in that same zone.
EVENT_TITLE_MAX_CHARS = 120
EVENT_FIELDS = ("title", "start_at", "end_at", "location", "description")
SLOT_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2})?(?:Z|[+-][0-9]{2}:[0-9]{2})?")
OWN_CALENDAR = re.compile(r"(?:course|user)_[0-9]+")


def read_object(path, what):
    """One Canvas object, or a plain refusal; an unreadable state is never treated as an empty one."""
    try:
        answer = guard_get(path).get("object")
    except OperationError as err:
        raise OperationError("could not read %s (%s). Nothing was written." % (what, err))
    if not isinstance(answer, dict) or answer.get("id") is None:
        raise OperationError("could not read %s: the answer was not a Canvas object. Nothing was written." % what)
    return answer


def own_calendar():
    """This account's personal calendar code, user_N, from users/self."""
    return "user_%s" % definition_id(read_object("users/self", "your Canvas profile")["id"], "your Canvas user id")


def calendar_zone(code):
    """(zone, source) for the calendar `code`: a course's own zone is the fallback to the profile's."""
    if code.startswith("course_"):
        return instructor_zone(read_object("courses/" + code[len("course_"):], "the course").get("time_zone"))
    return instructor_zone(None)


def event_title(definition, required):
    raw = definition.get("title")
    if raw is None and not required:
        return None
    title = raw.strip() if isinstance(raw, str) else ""
    if not title:
        raise OperationError("missing: title")
    refuse_invisible(title, "title")
    if "\n" in title or "\t" in title:
        raise OperationError("title must be one line")
    if len(title) > EVENT_TITLE_MAX_CHARS:
        raise OperationError("title is longer than %d characters" % EVENT_TITLE_MAX_CHARS)
    return title


def event_location(definition):
    raw = definition.get("location")
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise OperationError("location must be text")      # a number or false must never read as "" and clear it
    place = raw.strip()
    refuse_invisible(place, "location")
    if "\n" in place or "\t" in place or len(place) > EVENT_TITLE_MAX_CHARS:
        raise OperationError("location must be one line of at most %d characters" % EVENT_TITLE_MAX_CHARS)
    return place          # "" clears it


def event_description(definition):
    """The description as HTML, from plain text, or None when absent. It cannot be cleared."""
    raw = definition.get("description")
    if raw is None:
        return None
    return instructions_html(instruction_paragraphs(raw, "description", "edit-calendar-event"))


def slot_time(raw, label, zone):
    """An aware datetime for one boundary: an offset or Z is kept; a wall-clock time is read in `zone`,
    and one a daylight-saving change skips or repeats is refused (ag_instant), because it names no
    single instant."""
    text = raw.strip() if isinstance(raw, str) else ""
    shape = ("%s must be a local time like 2026-10-30T11:15 (or carry Z or an offset like -04:00); got %r"
             % (label, raw))
    if not SLOT_TIME.fullmatch(text) or int(text[11:13]) > 23:
        raise OperationError(shape)
    try:
        moment = iso_instant(text)
    except ValueError:
        raise OperationError(shape)
    if not 2000 <= moment.year <= 2100:
        raise OperationError("%s year %d is out of range" % (label, moment.year))
    if moment.tzinfo is None:
        if not isinstance(zone, zoneinfo.ZoneInfo):
            raise OperationError("%s has no offset: give the time with an offset, e.g. 2026-10-30T11:00-04:00; "
                                 "no time zone was found for this calendar" % label)
        moment = ag_instant(moment, zone, label).astimezone(zone)
    return moment


def canvas_instant(value, zone=UTC):
    """A Canvas timestamp as an aware datetime in `zone`, or None. Without a zone it means UTC. A
    time too near year 1 or 9999 to be moved into the zone is unreadable, the same as no time."""
    try:
        moment = iso_instant(str(value or "").strip())
        return moment.astimezone(zone) if moment.tzinfo else moment.replace(tzinfo=UTC).astimezone(zone)
    except (ValueError, OverflowError):
        return None


def refuse_past(moment, label, zone):
    if moment <= utcnow():
        raise OperationError("%s (%s) is in the past. Nothing was written - check the date."
                             % (label, moment.astimezone(zone).strftime("%a %b %-d %Y, %-I:%M %p")))


def refuse_foreign_event(event):
    """Only an ordinary course or personal event is changed here; the rest have their own owners."""
    if str(event.get("id") or "").startswith("assignment_") or event.get("type") == "assignment" or event.get("assignment"):
        raise OperationError("this is an assignment's due date, not a calendar event; change it through the "
                             "assignment. Nothing was written.")
    if event.get("appointment_group_id") or event.get("appointment_group_url") or event.get("reserve_url"):
        raise OperationError("this is a Scheduler sign-up slot or booking; it belongs to its sign-up group and is "
                             "not changed here. Nothing was written.")
    if event.get("parent_event_id") or event.get("child_events_count"):
        # Canvas's own shape for an event with different dates per section: a parent with one child per
        # section. Changing one side alone would leave the two disagreeing.
        raise OperationError("this event has different dates for different sections; change it in Canvas's "
                             "calendar, where every section's date is shown. Nothing was written.")
    if event.get("series_uuid"):
        raise OperationError("this is a repeating event; change it in Canvas's calendar, where you choose this "
                             "one or the whole series. Nothing was written.")
    code = str(event.get("context_code") or "")
    if not OWN_CALENDAR.fullmatch(code):
        raise OperationError("only course and personal calendar events are changed here; this one is on %r. "
                             "Nothing was written." % code)
    if event.get("workflow_state") == "deleted":
        raise OperationError("this event is already deleted. Nothing was written.")


def read_event(event_id):
    event = read_object("calendar_events/%s" % event_id, "the calendar event")
    refuse_foreign_event(event)
    code = str(event.get("context_code"))
    if code.startswith("user_") and code != own_calendar():
        raise OperationError("this event is on another person's calendar; only your own and your courses' "
                             "calendars are changed here. Nothing was written.")
    return event


def event_now(event):
    """The event as it stands, for the person judging the plan."""
    return {key: event.get(key) for key in ("title", "start_at", "end_at", "all_day", "context_code")}


def event_seen(event, *more):
    """What the person approved a change to: the event as read, which the --yes run must find again."""
    return {key: event.get(key) for key in ("title", "start_at", "end_at", "all_day", "context_code",
                                            "workflow_state", "location_name") + more}


def create_calendar_event(args):
    definition = exact_object(definition_file(args.definition), (),
                              ("title", "start_at", "end_at", "course_id", "personal", "location", "description"))
    personal = definition.get("personal")
    if personal is not None and not isinstance(personal, bool):
        raise OperationError("personal must be true or false")
    if bool(personal) == bool(str(definition.get("course_id") or "").strip()):
        raise OperationError("give exactly one of course_id (a course calendar) or personal: true "
                             "(your own calendar)")
    code = own_calendar() if personal else "course_%s" % definition_ids(definition, "course_id")[0]
    zone, source = calendar_zone(code)       # for a course this read also proves the course exists
    title = event_title(definition, True)
    start = slot_time(definition.get("start_at"), "start_at", zone)
    end = slot_time(definition.get("end_at"), "end_at", zone)
    if end <= start:
        raise OperationError("end_at must be after start_at")
    refuse_past(start, "start_at", zone)
    place = event_location(definition)
    description = event_description(definition)
    event = {"context_code": code, "title": title,
             "start_at": start.isoformat(timespec="seconds"), "end_at": end.isoformat(timespec="seconds")}
    if place:
        event["location_name"] = place
    if description:
        event["description"] = description
    effect = ("Only you see it." if personal else
              "Everyone in the course sees it on their calendar, and in a published course Canvas notifies them "
              "it was added (by each person's notification settings).")
    return task_plan(args, "create-calendar-event",
                     [{"method": "post", "path": "calendar_events", "body": {"calendar_event": event}}],
                     context={"calendar": code, "time_zone": {"name": str(zone), "source": source}, "effect": effect})


def edit_calendar_event(args):
    definition = exact_object(definition_file(args.definition), (), ("event_id",) + EVENT_FIELDS)
    event_id, = definition_ids(definition, "event_id")
    if not any(definition.get(field) is not None for field in EVENT_FIELDS):
        raise OperationError("nothing to change: give at least one of %s" % ", ".join(EVENT_FIELDS))
    event = read_event(event_id)
    code = str(event.get("context_code"))
    zone, source = calendar_zone(code)
    # a kept boundary is resent in the calendar's zone, the same form as the one given
    old_start, old_end = (canvas_instant(event.get(key), zone) for key in ("start_at", "end_at"))
    change = {}
    title = event_title(definition, False)
    if title is not None:
        change["title"] = title
    start = slot_time(definition["start_at"], "start_at", zone) if definition.get("start_at") is not None else old_start
    end = slot_time(definition["end_at"], "end_at", zone) if definition.get("end_at") is not None else old_end
    moved = definition.get("start_at") is not None or definition.get("end_at") is not None
    if moved:
        if start is None or end is None:
            raise OperationError("this event has no start or end time to keep; give both start_at and end_at")
        if end <= start:
            raise OperationError("end_at must be after start_at")
        # only the boundary the person gave is judged: an end-only edit of an event already under way is fine
        if definition.get("start_at") is not None:
            refuse_past(start, "start_at", zone)
        else:
            refuse_past(end, "end_at", zone)
        change["start_at"], change["end_at"] = (m.isoformat(timespec="seconds") for m in (start, end))
        # Canvas sends its "time changed" notice only when the time really changes, so only then is it promised
        moved = start != old_start or end != old_end
    place = event_location(definition)
    if place is not None:
        change["location_name"] = place
    description = event_description(definition)
    if description is not None:
        change["description"] = description
    effect = "Only what is listed changes."
    if moved and code.startswith("course_"):
        effect += " In a published course Canvas notifies its people that the time changed."
    return task_plan(args, "edit-calendar-event",
                     [{"method": "put", "path": "calendar_events/%s" % event_id, "body": {"calendar_event": change}}],
                     bound={"event": event_seen(event, *(("description",) if description is not None else ()))},
                     context={"event": event_now(event), "time_zone": {"name": str(zone), "source": source},
                              "effect": effect})


def delete_calendar_event(args):
    """Canvas sends a delete notice only for Scheduler events (calendar_event.rb set_broadcast_policy),
    and those are refused by read_event, so no one is notified: the plan says so, and that the person
    must tell people themselves."""
    definition = exact_object(definition_file(args.definition), (), ("event_id",))
    event_id, = definition_ids(definition, "event_id")
    event = read_event(event_id)
    return task_plan(args, "delete-calendar-event",
                     [{"method": "delete", "path": "calendar_events/%s" % event_id, "body": None}],
                     bound={"event": event_seen(event)},
                     context={"event": event_now(event),
                              "effect": "It disappears from everyone's calendar and Canvas does NOT notify anyone; "
                                        "tell people yourself if they were planning on it. This cannot be undone here."})


OPERATIONS = {"run-plan": run_plan, "create-rubric": create_rubric, "grade-with-rubric": grade_with_rubric, "grade-batch": grade_batch,
              "prepare-submission-review": prepare_submission_review,
              "download-assignment-submissions": download_assignment_submissions,
              "student-attention": student_attention, "class-outlook": class_outlook,
              "course-check": course_check, "course-copy": course_copy, "course-reschedule": course_reschedule,
              "regrade-quiz-question": regrade_quiz_question, "appointment-group": appointment_group,
              "set-published": set_published,
              "post-announcement": post_announcement, "create-assignment": make_assignment,
              "edit-assignment-instructions": edit_assignment_instructions,
              "create-calendar-event": create_calendar_event, "edit-calendar-event": edit_calendar_event,
              "delete-calendar-event": delete_calendar_event}


def parser():
    result = argparse.ArgumentParser(description="Specialized Canvas instructor operations via API Only")
    result.add_argument("--version", action="version", version=USER_AGENT)
    subs = result.add_subparsers(dest="operation", required=True)
    attention = subs.add_parser("student-attention")
    attention.add_argument("--course-id", type=id_type("course ID"), required=True)
    attention.add_argument("--limit", type=int, default=20)
    review = subs.add_parser("prepare-submission-review")
    review.add_argument("--course-id", type=id_type("course ID"), required=True)
    review.add_argument("--assignment-id", type=id_type("assignment ID"), required=True)
    review.add_argument("--student-id", type=id_type("student ID"), required=True)
    download = subs.add_parser("download-assignment-submissions")
    download.add_argument("--course-id", type=id_type("course ID"), required=True)
    download.add_argument("--assignment-id", type=id_type("assignment ID"), required=True)
    plan_options = argparse.ArgumentParser(add_help=False)
    plan_options.add_argument("--definition", required=True, help="path to a reviewed JSON operation definition")
    plan_options.add_argument("--expect-plan", metavar="DIGEST",
                              help="the plan_digest the dry run printed; --yes needs it, and is refused if "
                                   "the plan, read again now, is no longer exactly that")
    phase = plan_options.add_mutually_exclusive_group(required=True)
    phase.add_argument("--dry-run", action="store_true", help="read and show the exact write; send nothing")
    phase.add_argument("--yes", action="store_true", help="perform the previously reviewed write")
    course = argparse.ArgumentParser(add_help=False)
    course.add_argument("--course-id", type=id_type("course ID"), required=True)
    write = argparse.ArgumentParser(add_help=False, parents=[course, plan_options])
    create = subs.add_parser("create-rubric", parents=[write])
    create.add_argument("--assignment-id", type=id_type("assignment ID"),
                        help="also attach the new rubric to this assignment for grading, in the same write")
    grade = subs.add_parser("grade-with-rubric", parents=[write])
    grade.add_argument("--assignment-id", type=id_type("assignment ID"), required=True)
    grade.add_argument("--keep-post-policy", action="store_true",
                       help="leave an automatic-posting assignment automatic: every grade, criterion "
                            "and comment is visible to its student the moment it is written")
    grade.add_argument("--replace-existing", action="store_true",
                       help="also replace a score a person entered, or an existing rubric "
                            "assessment, which the dry run shows; an excused student is never replaced")
    batch = subs.add_parser("grade-batch", parents=[write])
    batch.add_argument("--assignment-id", type=id_type("assignment ID"), required=True)
    batch.add_argument("--max-rows", type=int, default=100, help="refuse a definition with more rows (1-100)")
    outlook = subs.add_parser("class-outlook")
    outlook.add_argument("--period", choices=("today", "week"), required=True)
    which = outlook.add_mutually_exclusive_group(required=True)
    which.add_argument("--course-id", action="append", type=id_type("course ID"))
    which.add_argument("--all-current", action="store_true")
    check = subs.add_parser("course-check")
    check.add_argument("--course-id", type=id_type("course ID"), required=True)
    check.add_argument("--term-start", metavar="YYYY-MM-DD", help="default: the course's term dates")
    check.add_argument("--term-end", metavar="YYYY-MM-DD")
    subs.add_parser("course-copy", parents=[write])
    reschedule = subs.add_parser("course-reschedule", parents=[write])
    reschedule.add_argument("--term-start", metavar="YYYY-MM-DD", help="default: the course's term dates")
    reschedule.add_argument("--term-end", metavar="YYYY-MM-DD")
    subs.add_parser("run-plan", parents=[write])
    subs.add_parser("regrade-quiz-question", parents=[write])
    subs.add_parser("appointment-group", parents=[write])
    for task in ("set-published", "post-announcement", "create-assignment", "edit-assignment-instructions"):
        subs.add_parser(task, parents=[write])
    for task in ("create-calendar-event", "edit-calendar-event", "delete-calendar-event"):
        subs.add_parser(task, parents=[plan_options])      # the course, or "personal", is in the definition
    return result


def run(argv):
    global WRITE_STARTED
    args = parser().parse_args(argv)
    WRITE_STARTED = False
    try:
        if getattr(args, "limit", 1) < 1 or getattr(args, "limit", 1) > 1000:
            raise OperationError("--limit must be between 1 and 1000")
        if getattr(args, "yes", False) and not args.expect_plan:   # before anything is read or sent
            raise OperationError(NEEDS_PLAN)
        result = OPERATIONS[args.operation](args)
        if result is not None:        # a grading operation prints its own evidence as it goes
            print(json.dumps(result, separators=(",", ":"), sort_keys=True))
        return 0
    except GuardUncertain as err:      # the write was sent; only a person resolves this
        sys.stderr.write("canvas-api-operations: %s\n" % err)
        return 3
    except OperationError as err:
        sys.stderr.write("canvas-api-operations: %s\n" % err)
        return 2
    except Exception as err:
        if WRITE_STARTED:              # e.g. stdout closed after the guard posted: exit 2 would be retried and send it twice
            sys.stderr.write("canvas-api-operations: the write was sent and something failed afterwards (%s); "
                             "inspect Canvas and the audit log rather than running this again\n" % err)
            return 3
        if isinstance(err, OSError):   # the guard is not installed, or the filesystem refused
            sys.stderr.write("canvas-api-operations: cannot run %s: %s\n" % (GUARD, err))
            return 2
        raise


def main(argv=None):
    """run(), then the flush every exit goes through. Through a pipe stdout is block-buffered, so a
    closed pipe shows only here; left to interpreter exit it would turn any code into 120. After a
    broken pipe stdout points at /dev/null (the remedy the Python signal docs give), and a run that
    would have been 0 becomes 3 when a write was sent, else 2: the person saw none of the output."""
    code = run(argv)
    try:
        sys.stdout.flush()
    except BrokenPipeError:
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except (OSError, ValueError):  # no real stdout to redirect
            pass
        if code == 0:
            code = 3 if WRITE_STARTED else 2
            sys.stderr.write("canvas-api-operations: the output could not be delivered (a closed pipe)%s\n"
                             % ("; the write was sent: inspect Canvas and the audit log rather than running "
                                "this again" if WRITE_STARTED else "; nothing was sent"))
    return code


if __name__ == "__main__":
    sys.exit(main())
