#!/usr/bin/env python3
"""Offline behavior tests for the optional Level 2 analysis program."""

import argparse
import ast
import copy
import datetime
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import sysconfig
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import zoneinfo
from unittest import mock

import test_canvas_api_guard as guard_tests
from test_canvas_api_guard import HOST, FakeResponse, GuardTestCase


SOURCE = os.path.join(os.path.dirname(__file__), "level2", "canvas_api_operations.py")
SPEC = importlib.util.spec_from_file_location("canvas_api_operations", SOURCE)
operations = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(operations)


class Args(object):
    course_id = "12"
    student_id = "34"
    limit = 20


class TestLevel2Operations(unittest.TestCase):
    def approve(self, operation, args, definition, get=None):
        """Set --expect-plan the way a person would: from the digest a dry run of the same
        inputs prints first."""
        dry = copy.copy(args)
        dry.dry_run, dry.yes = True, False
        with mock.patch.object(operations, "definition_file", return_value=definition), \
                mock.patch.object(operations, "guard_get",
                                  side_effect=get or (lambda path: {"object": {"id": 12}})), \
                mock.patch.object(operations, "guard_write", return_value=None), \
                mock.patch("sys.stdout", io.StringIO()) as out:
            operation(dry)
        args.expect_plan = json.loads(out.getvalue().splitlines()[0])["plan_digest"]
        return args

    def test_level2_has_no_credential_or_http_client_code(self):
        with open(SOURCE) as handle:
            source = handle.read()
        self.assertIn('GUARD = "/usr/local/libexec/canvas_api_guard.py"', source)
        self.assertNotIn("read_token", source)
        self.assertNotIn("urllib", source)
        self.assertNotIn("http.client", source)

    def test_student_attention_orders_signals_and_fetches_only_flagged_names(self):
        summaries = [
            {"id": 1, "page_views": 20, "participations": 4,
             "tardiness_breakdown": {"missing": 0, "late": 3, "on_time": 5, "total": 8}},
            {"id": 2, "page_views": 2, "participations": 0,
             "tardiness_breakdown": {"missing": 2, "late": 0, "on_time": 1, "total": 3}},
        ]
        identities = [{"id": 1, "name": "Jordan Lee", "sortable_name": "Lee, Jordan"},
                      {"id": 2, "name": "Casey Kim", "sortable_name": "Kim, Casey"}]
        def read(path):
            return summaries if "student_summaries" in path else identities
        with mock.patch.object(operations, "all_items", side_effect=read) as get:
            report = operations.student_attention(Args())
        self.assertEqual([student["student_id"] for student in report["students"]], [2, 1])
        self.assertEqual(report["students"][0]["name"], "Casey Kim")
        self.assertIn("user_ids[]=2", get.call_args_list[1][0][0])
        self.assertNotIn("courses/12/users?per_page=100", get.call_args_list[1][0][0])
        self.assertIn("not a risk score", report["definition"])

    def test_ids_are_numeric_and_positive(self):
        for invalid in ("0", "-1", "course-12"):
            with self.assertRaises(operations.OperationError):
                operations.canvas_id(invalid, "course ID")

    def test_a_cli_id_is_ascii_and_fits_canvas_64_bit_ids(self):
        self.assertEqual(operations.canvas_id("9" * 19, "course ID"), "9" * 19)
        for invalid in ("9" * 20, "\u00b2", "\u0663"):
            with self.subTest(invalid=invalid), self.assertRaises(operations.OperationError) as caught:
                operations.canvas_id(invalid, "course ID")
            self.assertEqual(str(caught.exception), "course ID must be a positive Canvas numeric ID")
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            operations.parser().parse_args(["set-published", "--course-id", "9" * 20, "--definition", "d", "--dry-run"])

    def test_a_non_numeric_id_is_a_usage_error_on_every_operation(self):
        """argparse reports only an ArgumentTypeError (or ValueError) from a type= as a usage
        error; an OperationError there escapes as a traceback. Every *-id option of every
        operation is tried, so a new one cannot miss the shared type."""
        subs = next(action for action in operations.parser()._actions
                    if isinstance(action, argparse._SubParsersAction))
        checked = 0
        for name, sub in subs.choices.items():
            for action in sub._actions:
                if not action.dest.endswith("_id"):
                    continue
                with self.subTest(operation=name, option=action.option_strings[0]), \
                        mock.patch("sys.stderr", io.StringIO()) as err, \
                        self.assertRaises(SystemExit) as caught:
                    operations.parser().parse_args([name, action.option_strings[0], "abc"])
                self.assertEqual(caught.exception.code, 2)
                self.assertIn("must be a positive Canvas numeric ID", err.getvalue())
                checked += 1
        self.assertEqual(checked, 23)

    def test_rubric_definition_is_converted_to_the_canvas_indexed_shape(self):
        body = operations.rubric_body({"title": "Lab rubric", "criteria": [{
            "description": "Craft", "points": 10,
            "ratings": [{"description": "Complete", "points": 10},
                        {"description": "Incomplete", "points": 0}]}]})
        self.assertEqual(body["rubric"]["criteria"]["0"]["description"], "Craft")
        # ratings are index-keyed like criteria; Canvas answers an array with a bare 500
        self.assertEqual(body["rubric"]["criteria"]["0"]["ratings"],
                         {"0": {"description": "Complete", "points": 10},
                          "1": {"description": "Incomplete", "points": 0}})
        self.assertEqual(body["rubric_association"]["purpose"], "bookmark")
        # false is not sent: Canvas stores it as null, which would read back as a mismatch
        self.assertNotIn("free_form_criterion_comments", body["rubric"])
        body = operations.rubric_body({"title": "Lab rubric", "free_form_criterion_comments": True, "criteria": [{
            "description": "Craft", "points": 10, "ratings": [{"description": "Complete", "points": 10}]}]})
        self.assertIs(body["rubric"]["free_form_criterion_comments"], True)

    def test_a_grade_entry_uses_live_ids_and_excludes_ignored_criteria_from_the_total(self):
        limits = operations.criterion_limits({"data": [
            {"id": "_1", "points": 10}, {"id": "_2", "points": 5, "ignore_for_scoring": True}]})
        self.assertEqual(limits, {"_1": (10, False), "_2": (5, True)})
        student, criteria, total, excluded, grade = operations.grade_entry(
            {"student_id": 4, "grade": 7,
             "criteria": {"_1": {"points": 8}, "_2": {"points": 5, "comments": "n/a"}}}, limits)
        self.assertEqual((student, total, excluded, grade), ("4", 8, ["_2"], 7))
        self.assertEqual(criteria["_2"], {"points": 5, "comments": "n/a"})   # still sent as given
        _, _, _, _, grade = operations.grade_entry({"student_id": 4, "criteria": {"_1": {"points": 8}}}, limits)
        self.assertIsNone(grade)
        _, _, _, _, grade = operations.grade_entry({"student_id": 4, "grade": None, "criteria": {"_1": {"points": 8}}}, limits)
        self.assertIsNone(grade)
        for bad, message in (
                ({"student_id": 4, "criteria": {"_404": {"points": 8}}}, "_404"),
                ({"student_id": 4, "criteria": {"_1": {"points": 11}}}, "exceeds the live maximum 10"),
                ({"student_id": 4, "criteria": {"_1": {"points": 1, "x": 1}}}, "unsupported field"),
                ({"student_id": 4, "grade": -1, "criteria": {"_1": {"points": 1}}}, "non-negative"),
                ({"student_id": 4, "grade": "A", "criteria": {"_1": {"points": 1}}}, "non-negative")):
            with self.assertRaises(operations.OperationError) as caught:
                operations.grade_entry(bad, limits)
            self.assertIn(message, str(caught.exception))

    def test_the_grades_envelope_is_bounded_free_of_duplicates_and_names_the_old_shape(self):
        grades = [{"student_id": n} for n in range(1, 51)]
        self.assertEqual(len(operations.grade_list({"grades": grades})), 50)
        for bad, message in (({"grades": []}, "non-empty"),
                             ({"grades": grades + [{"student_id": 51}]}, "50 students"),
                             ({"grades": [{"student_id": 1}, {"student_id": 1}]}, "repeats student ID 1"),
                             ({"grades": grades, "extra": 1}, "unsupported field"),
                             ({"student_id": 4, "criteria": {"_1": {"points": 8}}}, 'wrap this entry')):
            with self.assertRaises(operations.OperationError) as caught:
                operations.grade_list(bad)
            self.assertIn(message, str(caught.exception))

    def test_live_rubric_comes_from_the_assignment_object_alone(self):
        """Canvas puts the attached rubric's criteria on the assignment and documents no read
        for the association, so one assignment read is the whole preflight: no association
        id, no "use for grading" flag, no second request."""
        args = Args()
        args.assignment_id = "22"
        assignment = {"id": 22, "use_rubric_for_grading": False,
                      "rubric_settings": {"id": 9, "title": "Notes"},
                      "rubric": [{"id": "criterion_1", "points": 10, "description": "Notes"}]}
        with mock.patch.object(operations, "guard_get", return_value={"object": assignment}) as get:
            _, resolved = operations.live_rubric(args)
        self.assertEqual(resolved["data"][0]["id"], "criterion_1")
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args[0][0], "courses/12/assignments/22")
        with mock.patch.object(operations, "guard_get", return_value={"object": {"id": 22}}):
            with self.assertRaises(operations.OperationError) as caught:
                operations.live_rubric(args)
        self.assertIn("attach a rubric first", str(caught.exception))

    def test_prepare_submission_review_accepts_one_pdf_and_does_not_grade(self):
        args = Args()
        args.assignment_id = "22"
        assignment = {"id": 22, "name": "Week 2 Notes",
                      "html_url": "https://canvas.example.edu/courses/12/assignments/22"}
        submission = {"id": 99, "user_id": 34, "user": {"name": "Jordan Lee"},
                      "attachments": [{"id": 7, "display_name": "notes.pdf",
                                       "content-type": "application/pdf"}]}
        evidence = {"path": "/private/review.pdf", "sha256": "a" * 64, "bytes": 12}
        with mock.patch.object(operations, "guard_get", side_effect=[{"object": assignment}, {"object": submission}]), \
                mock.patch.object(operations, "guard_download_attachment", return_value=evidence) as download:
            result = operations.prepare_submission_review(args)
        download.assert_called_once_with("12", 7, "99", ".pdf")
        self.assertEqual(result["student"]["name"], "Jordan Lee")
        self.assertIn("no grade has been written", result["next_step"])
        self.assertEqual(result["current_grade"]["workflow_state"], None)
        self.assertEqual(result["speedgrader_url"],
                         "https://canvas.example.edu/courses/12/gradebook/speed_grader?assignment_id=22&student_id=34")

    def test_speedgrader_url_comes_only_from_canvas_own_assignment_url(self):
        self.assertIsNone(operations.speedgrader_url({}, "34"))
        self.assertIsNone(operations.speedgrader_url(
            {"html_url": "http://evil.example/courses/12/assignments/22"}, "34"))
        self.assertIsNone(operations.speedgrader_url(
            {"html_url": "https://canvas.example.edu/courses/12/assignments/22/extra"}, "34"))

    def test_prepare_submission_review_reports_an_existing_grade_before_anyone_reviews(self):
        """A regrade must be the instructor's decision: the result carries Canvas's current
        grade and says so in the next step instead of inviting a review."""
        args = Args()
        args.assignment_id = "22"
        submission = {"id": 99, "user_id": 34, "workflow_state": "graded", "score": 5.0,
                      "grade": "5", "graded_at": "2026-09-08T11:44:18Z",
                      "attachments": [{"id": 7, "display_name": "notes.pdf"}]}
        with mock.patch.object(operations, "guard_get", side_effect=[{"object": {}}, {"object": submission}]), \
                mock.patch.object(operations, "guard_download_attachment", return_value={"path": "/private/file"}):
            result = operations.prepare_submission_review(args)
        self.assertEqual(result["current_grade"],
                         {"workflow_state": "graded", "score": 5.0, "grade": "5",
                          "graded_at": "2026-09-08T11:44:18Z", "submitted_at": None, "late": None,
                          "grade_matches_current_submission": None, "grader_id": None})
        self.assertIn("Already graded 5 at 2026-09-08T11:44:18Z", result["next_step"])
        self.assertIn("no grade has been written", result["next_step"])

    def test_prepare_submission_review_accepts_multiple_document_types_but_refuses_empty(self):
        args = Args()
        args.assignment_id = "22"
        empty = {"id": 99, "user_id": 34, "attachments": []}
        with mock.patch.object(operations, "guard_get", side_effect=[{"object": {}}, {"object": empty}]), \
                mock.patch.object(operations, "guard_download_attachment") as download:
            with self.assertRaises(operations.OperationError):
                operations.prepare_submission_review(args)
        download.assert_not_called()
        attachments = [{"id": 1, "display_name": "page.jpg", "content-type": "image/jpeg"},
                       {"id": 2, "display_name": "notes.docx", "content-type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}]
        submission = {"id": 99, "user_id": 34, "attachments": attachments}
        with mock.patch.object(operations, "guard_get", side_effect=[{"object": {}}, {"object": submission}]), \
                mock.patch.object(operations, "guard_download_attachment", return_value={"path": "/private/file"}) as download:
            result = operations.prepare_submission_review(args)
        self.assertEqual(download.call_args_list[0][0], ("12", 1, "99", ".jpg"))
        self.assertEqual(download.call_args_list[1][0], ("12", 2, "99", ".docx"))
        self.assertEqual(len(result["attachments"]), 2)

    def test_submission_review_keeps_earlier_attempt_files_once(self):
        args = Args()
        args.assignment_id = "22"
        submission = {"id": 99, "user_id": 34, "user": {"name": "Jordan Lee"}, "attempt": 2,
                      "attachments": [{"id": 2, "display_name": "revision.png"}],
                      "submission_history": [
                          {"attempt": 1, "attachments": [{"id": 1, "display_name": "notes.pdf"}]},
                          {"attempt": 2, "attachments": [{"id": 2, "display_name": "revision.png"}]}]}
        with mock.patch.object(operations, "guard_get", side_effect=[{"object": {"id": 22}}, {"object": submission}]), \
                mock.patch.object(operations, "guard_download_attachment", return_value={"path": "/private/file"}) as download:
            result = operations.prepare_submission_review(args)
        self.assertEqual([call[0] for call in download.call_args_list], [("12", 1, "99", ".pdf"), ("12", 2, "99", ".png")])
        self.assertEqual([row["attempt"] for row in result["attachments"]], [1, 2])

    def test_batch_download_collects_all_students_and_attempts_without_submission_text(self):
        args = Args()
        args.assignment_id = "22"
        submissions = [
            {"id": 90, "user_id": 30, "attempt": 2,
             "attachments": [{"id": 2, "display_name": "photo.jpg"}],
             "submission_history": [{"attempt": 1, "attachments": [{"id": 1, "display_name": "draft.docx"}]}]},
            {"id": 91, "user_id": 31, "workflow_state": "unsubmitted", "body": "do not return this", "attachments": []},
        ]
        with mock.patch.object(operations, "guard_get", return_value={"object": {"id": 22, "name": "Week 2"}}), \
                mock.patch.object(operations, "all_items", return_value=submissions) as listed, \
                mock.patch.object(operations, "guard_download_attachment", return_value={"path": "/private/file"}) as download:
            result = operations.download_assignment_submissions(args)
        self.assertIn("include[]=submission_history", listed.call_args[0][0])
        self.assertEqual([call[0] for call in download.call_args_list], [("12", 1, "90", ".docx"), ("12", 2, "90", ".jpg")])
        self.assertEqual(result["downloaded_file_count"], 2)
        self.assertEqual(result["no_attachment_submission_count"], 1)
        self.assertNotIn("do not return this", str(result))

    def test_a_batch_over_the_total_size_limit_downloads_nothing(self):
        args = Args()
        args.assignment_id = "22"
        big = 480 * 1024 ** 2                  # under the per-file limit; 13 of them pass 6 GiB
        submissions = [{"id": 90 + n, "user_id": 30 + n, "attempt": 1,
                        "attachments": [{"id": n + 1, "display_name": "speech.mp4", "size": big}]}
                       for n in range(13)]
        with mock.patch.object(operations, "guard_get", return_value={"object": {"id": 22}}), \
                mock.patch.object(operations, "all_items", return_value=submissions), \
                mock.patch.object(operations, "guard_download_attachment") as download:
            with self.assertRaises(operations.OperationError) as caught:
                operations.download_assignment_submissions(args)
        download.assert_not_called()
        self.assertIn("6.1 GiB", str(caught.exception))
        self.assertIn("prepare-submission-review", str(caught.exception))

    def test_an_oversized_file_is_skipped_and_listed_and_the_rest_downloaded(self):
        args = Args()
        args.assignment_id = "22"
        submissions = [
            {"id": 90, "user_id": 30, "attempt": 1,
             "attachments": [{"id": 1, "display_name": "speech.mp4", "size": 600 * 1024 ** 2}]},
            {"id": 91, "user_id": 31, "attempt": 1,
             "attachments": [{"id": 2, "display_name": "essay.pdf", "size": 2048}]}]
        with mock.patch.object(operations, "guard_get", return_value={"object": {"id": 22}}), \
                mock.patch.object(operations, "all_items", return_value=submissions), \
                mock.patch.object(operations, "guard_download_attachment", return_value={"path": "/p"}) as download:
            result = operations.download_assignment_submissions(args)
        self.assertEqual([call[0][1] for call in download.call_args_list], [2])
        self.assertEqual((result["downloaded_file_count"], result["skipped_oversized_count"]), (1, 1))
        skipped = [f for f in result["files"] if "skipped" in f][0]
        self.assertEqual((skipped["student_id"], skipped["size"]), (30, 600 * 1024 ** 2))

    def test_a_single_review_names_a_skipped_oversized_file(self):
        args = Args()
        args.assignment_id, args.student_id = "22", "34"
        submission = {"id": 99, "user_id": 34, "attempt": 1,
                      "attachments": [{"id": 7, "display_name": "speech.mp4", "size": 700 * 1024 ** 2}]}
        with mock.patch.object(operations, "guard_get", side_effect=[{"object": {}}, {"object": submission}]), \
                mock.patch.object(operations, "guard_download_attachment") as download:
            result = operations.prepare_submission_review(args)
        download.assert_not_called()
        self.assertIn("1 file(s) over the 500 MiB review limit", result["next_step"])

    def test_a_negative_or_boolean_size_cannot_offset_the_total(self):
        args = Args()
        args.assignment_id = "22"
        submissions = [{"id": 90 + n, "user_id": 30 + n, "attempt": 1,
                        "attachments": [{"id": n + 1, "display_name": "a.mp4", "size": size}]}
                       for n, size in enumerate([-10 ** 12, True] + [450 * 1024 ** 2] * 12)]
        with mock.patch.object(operations, "guard_get", return_value={"object": {"id": 22}}), \
                mock.patch.object(operations, "all_items", return_value=submissions), \
                mock.patch.object(operations, "guard_download_attachment") as download:
            with self.assertRaises(operations.OperationError):
                operations.download_assignment_submissions(args)
        download.assert_not_called()

    def test_level2_write_delegates_to_the_fixed_guard_with_a_phase(self):
        completed = mock.Mock()
        completed.return_value = mock.Mock(returncode=0,
                                           stdout='{"verification": "not-run"}\n', stderr="")
        with mock.patch.object(operations.subprocess, "run", completed), \
                mock.patch("sys.stdout", io.StringIO()):
            operations.guard_write("post", "courses/12/assignments", {"assignment": {"name": "Lab"}},
                                   "dry-run")
        command = completed.call_args[0][0]
        self.assertEqual(command[:3], [operations.GUARD, "post", "courses/12/assignments"])
        self.assertIn("--dry-run", command)
        self.assertNotIn("--yes", command)
        self.assertEqual(command[-3:], ["-o", "json", "--dry-run"])

    def test_only_the_known_operations_remain(self):
        self.assertEqual(sorted(operations.OPERATIONS), [
            "appointment-group", "class-outlook", "course-check", "course-copy", "course-reschedule",
            "create-assignment", "create-calendar-event", "create-rubric", "delete-calendar-event",
            "download-assignment-submissions", "edit-assignment-instructions", "edit-calendar-event",
            "grade-batch", "grade-with-rubric", "post-announcement",
            "prepare-submission-review", "regrade-quiz-question", "run-plan", "set-published",
            "student-attention"])
        with open(SOURCE) as handle:
            source = handle.read()
        for gone in ("def attach_rubric", "def current_courses", "def roster_count", "def find_student",
                     "def needs_grading", "def course_health", "def assignment_performance",
                     "def student_trajectory", "def set_assignment_dates",
                     "def excuse_submission", "def create_assignment",
                     "def create_or_update_page", "def create_announcement",
                     "def quote_query", "def compact_course", "def assignment_rows",
                     "def iso_time", "def page_body", "def announcement_body",
                     "def grade_one", "def bulk_grade_with_rubric", "def verify_rubric_assessment",
                     "def grade_payload"):
            self.assertNotIn(gone, source, "%s should have moved to Level 1" % gone)

    def test_a_rubric_whose_criteria_do_not_read_back_is_uncertain_not_a_refusal(self):
        """The rubric exists in Canvas by then; only a person can resolve what it contains."""
        args = Args()
        args.definition, args.dry_run, args.yes = "unused", False, True
        definition = {"title": "Lab", "criteria": [
            {"description": "Craft", "points": 10,
             "ratings": [{"description": "Complete", "points": 10}]}]}
        self.approve(operations.create_rubric, args, definition)
        with mock.patch.object(operations, "definition_file", return_value=definition), \
                mock.patch.object(operations, "guard_get",
                                  side_effect=[{"object": {"id": 12}},
                                               {"object": {"id": 7, "data": []}}]), \
                mock.patch.object(operations, "guard_write",
                                  return_value={"object": {"id": 7}}), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(operations.GuardUncertain) as caught:
                operations.create_rubric(args)
        self.assertIn("WRITE STATUS UNCERTAIN", str(caught.exception))

    def test_create_rubric_with_an_assignment_attaches_it_in_the_same_write_and_reads_the_assignment_back(self):
        """Canvas's create call takes the assignment association, so creating and attaching a
        rubric is one approved write, proven by the assignment's rubric_settings."""
        args = Args()
        args.assignment_id, args.definition, args.dry_run, args.yes = "22", "unused", False, True
        definition = {"title": "AI Work", "criteria": [
            {"description": "Screenshot", "points": 15,
             "ratings": [{"description": "Shown", "points": 15}]}]}
        bare = {"id": 22, "html_url": "https://canvas.example.edu/courses/12/assignments/22"}
        self.approve(operations.create_rubric, args, definition,
                     lambda path: {"object": bare if "assignments" in path else {"id": 12}})
        created = {"id": 7, "data": [{"description": "Screenshot", "points": 15,
                                      "ratings": [{"description": "Shown", "points": 15}]}]}
        reads = [{"object": bare}, {"object": {"id": 12}}, {"object": created},
                 {"object": dict(bare, rubric_settings={"id": 7})}]
        with mock.patch.object(operations, "definition_file", return_value=definition), \
                mock.patch.object(operations, "guard_get", side_effect=reads) as get, \
                mock.patch.object(operations, "guard_write", return_value={"object": {"id": 7}}) as write, \
                mock.patch("sys.stdout", io.StringIO()):
            result = operations.create_rubric(args)["result"]
        association = write.call_args[0][2]["rubric_association"]
        self.assertEqual(association, {"association_type": "Assignment", "association_id": 22,
                                       "purpose": "grading", "use_for_grading": False})
        self.assertEqual(get.call_args_list[0][0][0], "courses/12/assignments/22")   # pre-read
        self.assertEqual(get.call_args[0][0], "courses/12/assignments/22")            # proof
        self.assertEqual(result, {"rubric_id": 7, "assignment_id": "22", "speedgrader_url":
                                  "https://canvas.example.edu/courses/12/gradebook/speed_grader?assignment_id=22"})

        # the assignment read back a different rubric: uncertain, never silently fine
        reads = [{"object": bare}, {"object": {"id": 12}}, {"object": created},
                 {"object": dict(bare, rubric_settings={"id": 6})}]
        with mock.patch.object(operations, "definition_file", return_value=definition), \
                mock.patch.object(operations, "guard_get", side_effect=reads), \
                mock.patch.object(operations, "guard_write", return_value={"object": {"id": 7}}), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(operations.GuardUncertain) as caught:
                operations.create_rubric(args)
        self.assertIn("did not read back rubric 7", str(caught.exception))

        # a rating that did not read back is uncertain too: ratings are what the encoder shapes
        mangled = {"id": 7, "data": [{"description": "Screenshot", "points": 15,
                                      "ratings": [{"description": "Shown", "points": 10}]}]}
        with mock.patch.object(operations, "definition_file", return_value=definition), \
                mock.patch.object(operations, "guard_get", side_effect=[{"object": bare}, {"object": {"id": 12}},
                                                                       {"object": mangled}]), \
                mock.patch.object(operations, "guard_write", return_value={"object": {"id": 7}}), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(operations.GuardUncertain) as caught:
                operations.create_rubric(args)
        self.assertIn("rubric ratings did not read back", str(caught.exception))

        # an assignment that already grades with a rubric is refused before any write
        with mock.patch.object(operations, "definition_file", return_value=definition), \
                mock.patch.object(operations, "guard_get",
                                  return_value={"object": dict(bare, rubric_settings={"id": 9})}), \
                mock.patch.object(operations, "guard_write") as write:
            with self.assertRaises(operations.OperationError) as caught:
                operations.create_rubric(args)
        self.assertIn("already has rubric 9 attached", str(caught.exception))
        write.assert_not_called()

    def test_create_rubric_without_an_assignment_bookmarks_it_to_the_course(self):
        args = Args()
        args.definition, args.dry_run, args.yes = "unused", True, False
        definition = {"title": "Lab", "criteria": [
            {"description": "Craft", "points": 10, "ratings": [{"description": "Done", "points": 10}]}]}
        with mock.patch.object(operations, "definition_file", return_value=definition), \
                mock.patch.object(operations, "guard_get", return_value={"object": {"id": 12}}), \
                mock.patch.object(operations, "guard_write", return_value={}) as write, \
                mock.patch("sys.stdout", io.StringIO()):
            operations.create_rubric(args)
        self.assertEqual(write.call_args[0][2]["rubric_association"],
                         {"association_type": "Course", "purpose": "bookmark", "association_id": 12})

    RUBRIC = {"title": "Lab", "criteria": [
        {"description": "Craft", "points": 10, "ratings": [{"description": "Done", "points": 10}]}]}
    CREATED = {"id": 7, "data": [{"description": "Craft", "points": 10,
                                  "ratings": [{"description": "Done", "points": 10}]}]}

    def test_yes_without_expect_plan_is_refused_before_anything_is_read_or_sent(self):
        common = ["--course-id", "12", "--definition", "d.json", "--yes"]
        for argv in (["create-rubric"] + common,
                     ["grade-with-rubric", "--assignment-id", "22"] + common,
                     ["run-plan"] + common,
                     ["regrade-quiz-question"] + common):
            with self.subTest(operation=argv[0]):
                with mock.patch.object(operations, "definition_file") as definition, \
                        mock.patch.object(operations, "guard_get") as get, \
                        mock.patch.object(operations, "guard_write") as write, \
                        mock.patch.object(operations.subprocess, "run") as run, \
                        mock.patch("sys.stderr", io.StringIO()) as err:
                    code = operations.main(argv)
                self.assertEqual(code, 2)
                self.assertIn("--expect-plan", err.getvalue())
                for touched in (definition, get, write, run):
                    touched.assert_not_called()

    def test_bind_refuses_a_yes_run_with_no_digest_and_never_binds_a_dry_run(self):
        yes, dry = Args(), Args()
        yes.dry_run, yes.yes, dry.dry_run, dry.yes = False, True, True, False
        with self.assertRaises(operations.OperationError) as caught:
            operations.bind(yes, "a" * 64)
        self.assertIn("--expect-plan", str(caught.exception))
        operations.bind(dry, "a" * 64)

    def test_a_dry_run_needs_no_expect_plan(self):
        with mock.patch.object(operations, "definition_file", return_value=self.SURVEY_PLAN), \
                mock.patch.object(operations, "guard_write", return_value=None), \
                mock.patch("sys.stdout", io.StringIO()) as out:
            code = operations.main(["run-plan", "--course-id", "12", "--definition", "d.json", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out.getvalue().splitlines()[0])["plan_digest"]), 64)

    def test_create_rubric_and_run_plan_are_bound_to_the_dry_run_they_name(self):
        edited_rubric = dict(self.RUBRIC, title="Lab, edited")
        edited_plan = {"steps": self.SURVEY_PLAN["steps"][:2]}

        def get(path):
            return {"object": self.CREATED if path.endswith("/rubrics/7") else {"id": 12}}

        def write(verb, path, body, phase, extra=None):
            return {"verification": "passed", "object": {"id": 7 if "rubrics" in path else 77}}

        for operation, approved, edited in ((operations.create_rubric, self.RUBRIC, edited_rubric),
                                            (operations.run_plan, self.SURVEY_PLAN, edited_plan)):
            with self.subTest(operation=operation.__name__):
                args = Args()
                args.definition, args.dry_run, args.yes = "unused", False, True
                self.approve(operation, args, approved, get)
                with mock.patch.object(operations, "definition_file", return_value=edited), \
                        mock.patch.object(operations, "guard_get", side_effect=get), \
                        mock.patch.object(operations, "guard_write", side_effect=write) as written, \
                        mock.patch("sys.stdout", io.StringIO()) as out:
                    with self.assertRaises(operations.OperationError) as caught:
                        operation(args)
                self.assertNotIsInstance(caught.exception, operations.GuardUncertain)
                self.assertIn("not the plan that was approved", str(caught.exception))
                written.assert_not_called()
                with mock.patch.object(operations, "definition_file", return_value=approved), \
                        mock.patch.object(operations, "guard_get", side_effect=get), \
                        mock.patch.object(operations, "guard_write", side_effect=write) as written, \
                        mock.patch("sys.stdout", io.StringIO()) as out:
                    operation(args)
                self.assertTrue(written.called)
                # the digest does not depend on the phase: the --yes run prints the one it was given
                self.assertEqual(json.loads(out.getvalue().splitlines()[0])["plan_digest"], args.expect_plan)

    def test_speedgrader_url_is_the_assignment_page_without_a_student(self):
        assignment = {"html_url": "https://canvas.example.edu/courses/12/assignments/22"}
        self.assertEqual(operations.speedgrader_url(assignment),
                         "https://canvas.example.edu/courses/12/gradebook/speed_grader?assignment_id=22")

    def plan_args(self, dry_run):
        args = Args()
        args.definition, args.dry_run, args.yes = "unused", dry_run, not dry_run
        if not dry_run:
            self.approve(operations.run_plan, args, self.SURVEY_PLAN)
        return args

    SURVEY_PLAN = {"steps": [
        {"verb": "post", "path": "courses/12/quizzes",
         "body": {"quiz": {"title": "Speaker Survey", "quiz_type": "graded_survey", "published": False}},
         "capture": {"quiz": "id"}},
        {"verb": "post", "path": "courses/12/quizzes/{quiz}/questions",
         "body": {"question": {"question_text": "Rate the talk", "question_type": "multiple_choice_question"}}},
        {"verb": "put", "path": "courses/12/quizzes/{quiz}", "body": {"quiz": {"published": True}}}]}

    def test_a_plan_is_validated_before_anything_is_shown(self):
        bad = [
            ({"steps": []}, "non-empty"),
            ({"steps": [{"verb": "get", "path": "courses/12", "body": {}}]}, "verb must be one of"),
            ({"steps": [{"verb": "post", "path": "courses/12/quizzes"}]}, "needs an object body"),
            ({"steps": [{"verb": "put", "path": "courses/12/quizzes/5", "body": {}, "capture": {"q": "id"}}]},
             "only a post can capture"),
            ({"steps": [{"verb": "post", "path": "courses/12/quizzes/{quiz}/questions", "body": {}}]},
             "refers to {quiz}, which no earlier step captures"),
            ({"steps": [{"verb": "post", "path": "courses/12/quizzes", "body": {}, "capture": {"Quiz": "id"}}]},
             "capture must map"),
            ({"steps": [{"verb": "post", "path": "courses/12/x", "body": {}}] * 51}, "limited to 50 steps"),
        ]
        for definition, message in bad:
            with self.subTest(message=message):
                with self.assertRaises(operations.OperationError) as caught:
                    operations.plan_steps(definition)
                self.assertIn(message, str(caught.exception))

    def test_a_dry_run_shows_every_step_with_its_placeholder_and_writes_nothing(self):
        with mock.patch.object(operations, "definition_file", return_value=self.SURVEY_PLAN), \
                mock.patch.object(operations, "guard_write", return_value=None) as write, \
                mock.patch("sys.stdout", io.StringIO()) as out:
            operations.run_plan(self.plan_args(dry_run=True))
        self.assertEqual([call[0][3] for call in write.call_args_list], ["dry-run"] * 3)
        self.assertEqual(write.call_args_list[1][0][1], "courses/12/quizzes/{quiz}/questions")
        self.assertIn('"steps_total":3', out.getvalue())
        self.assertIn('"steps_written":0', out.getvalue())

    def test_an_approved_plan_runs_in_order_and_later_steps_use_what_earlier_ones_created(self):
        def write(verb, path, body, phase, extra=None):
            return {"verification": "passed", "object": {"id": 77} if verb == "post" else {}}
        with mock.patch.object(operations, "definition_file", return_value=self.SURVEY_PLAN), \
                mock.patch.object(operations, "guard_write", side_effect=write) as written, \
                mock.patch("sys.stdout", io.StringIO()) as out:
            operations.run_plan(self.plan_args(dry_run=False))
        self.assertEqual([call[0][1] for call in written.call_args_list],
                         ["courses/12/quizzes", "courses/12/quizzes/77/questions", "courses/12/quizzes/77"])
        self.assertEqual([call[0][3] for call in written.call_args_list], ["yes"] * 3)
        self.assertIn('"steps_written":3', out.getvalue())
        self.assertIn('"quiz":77', out.getvalue())

    def test_a_captured_value_that_is_not_an_id_fills_no_later_step(self):
        """The approved plan showed {quiz}; only an id may fill it, so a value Canvas returned
        cannot change where or what a later step writes."""
        for created in ("77/../../users/self", "77?x=1", True, None, 0, -3, "", 7.5):
            with self.subTest(created=created):
                def write(verb, path, body, phase, extra=None):
                    return {"verification": "passed", "object": {"id": created}}
                with mock.patch.object(operations, "definition_file", return_value=self.SURVEY_PLAN), \
                        mock.patch.object(operations, "guard_write", side_effect=write) as written, \
                        mock.patch("sys.stdout", io.StringIO()):
                    with self.assertRaises(operations.GuardUncertain) as caught:
                        operations.run_plan(self.plan_args(dry_run=False))
                self.assertIn("stopped after 1 of 3 steps", str(caught.exception))
                self.assertEqual(len(written.call_args_list), 1)

    def test_a_captured_id_given_as_digits_fills_the_slot(self):
        def write(verb, path, body, phase, extra=None):
            return {"verification": "passed", "object": {"id": "77"} if verb == "post" else {}}
        with mock.patch.object(operations, "definition_file", return_value=self.SURVEY_PLAN), \
                mock.patch.object(operations, "guard_write", side_effect=write) as written, \
                mock.patch("sys.stdout", io.StringIO()):
            operations.run_plan(self.plan_args(dry_run=False))
        self.assertEqual(written.call_args_list[2][0][1], "courses/12/quizzes/77")

    def test_a_plan_stops_at_the_first_uncertain_step_and_says_which_ran(self):
        def write(verb, path, body, phase, extra=None):
            if path.endswith("/questions"):
                raise operations.GuardUncertain("WRITE STATUS UNCERTAIN: read-back mismatch")
            return {"verification": "passed", "object": {"id": 77}}
        with mock.patch.object(operations, "definition_file", return_value=self.SURVEY_PLAN), \
                mock.patch.object(operations, "guard_write", side_effect=write) as written, \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(operations.GuardUncertain) as caught:
                operations.run_plan(self.plan_args(dry_run=False))
        self.assertIn("stopped after 1 of 3 steps", str(caught.exception))
        self.assertEqual(len(written.call_args_list), 2)           # the publish step never ran

    def test_the_shared_executor_takes_a_validated_list_and_leaves_the_50_step_limit_to_plan_steps(self):
        steps = [{"index": n, "verb": "put", "path": "courses/12/modules/%d" % n, "body": {}, "capture": {}}
                 for n in range(1, 61)]
        with mock.patch.object(operations, "guard_write", return_value={"verification": "passed"}) as written:
            done, captured = operations.run_steps(steps, "yes")
        self.assertEqual((len(done), captured, len(written.call_args_list)), (60, {}, 60))
        with self.assertRaises(operations.OperationError):
            operations.plan_steps({"steps": [{"verb": "put", "path": "x", "body": {}}] * 60})

    def test_a_created_object_that_does_not_read_back_its_id_stops_the_plan(self):
        def write(verb, path, body, phase, extra=None):
            return {"verification": "passed", "object": {"title": "no id here"}}
        with mock.patch.object(operations, "definition_file", return_value=self.SURVEY_PLAN), \
                mock.patch.object(operations, "guard_write", side_effect=write) as written, \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(operations.GuardUncertain) as caught:
                operations.run_plan(self.plan_args(dry_run=False))
        self.assertIn("did not read back 'id'", str(caught.exception))
        self.assertEqual(len(written.call_args_list), 1)

    def test_a_refusal_before_any_write_is_an_ordinary_refusal(self):
        """The guard refuses create-and-publish at the dry run; a plan that publishes first is
        refused whole, and nothing was written, so it is not uncertain."""
        with mock.patch.object(operations, "definition_file", return_value=self.SURVEY_PLAN), \
                mock.patch.object(operations, "guard_write",
                                  side_effect=operations.OperationError("API Only guard failed: refusing to create a quiz already published")), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(operations.OperationError) as caught:
                operations.run_plan(self.plan_args(dry_run=False))
        self.assertNotIn("stopped after", str(caught.exception))

    def test_a_missing_guard_prints_one_line_and_never_a_traceback(self):
        with mock.patch.object(operations.subprocess, "run",
                               side_effect=FileNotFoundError(2, "No such file or directory")), \
                mock.patch("sys.stderr", io.StringIO()) as err:
            code = operations.main(["student-attention", "--course-id", "12"])
        self.assertEqual(code, 2)
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1)
        self.assertIn("canvas-api-operations: cannot run", err.getvalue())

    def test_an_uncertain_guard_write_is_raised_not_retried(self):
        refused = mock.Mock(returncode=3, stdout='{"verification": "failed"}\n',
                            stderr="canvas-api-guard: WRITE STATUS UNCERTAIN: read-back failed")
        with mock.patch.object(operations.subprocess, "run",
                               return_value=refused) as run, \
                mock.patch("sys.stdout", io.StringIO()) as out:
            with self.assertRaises(operations.GuardUncertain):
                operations.guard_write("put", "courses/12/assignments/22/submissions/34",
                                       {"submission": {"posted_grade": 9}}, "yes")
        self.assertEqual(run.call_count, 1)
        self.assertIn("verification", out.getvalue())     # the evidence is still shown

    def test_a_write_the_guard_accepted_but_did_not_prove_is_uncertain_not_a_refusal(self):
        """Exit 0 means the write was sent; 'not proven' and 'no evidence' are then exit 3."""
        for stdout in ('{"verification": "failed"}\n', "not json\n", "{}\n"):
            with self.subTest(stdout=stdout):
                sent = mock.Mock(returncode=0, stdout=stdout, stderr="")
                with mock.patch.object(operations.subprocess, "run", return_value=sent), \
                        mock.patch("sys.stdout", io.StringIO()):
                    with self.assertRaises(operations.GuardUncertain):
                        operations.guard_write("put", "courses/12/x", {"a": 1}, "yes")
                    with mock.patch.object(operations, "definition_file", return_value=self.SURVEY_PLAN):
                        with self.assertRaises(operations.GuardUncertain):    # the first step of a plan
                            operations.run_plan(self.plan_args(dry_run=False))

    def test_guard_output_that_is_json_but_not_an_object_is_never_a_traceback(self):
        for stdout in ("[]\n", "[1]\n", '"passed"\n', "7\n", "null\n"):
            with self.subTest(stdout=stdout):
                sent = mock.Mock(returncode=0, stdout=stdout, stderr="")
                with mock.patch.object(operations.subprocess, "run", return_value=sent), \
                        mock.patch("sys.stdout", io.StringIO()):
                    with self.assertRaises(operations.GuardUncertain):
                        operations.guard_write("put", "courses/12/x", {"a": 1}, "yes")
                    with self.assertRaises(operations.OperationError) as caught:
                        operations.guard_write("put", "courses/12/x", {"a": 1}, "dry-run")
                    self.assertNotIsInstance(caught.exception, operations.GuardUncertain)

    def test_a_rubric_that_was_created_but_cannot_be_read_back_is_uncertain_not_a_refusal(self):
        definition = {"title": "Lab", "criteria": [
            {"description": "Craft", "points": 10,
             "ratings": [{"description": "Complete", "points": 10}]}]}
        for name, created, reads in (
                ("no id returned", {"object": {}}, [{"object": {"id": 12}}]),
                ("read-back refused", {"object": {"id": 7}},
                 [{"object": {"id": 12}}, operations.OperationError("API Only guard failed: canvas returned 500")])):
            with self.subTest(name):
                args = Args()
                args.definition, args.dry_run, args.yes = "unused", False, True
                self.approve(operations.create_rubric, args, definition)
                with mock.patch.object(operations, "definition_file", return_value=definition), \
                        mock.patch.object(operations, "guard_get", side_effect=reads), \
                        mock.patch.object(operations, "guard_write", return_value=created), \
                        mock.patch("sys.stdout", io.StringIO()):
                    with self.assertRaises(operations.GuardUncertain) as caught:
                        operations.create_rubric(args)
                self.assertIn("rubric was created", str(caught.exception))

    def test_a_guard_failure_is_reported_as_its_last_line_only(self):
        """Under -o json the guard's confirmation preamble goes to stderr, so its own
        `canvas-api-guard:` line is the LAST one. Repeating all of stderr would print the
        request body a second time and turn a one-line failure into a paragraph."""
        stderr = ("about to PUT https://canvas.example.edu/api/v1/courses/12\n"
                  "requested changes:\n"
                  "  posted_grade           null -> 95\n"
                  "canvas-api-guard: refusing to write without confirmation\n")
        completed = mock.Mock(returncode=2, stdout="", stderr=stderr)
        with mock.patch.object(operations.subprocess, "run", return_value=completed):
            with self.assertRaises(operations.OperationError) as caught:
                operations.guard_get("courses/12")
        self.assertEqual(str(caught.exception), "API Only guard failed: canvas-api-guard: "
                                                "refusing to write without confirmation")
        with mock.patch.object(operations.subprocess, "run", return_value=completed), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(operations.OperationError) as caught:
                operations.guard_write("put", "courses/12", {}, "yes")
        self.assertNotIn("posted_grade", str(caught.exception))
        self.assertEqual(len(str(caught.exception).splitlines()), 1)

    def test_an_uncertain_write_reports_one_line_too(self):
        stderr = ("about to PUT https://canvas.example.edu/api/v1/courses/12\n"
                  "  posted_grade           null -> 95\n"
                  "canvas-api-guard: WRITE STATUS UNCERTAIN: read-back did not match\n")
        completed = mock.Mock(returncode=3, stdout="", stderr=stderr)
        with mock.patch.object(operations.subprocess, "run", return_value=completed), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(operations.GuardUncertain) as caught:
                operations.guard_write("put", "courses/12", {}, "yes")
        self.assertNotIn("posted_grade", str(caught.exception))
        self.assertEqual(len(str(caught.exception).splitlines()), 1)
        self.assertTrue(str(caught.exception).endswith(
            "canvas-api-guard: WRITE STATUS UNCERTAIN: read-back did not match"))

    def test_main_maps_an_uncertain_write_to_exit_3(self):
        def uncertain(args):
            raise operations.GuardUncertain("the write was sent and could not be verified")

        with mock.patch.dict(operations.OPERATIONS, {"student-attention": uncertain}), \
                mock.patch("sys.stderr", io.StringIO()) as err:
            code = operations.main(["student-attention", "--course-id", "12"])
        self.assertEqual(code, 3)
        self.assertIn("could not be verified", err.getvalue())

    def announce(self, run, stdout=None):
        """post-announcement through main with only subprocess.run faked: (exit code, stderr, writes sent)."""
        sent = []

        def fake(command, **kwargs):
            if command[1] == "post":
                sent.append(command[-1])
            return run(command)

        argv = ["post-announcement", "--course-id", "12", "--definition", "unused"]
        with mock.patch.object(operations, "definition_file", return_value={"title": "T", "message": "M"}), \
                mock.patch.object(operations.subprocess, "run", side_effect=fake), \
                mock.patch("sys.stdout", io.StringIO()) as out:
            operations.main(argv + ["--dry-run"])
            digest = json.loads(out.getvalue().splitlines()[0])["plan_digest"]
        sent.clear()
        with mock.patch.object(operations, "definition_file", return_value={"title": "T", "message": "M"}), \
                mock.patch.object(operations.subprocess, "run", side_effect=fake), \
                mock.patch("sys.stdout", stdout or io.StringIO()), mock.patch("sys.stderr", io.StringIO()) as err:
            code = operations.main(argv + ["--yes", "--expect-plan", digest])
        return code, err.getvalue(), sent

    def test_a_write_that_was_sent_never_exits_2_even_when_printing_it_fails(self):
        class ClosedPipe(io.StringIO):
            def write(self, text):
                if "verification" in text:
                    raise BrokenPipeError(32, "Broken pipe")
                return super().write(text)

        def guard(command):
            if command[1] == "get":
                return mock.Mock(returncode=0, stdout='{"object": {"id": 12}}', stderr="")
            return mock.Mock(returncode=0, stdout='{"verification": "passed"}\n', stderr="")

        code, err, sent = self.announce(guard, ClosedPipe())
        self.assertEqual((code, len(sent)), (3, 1))
        self.assertIn("the write was sent", err)
        self.assertNotIn("cannot run", err)

    def test_a_sent_write_whose_buffered_output_cannot_be_flushed_is_exit_3(self):
        """Through a pipe, stdout is block-buffered: the writes succeed and the broken pipe only
        shows at the flush, which must happen before main returns, not at interpreter exit."""
        class ClosedAtFlush(io.StringIO):
            def flush(self):
                raise BrokenPipeError(32, "Broken pipe")

        def guard(command):
            if command[1] == "get":
                return mock.Mock(returncode=0, stdout='{"object": {"id": 12}}', stderr="")
            return mock.Mock(returncode=0, stdout='{"verification": "passed"}\n', stderr="")

        code, err, sent = self.announce(guard, ClosedAtFlush())
        self.assertEqual((code, len(sent)), (3, 1))
        self.assertIn("the write was sent", err)

    def closed_pipe_run(self, write_exit=0, dry_run=False):
        """A real process whose stdout is a pipe nobody reads, against a fake guard whose writes
        exit write_exit; returns (exit code, what the fake guard was asked to send on --yes)."""
        with tempfile.TemporaryDirectory() as tmp:
            guard, log = os.path.join(tmp, "guard.py"), os.path.join(tmp, "sent.log")
            with open(guard, "w") as handle:
                handle.write("#!%s\nimport sys, json\n"
                             "if sys.argv[1] == 'get':\n    print(json.dumps({'object': {'id': 12}})); sys.exit(0)\n"
                             "if sys.argv[-1] == '--yes':\n    open(%r, 'a').write(sys.argv[1] + '\\n')\n"
                             "print(json.dumps({'verification': 'passed', 'id': 1})); sys.exit(%d if sys.argv[-1] == '--yes' else 0)\n"
                             % (sys.executable, log, write_exit))
            os.chmod(guard, 0o755)
            definition = os.path.join(tmp, "definition.json")
            with open(definition, "w") as handle:
                handle.write('{"title": "T", "message": "M"}')
            run = ("import sys; sys.path.insert(0, %r); import canvas_api_operations as ops; "
                   "ops.GUARD = %r; sys.exit(ops.main(sys.argv[1:]))"
                   % (os.path.join(os.path.dirname(os.path.abspath(__file__)), "level2"), guard))
            argv = [sys.executable, "-c", run, "post-announcement", "--course-id", "12", "--definition", definition]
            if dry_run:
                argv.append("--dry-run")
            else:
                dry = subprocess.run(argv + ["--dry-run"], capture_output=True, text=True)
                self.assertEqual(dry.returncode, 0, dry.stderr)
                digest = next(json.loads(line)["plan_digest"] for line in dry.stdout.splitlines()
                              if "plan_digest" in line)
                argv += ["--yes", "--expect-plan", digest]
            read, write = os.pipe()
            os.close(read)                         # nobody will ever read what it prints
            try:
                code = subprocess.run(argv, stdout=write, stderr=subprocess.PIPE).returncode
            finally:
                os.close(write)
            with open(log, "a+") as handle:
                handle.seek(0)
                return code, handle.read().split()

    def test_a_sent_write_into_a_closed_real_pipe_exits_3_not_120(self):
        """What stays buffered would fail again at interpreter exit, and Python would then exit
        120 whatever main returned."""
        self.assertEqual(self.closed_pipe_run(), (3, ["post"]))

    def test_an_uncertain_write_into_a_closed_real_pipe_stays_3(self):
        self.assertEqual(self.closed_pipe_run(write_exit=3), (3, ["post"]))

    def test_a_dry_run_into_a_closed_real_pipe_is_2_and_sends_nothing(self):
        self.assertEqual(self.closed_pipe_run(dry_run=True), (2, []))

    def test_a_guard_that_cannot_be_started_is_still_exit_2_on_a_yes_run(self):
        def guard(command):
            if command[1] == "get":
                return mock.Mock(returncode=0, stdout='{"object": {"id": 12}}', stderr="")
            if command[-1] == "--yes":
                raise FileNotFoundError(2, "No such file or directory")
            return mock.Mock(returncode=0, stdout='{"dry_run":true}\n', stderr="")

        code, err, sent = self.announce(guard)
        self.assertEqual(code, 2)
        self.assertIn("cannot run", err)

    def test_an_operation_that_prints_its_own_evidence_adds_no_trailing_null(self):
        def prints(args):
            print('{"result": "printed once"}')

        with mock.patch.dict(operations.OPERATIONS, {"student-attention": prints}), \
                mock.patch("sys.stdout", io.StringIO()) as out:
            code = operations.main(["student-attention", "--course-id", "12"])
        self.assertEqual(code, 0)
        self.assertNotIn("null", out.getvalue())


class GradeFixtures(object):
    ASSIGNMENT = {"id": 22, "points_possible": 20, "post_manually": False,
                  "use_rubric_for_grading": False, "rubric_settings": {"id": 9},
                  "html_url": "https://canvas.example.edu/courses/12/assignments/22",
                  "rubric": [{"id": "_1", "points": 10, "description": "Thesis"},
                             {"id": "_2", "points": 10, "description": "Evidence"},
                             {"id": "_3", "points": 5, "description": "Outcome",
                              "ignore_for_scoring": True}]}
    ALL_GRADED = {"grades": [
        {"student_id": 4, "grade": 14, "criteria": {"_1": {"points": 8}}},
        {"student_id": 5, "grade": 10, "criteria": {"_1": {"points": 10}}}]}

    DEFINITION = {"grades": [
        {"student_id": 4, "grade": 14,
         "criteria": {"_1": {"points": 8, "comments": "Clear thesis."}, "_2": {"points": 6}, "_3": {"points": 5}}},
        {"student_id": 5, "criteria": {"_1": {"points": 10}}}]}

    def args(self, dry_run=False, keep=False, definition=None, replace=False):
        args = Args()
        args.assignment_id, args.definition = "22", "unused"
        args.dry_run, args.yes, args.keep_post_policy = dry_run, not dry_run, keep
        args.replace_existing = replace
        self.definition = definition or self.DEFINITION
        return args

    def submission(self, student_id, assessment=None, score=None, matches=None):
        return {"id": 100 + student_id, "user_id": student_id, "score": score,
                "grade_matches_current_submission": matches,
                "grade": None if score is None else str(score), "graded_at": None,
                "workflow_state": "submitted", "posted_at": None,
                "user": {"id": student_id, "name": "Student %d" % student_id},
                "rubric_assessment": assessment or {}}

    def reads(self, assignment=None, submissions=None):
        assignment = assignment or self.ASSIGNMENT
        def read(path):
            if path == "courses/12":
                return {"object": {"id": 12}}
            if path == "courses/12/assignments/22":
                return {"object": assignment}
            for student_id in (4, 5, 6):
                if "/submissions/%d?" % student_id in path:
                    self.assertIn("include[]=rubric_assessment", path)
                    self.assertIn("include[]=user", path)
                    return {"object": (submissions or {}).get(student_id, self.submission(student_id))}
            raise AssertionError("unexpected read %s" % path)
        return read

    def approve(self, args, assignment=None, submissions=None):
        """Set --expect-plan from a clean dry run of the same inputs, as a person would."""
        dry = copy.copy(args)
        dry.dry_run, dry.yes = True, False
        with mock.patch.object(operations, "definition_file", return_value=self.definition), \
                mock.patch.object(operations, "guard_get", side_effect=self.reads(assignment, submissions)), \
                mock.patch.object(operations, "guard_post_policy"), \
                mock.patch.object(operations, "guard_hide_grades"), \
                mock.patch.object(operations, "guard_write"), \
                mock.patch("sys.stdout", io.StringIO()) as out:
            operations.grade_with_rubric(dry)
        args.expect_plan = json.loads(out.getvalue().splitlines()[0])["plan_digest"]
        return args

    def refusal(self, args, submissions=None):
        """The refusal text of a --yes run, with nothing sent. The digest given is wrong on
        purpose: a protected row is refused before any digest is compared."""
        args.expect_plan = "0" * 64
        with self.assertRaises(operations.OperationError) as caught:
            self.run_grade(args, submissions=submissions)
        self.assertNotIsInstance(caught.exception, operations.GuardUncertain)
        self.assertEqual(self.calls, [])
        return str(caught.exception)

    def run_grade(self, args, assignment=None, submissions=None, switch=None, fail_write=None,
                  restore=None, hide_fail=None, fail_with=None):
        if args.yes and getattr(args, "expect_plan", None) is None:
            self.approve(args, assignment, submissions)
        calls = self.calls = []
        def policy(course_id, assignment_id, policy, phase):
            calls.append(("post-policy", course_id, assignment_id, policy, phase))
            if switch and policy == "manual":
                raise switch
            if restore and policy == "automatic":
                raise restore
            return None if phase == "dry-run" else {"verification": "passed"}
        def hide(course_id, assignment_id, student_ids, phase):
            calls.append(("hide-grades", course_id, assignment_id, list(student_ids), phase))
            if hide_fail:
                raise hide_fail
            return None if phase == "dry-run" else {"verification": "passed"}
        def put(verb, path, body, phase, extra=None):
            calls.append((verb, path, body, phase))
            if fail_write and len([c for c in calls if c[0] == "put"]) == fail_write:
                raise fail_with or operations.OperationError("API Only guard failed: 500")
            return None if phase == "dry-run" else {"verification": "passed",
                "changes": [{"field": "posted_grade", "match": True},
                            {"field": "rubric_assessment._1", "match": True}]}
        with mock.patch.object(operations, "definition_file", return_value=self.definition), \
                mock.patch.object(operations, "guard_get", side_effect=self.reads(assignment, submissions)), \
                mock.patch.object(operations, "guard_post_policy", side_effect=policy), \
                mock.patch.object(operations, "guard_hide_grades", side_effect=hide), \
                mock.patch.object(operations, "guard_write", side_effect=put), \
                mock.patch("sys.stdout", io.StringIO()) as out:
            result = operations.grade_with_rubric(args)
        plan = json.loads(out.getvalue().splitlines()[0])
        return plan, result, calls


class TestGradeWithRubric(GradeFixtures, unittest.TestCase):
    def test_an_automatic_assignment_is_switched_to_manual_before_the_first_write(self):
        plan, result, calls = self.run_grade(self.args())
        self.assertEqual(plan["post_policy"]["switched_by_this_run"], True)
        self.assertIn("until you click Post grades", plan["student_visibility"])
        self.assertEqual(calls[0], ("post-policy", "12", "22", "manual", "yes"))
        self.assertEqual([c[0] for c in calls[1:]], ["put", "put"])
        self.assertEqual(result["students_written"], 2)
        self.assertEqual(result["grades_written"], 1)
        self.assertEqual(result["assessments_only"], 1)
        self.assertEqual(result["grades_not_yet_visible"], 1)
        self.assertIn("Post grades, then Graded", result["release"])
        self.assertEqual(result["post_policy"]["switched_by_this_run"], True)

    def test_a_definition_edited_after_the_dry_run_is_refused_with_nothing_sent(self):
        approved = self.approve(self.args()).expect_plan              # approved: DEFINITION
        args = self.args(definition=self.ALL_GRADED)
        args.expect_plan = approved
        with self.assertRaises(operations.OperationError) as caught:
            self.run_grade(args)
        self.assertNotIsInstance(caught.exception, operations.GuardUncertain)
        self.assertIn("not the plan that was approved", str(caught.exception))
        self.assertEqual(self.calls, [])

    def test_a_score_that_appears_between_the_dry_run_and_yes_is_refused_before_the_switch(self):
        args = self.approve(self.args())
        with self.assertRaises(operations.OperationError) as caught:
            self.run_grade(args, submissions={5: self.submission(5, score=7.0, matches=True)})
        self.assertIn("not the plan that was approved", str(caught.exception))
        self.assertEqual(self.calls, [])                  # no post-policy switch, hide or write

    def test_the_yes_run_prints_the_digest_its_dry_run_printed(self):
        dry, _, _ = self.run_grade(self.args(dry_run=True))
        yes, _, _ = self.run_grade(self.args())
        self.assertEqual(len(dry["plan_digest"]), 64)
        self.assertEqual(yes["plan_digest"], dry["plan_digest"])

    def test_an_entry_with_a_grade_writes_both_and_an_entry_without_writes_criteria_only(self):
        _, _, calls = self.run_grade(self.args())
        _, path, body, phase = calls[1]
        self.assertEqual(path, "courses/12/assignments/22/submissions/4"
                               "?include[]=rubric_assessment&include[]=user")
        self.assertEqual(body, {"submission": {"posted_grade": 14},
                                "rubric_assessment": {"_1": {"points": 8, "comments": "Clear thesis."},
                                                      "_2": {"points": 6}, "_3": {"points": 5}}})
        self.assertEqual(phase, "yes")
        _, path, body, _ = calls[2]
        self.assertIn("/submissions/5?", path)
        self.assertEqual(body, {"rubric_assessment": {"_1": {"points": 10}}})

    def test_the_dry_run_reports_totals_grades_visibility_and_current_state_and_writes_nothing_live(self):
        plan, result, calls = self.run_grade(self.args(dry_run=True, replace=True),
                                       submissions={4: self.submission(4, {"_1": {"points": 3.0}})})
        self.assertIsNone(result)
        self.assertEqual(plan["phase"], "dry-run")
        self.assertTrue(all(c[-1] == "dry-run" for c in calls))
        first, second = plan["grades"]
        self.assertEqual((first["criterion_total"], first["grade"]), (14, 14))   # _3 excluded
        self.assertNotIn("difference", first)
        self.assertEqual(first["excluded_from_total"], ["_3"])
        self.assertEqual(first["points_possible"], 20)
        self.assertEqual(first["student_name"], "Student 4")
        self.assertTrue(first["existing_assessment"])
        self.assertIsNone(first["posted_at"])
        self.assertEqual(first["current_grade"]["score"], None)
        self.assertTrue(first["speedgrader_url"].endswith("speed_grader?assignment_id=22&student_id=4"))
        self.assertIsNone(second["grade"])
        self.assertFalse(second["existing_assessment"])

    def test_a_stated_grade_that_is_not_the_sum_is_written_and_labelled(self):
        definition = {"grades": [{"student_id": 4, "grade": 12,
                                  "criteria": {"_1": {"points": 8}, "_2": {"points": 6}}}]}
        plan, _, calls = self.run_grade(self.args(definition=definition))
        self.assertEqual(plan["grades"][0]["difference"], -2)
        self.assertEqual(calls[1][2]["submission"], {"posted_grade": 12})
        extra = {"grades": [{"student_id": 4, "grade": 25, "criteria": {"_1": {"points": 8}}}]}
        plan, _, _ = self.run_grade(self.args(definition=extra))
        self.assertEqual(plan["grades"][0]["difference"], 17)          # extra credit is allowed

    def test_keep_post_policy_skips_the_switch_and_says_everything_will_be_visible(self):
        plan, result, calls = self.run_grade(self.args(keep=True))
        self.assertEqual(plan["post_policy"], {"before": "automatic", "during": "automatic",
                                               "switched_by_this_run": False, "restored_after": False})
        self.assertIn("visible to its student when written", plan["student_visibility"])
        self.assertNotIn("post-policy", [c[0] for c in calls])
        self.assertEqual(result["grades_not_yet_visible"], 0)
        self.assertIn("posted automatically", result["release"])

    def test_an_assignment_already_manual_is_left_alone(self):
        plan, _, calls = self.run_grade(self.args(), assignment=dict(self.ASSIGNMENT, post_manually=True))
        self.assertEqual(plan["post_policy"], {"before": "manual", "during": "manual",
                                               "switched_by_this_run": False, "restored_after": False})
        self.assertNotIn("post-policy", [c[0] for c in calls])

    def test_a_switch_the_guard_refuses_or_cannot_prove_ends_the_run_before_any_write(self):
        for failure in (operations.OperationError("API Only guard failed: Canvas refused"),
                        operations.GuardUncertain("WRITE STATUS UNCERTAIN: post_manually")):
            puts = []
            with mock.patch.object(operations, "definition_file", return_value=self.DEFINITION), \
                    mock.patch.object(operations, "guard_get", side_effect=self.reads()), \
                    mock.patch.object(operations, "guard_post_policy", side_effect=failure), \
                    mock.patch.object(operations, "guard_write", side_effect=lambda *a, **k: puts.append(a)), \
                    mock.patch("sys.stdout", io.StringIO()):
                with self.assertRaises(type(failure)):
                    operations.grade_with_rubric(self.approve(self.args()))
            self.assertEqual(puts, [])

    def test_refusals_happen_before_any_write(self):
        fifty_one = {"grades": [{"student_id": n, "criteria": {"_1": {"points": 1}}} for n in range(1, 52)]}
        cases = [
            (dict(self.ASSIGNMENT, rubric=[]), None, None, "no attached Canvas rubric"),
            (dict(self.ASSIGNMENT, use_rubric_for_grading=True), None, None, "use_rubric_for_grading"),
            (None, {"grades": [{"student_id": 4, "criteria": {"_9": {"points": 1}}}]}, None, "_9"),
            (None, {"grades": [{"student_id": 4, "criteria": {"_1": {"points": 11}}}]}, None, "exceeds"),
            (None, {"grades": [{"student_id": 4, "grade": -1, "criteria": {"_1": {"points": 1}}}]}, None, "non-negative"),
            (None, {"grades": [{"student_id": 4, "criteria": {"_1": {"points": 1}}},
                               {"student_id": 4, "criteria": {"_1": {"points": 1}}}]}, None, "repeats"),
            (None, {"grades": []}, None, "non-empty"),
            (None, fifty_one, None, "50 students"),
            (None, {"student_id": 4, "criteria": {"_1": {"points": 1}}}, None, "wrap this entry"),
            (None, {"grades": [{"student_id": 4, "grade": 14, "criteria": {"_1": {"points": 8}}}]},
             {4: self.submission(4, {"_1": {"points": 8.0}}, score=12.0)}, "already has score 12.0"),
        ]
        for assignment, definition, submissions, message in cases:
            with self.subTest(message=message):
                with self.assertRaises(operations.OperationError) as caught:
                    self.run_grade(self.args(definition=definition), assignment=assignment, submissions=submissions)
                self.assertIn(message, str(caught.exception))
                self.assertNotIsInstance(caught.exception, operations.GuardUncertain)

    def test_a_criteria_only_entry_on_a_student_already_scored_replaces_nothing_and_is_allowed(self):
        definition = {"grades": [{"student_id": 4, "criteria": {"_1": {"points": 9}}}]}
        plan, result, calls = self.run_grade(self.args(definition=definition),
                                       submissions={4: self.submission(4, score=12.0)})
        self.assertEqual(result["assessments_only"], 1)
        self.assertEqual([c for c in calls if c[0] == "put"][-1][2], {"rubric_assessment": {"_1": {"points": 9}}})
        self.assertEqual(plan["grades"][0]["current_grade"]["score"], 12.0)
        self.assertNotIn("replaces", plan["grades"][0])

    ASSESSED = {"_1": {"points": 8.0, "comments": "Entered by hand.", "rating_id": "r1"},
                "_2": {"points": 6.0}}

    def test_a_criteria_only_entry_over_an_existing_assessment_is_refused_unless_asked(self):
        definition = {"grades": [{"student_id": 4, "criteria": {"_1": {"points": 9}}}]}
        held = {4: self.submission(4, self.ASSESSED, score=12.0)}
        message = self.refusal(self.args(definition=definition), held)
        self.assertIn("student 4", message)
        self.assertIn("rubric assessment (2 criteria)", message)
        self.assertIn("--replace-existing", message)
        restated = {"grades": [{"student_id": 4, "criteria": {"_1": {"points": 9}, "_2": {"points": 6}}}]}
        plan, result, calls = self.run_grade(self.args(definition=restated, replace=True), submissions=held)
        self.assertEqual(result["assessments_only"], 1)
        self.assertEqual(plan["grades"][0]["replaces"]["assessment"],
                         {"_1": {"points": 8.0, "comments": "Entered by hand."}, "_2": {"points": 6.0, "comments": None}})
        self.assertEqual([c for c in calls if c[0] == "put"][-1][2],
                         {"rubric_assessment": {"_1": {"points": 9}, "_2": {"points": 6}}})

    def test_replacing_an_assessment_must_name_every_criterion_it_holds(self):
        """Canvas replaces the WHOLE assessment (rubric_association.rb#assess builds it only from
        the criteria sent), so an entry that omits one deletes its points and comments."""
        definition = {"grades": [{"student_id": 4, "criteria": {"_1": {"points": 9}}},
                                 {"student_id": 5, "criteria": {"_1": {"points": 9}, "_2": {"points": 1}}},
                                 {"student_id": 6, "criteria": {"_1": {"points": 9}}}]}
        held = {4: self.submission(4, self.ASSESSED),                                  # holds _1 _2
                5: self.submission(5, {"_1": {"points": 1.0}, "_2": {"points": 2.0}, "_3": {"points": 3.0}}),
                6: self.submission(6)}                                                 # holds nothing
        for phase in (False, True):
            with self.subTest(dry_run=phase):
                args = self.args(dry_run=phase, definition=definition, replace=True)
                args.expect_plan = "0" * 64
                with self.assertRaises(operations.OperationError) as caught:
                    self.run_grade(args, submissions=held)
                message = str(caught.exception)
                self.assertNotIsInstance(caught.exception, operations.GuardUncertain)
                self.assertIn("student 4 would lose _2", message)
                self.assertIn("student 5 would lose _3", message)
                self.assertNotIn("student 6", message)
                self.assertIn("replaces the whole assessment", message)
                self.assertEqual([c for c in self.calls if c[0] in ("put", "post-policy", "hide-grades")], [])

    def test_a_group_assignment_graded_as_a_group_is_refused_before_any_write(self):
        """Canvas applies a grade and an assessment to every member of the group unless the
        assignment grades students individually (abstract_assignment.rb#grade_student,
        rubric_association.rb#assess), and this tool only reads the named student's submission."""
        for group in ({"group_category_id": 5}, {"group_category_id": 5, "grade_group_students_individually": False},
                      {"group_category_id": 5, "grade_group_students_individually": None}):
            with self.subTest(group=group):
                with self.assertRaises(operations.OperationError) as caught:
                    self.run_grade(self.args(dry_run=True), assignment=dict(self.ASSIGNMENT, **group))
                self.assertNotIsInstance(caught.exception, operations.GuardUncertain)
                self.assertIn("every member of the group", str(caught.exception))
                self.assertEqual([c for c in self.calls if c[0] in ("put", "post-policy", "hide-grades")], [])
        for allowed in ({"group_category_id": 5, "grade_group_students_individually": True},
                        {"group_category_id": None, "grade_group_students_individually": False}, {}):
            with self.subTest(allowed=allowed):
                _, result, _ = self.run_grade(self.args(), assignment=dict(self.ASSIGNMENT, **allowed))
                self.assertEqual(result["students_written"], 2)

    def test_every_protected_student_is_listed_in_one_refusal(self):
        definition = {"grades": [{"student_id": 4, "criteria": {"_1": {"points": 9}}},
                                 {"student_id": 5, "grade": 10, "criteria": {"_1": {"points": 10}}}]}
        held = {4: self.submission(4, self.ASSESSED), 5: dict(self.submission(5, score=3.0, matches=True), grader_id=77)}
        message = self.refusal(self.args(definition=definition), held)
        self.assertIn("student 4 already has a rubric assessment", message)
        self.assertIn("student 5 already has score 3.0", message)
        self.assertIn("entered by a person", message)
        self.assertIn("put courses/12/assignments/22/submissions/4", message)    # the one-grade alternative
        self.assertIn("to leave them as they are, remove those students' entries from the definition "
                      "and run the dry run again", message)                     # the usual way out

    def test_an_excused_submission_is_refused_with_and_without_the_flag(self):
        for definition in ({"grades": [{"student_id": 4, "grade": 14, "criteria": {"_1": {"points": 8}}}]},
                           {"grades": [{"student_id": 4, "criteria": {"_1": {"points": 8}}}]}):
            for replace in (False, True):
                with self.subTest(grade=definition["grades"][0].get("grade"), replace=replace):
                    excused = {4: dict(self.submission(4), excused=True)}      # score null
                    message = self.refusal(self.args(definition=definition, replace=replace), excused)
                    self.assertIn("student 4 is excused", message)
                    self.assertIn("un-excuse", message)
                    self.assertIn("remove those students' entries", message)

    def test_a_grade_a_person_entered_before_a_resubmission_is_refused_and_replaced_only_when_asked(self):
        stale = {4: dict(self.submission(4, score=18.0, matches=False), grader_id=77)}
        definition = {"grades": [{"student_id": 4, "grade": 14, "criteria": {"_1": {"points": 8}}}]}
        self.assertIn("entered by a person", self.refusal(self.args(definition=definition), stale))
        plan, result, calls = self.run_grade(self.args(definition=definition, replace=True), submissions=stale)
        row = plan["grades"][0]
        self.assertEqual((row["replaces"]["score"], row["replaces"]["entered_by_person"]), (18.0, True))
        self.assertEqual(sorted(row["replaces"]), ["assessment", "entered_by_person", "grade", "graded_at", "score"])
        self.assertNotIn("replaces_score", row)         # Canvas did not enter it
        self.assertEqual([c for c in calls if c[0] == "put"][-1][2]["submission"], {"posted_grade": 14})
        self.assertEqual(result["grades_written"], 1)

    def test_only_a_null_or_non_positive_number_is_canvas_and_anything_else_fails_closed_as_a_person(self):
        definition = {"grades": [{"student_id": 4, "grade": 14, "criteria": {"_1": {"points": 8}}}]}
        for grader in (None, 0, -17, 0.0, -1.5):
            with self.subTest(canvas=grader):
                canvas = {4: dict(self.submission(4, score=0.0, matches=False), grader_id=grader)}
                plan, result, _ = self.run_grade(self.args(definition=definition), submissions=canvas)
                self.assertEqual(result["grades_written"], 1)
                self.assertIn("Canvas entered it", plan["grades"][0]["replaces_score"]["why"])
                self.assertNotIn("replaces", plan["grades"][0])
        for person in (1, 77, 7.0, "42", True, False, {"id": 7}, float("nan")):
            with self.subTest(person=person):
                with self.assertRaises(operations.OperationError):
                    self.run_grade(self.args(definition=definition),
                                   submissions={4: dict(self.submission(4, score=0.0, matches=False), grader_id=person)})

    def test_a_score_canvas_says_predates_the_submission_is_graded_and_labelled(self):
        # Observed 2026-11-28: a missing-work zero (grader_id null) left on a late submission.
        stale = self.submission(4, score=0.0, matches=False)
        stale["graded_at"] = "2026-11-07T05:10:53Z"
        definition = {"grades": [{"student_id": 4, "grade": 14, "criteria": {"_1": {"points": 8}}}]}
        plan, result, calls = self.run_grade(self.args(definition=definition), submissions={4: stale})
        self.assertEqual([c for c in calls if c[0] == "put"][-1][2]["submission"], {"posted_grade": 14})
        self.assertEqual(result["grades_written"], 1)
        self.assertEqual(plan["grades"][0]["replaces_score"]["score"], 0.0)
        self.assertEqual(plan["grades"][0]["replaces_score"]["graded_at"], "2026-11-07T05:10:53Z")
        self.assertEqual(plan["grades"][0]["replaces_score"]["why"],
                         "Canvas entered it automatically (e.g. missing work) before the current submission")

    def late_zero(self, graded_at, score=0.0):
        return dict(self.submission(4, score=score, matches=True), late=True, graded_at=graded_at,
                    submitted_at="2026-11-10T19:05:03Z")

    def test_a_zero_recorded_before_a_late_submission_is_graded(self):
        definition = {"grades": [{"student_id": 4, "grade": 14, "criteria": {"_1": {"points": 8}}}]}
        plan, result, _ = self.run_grade(self.args(definition=definition),
                                         submissions={4: self.late_zero("2026-11-07T05:10:53Z")})
        self.assertEqual(result["grades_written"], 1)
        self.assertEqual(plan["grades"][0]["replaces_score"]["score"], 0.0)
        self.assertEqual(plan["grades"][0]["replaces_score"]["why"],
                         "Canvas entered it automatically (e.g. missing work) as a zero before this late submission arrived")
        person = dict(self.late_zero("2026-11-07T05:10:53Z"), grader_id=77)      # a person's zero is theirs
        with self.assertRaises(operations.OperationError):
            self.run_grade(self.args(definition=definition), submissions={4: person})
        date_only = dict(self.late_zero("2026-11-07"))      # no zone: names no instant, refused
        with self.assertRaises(operations.OperationError):
            self.run_grade(self.args(definition=definition), submissions={4: date_only})

    def test_a_zero_entered_after_the_late_work_arrived_is_refused(self):
        definition = {"grades": [{"student_id": 4, "grade": 14, "criteria": {"_1": {"points": 8}}}]}
        for case in (self.late_zero("2026-11-12T09:00:00Z"),            # graded after it arrived
                     self.late_zero("2026-11-07T05:10:53Z", score=5.0),  # not a zero
                     dict(self.late_zero("2026-11-07T05:10:53Z"), late=False)):
            with self.subTest(case=case):
                with self.assertRaises(operations.OperationError):
                    self.run_grade(self.args(definition=definition), submissions={4: case})

    def test_an_excused_submission_with_a_stale_score_is_still_refused(self):
        excused = dict(self.submission(4, score=0.0, matches=False), excused=True)
        definition = {"grades": [{"student_id": 4, "grade": 14, "criteria": {"_1": {"points": 8}}}]}
        with self.assertRaises(operations.OperationError):
            self.run_grade(self.args(definition=definition), submissions={4: excused})

    def test_a_score_that_matches_the_submission_is_still_refused(self):
        definition = {"grades": [{"student_id": 4, "grade": 14, "criteria": {"_1": {"points": 8}}}]}
        with self.assertRaises(operations.OperationError) as caught:
            self.run_grade(self.args(definition=definition),
                           submissions={4: self.submission(4, score=12.0, matches=True)})
        self.assertIn("already has score 12.0", str(caught.exception))

    def test_a_persons_grade_before_a_resubmission_still_reads_as_already_graded_for_review(self):
        """The state Canvas stores after a resubmission over a person's grade: workflow_state
        submitted (abstract_assignment.rb submission_attributes), the grade no longer matching,
        and the person's grader_id still on the score."""
        args = mock.Mock(course_id="12", student_id="34")
        args.assignment_id = "22"
        submission = {"id": 99, "user_id": 34, "workflow_state": "submitted", "score": 8.0, "grade": "8",
                      "graded_at": "2026-11-07T05:10:53Z", "grade_matches_current_submission": False,
                      "grader_id": 77, "attachments": [{"id": 7, "display_name": "essay.pdf"}]}
        with mock.patch.object(operations, "guard_get", side_effect=[{"object": {}}, {"object": submission}]), \
                mock.patch.object(operations, "guard_download_attachment", return_value={"path": "/private/file"}):
            result = operations.prepare_submission_review(args)
        self.assertIn("Already graded 8 at 2026-11-07T05:10:53Z: ask the instructor", result["next_step"])
        self.assertEqual(result["current_grade"]["grader_id"], 77)       # Codex can tell who entered it

    def test_a_canvas_entered_zero_after_a_resubmission_is_still_to_be_reviewed(self):
        args = mock.Mock(course_id="12", student_id="34")
        args.assignment_id = "22"
        submission = {"id": 99, "user_id": 34, "workflow_state": "submitted", "score": 0.0, "grade": "0",
                      "graded_at": "2026-11-07T05:10:53Z", "grade_matches_current_submission": False,
                      "grader_id": None, "attachments": [{"id": 7, "display_name": "essay.pdf"}]}
        with mock.patch.object(operations, "guard_get", side_effect=[{"object": {}}, {"object": submission}]), \
                mock.patch.object(operations, "guard_download_attachment", return_value={"path": "/private/file"}):
            result = operations.prepare_submission_review(args)
        self.assertNotIn("Already graded", result["next_step"])

    def test_a_stale_score_does_not_read_as_already_graded_for_review(self):
        args = mock.Mock(course_id="12", student_id="34")
        args.assignment_id = "22"
        submission = {"id": 99, "user_id": 34, "workflow_state": "graded", "score": 0.0, "grade": "0",
                      "graded_at": "2026-11-07T05:10:53Z", "grade_matches_current_submission": False,
                      "attachments": [{"id": 7, "display_name": "essay.pdf"}]}
        with mock.patch.object(operations, "guard_get", side_effect=[{"object": {}}, {"object": submission}]), \
                mock.patch.object(operations, "guard_download_attachment", return_value={"path": "/private/file"}):
            result = operations.prepare_submission_review(args)
        self.assertNotIn("Already graded", result["next_step"])
        self.assertIs(result["current_grade"]["grade_matches_current_submission"], False)

    def test_the_already_scored_refusal_names_the_guard_call_that_changes_a_grade(self):
        definition = {"grades": [{"student_id": 4, "grade": 14, "criteria": {"_1": {"points": 8}}}]}
        with self.assertRaises(operations.OperationError) as caught:
            self.run_grade(self.args(definition=definition),
                     submissions={4: self.submission(4, {"_1": {"points": 8.0}}, score=12.0)})
        self.assertIn("put courses/12/assignments/22/submissions/4", str(caught.exception))
        self.assertIn("graded_at", str(caught.exception))

    def test_the_auto_grading_refusal_names_both_remedy_commands(self):
        with self.assertRaises(operations.OperationError) as caught:
            self.run_grade(self.args(), assignment=dict(self.ASSIGNMENT, use_rubric_for_grading=True))
        text = str(caught.exception)
        self.assertIn('get "courses/12/rubrics/9?include[]=assignment_associations"', text)
        self.assertIn("put courses/12/rubric_associations/<ID>", text)
        self.assertIn('"use_for_grading": false', text)

    def test_a_bad_third_entry_writes_nothing_at_all(self):
        definition = {"grades": self.DEFINITION["grades"]
                      + [{"student_id": 6, "criteria": {"_1": {"points": 99}}}]}
        seen = []
        def record(*a, **k):
            seen.append(a)
        with mock.patch.object(operations, "definition_file", return_value=definition), \
                mock.patch.object(operations, "guard_get", side_effect=self.reads()), \
                mock.patch.object(operations, "guard_post_policy", side_effect=record), \
                mock.patch.object(operations, "guard_write", side_effect=record), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(operations.OperationError):
                operations.grade_with_rubric(self.args(definition=definition))
        self.assertEqual(seen, [])

    def test_a_canvas_failure_part_way_through_is_uncertain_and_counts(self):
        with self.assertRaises(operations.GuardUncertain) as caught:
            self.run_grade(self.args(), fail_write=2)
        self.assertIn("1 of 2", str(caught.exception))

    def test_an_unproved_write_part_way_through_still_says_how_far_it_got_and_what_was_done(self):
        """The guard exits 0 without proof (GuardUncertain from guard_command) on the 2nd student."""
        unproved = operations.GuardUncertain("API Only sent the write but did not prove it")
        with self.assertRaises(operations.GuardUncertain) as caught:
            self.run_grade(self.args(), fail_write=2, fail_with=unproved)
        message = str(caught.exception)
        self.assertIn("stopped after 1 of 2 students", message)
        self.assertIn("now on manual posting", message)
        self.assertIn("did not prove it", message)
        with self.assertRaises(operations.GuardUncertain) as caught:      # the very first write
            self.run_grade(self.args(), fail_write=1, fail_with=unproved)
        self.assertIn("stopped after 0 of 2 students", str(caught.exception))
        self.assertIn("now on manual posting", str(caught.exception))

    def test_a_criterion_the_live_rubric_no_longer_has_sends_the_instructor_to_speedgrader(self):
        stale = {"_1": {"points": 1.0}, "_9": {"points": 2.0}}
        definition = {"grades": [{"student_id": 4, "criteria": {"_1": {"points": 9}}}]}
        args = self.args(dry_run=True, definition=definition, replace=True)
        with self.assertRaises(operations.OperationError) as caught:
            self.run_grade(args, submissions={4: self.submission(4, stale)})
        message = str(caught.exception)
        self.assertIn("student 4", message)
        self.assertIn("rubric changed since", message)
        self.assertIn("SpeedGrader", message)
        self.assertNotIn("name every criterion", message)

    def test_a_grade_the_guard_did_not_prove_is_uncertain(self):
        seen = []
        def put(verb, path, body, phase, extra=None):
            seen.append(path)
            rows = [{"field": "rubric_assessment._1", "match": True}]
            if "submission" in body and len(seen) == 1:
                rows.append({"field": "posted_grade", "match": None})   # score not exposed
            elif "submission" in body:
                rows.append({"field": "posted_grade", "match": True})
            return {"verification": "passed", "changes": rows}
        with mock.patch.object(operations, "definition_file", return_value=self.DEFINITION), \
                mock.patch.object(operations, "guard_get", side_effect=self.reads()), \
                mock.patch.object(operations, "guard_post_policy", return_value={"verification": "passed"}), \
                mock.patch.object(operations, "guard_write", side_effect=put), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(operations.GuardUncertain) as caught:
                operations.grade_with_rubric(self.approve(self.args()))
        self.assertIn("student 4", str(caught.exception))
        self.assertIn("0 of 2", str(caught.exception))

    def test_when_every_entry_is_graded_the_assignment_goes_back_to_automatic(self):
        plan, result, calls = self.run_grade(self.args(definition=self.ALL_GRADED))
        self.assertEqual(plan["post_policy"], {"before": "automatic", "during": "manual",
                                               "switched_by_this_run": True, "restored_after": True})
        self.assertEqual(calls[-1], ("post-policy", "12", "22", "automatic", "yes"))
        self.assertIn("back on automatic posting", result["release"])

    def test_an_entry_without_a_grade_keeps_the_assignment_manual(self):
        # Source-confirmed: automatic posting shows an unposted submission with no score.
        plan, result, calls = self.run_grade(self.args())
        self.assertFalse(plan["post_policy"]["restored_after"])
        self.assertIn("1 entry carry criteria but no grade", plan["post_policy"]["left_manual_because"])
        self.assertNotIn("automatic", [c[3] for c in calls if c[0] == "post-policy"])
        self.assertIn("stays on manual posting", result["release"])

    def test_a_run_with_no_grades_says_everything_is_still_held(self):
        definition = {"grades": [{"student_id": 4, "criteria": {"_1": {"points": 8}}}]}
        _, result, _ = self.run_grade(self.args(definition=definition))
        self.assertEqual((result["grades_not_yet_visible"], result["assessments_not_yet_visible"]), (0, 1))
        self.assertNotIn("posted automatically", result["release"])
        self.assertIn("nothing is visible yet", result["release"])
        self.assertIn("stays on manual posting", result["release"])

    def test_a_refused_hide_after_the_switch_is_uncertain_not_a_refusal(self):
        posted = dict(self.submission(4, score=None), posted_at="2026-09-01T00:00:00Z")
        with self.assertRaises(operations.GuardUncertain) as caught:
            self.run_grade(self.args(), submissions={4: posted},
                           hide_fail=operations.OperationError("API Only guard failed: refused"))
        self.assertIn("manual posting", str(caught.exception))

    def test_a_refused_first_write_after_the_switch_is_uncertain_not_a_refusal(self):
        with self.assertRaises(operations.GuardUncertain) as caught:
            self.run_grade(self.args(), fail_write=1)
        self.assertIn("now on manual posting", str(caught.exception))

    def test_an_already_posted_submission_is_hidden_before_any_write(self):
        posted = dict(self.submission(4, score=None), posted_at="2026-09-01T00:00:00Z")
        plan, result, calls = self.run_grade(self.args(definition=self.ALL_GRADED), submissions={4: posted})
        self.assertEqual(plan["hidden_first"], ["4"])
        self.assertEqual([c[0] for c in calls], ["post-policy", "hide-grades", "put", "put", "post-policy"])
        self.assertEqual(calls[1], ("hide-grades", "12", "22", ["4"], "yes"))
        self.assertEqual(result["grades_not_yet_visible"], 2)
        self.assertEqual(result["already_visible"], 0)

    def test_nothing_is_hidden_when_the_assignment_stays_automatic(self):
        posted = dict(self.submission(4, score=None), posted_at="2026-09-01T00:00:00Z")
        plan, _, calls = self.run_grade(self.args(keep=True), submissions={4: posted})
        self.assertEqual(plan["hidden_first"], [])
        self.assertNotIn("hide-grades", [c[0] for c in calls])

    def test_a_failed_hide_on_a_manual_assignment_is_a_plain_refusal(self):
        posted = dict(self.submission(4, score=None), posted_at="2026-09-01T00:00:00Z")
        with self.assertRaises(operations.OperationError) as caught:
            self.run_grade(self.args(), assignment=dict(self.ASSIGNMENT, post_manually=True),
                           submissions={4: posted},
                           hide_fail=operations.OperationError("API Only guard failed: refused"))
        self.assertNotIsInstance(caught.exception, operations.GuardUncertain)

    def test_a_failed_restore_after_every_write_is_uncertain_and_says_it_is_still_manual(self):
        with self.assertRaises(operations.GuardUncertain) as caught:
            self.run_grade(self.args(definition=self.ALL_GRADED),
                           restore=operations.OperationError("API Only guard failed: x"))
        self.assertIn("still manual", str(caught.exception))
        self.assertIn("all 2 students were written", str(caught.exception))

    def test_a_dry_run_shows_the_hide_and_the_restore_and_writes_nothing(self):
        posted = dict(self.submission(4, score=None), posted_at="2026-09-01T00:00:00Z")
        _, result, calls = self.run_grade(self.args(dry_run=True, definition=self.ALL_GRADED),
                                          submissions={4: posted})
        self.assertIsNone(result)
        self.assertEqual([c[0] for c in calls], ["post-policy", "hide-grades", "put", "put", "post-policy"])
        self.assertTrue(all(c[-1] == "dry-run" for c in calls))

    def test_guard_post_policy_delegates_to_the_fixed_guard(self):
        completed = mock.Mock(return_value=mock.Mock(returncode=0, stdout='{"verification": "passed"}\n', stderr=""))
        with mock.patch.object(operations.subprocess, "run", completed), \
                mock.patch("sys.stdout", io.StringIO()):
            evidence = operations.guard_post_policy("12", "22", "manual", "yes")
        self.assertEqual(evidence["verification"], "passed")
        self.assertEqual(completed.call_args[0][0], [
            operations.GUARD, "post-policy", "--course-id", "12", "--assignment-id", "22",
            "manual", "-o", "json", "--yes"])


QUESTION = {"id": 789, "quiz_id": 5, "question_type": "multiple_choice_question",
            "points_possible": 2.0,
            "answers": [{"id": 1001, "text": "A", "weight": 100},
                        {"id": 1002, "text": "B", "weight": 0},
                        {"id": 1003, "text": "C", "weight": 0},
                        {"id": 1004, "text": "D", "weight": 0}]}
QUIZ = {"id": 5, "title": "Unit 2 Quiz", "quiz_type": "assignment", "assignment_id": 77,
        "points_possible": 10.0}
SUBMISSIONS = {"quiz_submissions": [
    {"id": 55, "user_id": 34, "attempt": 1, "score": 6.0, "workflow_state": "complete"},
    {"id": 56, "user_id": 35, "attempt": 2, "score": 8.0, "workflow_state": "complete"},
    {"id": 57, "user_id": 36, "attempt": 1, "score": 4.0, "workflow_state": "untaken"}]}
HISTORY = {
    "34": {"id": 900, "user_id": 34, "attempt": 1, "score": 6.0, "submission_history": [
        {"attempt": 1, "score": 6.0, "submission_data": [
            {"question_id": 789, "answer_id": 1003, "correct": False, "points": 0.0},
            {"question_id": 790, "answer_id": 2001, "correct": True, "points": 6.0}]}]},
    "35": {"id": 901, "user_id": 35, "attempt": 2, "score": 8.0, "submission_history": [
        {"attempt": 1, "score": 5.0, "submission_data": [
            {"question_id": 789, "answer_id": 1001, "correct": True, "points": 2.0}]},
        {"attempt": 2, "score": 8.0, "submission_data": [
            {"question_id": 789, "answer_id": 1001, "correct": True, "points": 2.0}]}]}}


def roster_then_lists(names):
    """all_items that answers the roster read with names and walks every other list for real."""
    real = operations.all_items
    return lambda path, list_key=None: names if "/users?" in path else real(path, list_key)


class TestGradeBatch(unittest.TestCase):
    ASSIGNMENT = {"id": 22, "points_possible": 20, "post_manually": True, "grading_type": "points"}

    def args(self, dry_run=False):
        args = Args()
        args.assignment_id, args.definition = "22", "unused"
        args.dry_run, args.yes, args.expect_plan, args.max_rows = dry_run, not dry_run, None, 100
        return args

    def sub(self, student_id, score=None, **fields):
        return dict({"user_id": student_id, "score": score, "entered_score": score, "grader_id": None, "excused": False,
                     "user": {"display_name": "Student %d" % student_id}}, **fields)

    def run_batch(self, rows, assignment=None, subs=None, yes=False, expect=None, fail_at=None,
                  fail_with=None, proved=True, max_rows=100):
        grades = {"grades": [{"student_id": s, "grade": g} for s, g in rows]}
        subs = subs if subs is not None else {s: self.sub(s) for s, _ in rows}
        sent = self.sent = []
        def read(path):
            if path == "courses/12/assignments/22":
                return {"object": dict(self.ASSIGNMENT, **(assignment or {}))}
            base = "courses/12/assignments/22/submissions?include[]=user_summary&per_page=100"
            self.assertTrue(path.startswith(base), path)         # the whole list, never one student
            page = int(path.partition("&page=")[2] or 1)
            everyone = list(subs.values())
            return {"items": everyone[2 * page - 2:2 * page],      # two to a page: every page is read
                    "next": base + "&page=%d" % (page + 1) if len(everyone) > 2 * page else None}
        def put(verb, path, body, phase, extra=None):
            sent.append((path, body, phase))
            if phase == "yes" and fail_at == len(sent):
                raise fail_with or operations.GuardUncertain("uncertain")
            return None if phase == "dry-run" else {"changes": [{"field": "posted_grade", "match": proved}]}
        args = self.args(dry_run=not yes)
        args.expect_plan, args.max_rows = expect, max_rows
        with mock.patch.object(operations, "definition_file", return_value=grades), \
                mock.patch.object(operations, "guard_get", side_effect=read), \
                mock.patch.object(operations, "guard_write", side_effect=put), \
                mock.patch("sys.stdout", io.StringIO()) as out:
            try:
                result = operations.grade_batch(args)
            finally:
                self.plan = (out.getvalue().splitlines() or ["{}"])[0]
        return json.loads(self.plan), result

    def refused(self, rows, text, **kw):
        with self.assertRaises(operations.OperationError) as caught:
            self.run_batch(rows, **kw)
        self.assertIn(text, str(caught.exception))
        self.assertEqual([s for s in self.sent if s[2] == "yes"], [])
        return str(caught.exception)

    def test_refusals_list_every_offending_row(self):
        self.refused([(4, 5), (4, 6)], "student 4")                       # duplicate
        message = self.refused([(4, 5), (9, 5)], "student 9 has no submission", subs={4: self.sub(4)})
        self.assertNotIn("student 4", message)
        for bad in (float("nan"), float("inf"), 1e308):                  # a refusal, never a traceback
            self.refused([(4, bad)], "student 4")
        self.run_batch([(4, 100)], assignment={"points_possible": 0})     # 100 passes on a 0-point assignment
        message = self.refused([(4, "5"), (5, -1), (6, 5.123), (7, True)], "student 7")
        for student in "456":
            self.assertIn("student %s" % student, message)
        message = self.refused([(4, 41), (5, 40), (6, 3)], "student 4")   # above 2 x 20
        self.assertNotIn("student 5", message)
        self.refused([(4, 101)], "student 4", assignment={"points_possible": 0})
        self.refused([(4, 5), (5, 5)], "limited to 1 rows; split the grades into runs of at most 1", max_rows=1)
        self.refused([(4, 5)], "between 1 and 100", max_rows=0)
        self.refused([(4, 5)], "between 1 and 100", max_rows=101)
        self.refused([(4, 5)], "points", assignment={"grading_type": "letter_grade"})
        self.refused([(4, 5)], "group assignment", assignment={"group_category_id": 3})

    def test_the_definition_has_one_to_fifty_exact_entries(self):
        for rows in ([], [(n, 1) for n in range(1, 102)]):
            self.refused(rows, "grades")
        with mock.patch.object(operations, "definition_file",
                               return_value={"grades": [{"student_id": 4, "grade": 1, "x": 1}]}), \
                mock.patch.object(operations, "guard_get", return_value={"object": self.ASSIGNMENT}):
            with self.assertRaises(operations.OperationError):
                operations.grade_batch(self.args(dry_run=True))

    def test_the_plan_table_names_rows_markers_and_visibility(self):
        subs = {4: self.sub(4, 12.0, grader_id=77), 5: self.sub(5, 9.5, excused=True),
                6: self.sub(6, 15.0), 7: self.sub(7)}
        plan, result = self.run_batch([(4, 14), (5, 9.5), (6, 15), (7, 22)], subs=subs)
        rows = {row["student_id"]: row for row in plan["rows"]}
        self.assertEqual((rows[4]["name"], rows[4]["entered_score"], rows[4]["grade"], rows[4]["out_of"]),
                         ("Student 4", 12.0, 14, 20))
        self.assertEqual(rows[4]["markers"], ["entered_by_person"])
        self.assertEqual(rows[5]["markers"], ["excused: will be un-excused"])    # never "already"
        self.assertEqual(rows[6]["markers"], ["already"])
        self.assertEqual((rows[7]["entered_score"], rows[7]["markers"]), (None, ["extra"]))
        self.assertEqual([s[0].split("/submissions/")[1][0] for s in self.sent], ["4", "5", "7"])
        self.assertEqual(len(plan["plan_digest"]), 64)
        self.assertEqual(plan["visibility"], "hidden until the instructor posts grades")
        plan, _ = self.run_batch([(4, 1)], assignment={"post_manually": False})
        self.assertEqual(plan["visibility"], "students see these scores as soon as they are written")

    def test_the_plan_carries_whole_class_statistics_from_the_full_list(self):
        subs = {4: self.sub(4, 10.0), 5: self.sub(5, 99.0, excused=True), 6: self.sub(6, 20.0),
                7: self.sub(7), 8: self.sub(8)}
        plan, _ = self.run_batch([(4, 16), (7, 8)], subs=subs)
        self.assertEqual(plan["class"]["before"], {"graded": 2, "mean": 15.0, "stdev": 5.0, "min": 10.0, "max": 20.0})
        self.assertEqual(plan["class"]["after"], {"graded": 3, "mean": 14.67, "stdev": 4.99, "min": 8, "max": 20.0})
        self.assertEqual(plan["class"]["ungraded_after"], 1)            # student 8 only; 5 is excused
        self.assertEqual(plan["max_rows"], 100)
        plan, _ = self.run_batch([(4, 16)], subs={4: self.sub(4)})
        self.assertEqual((plan["class"]["before"]["stdev"], plan["class"]["before"]["mean"]), (None, None))
        self.assertIsNone(plan["class"]["after"]["stdev"])

    def test_the_test_student_is_ignored_everywhere(self):
        fake = self.sub(9, 50.0, user={"display_name": "Test Student", "fake_student": True})
        subs = {4: self.sub(4, 10.0), 9: fake, 5: self.sub(5)}
        plan, _ = self.run_batch([(4, 16)], subs=subs)
        self.assertEqual(plan["class"]["before"]["graded"], 1)
        self.assertEqual((plan["class"]["after"]["graded"], plan["class"]["ungraded_after"]), (1, 1))
        self.refused([(4, 16), (9, 5)], "student 9 has no submission", subs=subs)

    def test_after_statistics_follow_excusals_in_and_out_of_the_batch(self):
        subs = {4: self.sub(4, 10.0, excused=True), 5: self.sub(5, excused=True), 6: self.sub(6, 20.0)}
        plan, _ = self.run_batch([(4, 16)], subs=subs)      # 4 is un-excused by the write; 5 stays excused
        self.assertEqual(plan["class"]["before"]["graded"], 1)
        self.assertEqual(plan["class"]["after"]["graded"], 2)
        self.assertEqual(plan["class"]["ungraded_after"], 0)

    def test_a_null_grade_clears_that_students_score(self):
        subs = {4: self.sub(4, 12.0), 5: self.sub(5), 6: self.sub(6, 20.0), 7: self.sub(7, 8.0)}
        plan, _ = self.run_batch([(4, None), (5, None)], subs=subs)
        rows = {row["student_id"]: row for row in plan["rows"]}
        self.assertEqual((rows[4]["grade"], rows[4]["entered_score"], rows[4]["markers"]), (None, 12.0, ["cleared"]))
        self.assertEqual(rows[5]["markers"], ["cleared", "already"])          # nothing to clear
        self.assertEqual([s[0].split("/submissions/")[1][0] for s in self.sent], ["4"])
        self.assertEqual(plan["class"]["after"]["graded"], 2)                  # 6 and 7 stay graded
        self.assertEqual(plan["class"]["ungraded_after"], 2)                   # 4 and 5
        digest = plan["plan_digest"]
        self.run_batch([(4, None), (5, None)], subs=subs, yes=True, expect=digest)
        self.assertEqual(self.sent, [("courses/12/assignments/22/submissions/4?include[]=user",
                                      {"submission": {"posted_grade": ""}}, "yes")])
        _, result = self.run_batch([(5, None)], subs=subs)
        self.assertEqual(result["result"], "ALREADY IN PLACE")

    def test_clearing_an_excused_student_is_refused(self):
        self.refused([(4, None)], "student 4 is excused; un-excuse in Canvas first",
                     subs={4: self.sub(4, excused=True)})

    def test_the_before_value_is_the_entered_score_not_the_penalised_one(self):
        late = {"score": 9.0, "entered_score": 10.0, "late": True}       # a 1 point late penalty
        plan, _ = self.run_batch([(4, 10)], subs={4: self.sub(4, **late)})
        self.assertEqual(plan["rows"][0]["entered_score"], 10.0)
        self.assertEqual(plan["rows"][0]["markers"], ["already"])
        self.assertEqual(self.sent, [])
        plan, _ = self.run_batch([(4, 10)], subs={4: self.sub(4, score=8.1, entered_score=9.0, late=True)})
        self.assertEqual((plan["rows"][0]["entered_score"], plan["rows"][0]["markers"]), (9.0, []))
        self.assertEqual(len(self.sent), 1)

    def test_class_statistics_use_entered_scores(self):
        subs = {4: self.sub(4, score=9.0, entered_score=10.0), 5: self.sub(5, score=18.0, entered_score=20.0)}
        plan, _ = self.run_batch([(4, 12)], subs=subs)
        self.assertEqual(plan["class"]["before"]["mean"], 15.0)
        self.assertEqual(plan["class"]["after"]["mean"], 16.0)

    def test_a_missing_entered_score_falls_back_to_score_and_says_so(self):
        sub = self.sub(4, 9.0)
        del sub["entered_score"]
        plan, _ = self.run_batch([(4, 10)], subs={4: sub})
        self.assertEqual((plan["rows"][0]["entered_score"], plan["rows"][0]["markers"]),
                         (9.0, ["late_penalty_unknown"]))

    def test_max_rows_is_bound_into_the_digest(self):
        self.assertNotEqual(self.run_batch([(4, 5)])[0]["plan_digest"],
                            self.run_batch([(4, 5)], max_rows=30)[0]["plan_digest"])

    def test_every_row_already_in_place_sends_nothing(self):
        for yes in (False, True):
            subs, expect = {4: self.sub(4, 7.004)}, None
            if yes:
                expect = self.run_batch([(4, 7)], subs=subs)[0]["plan_digest"]
            plan, result = self.run_batch([(4, 7)], subs=subs, yes=yes, expect=expect)
            self.assertEqual(result["result"], "ALREADY IN PLACE")
            self.assertEqual(self.sent, [])

    def test_a_score_that_changes_after_the_dry_run_refuses_yes_before_any_write(self):
        digest = self.run_batch([(4, 5), (5, 5)])[0]["plan_digest"]
        self.refused([(4, 5), (5, 5)], "not the plan that was approved", yes=True, expect=digest,
                     subs={4: self.sub(4), 5: self.sub(5, 3.0)})
        self.assertEqual(self.sent, [])

    def test_a_happy_yes_run_writes_one_posted_grade_per_row(self):
        digest = self.run_batch([(4, 5), (5, 6)])[0]["plan_digest"]
        _, result = self.run_batch([(4, 5), (5, 6)], yes=True, expect=digest)
        self.assertEqual(self.sent, [
            ("courses/12/assignments/22/submissions/4?include[]=user", {"submission": {"posted_grade": 5}}, "yes"),
            ("courses/12/assignments/22/submissions/5?include[]=user", {"submission": {"posted_grade": 6}}, "yes")])
        self.assertEqual(result["rows_written"], 2)

    def test_a_partial_failure_reports_each_row_and_is_uncertain(self):
        rows = [(4, 5), (5, 6), (6, 7)]
        digest = self.run_batch(rows)[0]["plan_digest"]
        with self.assertRaises(operations.GuardUncertain) as caught:
            self.run_batch(rows, yes=True, expect=digest, fail_at=2)
        message = str(caught.exception)
        self.assertTrue(message.startswith("grade-batch stopped; applied: 4; failed (uncertain): 5; "
                                           "not attempted: 6; "), message)
        self.assertEqual(len(self.sent), 2)
        with self.assertRaises(operations.GuardUncertain):          # an unproved read-back is uncertain too
            self.run_batch(rows, yes=True, expect=digest, proved=False)

    def test_a_first_write_refused_outright_is_an_ordinary_refusal(self):
        digest = self.run_batch([(4, 5)])[0]["plan_digest"]
        with self.assertRaises(operations.OperationError) as caught:
            self.run_batch([(4, 5)], yes=True, expect=digest, fail_at=1,
                           fail_with=operations.OperationError("API Only guard failed: 422"))
        self.assertNotIsInstance(caught.exception, operations.GuardUncertain)


class QuizRegradeFixtures(object):
    """Shared fixtures for the regrade tests. A plain mixin, not a TestCase: subclassing a
    TestCase would rerun every inherited test under the child's name."""

    def args(self, dry_run=True):
        args = Args()
        args.definition, args.dry_run, args.yes = "unused", dry_run, not dry_run
        return args

    def reads(self, path, list_key=None):
        if path.startswith("courses/12/quizzes/5/questions/789"):
            return {"object": QUESTION}
        if path == "courses/12/quizzes/5":
            return {"object": QUIZ}
        if path == "courses/12/quizzes/5/submissions?per_page=100" and list_key == "quiz_submissions":
            return {"items": SUBMISSIONS["quiz_submissions"], "next": None}
        if path.startswith("courses/12/assignments/77/submissions/"):
            return {"object": HISTORY[path.split("/")[5].split("?")[0]]}
        if path == "courses/12":
            return {"object": {"id": 12}}
        raise AssertionError("unexpected read %r" % path)

    def plan(self, definition=None):
        definition = definition or {"quiz_id": 5, "question_id": 789,
                                    "correct_answer_ids": [1003, 1004]}
        names = [{"id": 34, "name": "Jordan Lee", "sortable_name": "Lee, Jordan"},
                 {"id": 35, "name": "Casey Kim", "sortable_name": "Kim, Casey"}]
        with mock.patch.object(operations, "definition_file", return_value=definition), \
                mock.patch.object(operations, "guard_get", side_effect=self.reads), \
                mock.patch.object(operations, "all_items", side_effect=roster_then_lists(names)):
            return operations.regrade_plan(self.args())



class TestQuizRegradePlan(QuizRegradeFixtures, unittest.TestCase):
    """The read side: what would change, before anything is sent."""

    def test_the_plan_names_every_attempt_and_both_directions_of_the_delta(self):
        _, _, _, question, rows, changed = self.plan()
        self.assertEqual(question["id"], 789)
        # the untaken submission is never a candidate
        self.assertEqual([row["user_id"] for row in rows], [34, 35])
        gained, lost = rows[0], rows[1]
        self.assertEqual((gained["name"], gained["attempt"], gained["old_points"],
                          gained["new_points"], gained["delta"], gained["expected_score"]),
                         ("Jordan Lee", 1, 0.0, 2.0, 2.0, 8.0))
        # C and D are now correct, so A is not: this student loses the points
        self.assertEqual((lost["name"], lost["attempt"], lost["old_points"],
                          lost["new_points"], lost["delta"], lost["expected_score"]),
                         ("Casey Kim", 2, 2.0, 0.0, -2.0, 6.0))
        self.assertEqual(len(changed), 2)

    def test_the_new_answer_key_keeps_every_answer_and_only_changes_the_weights(self):
        answers = operations.regrade_answer_key(QUESTION, ["1003", "1004"])
        self.assertEqual(answers, [{"id": 1001, "text": "A", "weight": 0},
                                   {"id": 1002, "text": "B", "weight": 0},
                                   {"id": 1003, "text": "C", "weight": 100},
                                   {"id": 1004, "text": "D", "weight": 100}])

    def test_an_unsupported_question_type_is_refused_before_anything_is_read_back(self):
        with self.assertRaises(operations.OperationError) as caught:
            operations.regrade_answer_key(dict(QUESTION, question_type="essay_question"),
                                          ["1003"])
        self.assertEqual(str(caught.exception),
                         "regrade supports multiple_choice_question and true_false_question; "
                         "question 789 is essay_question")

    def test_an_answer_that_is_not_on_the_question_is_refused(self):
        with self.assertRaises(operations.OperationError) as caught:
            operations.regrade_answer_key(QUESTION, ["9999"])
        self.assertEqual(str(caught.exception),
                         "answer 9999 is not an answer of question 789 "
                         "(available: 1001, 1002, 1003, 1004)")

    def test_a_quiz_that_is_not_a_graded_classic_quiz_is_refused(self):
        def reads(path, list_key=None):
            return {"object": dict(QUIZ, quiz_type="practice_quiz", assignment_id=None)}
        with mock.patch.object(operations, "definition_file",
                               return_value={"quiz_id": 5, "question_id": 789,
                                             "correct_answer_ids": [1003]}), \
                mock.patch.object(operations, "guard_get", side_effect=reads):
            with self.assertRaises(operations.OperationError) as caught:
                operations.regrade_plan(self.args())
        self.assertIn("only a graded classic quiz", str(caught.exception))
        self.assertIn("New Quizzes", str(caught.exception))

    def test_the_definition_takes_ids_only_and_refuses_anything_else(self):
        for bad in ({"quiz_id": 5, "question_id": 789, "correct_answer_ids": ["C"]},
                    {"quiz_id": 5, "question_id": 789, "correct_answer_ids": []},
                    {"quiz_id": 5, "question_id": 789, "correct_answer_ids": [1003, 1003]},
                    {"quiz_id": 5, "question_id": 789, "correct_answer_ids": [1003],
                     "comment": "hi"}):
            with self.assertRaises(operations.OperationError):
                operations.regrade_definition(bad)

    def test_the_submission_list_envelope_is_read_as_a_list_by_api_only(self):
        pages = {"courses/12/quizzes/5/submissions?per_page=100":
                 {"items": SUBMISSIONS["quiz_submissions"][:2], "next": "/api/v1/courses/12/quizzes/5/submissions?page=2"},
                 "/api/v1/courses/12/quizzes/5/submissions?page=2":
                 {"items": SUBMISSIONS["quiz_submissions"][2:], "next": None}}
        with mock.patch.object(operations, "guard_get", side_effect=lambda path, list_key=None: pages[path]) as get:
            found = operations.quiz_submissions("12", "5")
        self.assertEqual([row["id"] for row in found], [55, 56, 57])
        self.assertEqual(get.call_args_list, [mock.call(path, "quiz_submissions") for path in pages])

    def test_more_attempts_than_the_cap_is_refused_before_any_write(self):
        many = {"quiz_submissions": [
            dict(SUBMISSIONS["quiz_submissions"][0], id=100 + n, user_id=100 + n)
            for n in range(operations.QUIZ_REGRADE_LIMIT + 1)]}
        history = {"attempt": 1, "score": 6.0, "submission_history": [
            {"attempt": 1, "score": 6.0, "submission_data": [
                {"question_id": 789, "answer_id": 1003, "points": 0.0}]}]}

        def reads(path, list_key=None):
            if path == "courses/12/quizzes/5/submissions?per_page=100" and list_key == "quiz_submissions":
                return {"items": many["quiz_submissions"], "next": None}
            if path.startswith("courses/12/assignments/77/submissions/"):
                return {"object": history}
            return self.reads(path, list_key)

        with mock.patch.object(operations, "definition_file",
                               return_value={"quiz_id": 5, "question_id": 789,
                                             "correct_answer_ids": [1003, 1004]}), \
                mock.patch.object(operations, "guard_get", side_effect=reads), \
                mock.patch.object(operations, "guard_write") as write:
            with self.assertRaises(operations.OperationError) as caught:
                operations.regrade_plan(self.args())
        self.assertIn("refuses more than 100 attempts", str(caught.exception))
        write.assert_not_called()


class TestQuizRegradeWrites(QuizRegradeFixtures, unittest.TestCase):
    """Every write goes through API Only. One at a time, and the attempt score is read back
    here: it is not a field API Only can prove on the submission object."""

    def run_regrade(self, dry_run=False, scores=(8.0, 6.0), key=(1003, 1004), expect_plan=None):
        """Returns (guard_get mock, guard_write mock). scores are what each read-back reports.
        A --yes run with no expect_plan is approved from a dry run of the same key first."""
        if not dry_run and expect_plan is None:
            self.run_regrade(dry_run=True, key=key)
            expect_plan = json.loads(self.out.splitlines()[0])["plan_digest"]
        # The fixture always returns 1003 and 1004 as correct after the write.
        # For the normal case (key=(1003,1004)), this matches what we wrote.
        # For the mismatch case (key=(1003,)), this simulates an unexpected response.
        after = dict(QUESTION, answers=[dict(a, weight=(100 if a["id"] in (1003, 1004) else 0))
                                        for a in QUESTION["answers"]])
        read_backs = {"55": scores[0], "56": scores[1]}

        def reads(path, list_key=None):
            if "?attempt=" in path:
                submission_id = path.split("/submissions/")[1].split("?")[0]
                return {"object": {"quiz_submissions": [
                    {"id": int(submission_id), "attempt": int(path.split("attempt=")[1]),
                     "score": read_backs[submission_id]}]}}
            if path.startswith("courses/12/quizzes/5/questions/789") and questions_written:
                return {"object": after}
            return self.reads(path, list_key)

        questions_written = []

        def write(verb, path, body, phase, extra=None):
            if "/questions/" in path:
                questions_written.append(body)
            return {"verification": "passed"}

        names = [{"id": 34, "name": "Jordan Lee"}, {"id": 35, "name": "Casey Kim"}]
        with mock.patch.object(operations, "definition_file",
                               return_value={"quiz_id": 5, "question_id": 789,
                                             "correct_answer_ids": list(key)}), \
                mock.patch.object(operations, "guard_get", side_effect=reads) as get, \
                mock.patch.object(operations, "all_items", side_effect=roster_then_lists(names)), \
                mock.patch.object(operations, "time") as clock, \
                mock.patch.object(operations, "guard_write", side_effect=write) as written, \
                mock.patch("sys.stdout", io.StringIO()) as out:
            try:
                args = self.args(dry_run=dry_run)
                args.expect_plan = expect_plan
                operations.regrade_quiz_question(args)
            finally:
                self.clock, self.out = clock, out.getvalue()
        return get, written

    def test_the_dry_run_prints_a_plan_digest_that_the_yes_run_can_be_bound_to(self):
        """An approver sees N attempts; if one arrives in between, the --yes run must not score
        it unseen. The digest names exactly the (submission, attempt, new points) rows."""
        self.run_regrade(dry_run=True)
        first_document = self.out.splitlines()[0]      # the plan, printed first
        digest = json.loads(first_document)["plan_digest"]
        self.assertEqual(len(digest), 64)
        # the one plan document also names the answer-key write; only the summary follows it
        self.assertEqual(json.loads(first_document)["target"], "courses/12/quizzes/5/questions/789")
        self.assertIn("answers", json.loads(first_document)["body"]["question"])
        self.assertEqual(len(self.out.splitlines()), 2)
        _, written = self.run_regrade(expect_plan=digest)          # same plan: proceeds
        self.assertEqual(len(written.call_args_list), 3)

    def test_a_plan_that_moved_since_approval_is_refused_before_any_write(self):
        with self.assertRaises(operations.OperationError) as caught:
            self.run_regrade(expect_plan="0" * 64)
        self.assertIn("not the plan that was approved", str(caught.exception))
        self.assertNotIn("courses/12/quizzes/5/questions/789", self.out)   # nothing was written

    def test_a_definition_edited_after_the_dry_run_is_refused_with_nothing_sent(self):
        self.run_regrade(dry_run=True)
        approved = json.loads(self.out.splitlines()[0])["plan_digest"]
        # the same rows, a different answer key: nobody picked 1004, so only the key differs
        with self.assertRaises(operations.OperationError) as caught:
            self.run_regrade(key=(1003,), expect_plan=approved)
        self.assertNotIsInstance(caught.exception, operations.GuardUncertain)
        self.assertIn("not the plan that was approved", str(caught.exception))
        self.assertEqual(self.out, "")

    def test_the_digest_names_the_quiz_both_writes_go_to(self):
        documents = []
        real = operations.plan_digest
        with mock.patch.object(operations, "plan_digest",
                               side_effect=lambda document: documents.append(document) or real(document)):
            self.run_regrade(dry_run=True)
        self.assertEqual(str(documents[0]["quiz_id"]), "5")

    def test_the_digest_covers_the_answer_key_as_written_not_only_the_rows(self):
        self.run_regrade(dry_run=True)
        plain = json.loads(self.out.splitlines()[0])["plan_digest"]
        with mock.patch.dict(QUESTION["answers"][1], {"text": "B, edited live"}):
            self.run_regrade(dry_run=True)
        self.assertNotEqual(json.loads(self.out.splitlines()[0])["plan_digest"], plain)

    def test_the_yes_run_prints_the_digest_its_dry_run_printed(self):
        self.run_regrade(dry_run=True)
        dry = json.loads(self.out.splitlines()[0])["plan_digest"]
        self.run_regrade(expect_plan=dry)
        self.assertEqual(json.loads(self.out.splitlines()[0])["plan_digest"], dry)

    def test_the_answer_key_is_written_once_and_then_each_attempt_individually(self):
        _, written = self.run_regrade()
        paths = [call[0][1] for call in written.call_args_list]
        self.assertEqual(paths, ["courses/12/quizzes/5/questions/789",
                                 "courses/12/quizzes/5/submissions/55",
                                 "courses/12/quizzes/5/submissions/56"])
        self.assertEqual(written.call_args_list[0][0][2], {"question": {"answers": [
            {"id": 1001, "text": "A", "weight": 0}, {"id": 1002, "text": "B", "weight": 0},
            {"id": 1003, "text": "C", "weight": 100}, {"id": 1004, "text": "D", "weight": 100}]}})
        # no fudge_points and no comment: canvas-cli's regrade sends neither
        self.assertEqual(written.call_args_list[1][0][2],
                         {"quiz_submissions": [{"attempt": 1,
                                                "questions": {"789": {"score": 2.0}}}]})
        self.assertEqual(written.call_args_list[2][0][2],
                         {"quiz_submissions": [{"attempt": 2,
                                                "questions": {"789": {"score": 0.0}}}]})
        self.assertEqual([call[0][3] for call in written.call_args_list], ["yes"] * 3)

    def test_each_attempt_is_read_back_at_its_own_attempt_number(self):
        get, _ = self.run_regrade()
        read_backs = [call[0][0] for call in get.call_args_list if "?attempt=" in call[0][0]]
        self.assertEqual(read_backs, ["courses/12/quizzes/5/submissions/55?attempt=1",
                                      "courses/12/quizzes/5/submissions/56?attempt=2"])
        self.assertIn('"verified":true', self.out)

    def test_a_score_that_does_not_read_back_is_uncertain_and_stops_the_batch(self):
        with self.assertRaises(operations.GuardUncertain) as caught:
            self.run_regrade(scores=(6.0, 6.0))
        self.assertIn("WRITE STATUS UNCERTAIN: submission 55 attempt 1 read back score 6.0, "
                      "expected 8.0", str(caught.exception))
        self.assertIn("answer key was already rewritten", str(caught.exception))
        # Canvas can lag, so the read is retried a bounded number of times before that is said
        self.assertEqual(self.clock.sleep.call_count, operations.READ_BACK_READS - 1)

    def test_an_answer_key_that_does_not_read_back_stops_before_any_attempt_is_written(self):
        with self.assertRaises(operations.GuardUncertain) as caught:
            self.run_regrade(key=(1003,))       # the fixture reads back 1003 and 1004
        self.assertIn("WRITE STATUS UNCERTAIN", str(caught.exception))
        self.assertIn("question 789 reports correct answer(s) 1003, 1004, not 1003",
                      str(caught.exception))

    def test_a_dry_run_writes_nothing_and_reads_nothing_back(self):
        get, written = self.run_regrade(dry_run=True)
        self.assertEqual([call[0][3] for call in written.call_args_list], ["dry-run"] * 3)
        self.assertEqual([call[0][0] for call in get.call_args_list
                          if "?attempt=" in call[0][0]], [])
        self.assertIn('"phase":"dry-run"', self.out)
        self.assertIn('"attempts_written":0', self.out)

    def test_a_refusal_after_the_first_written_attempt_becomes_uncertain(self):
        calls = []

        def write(verb, path, body, phase, extra=None):
            calls.append(path)
            if phase == "yes" and len(calls) == 3:
                raise operations.OperationError("Canvas rejected the attempt")
            return {"verification": "passed"}

        with mock.patch.object(operations, "regrade_plan", return_value=(
                "5", "789", ["1003"], QUESTION,
                [], [{"submission_id": 55, "attempt": 1, "new_points": 2.0, "old_points": 0.0,
                      "expected_score": 8.0, "user_id": 34, "delta": 2.0},
                     {"submission_id": 56, "attempt": 2, "new_points": 0.0, "old_points": 2.0,
                      "expected_score": 6.0, "user_id": 35, "delta": -2.0}])), \
                mock.patch.object(operations, "guard_get"), \
                mock.patch.object(operations, "verify_answer_key"), \
                mock.patch.object(operations, "read_back_attempt"), \
                mock.patch.object(operations, "guard_write", side_effect=write), \
                mock.patch("sys.stdout", io.StringIO()) as out:
            operations.regrade_quiz_question(self.args())            # the dry run, to approve
            args = self.args(dry_run=False)
            args.expect_plan = json.loads(out.getvalue().splitlines()[0])["plan_digest"]
            calls.clear()
            with self.assertRaises(operations.GuardUncertain) as caught:
                operations.regrade_quiz_question(args)
        self.assertIn("stopped after 1 of 2 attempts", str(caught.exception))
        self.assertIn("are not retried", str(caught.exception))

    CHANGED = [{"submission_id": 55, "attempt": 1, "new_points": 2.0, "old_points": 0.0, "expected_score": 8.0,
                "user_id": 34, "delta": 2.0},
               {"submission_id": 56, "attempt": 2, "new_points": 0.0, "old_points": 2.0, "expected_score": 6.0,
                "user_id": 35, "delta": -2.0}]

    def regrade_with(self, write=None, verify=None, read_back=None, changed=None, dry_run=False):
        """Run regrade_quiz_question over a fixed plan with the given failures; --yes is approved
        from a dry run of the same plan first. Returns the output lines of the final run."""
        changed = copy.deepcopy(changed or self.CHANGED)
        with mock.patch.object(operations, "regrade_plan",
                               side_effect=lambda args: ("5", "789", ["1003"], QUESTION, [], changed)), \
                mock.patch.object(operations, "guard_get"), \
                mock.patch.object(operations, "guard_write", return_value={"verification": "passed"}), \
                mock.patch.object(operations, "verify_answer_key"), \
                mock.patch.object(operations, "read_back_attempt"), \
                mock.patch("sys.stdout", io.StringIO()) as out:
            operations.regrade_quiz_question(self.args())
            digest = json.loads(out.getvalue().splitlines()[0])["plan_digest"]
            if dry_run:
                return digest
            args = self.args(dry_run=False)
            args.expect_plan = digest
            with mock.patch.object(operations, "guard_write", side_effect=write or (lambda *a, **k: {"verification": "passed"})), \
                    mock.patch.object(operations, "verify_answer_key", side_effect=verify), \
                    mock.patch.object(operations, "read_back_attempt", side_effect=read_back):
                operations.regrade_quiz_question(args)

    def test_anything_that_fails_after_the_answer_key_was_written_is_uncertain_and_says_so(self):
        """The key is the first write; from then on a plain refusal is not 'nothing was sent'."""
        def refuse_first_attempt(verb, path, body, phase, extra=None):
            if "/submissions/" in path:
                raise operations.OperationError("API Only guard failed: canvas returned 422")
            return {"verification": "passed"}
        cases = {"the first attempt write is refused": dict(write=refuse_first_attempt),
                 "the key read-back cannot be read": dict(
                     verify=operations.OperationError("API Only guard failed: canvas returned 500")),
                 "the key read-back disagrees": dict(
                     verify=operations.GuardUncertain("WRITE STATUS UNCERTAIN: wrong key")),
                 "the attempt read-back cannot be read": dict(
                     read_back=operations.OperationError("API Only guard failed: canvas returned 500"))}
        for name, failure in cases.items():
            with self.subTest(name):
                with self.assertRaises(operations.GuardUncertain) as caught:
                    self.regrade_with(**failure)
                self.assertIn("answer key was already rewritten", str(caught.exception))
                self.assertIn("0 of 2 attempts", str(caught.exception))

    def test_a_refusal_in_a_dry_run_stays_an_ordinary_refusal(self):
        with mock.patch.object(operations, "regrade_plan",
                               return_value=("5", "789", ["1003"], QUESTION, [], copy.deepcopy(self.CHANGED))), \
                mock.patch.object(operations, "guard_get"), \
                mock.patch.object(operations, "guard_write",
                                  side_effect=operations.OperationError("API Only guard failed: 422")), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(operations.OperationError) as caught:
                operations.regrade_quiz_question(self.args())
        self.assertNotIsInstance(caught.exception, operations.GuardUncertain)

    def test_the_digest_names_what_each_attempt_was_worth_when_it_was_approved(self):
        """Between the dry run and --yes a TA may change an attempt's points for the question;
        the approved deltas then differ from what --yes would do, so the digest must change."""
        plain = self.regrade_with(dry_run=True)
        moved = copy.deepcopy(self.CHANGED)
        moved[1]["old_points"], moved[1]["delta"] = 1.5, -1.5
        self.assertNotEqual(self.regrade_with(changed=moved, dry_run=True), plain)

    def test_the_digest_ignores_row_order_and_dict_key_order_and_is_canonical_json(self):
        plain = self.regrade_with(dry_run=True)
        self.assertEqual(self.regrade_with(changed=list(reversed(self.CHANGED)), dry_run=True), plain)
        shuffled = [dict(reversed(list(row.items()))) for row in self.CHANGED]
        self.assertEqual(self.regrade_with(changed=shuffled, dry_run=True), plain)
        # plan_digest itself: nested key order, the phase and whitespace never matter ...
        one = {"operation": "x", "phase": "dry-run", "body": {"a": 1, "b": {"c": [1, 2], "d": "\u00e9"}}}
        two = {"body": {"b": {"d": "\u00e9", "c": [1, 2]}, "a": 1}, "phase": "yes", "operation": "x"}
        self.assertEqual(operations.plan_digest(one), operations.plan_digest(two))
        # ... and the bytes hashed are sorted-key compact ASCII JSON, so a digest is reproducible
        # by anyone holding the document (this value was computed outside the code under test)
        self.assertEqual(operations.plan_digest(one),
                         hashlib.sha256(b'{"body":{"a":1,"b":{"c":[1,2],"d":"\\u00e9"}},"operation":"x"}').hexdigest())
        # a list is ordered: reordering it IS a different plan
        self.assertNotEqual(operations.plan_digest({"steps": [1, 2]}), operations.plan_digest({"steps": [2, 1]}))

    def test_only_the_full_lower_case_digest_binds(self):
        digest = self.regrade_with(dry_run=True)
        for name, given in (("a 12-character prefix", digest[:12]), ("upper case", digest.upper()),
                            ("empty", ""), ("padded", " " + digest), ("one character short", digest[:-1])):
            with self.subTest(name):
                args = self.args(dry_run=False)
                args.expect_plan = given
                with self.assertRaises(operations.OperationError) as caught:
                    operations.bind(args, digest)
                self.assertNotIsInstance(caught.exception, operations.GuardUncertain)
                if given == "":
                    self.assertEqual(str(caught.exception), operations.NEEDS_PLAN)   # not "a different plan"
        args = self.args(dry_run=False)
        args.expect_plan = digest
        operations.bind(args, digest)

    def test_the_operation_is_registered_and_takes_only_the_reviewed_write_flags(self):
        self.assertIs(operations.OPERATIONS["regrade-quiz-question"],
                      operations.regrade_quiz_question)
        parsed = operations.parser().parse_args(
            ["regrade-quiz-question", "--course-id", "12", "--definition", "r.json", "--dry-run"])
        self.assertTrue(parsed.dry_run)
        with mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit):        # a phase is required, as for every write
                operations.parser().parse_args(
                    ["regrade-quiz-question", "--course-id", "12", "--definition", "r.json"])

    def test_a_repeated_attempt_number_uses_the_later_history_entry(self):
        """When an attempt number appears twice in the submission history, the later entry's
        answer and points drive the row, matching the live-tested Go reference."""
        # Modify HISTORY to have two entries for attempt 1 with different answers
        modified_history = {
            "34": {"id": 900, "user_id": 34, "attempt": 1, "score": 10.0, "submission_history": [
                {"attempt": 1, "score": 6.0, "submission_data": [
                    {"question_id": 789, "answer_id": 1001, "correct": True, "points": 2.0}]},
                {"attempt": 1, "score": 10.0, "submission_data": [
                    {"question_id": 789, "answer_id": 1003, "correct": False, "points": 0.0}]}]},
            "35": {"id": 901, "user_id": 35, "attempt": 2, "score": 8.0, "submission_history": [
                {"attempt": 2, "score": 8.0, "submission_data": [
                    {"question_id": 789, "answer_id": 1001, "correct": True, "points": 2.0}]}]}}

        def reads(path, list_key=None):
            if path.startswith("courses/12/quizzes/5/questions/789"):
                return {"object": QUESTION}
            if path == "courses/12/quizzes/5":
                return {"object": QUIZ}
            if path == "courses/12/quizzes/5/submissions?per_page=100" and list_key == "quiz_submissions":
                return {"items": [
                    {"id": 55, "user_id": 34, "attempt": 1, "score": 10.0, "workflow_state": "complete"},
                    {"id": 56, "user_id": 35, "attempt": 2, "score": 8.0, "workflow_state": "complete"}],
                    "next": None}
            if path.startswith("courses/12/assignments/77/submissions/"):
                return {"object": modified_history[path.split("/")[5].split("?")[0]]}
            if path == "courses/12":
                return {"object": {"id": 12}}
            raise AssertionError("unexpected read %r" % path)

        names = [{"id": 34, "name": "Jordan Lee"}, {"id": 35, "name": "Casey Kim"}]
        with mock.patch.object(operations, "definition_file",
                               return_value={"quiz_id": 5, "question_id": 789,
                                             "correct_answer_ids": [1003, 1004]}), \
                mock.patch.object(operations, "guard_get", side_effect=reads), \
                mock.patch.object(operations, "all_items", side_effect=roster_then_lists(names)):
            _, _, _, _, rows, _ = operations.regrade_plan(self.args())
        # The second entry for attempt 1 should be used: answer 1003, points 0.0
        gained = rows[0]  # user 34
        self.assertEqual((gained["selected_answer_id"], gained["old_points"], gained["new_points"]),
                         ("1003", 0.0, 2.0))

    def test_a_selected_answer_id_is_normalised_before_comparison(self):
        """Canvas may send the selected answer id as an int, a whole-number float, or a numeric
        string, whitespace and all; anything else, None, or a value <= 0 means unanswered -
        mirroring the live-tested Go decoder (canvas-cli's selectedAnswerID)."""
        submission = {"id": 900, "user_id": 34, "attempt": 1, "score": 6.0}

        def row_for(raw_answer_id):
            history = {"submission_history": [
                {"attempt": 1, "score": 6.0, "submission_data": [
                    {"question_id": 789, "answer_id": raw_answer_id, "points": 0.0}]}]}
            with mock.patch.object(operations, "guard_get", return_value={"object": history}):
                return operations.attempt_row("12", "77", submission, QUESTION, ["1003", "1004"])

        for raw in (1003, 1003.0, " 1003"):
            row = row_for(raw)
            self.assertNotIn("skipped", row)
            self.assertEqual(row["selected_answer_id"], "1003")
            self.assertEqual(row["new_points"], 2.0)

        for raw in ("1003.5", 0, None):
            row = row_for(raw)
            self.assertIn("skipped", row)
            self.assertIsNone(row["selected_answer_id"])


class TestImportBoundary(unittest.TestCase):
    """Level 2 reaches the guard only as the installed program. Importing it would run a source
    copy in this process, past its provenance check and Codex's approval rule for that path, and
    an install has no pip step, so both programs import the standard library and nothing else."""

    def imports(self, path):
        with open(path) as source:
            tree = ast.parse(source.read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    yield alias.name.split(".")[0]
            elif isinstance(node, ast.ImportFrom):
                yield "." if node.level else node.module.split(".")[0]

    def assert_standard_library(self, name):
        spec = importlib.util.find_spec(name) if name != "." else None
        origin = spec and spec.origin
        stdlib = sysconfig.get_paths()["stdlib"]
        self.assertTrue(origin in ("built-in", "frozen") or (
            origin and origin.startswith(stdlib + os.sep) and "site-packages" not in origin),
            "%s is not in the standard library (%s)" % (name, origin))

    def test_level2_never_imports_the_guard(self):
        self.assertNotIn("canvas_api_guard", set(self.imports(SOURCE)))

    def test_both_programs_import_only_the_standard_library(self):
        guard = os.path.join(os.path.dirname(SOURCE), os.pardir, "canvas_api_guard.py")
        for path in (SOURCE, guard):
            for name in set(self.imports(path)):
                with self.subTest(path=os.path.basename(path), module=name):
                    self.assert_standard_library(name)


class TestGuardWriteContract(GuardTestCase):
    """The one contract between the layers: what the real guard prints for a `-o json` write
    is exactly what guard_write parses. Mocked stdout shapes cannot prove this."""

    def test_guard_write_parses_the_real_guards_json_write_output(self):
        path = "courses/12/assignments/22/submissions/34"
        body = {"submission": {"posted_grade": 95}}
        graded = {"id": 34, "user_id": 34, "grade": "95", "entered_grade": "95",
                  "score": 95.0, "entered_score": 95.0}
        responses = [FakeResponse(payload=dict(graded, grade="60", entered_grade="60",
                                               score=60.0, entered_score=60.0)),
                     FakeResponse(payload=graded), FakeResponse(payload=graded)]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, captured = self.run_main([
                "put", path, "--yes", "-o", "json", "-d", json.dumps(body)])
        self.assertEqual(code, 0)
        completed = mock.Mock(returncode=0, stdout=captured, stderr="")
        with mock.patch.object(operations.subprocess, "run", return_value=completed), \
                mock.patch("sys.stdout", io.StringIO()):
            evidence = operations.guard_write("put", path, body, "yes")
        self.assertEqual(evidence["verification"], "passed")
        self.assertEqual(evidence["url"], "https://" + HOST + "/api/v1/" + path)

    def test_the_real_guard_proves_the_course_copy_post_by_its_migration_type(self):
        """The read-back is content_migration_json (lib/api/v1/content_migration.rb): of the body's
        leaves only migration_type is a top-level field, so it is the one the guard proves; the
        nested settings and date options are unexposed there and prove nothing either way."""
        body = run_copy(copy_canvas(), dict(COPY, day_substitutions={"1": 2}))[1].call_args[0][2]   # the operation's own
        created = {"id": 55, "user_id": 9, "workflow_state": "running", "migration_type": "course_copy_importer",
                   "migration_type_title": "Copy a Canvas Course", "created_at": "2026-08-01T12:00:00Z",
                   "started_at": None, "finished_at": None, "migration_issues_count": 0,
                   "migration_issues_url": "https://%s/api/v1/courses/12/content_migrations/55/migration_issues" % HOST,
                   "progress_url": "https://%s/api/v1/progress/9" % HOST,
                   "settings": {"source_course_id": 7, "source_course_name": "Bio 102 Spring"}}
        for read_back, code in ((created, 0), (dict(created, migration_type="zip_file_importer"), 3)):
            with mock.patch("urllib.request.urlopen", side_effect=[FakeResponse(payload=created),
                                                                   FakeResponse(payload=read_back)]) as sent:
                status, captured = self.run_main(["post", "courses/12/content_migrations", "--yes", "-o", "json",
                                                  "-d", json.dumps(body)])
            self.assertEqual(status, code)
            self.assertTrue(sent.call_args_list[1][0][0].full_url.endswith("/api/v1/courses/12/content_migrations/55"))
        with mock.patch("urllib.request.urlopen", side_effect=[FakeResponse(payload=created),
                                                               FakeResponse(payload=created)]):
            _, captured = self.run_main(["post", "courses/12/content_migrations", "--yes", "-o", "json",
                                         "-d", json.dumps(body)])
        completed = mock.Mock(returncode=0, stdout=captured, stderr="")
        with mock.patch.object(operations.subprocess, "run", return_value=completed), \
                mock.patch("sys.stdout", io.StringIO()):
            evidence = operations.guard_write("post", "courses/12/content_migrations", body, "yes")
        proved = {row["field"]: row["match"] for row in evidence["changes"]}
        self.assertIs(proved.pop("migration_type"), True)
        self.assertEqual(set(proved.values()), {None})
        self.assertEqual(evidence["object"]["id"], 55)

    def test_the_real_guard_proves_both_regrade_writes(self):
        """A regrade sends Canvas's resource[][field] shapes; the guard must prove them and
        guard_write must parse the evidence it prints for them."""
        answers = [{"id": 1001, "text": "A", "weight": 100}, {"id": 1002, "text": "B", "weight": 0},
                   {"id": 1003, "text": "C", "weight": 0}, {"id": 1004, "text": "D", "weight": 0}]
        regraded = [dict(a, weight=(100 if a["id"] in (1003, 1004) else 0)) for a in answers]
        question = {"id": 789, "quiz_id": 5, "question_type": "multiple_choice_question",
                    "points_possible": 2.0, "answers": answers}
        key_body = {"question": {"answers": regraded}}
        with mock.patch("urllib.request.urlopen", side_effect=[
                FakeResponse(payload=question),
                FakeResponse(payload=dict(question, answers=regraded)),
                FakeResponse(payload=dict(question, answers=regraded))]):
            code, captured = self.run_main(["put", "courses/12/quizzes/5/questions/789", "--yes",
                                            "-o", "json", "-d", json.dumps(key_body)])
        self.assertEqual(code, 0)
        completed = mock.Mock(returncode=0, stdout=captured, stderr="")
        with mock.patch.object(operations.subprocess, "run", return_value=completed), \
                mock.patch("sys.stdout", io.StringIO()):
            evidence = operations.guard_write("put", "courses/12/quizzes/5/questions/789",
                                              key_body, "yes")
        self.assertEqual(evidence["verification"], "passed")

        before = {"quiz_submissions": [{"id": 55, "user_id": 34, "attempt": 1, "score": 6.0}]}
        after = {"quiz_submissions": [dict(before["quiz_submissions"][0], score=8.0)]}
        score_body = {"quiz_submissions": [{"attempt": 1,
                                            "questions": {"789": {"score": 2.0}}}]}
        with mock.patch("urllib.request.urlopen", side_effect=[
                FakeResponse(payload=before), FakeResponse(payload=after),
                FakeResponse(payload=after)]):
            code, captured = self.run_main(["put", "courses/12/quizzes/5/submissions/55", "--yes",
                                            "-o", "json", "-d", json.dumps(score_body)])
        self.assertEqual(code, 0)
        completed = mock.Mock(returncode=0, stdout=captured, stderr="")
        with mock.patch.object(operations.subprocess, "run", return_value=completed), \
                mock.patch("sys.stdout", io.StringIO()):
            evidence = operations.guard_write("put", "courses/12/quizzes/5/submissions/55",
                                              score_body, "yes")
        self.assertEqual(evidence["verification"], "passed")
        self.assertEqual(evidence["url"],
                         "https://" + HOST + "/api/v1/courses/12/quizzes/5/submissions/55")

    def test_the_real_guard_proves_a_criteria_only_write(self):
        path = "courses/12/assignments/22/submissions/34?include[]=rubric_assessment&include[]=user"
        body = {"rubric_assessment": {"_1": {"points": 8, "comments": "Clear thesis."}}}
        stored = {"id": 34, "user_id": 34, "rubric_assessment": {"_1": {"points": 8.0, "comments": "Clear thesis."}}}
        with mock.patch("urllib.request.urlopen", side_effect=[
                FakeResponse(payload={"id": 34, "user_id": 34}), FakeResponse(payload=stored),
                FakeResponse(payload=stored)]):
            code, captured = self.run_main(["put", path, "--yes", "-o", "json", "-d", json.dumps(body)])
        self.assertEqual(code, 0)
        completed = mock.Mock(returncode=0, stdout=captured, stderr="")
        with mock.patch.object(operations.subprocess, "run", return_value=completed), \
                mock.patch("sys.stdout", io.StringIO()):
            evidence = operations.guard_write("put", path, body, "yes")
        self.assertEqual(evidence["verification"], "passed")
        self.assertEqual([row["field"] for row in evidence["changes"]], ["rubric_assessment._1"])

    def test_the_real_guard_proves_a_grade_and_criteria_in_one_write(self):
        path = "courses/12/assignments/22/submissions/34?include[]=rubric_assessment&include[]=user"
        body = {"submission": {"posted_grade": 8}, "rubric_assessment": {"_1": {"points": 8}}}
        stored = {"id": 34, "user_id": 34, "score": 8.0, "entered_score": 8.0,
                  "rubric_assessment": {"_1": {"points": 8.0}}}
        with mock.patch("urllib.request.urlopen", side_effect=[
                FakeResponse(payload={"id": 34, "user_id": 34, "score": None}),
                FakeResponse(payload=stored), FakeResponse(payload=stored)]):
            code, captured = self.run_main(["put", path, "--yes", "-o", "json", "-d", json.dumps(body)])
        self.assertEqual(code, 0)
        completed = mock.Mock(returncode=0, stdout=captured, stderr="")
        with mock.patch.object(operations.subprocess, "run", return_value=completed), \
                mock.patch("sys.stdout", io.StringIO()):
            evidence = operations.guard_write("put", path, body, "yes")
        self.assertEqual(evidence["verification"], "passed")
        self.assertEqual(sorted(row["field"] for row in evidence["changes"]),
                         ["posted_grade", "rubric_assessment._1"])
        self.assertTrue(all(row["match"] is True for row in evidence["changes"]))


NOW = datetime.datetime(2026, 12, 1, 15, 0, tzinfo=datetime.timezone.utc)    # Tue 10:00 in New York


def term(start, end):
    return {"start_at": start, "end_at": end}


def teaching(course_id, **fields):
    course = {"id": course_id, "name": "Course %s" % course_id, "workflow_state": "available",
              "enrollments": [{"type": "teacher", "enrollment_state": "active"}]}
    course.update(fields)
    return course


class TestOutlookSelection(unittest.TestCase):
    def test_the_day_starts_at_local_midnight_not_utc_midnight(self):
        zone = zoneinfo.ZoneInfo("America/New_York")
        start = operations.day_start(zone, NOW, 0)
        self.assertEqual(start.astimezone(datetime.timezone.utc).isoformat(), "2026-12-01T05:00:00+00:00")
        late = datetime.datetime(2026, 12, 2, 3, 30, tzinfo=datetime.timezone.utc)   # 22:30 Dec 1 local
        self.assertEqual(operations.day_start(zone, late, 0), start)
        self.assertEqual(operations.day_start(zone, NOW, -7).day, 24)     # Nov 24 local midnight

    def test_the_zone_falls_back_from_profile_to_course_to_utc_and_says_which(self):
        self.assertEqual(operations.local_zone("America/Chicago", "Asia/Tokyo")[1], "your Canvas profile")
        zone, source = operations.local_zone("Not/AZone", "Asia/Tokyo")
        self.assertEqual((str(zone), source), ("Asia/Tokyo", "the course"))
        zone, source = operations.local_zone(None, "Eastern Time (US & Canada)")
        self.assertEqual(zone, datetime.timezone.utc)
        self.assertIn("UTC", source)

    def test_all_current_keeps_available_courses_inside_their_dates(self):
        courses = [teaching(1, term=term("2026-08-20T00:00:00Z", "2026-12-20T00:00:00Z")),
                   teaching(2, term=term("2026-01-10T00:00:00Z", "2026-05-01T00:00:00Z")),
                   teaching(3),                                                   # no dates: current
                   teaching(4, workflow_state="unpublished"),
                   teaching(5, restrict_enrollments_to_course_dates=True,
                            start_at="2026-12-10T00:00:00Z", term=term(None, None)),
                   teaching(6, enrollments=[{"type": "student", "enrollment_state": "active"}])]
        args = mock.Mock(all_current=True, course_id=None)
        with mock.patch.object(operations, "all_items", return_value=courses):
            chosen, skipped = operations.outlook_courses(args, NOW)
        self.assertEqual([course["id"] for course in chosen], [1, 3])
        self.assertEqual(skipped, [])

    def test_a_named_course_the_user_does_not_teach_is_skipped_with_a_reason(self):
        args = mock.Mock(all_current=False, course_id=["1", "9"])
        with mock.patch.object(operations, "all_items", return_value=[teaching(1)]):
            chosen, skipped = operations.outlook_courses(args, NOW)
        self.assertEqual([course["id"] for course in chosen], [1])
        self.assertEqual(skipped[0]["course_id"], "9")
        self.assertIn("teach", skipped[0]["reason"])

    def test_more_than_ten_courses_is_refused_naming_them(self):
        args = mock.Mock(all_current=True, course_id=None)
        with mock.patch.object(operations, "all_items", return_value=[teaching(n) for n in range(1, 12)]):
            with self.assertRaises(operations.OperationError) as caught:
                operations.outlook_courses(args, NOW)
        self.assertIn("Course 11", str(caught.exception))
        self.assertIn("10", str(caught.exception))

    def test_exactly_one_way_of_choosing_courses(self):
        parse = operations.parser().parse_args
        self.assertEqual(parse(["class-outlook", "--period", "week", "--course-id", "1",
                                "--course-id", "2"]).course_id, ["1", "2"])
        self.assertTrue(parse(["class-outlook", "--period", "today", "--all-current"]).all_current)
        for bad in (["--period", "today"], ["--period", "today", "--all-current", "--course-id", "1"],
                    ["--course-id", "1"], ["--period", "month", "--course-id", "1"],
                    ["--period", "today", "--course-id", "abc"]):
            with self.assertRaises(SystemExit), mock.patch("sys.stderr", io.StringIO()):
                parse(["class-outlook"] + bad)


class OutlookCanvas(object):
    """A fake guard_get that answers the way Canvas does: 100 rows to a page with a next link,
    submissions read `grouped` (a list of students, each with a `submissions` array, paged by
    student), and only published assignments readable (an unpublished id is refused)."""
    def __init__(self, courses, zone="America/New_York", unread="3", **by_course):
        self.courses, self.zone, self.unread, self.by_course, self.paths = courses, zone, unread, by_course, []

    def page(self, rows, path):
        number = int((re.search(r"[&?]page=(\d+)", path) or [0, 1])[1])
        more = len(rows) > number * 100
        return {"items": rows[(number - 1) * 100:number * 100],
                "next": re.sub(r"&page=\d+", "", path) + "&page=%d" % (number + 1) if more else None}

    def grouped(self, course, path, assignments):
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
        assert "grouped" in query and query["student_ids[]"] == ["all"], path
        assert set(query["exclude_response_fields[]"]) == {"body", "attachments", "preview_url", "discussion_entries"}, path
        published = {str(a["id"]) for a in assignments if a.get("published")}
        ids = set(query.get("assignment_ids[]", published))
        if ids - published:
            raise operations.OperationError("API Only guard failed: 403 invalid assignment ids requested")
        since, state = query.get("submitted_since", [None])[0], query.get("workflow_state", [None])[0]
        wants_comments = "submission_comments" in query.get("include[]", [])
        students = {str(e["user_id"]): [] for e in course["enrollments"]}       # a student with nothing still appears
        for row in course["students/submissions"]:
            students.setdefault(str(row["user_id"]), [])
            if (str(row["assignment_id"]) in ids and (state is None or row["workflow_state"] == state)
                    and (since is None or (row["submitted_at"] or "") > since)):
                students[str(row["user_id"])].append(
                    row if wants_comments else {k: v for k, v in row.items() if k != "submission_comments"})
        return [{"user_id": int(user), "submissions": rows} for user, rows in sorted(students.items())]

    def __call__(self, path):
        self.paths.append(path)
        if path.startswith("users/self/profile"):
            return {"object": {"time_zone": self.zone} if self.zone else None}
        if path.startswith("conversations/unread_count"):
            return {"object": {"unread_count": self.unread} if self.unread else None}
        if path.startswith("courses?"):
            return {"items": self.courses, "next": None}
        if path.startswith("calendar_events"):
            number, kind = re.search(r"context_codes\[\]=course_(\d+)", path).group(1), "calendar_events"
        else:
            number, kind = re.match(r"courses/(\d+)/?(assignments|enrollments|students/submissions|modules|quizzes|"
                                    r"discussion_topics)?", path).groups()
            kind = kind or "syllabus"
        course = self.by_course["c" + number]
        if isinstance(course.get(kind), Exception):
            raise course[kind]
        if kind == "assignments":
            assert "include[]=all_dates" in path, path
        if kind == "students/submissions":
            return self.page(self.grouped(course, path, course["assignments"]), path)
        if kind == "syllabus":
            return {"object": {"syllabus_body": course.get("syllabus")}}
        if kind == "calendar_events":
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
            first, last = (query[k][0] for k in ("start_date", "end_date"))
            assert first.endswith("Z") and last.endswith("Z"), path       # instants, not dates
            return self.page([e for e in course.get(kind, []) if e["start_at"] <= last and e["end_at"] >= first], path)
        return self.page(course.get(kind, []), path)

    def run(self, period, course_ids=("12",), now=NOW):
        args = mock.Mock(period=period, all_current=False, course_id=list(course_ids))
        with mock.patch.object(operations, "guard_get", side_effect=self), \
                mock.patch.object(operations, "utcnow", return_value=now):
            return json.loads(json.dumps(operations.class_outlook(args)))

    def reads(self, kind="students/submissions"):
        return [path for path in self.paths if kind in path]


def assignment(number, due, **fields):
    row = {"id": number, "name": "Work %d" % number, "due_at": due, "published": True, "points_possible": 10,
           "grading_type": "points", "needs_grading_count": 0, "has_overrides": False,
           "html_url": "https://canvas.test/courses/12/assignments/%d" % number}
    row.update(fields)
    return row


def entry(user, assignment_id, **fields):
    row = {"user_id": user, "assignment_id": assignment_id, "workflow_state": "unsubmitted",
           "submitted_at": None, "graded_at": None, "late": False, "missing": False, "excused": False}
    row.update(fields)
    return row


ANA, BEN = 101, 102
ROSTER = [{"user_id": ANA, "user": {"name": "Ana"}, "last_activity_at": "2026-11-30T12:00:00Z",
           "grades": {"current_score": 91.0}},
          {"user_id": BEN, "user": {"name": "Ben"}, "last_activity_at": "2026-11-20T12:00:00Z",
           "grades": {"current_score": 64.5}}]
LOCAL_LATE_NIGHT = "2026-12-02T04:30:00Z"     # 23:30 local on Dec 1: due today; naive UTC says tomorrow
LOCAL_LATE_LAST_NIGHT = "2026-12-01T04:30:00Z"  # 23:30 local on Nov 30: NOT today; naive UTC says today


class TestOutlookToday(unittest.TestCase):
    def canvas(self, assignments, submissions=(), roster=ROSTER, unread="3"):
        return OutlookCanvas([teaching(12)], unread=unread,
                             c12={"assignments": assignments, "enrollments": roster,
                                  "students/submissions": list(submissions)})

    def test_due_today_and_tomorrow_follow_the_local_day(self):
        canvas = self.canvas([assignment(1, LOCAL_LATE_NIGHT, has_overrides=True),
                              assignment(2, LOCAL_LATE_LAST_NIGHT),
                              assignment(3, "2026-12-03T03:00:00Z"),      # 22:00 local Dec 2
                              assignment(4, "2026-12-04T03:00:00Z")],
                             [entry(ANA, 1, submitted_at="2026-11-30T12:00:00Z", workflow_state="submitted")])
        due = canvas.run("today")["courses"][0]["due"]["items"]
        self.assertEqual([(row["assignment_id"], row["day"]) for row in due], [(1, "today"), (3, "tomorrow")])
        self.assertEqual((due[0]["submitted"], due[0]["expected"], due[0]["expected_is_approximate"]),
                         (1, 2, True))
        self.assertFalse(due[1]["expected_is_approximate"])

    def test_to_grade_is_ordered_by_the_oldest_waiting_and_capped_with_a_more_count(self):
        assignments = [assignment(n, "2026-11-20T12:00:00Z", needs_grading_count=n) for n in range(1, 13)]
        waiting = [entry(ANA, n, workflow_state="submitted", submitted_at="2026-11-%02dT12:00:00Z" % (30 - n))
                   for n in range(1, 13)]
        waiting += [entry(BEN, 12, workflow_state="graded", submitted_at="2026-10-01T12:00:00Z"),   # not waiting
                    entry(BEN, 12, workflow_state="submitted", submitted_at="2026-10-03T12:00:00Z", excused=True),
                    entry(999, 12, workflow_state="submitted", submitted_at="2026-10-02T12:00:00Z")]  # not in the class
        course = self.canvas(assignments, waiting).run("today")["courses"][0]
        self.assertEqual(len(course["to_grade"]["items"]), 10)
        self.assertEqual(course["to_grade"]["more"], 2)
        self.assertEqual(course["to_grade"]["items"][0]["assignment_id"], 12)    # oldest: Nov 18
        self.assertEqual(course["to_grade"]["items"][0]["oldest_waiting_since"], "2026-11-18T12:00:00Z")
        self.assertEqual(course["to_grade"]["items"][0]["speedgrader_url"],
                         "https://canvas.test/courses/12/gradebook/speed_grader?assignment_id=12")
        self.assertEqual(course["to_grade_total"], sum(range(1, 13)))

    def test_fix_before_due_names_each_problem_in_plain_words(self):
        canvas = self.canvas([
            assignment(1, "2026-12-03T03:00:00Z", published=False),
            assignment(2, "2026-12-03T03:00:00Z", points_possible=0),
            assignment(3, "2026-12-03T03:00:00Z", unlock_at="2026-12-04T00:00:00Z"),
            assignment(4, "2026-12-03T03:00:00Z", lock_at="2026-12-02T00:00:00Z"),
            assignment(5, "2026-12-03T03:00:00Z"),
            assignment(6, "2026-12-20T03:00:00Z", published=False)])
        rows = {row["assignment_id"]: row["problems"]
                for row in canvas.run("today")["courses"][0]["fix_before_due"]["items"]}
        self.assertEqual(rows, {1: ["not published"], 2: ["no points set"],
                                3: ["opens after it is due"], 4: ["closes before it is due"]})

    def test_late_work_counts_from_the_start_of_yesterday_local(self):
        canvas = self.canvas([assignment(2, LOCAL_LATE_LAST_NIGHT)], [
            entry(ANA, 2, late=True, submitted_at="2026-12-01T04:30:00Z"),    # 23:30 local Nov 30: counts
            entry(BEN, 2, late=True, submitted_at="2026-11-30T04:30:00Z")])   # 23:30 local Nov 29: before
        late = canvas.run("today")["courses"][0]["late_since_yesterday"]["items"]
        self.assertEqual([(row["assignment_id"], row["late"]) for row in late], [(2, 1)])

    def test_a_comment_waits_only_when_the_student_wrote_last_and_after_the_grade(self):
        def comments(author, at):
            return [{"author_id": 900, "created_at": "2026-11-29T00:00:00Z"}, {"author_id": author, "created_at": at}]
        canvas = self.canvas([assignment(2, "2026-11-28T12:00:00Z")], [
            entry(ANA, 2, graded_at="2026-11-30T10:00:00Z", submission_comments=comments(ANA, "2026-12-01T10:00:00Z")),
            entry(BEN, 2, graded_at="2026-11-30T10:00:00Z", submission_comments=comments(900, "2026-12-01T10:00:00Z"))])
        waiting = canvas.run("today")["courses"][0]["comments_waiting"]["items"]
        self.assertEqual([(row["student"], row["assignment_id"], row["comment_at"]) for row in waiting],
                         [("Ana", 2, "2026-12-01T10:00:00Z")])
        self.assertEqual(set(waiting[0]), {"student", "student_id", "assignment_id", "assignment", "comment_at"})
        older = self.canvas([assignment(2, "2026-11-28T12:00:00Z")], [
            entry(ANA, 2, graded_at="2026-12-01T12:00:00Z", submission_comments=comments(ANA, "2026-12-01T10:00:00Z"))])
        self.assertEqual(older.run("today")["courses"][0]["comments_waiting"]["items"], [])
        ungraded = self.canvas([assignment(2, "2026-11-28T12:00:00Z")], [      # ungraded work is already in to_grade
            entry(ANA, 2, submission_comments=comments(ANA, "2026-12-01T10:00:00Z"))])
        self.assertEqual(ungraded.run("today")["courses"][0]["comments_waiting"]["items"], [])

    def test_comments_are_requested_only_for_assignments_due_in_the_last_14_days(self):
        canvas = self.canvas([assignment(1, "2026-11-28T12:00:00Z"), assignment(2, "2026-10-01T12:00:00Z",
                                                                                  needs_grading_count=1)])
        result = canvas.run("today")
        reads = [path for path in canvas.reads() if "assignment_ids[]" in path]
        self.assertEqual([("include[]=submission_comments" in path, "assignment_ids[]=1" in path) for path in reads],
                         [(True, True), (False, False)])
        self.assertEqual(result["comments_window_days"], 14)

    def test_submissions_are_read_fifty_assignments_at_a_time_and_only_for_published_ones(self):
        many = [assignment(n, "2026-12-01T20:00:00Z") for n in range(1, 121)] + [
            assignment(500, "2026-12-01T20:00:00Z", published=False)]
        canvas = self.canvas(many)
        canvas.run("today")
        reads = [path for path in canvas.reads() if "assignment_ids[]" in path]
        self.assertEqual([path.count("assignment_ids[]=") for path in reads], [50, 50, 20])
        self.assertTrue(all("assignment_ids[]=500" not in path for path in reads))

    def test_an_assignment_dated_only_per_section_is_found_by_any_of_its_dates(self):
        later = "2026-12-20T05:00:00Z"
        canvas = self.canvas([
            assignment(1, None, has_overrides=True, all_dates=[{"due_at": LOCAL_LATE_NIGHT}, {"due_at": later}]),
            assignment(2, later, has_overrides=True, all_dates=[{"base": True, "due_at": later},
                                                                {"due_at": "2026-12-03T03:00:00Z"}]),
            assignment(3, None, has_overrides=True, all_dates=[{"due_at": later}])])
        due = canvas.run("today")["courses"][0]["due"]["items"]
        self.assertEqual([(row["assignment_id"], row["day"], row["due_at"]) for row in due],
                         [(1, "today", LOCAL_LATE_NIGHT), (2, "tomorrow", "2026-12-03T03:00:00Z")])
        self.assertEqual((due[0]["sections"], due[0]["due_dates"]), (True, [LOCAL_LATE_NIGHT]))
        self.assertNotIn("sections", self.canvas([assignment(4, LOCAL_LATE_NIGHT)]).run(
            "today")["courses"][0]["due"]["items"][0])

    def test_fix_before_due_judges_each_section_date_by_its_own_unlock_and_lock(self):
        soon, later = "2026-12-03T03:00:00Z", "2026-12-04T03:00:00Z"
        canvas = self.canvas([
            assignment(1, None, published=False, all_dates=[{"due_at": soon}]),
            assignment(2, None, all_dates=[{"due_at": soon, "lock_at": "2026-12-02T00:00:00Z", "title": "Section B"},
                                           {"due_at": later, "lock_at": "2026-12-10T00:00:00Z", "title": "Section C"}]),
            assignment(3, soon, lock_at="2026-12-01T00:00:00Z",           # the base lock is not the section's
                       all_dates=[{"due_at": soon, "lock_at": "2026-12-10T00:00:00Z"}]),
            assignment(4, None, all_dates=[{"due_at": soon, "unlock_at": "2026-12-05T00:00:00Z"}])])
        rows = {row["assignment_id"]: row["problems"]
                for row in canvas.run("today")["courses"][0]["fix_before_due"]["items"]}
        self.assertEqual(rows, {1: ["not published"], 2: ["closes before it is due (Section B)"],
                                4: ["opens after it is due"]})

    def test_a_section_that_opens_after_it_is_due_is_named(self):
        soon = "2026-12-03T03:00:00Z"
        canvas = self.canvas([assignment(1, None, all_dates=[
            {"due_at": soon, "unlock_at": "2026-12-05T00:00:00Z", "title": "Section A"},
            {"due_at": soon, "unlock_at": "2026-12-01T00:00:00Z", "title": "Section B"}])])
        rows = canvas.run("today")["courses"][0]["fix_before_due"]["items"]
        self.assertEqual([row["problems"] for row in rows], [["opens after it is due (Section A)"]])

    def test_section_dates_canvas_did_not_list_are_flagged_not_dropped(self):
        canvas = self.canvas([
            assignment(1, None, has_overrides=True, all_dates_count=30, all_dates=[{"due_at": LOCAL_LATE_NIGHT}]),
            assignment(2, "2026-12-30T00:00:00Z", has_overrides=True, all_dates_count=30, all_dates=[])])
        course = canvas.run("today")["courses"][0]
        self.assertEqual(course["due"]["items"][0]["note"], "more section dates than Canvas listed")
        self.assertEqual([row["assignment_id"] for row in course["dates_not_listed"]["items"]], [1, 2])

    def test_late_work_is_read_for_every_assignment_whatever_its_age(self):
        canvas = self.canvas([assignment(2, "2026-09-01T12:00:00Z")], [
            entry(ANA, 2, late=True, submitted_at="2026-11-30T05:00:00Z"),      # exactly the start of yesterday
            entry(BEN, 2, late=True, submitted_at="2026-11-30T04:59:00Z")])     # a minute before it
        late = canvas.run("today")["courses"][0]["late_since_yesterday"]["items"]
        self.assertEqual([(row["assignment_id"], row["late"]) for row in late], [(2, 1)])
        read = [path for path in canvas.reads() if "submitted_since" in path]
        self.assertEqual(len(read), 1)
        self.assertIn("submitted_since=2026-11-30T04:59:59Z", read[0])
        self.assertNotIn("assignment_ids[]", read[0])

    def test_every_submissions_read_leaves_out_bodies_attachments_and_previews(self):
        canvas = self.canvas([assignment(1, LOCAL_LATE_NIGHT, needs_grading_count=1)])
        for period in ("today", "week"):
            canvas.paths.clear()
            canvas.run(period)
            reads = canvas.reads()
            self.assertTrue(reads)
            for field in ("body", "attachments", "preview_url", "discussion_entries"):
                self.assertTrue(all("&exclude_response_fields[]=%s" % field in path for path in reads), (period, field))

    def test_late_work_from_someone_not_on_the_roster_is_not_counted(self):
        canvas = self.canvas([assignment(2, "2026-11-20T12:00:00Z")], [
            entry(ANA, 2, late=True, submitted_at="2026-12-01T10:00:00Z"),
            entry(999, 2, late=True, submitted_at="2026-12-01T10:00:00Z")])      # a concluded student
        late = canvas.run("today")["courses"][0]["late_since_yesterday"]["items"]
        self.assertEqual([(row["assignment_id"], row["late"]) for row in late], [(2, 1)])

    def test_a_null_guard_object_does_not_stop_the_run(self):
        result = OutlookCanvas([teaching(12, time_zone="Asia/Tokyo")], zone=None, unread=None,
                               c12={"assignments": [], "enrollments": [], "students/submissions": []}).run("today")
        self.assertIsNone(result["unread_messages"])
        self.assertEqual(result["time_zone"], {"name": "Asia/Tokyo", "source": "the course"})

    def test_work_collected_outside_canvas_shows_no_counts(self):
        canvas = self.canvas([assignment(1, LOCAL_LATE_NIGHT, submission_types=["on_paper"]),
                              assignment(2, LOCAL_LATE_NIGHT, submission_types=["external_tool", "none"]),
                              assignment(3, LOCAL_LATE_NIGHT, submission_types=["on_paper", "online_upload"])])
        due = {row["assignment_id"]: row for row in canvas.run("today")["courses"][0]["due"]["items"]}
        for number in (1, 2):
            self.assertEqual(due[number]["submissions"], "not collected in Canvas")
            self.assertNotIn("submitted", due[number])
            self.assertNotIn("expected", due[number])
        self.assertEqual(due[3]["submitted"], 0)

    def test_a_named_course_that_has_ended_says_so(self):
        canvas = OutlookCanvas([teaching(12, enrollments=[{"type": "teacher", "enrollment_state": "completed"}])],
                               c12={"assignments": [], "enrollments": [], "students/submissions": []})
        with self.assertRaises(operations.OperationError) as caught:
            canvas.run("today")
        self.assertIn("the course or its term has ended", str(caught.exception))

    def test_unread_messages_are_reported_once_for_all_courses(self):
        result = self.canvas([assignment(1, "2026-11-28T12:00:00Z")]).run("today")
        self.assertEqual(result["unread_messages"], 3)
        self.assertEqual(result["to_grade_total"], 0)
        self.assertEqual(result["time_zone"], {"name": "America/New_York", "source": "your Canvas profile"})

    def test_a_course_canvas_refuses_is_skipped_and_the_rest_continue(self):
        canvas = OutlookCanvas([teaching(12), teaching(13)],
                               c12={"assignments": [], "enrollments": ROSTER, "students/submissions": []},
                               c13={"assignments": operations.OperationError("API Only guard failed: 403"),
                                    "enrollments": [], "students/submissions": []})
        result = canvas.run("today", ("12", "13"))
        self.assertEqual([course["course_id"] for course in result["courses"]], ["12"])
        self.assertEqual(result["courses_skipped"][0]["course_id"], "13")
        self.assertIn("403", result["courses_skipped"][0]["reason"])

    def test_when_every_course_fails_the_run_fails(self):
        canvas = OutlookCanvas([teaching(13)], c13={"assignments": operations.OperationError("denied"),
                                                    "enrollments": [], "students/submissions": []})
        with self.assertRaises(operations.OperationError):
            canvas.run("today", ("13",))

    def test_the_operation_only_reads(self):
        with open(SOURCE) as handle:
            source = handle.read()
        start = source.index("# class-outlook:")
        body = source[start:source.index("# Each of these computes across several Canvas calls")]
        for write in ("guard_write", "guard_command", "guard_post_policy", "guard_hide_grades", "subprocess"):
            self.assertNotIn(write, body)


def student(user, name, score=90.0, active="2026-11-30T12:00:00Z"):
    row = {"user_id": user, "user": {"name": name}, "grades": {"current_score": score}}
    if active:
        row["last_activity_at"] = active
    return row


class TestOutlookWeek(unittest.TestCase):
    def canvas(self, assignments, submissions=(), roster=ROSTER):
        return OutlookCanvas([teaching(12)], c12={"assignments": assignments, "enrollments": roster,
                                                  "students/submissions": list(submissions)})

    def week(self, assignments, submissions=(), roster=ROSTER):
        return self.canvas(assignments, submissions, roster).run("week")

    def test_last_week_counts_exclude_excused_from_missing(self):
        subs = [entry(ANA, 1, workflow_state="graded", submitted_at="2026-11-27T19:00:00Z", graded_at="2026-11-28T10:00:00Z"),
                entry(BEN, 1, missing=True),
                entry(103, 1, missing=True, excused=True),
                entry(104, 1, workflow_state="submitted", late=True, submitted_at="2026-11-28T10:00:00Z"),
                entry(105, 1, workflow_state="graded", excused=True),
                entry(106, 1, workflow_state="submitted", submitted_at="2026-11-28T11:00:00Z",
                      graded_at="2026-11-27T21:00:00Z")]          # resubmitted after grading: not graded now
        roster = ROSTER + [student(n, "S%d" % n) for n in (103, 104, 105, 106)]
        row = self.week([assignment(1, "2026-11-27T20:00:00Z", needs_grading_count=1),
                         assignment(2, "2026-11-20T20:00:00Z")], subs, roster)["courses"][0]["closed_last_week"]
        self.assertEqual([r["assignment_id"] for r in row["items"]], [1])     # the 11-day-old one is not last week's
        self.assertEqual({k: row["items"][0][k] for k in ("submitted", "missing", "late", "graded", "still_to_grade")},
                         {"submitted": 3, "missing": 1, "late": 1, "graded": 1, "still_to_grade": 1})

    def test_who_to_contact_gives_each_reason_its_value_and_sorts_by_reason_count_then_missing(self):
        roster = [student(1, "Ben", score=64.5, active="2026-11-20T12:00:00Z"),
                  student(2, "Dee", score=60.0),
                  student(3, "Eli", score=61.0),
                  student(4, "Abe", score=62.0, active="2026-11-01T12:00:00Z"),
                  student(5, "Gus")]
        subs = [entry(user, number, missing=True) for user in (1, 3) for number in (1, 2)] + [entry(5, 1, missing=True), entry(2, 1, missing=True)]
        result = self.week([assignment(1, "2026-11-20T20:00:00Z"), assignment(2, "2026-11-10T20:00:00Z")], subs, roster)
        rows = result["courses"][0]["students_to_contact"]["items"]
        self.assertEqual([row["student"] for row in rows], ["Ben", "Eli", "Abe", "Dee"])   # Gus: one miss, no reason
        self.assertEqual(rows[0]["reasons"], [{"reason": "missing", "value": 2},
                                              {"reason": "no_activity", "value": 11},
                                              {"reason": "current_score", "value": 64.5}])
        self.assertEqual(result["thresholds"], operations.THRESHOLDS)
        self.assertIn("not a risk rating", result["note"])
        self.assertNotIn("thresholds", result["courses"][0])

    def test_missing_only_counts_the_last_28_days(self):
        subs = [entry(BEN, 1, missing=True), entry(BEN, 2, missing=True)]
        result = self.week([assignment(1, "2026-11-20T20:00:00Z"), assignment(2, "2026-10-01T20:00:00Z")], subs)
        reasons = [r["reason"] for row in result["courses"][0]["students_to_contact"]["items"] for r in row["reasons"]]
        self.assertNotIn("missing", reasons)

    def test_no_activity_data_is_never_reported_as_inactive(self):
        roster = [student(1, "Ben", score=90.0, active=None), student(2, "Ana", score=90.0, active=None)]
        result = self.week([assignment(1, "2026-11-20T20:00:00Z")], [entry(1, 1, missing=True)], roster)
        course = result["courses"][0]
        self.assertEqual(course["activity"], "not available")
        self.assertEqual(course["students_to_contact"]["items"], [])
        quiet = [student(1, "Ben", active="2026-10-01T00:00:00Z")]
        self.assertEqual(self.week([], [], quiet)["courses"][0]["activity"], "available")

    def test_a_course_that_hides_current_scores_never_flags_a_score(self):
        roster = [student(1, "Ben", score=None)]
        self.assertEqual(self.week([], [], roster)["courses"][0]["students_to_contact"]["items"], [])

    def test_the_contact_list_is_capped_at_15_with_a_more_count(self):
        roster = [student(n, "S%02d" % n, score=50.0) for n in range(1, 17)]
        contact = self.week([], [], roster)["courses"][0]["students_to_contact"]
        self.assertEqual((len(contact["items"]), contact["more"]), (15, 1))

    def test_closed_assignments_are_capped_at_15(self):
        closed = [assignment(n, "2026-11-27T20:00:00Z") for n in range(1, 18)]
        row = self.week(closed)["courses"][0]["closed_last_week"]
        self.assertEqual((len(row["items"]), row["more"]), (15, 2))

    def test_this_week_lists_the_next_seven_local_days_with_problems_and_the_backlog(self):
        week = self.week([assignment(1, "2026-12-08T04:30:00Z"),                       # 23:30 local Dec 7: in
                          assignment(2, "2026-12-08T05:30:00Z"),                       # 00:30 local Dec 8: out
                          assignment(3, "2026-12-03T03:00:00Z", published=False),
                          assignment(4, "2026-11-20T12:00:00Z", needs_grading_count=3)],
                         [entry(ANA, 4, workflow_state="submitted", submitted_at="2026-11-25T12:00:00Z")])
        ahead = week["courses"][0]["this_week"]
        self.assertEqual([(r["assignment_id"], r["problems"]) for r in ahead["due"]["items"]],
                         [(3, ["not published"]), (1, [])])
        self.assertEqual(ahead["to_grade"]["items"][0]["oldest_waiting_since"], "2026-11-25T12:00:00Z")
        self.assertNotIn("unread_messages", week)

    def test_last_week_and_the_missing_window_follow_any_section_date(self):
        both = [{"due_at": "2026-11-27T20:00:00Z"}, {"due_at": "2026-11-26T20:00:00Z"}]
        row = self.week([assignment(1, "2026-12-20T00:00:00Z", has_overrides=True, all_dates=both),
                         assignment(2, None, has_overrides=True, all_dates=[{"due_at": "2026-12-20T00:00:00Z"}])],
                        [entry(BEN, 1, missing=True)])["courses"][0]["closed_last_week"]["items"]
        self.assertEqual([(r["assignment_id"], r["due_at"], r["sections"], r["due_dates"]) for r in row],
                         [(1, "2026-11-26T20:00:00Z", True, ["2026-11-26T20:00:00Z", "2026-11-27T20:00:00Z"])])
        self.assertEqual(row[0]["missing"], 1)

    def test_excused_work_is_not_missing_when_deciding_who_to_contact(self):
        roster = [student(1, "Ben")]
        subs = [entry(1, 1, missing=True, excused=True), entry(1, 2, missing=True, excused=True)]
        result = self.week([assignment(1, "2026-11-20T20:00:00Z"), assignment(2, "2026-11-21T20:00:00Z")], subs, roster)
        self.assertEqual(result["courses"][0]["students_to_contact"]["items"], [])

    def test_a_score_of_exactly_70_is_not_flagged_and_just_under_is(self):
        rows = self.week([], [], [student(1, "Ben", score=70.0), student(2, "Dee", score=69.9)]
                         )["courses"][0]["students_to_contact"]["items"]
        self.assertEqual([row["student"] for row in rows], ["Dee"])

    def test_exactly_seven_days_without_activity_is_flagged_and_just_under_is_not(self):
        rows = self.week([], [], [student(1, "Ben", active="2026-11-24T15:00:00Z"),
                                  student(2, "Dee", active="2026-11-24T15:00:01Z")]
                         )["courses"][0]["students_to_contact"]["items"]
        self.assertEqual([(row["student"], row["reasons"]) for row in rows],
                         [("Ben", [{"reason": "no_activity", "value": 7}])])

    def test_a_student_with_no_recorded_activity_is_named_only_when_the_course_reports_activity(self):
        null = student(2, "Dee", active=None)
        null["last_activity_at"] = None
        rows = self.week([], [], [student(1, "Ana"), null])["courses"][0]["students_to_contact"]["items"]
        self.assertEqual([(row["student"], row["reasons"]) for row in rows],
                         [("Dee", [{"reason": "no recorded course activity"}])])
        nobody = student(3, "Eli", active=None)
        nobody["last_activity_at"] = None
        course = self.week([], [], [nobody, student(4, "Fay", active=None)])["courses"][0]
        self.assertEqual((course["students_to_contact"]["items"], course["activity"]), ([], "not available"))

    def test_work_collected_outside_canvas_shows_no_counts_last_week(self):
        row = self.week([assignment(1, "2026-11-27T20:00:00Z", submission_types=["on_paper"])]
                        )["courses"][0]["closed_last_week"]["items"][0]
        self.assertEqual(row["submissions"], "not collected in Canvas")
        self.assertTrue(all(key not in row for key in ("submitted", "missing", "late")))

    def test_the_week_follows_the_local_day_on_the_days_the_clocks_change(self):
        zone = zoneinfo.ZoneInfo("America/New_York")
        for day, hours in (((2026, 11, 1), 25), ((2026, 3, 8), 23)):
            noon = datetime.datetime(*day, 17, 0, tzinfo=datetime.timezone.utc)
            utc = lambda offset: operations.day_start(zone, noon, offset).astimezone(datetime.timezone.utc)
            self.assertEqual((utc(1) - utc(0)).total_seconds(), hours * 3600)
        fall = datetime.datetime(2026, 11, 1, 17, 0, tzinfo=datetime.timezone.utc)       # noon, after the clocks went back
        canvas = self.canvas([
            assignment(1, "2026-11-02T04:59:00Z"),      # 23:59 local Nov 1: today
            assignment(2, "2026-11-02T05:00:00Z"),      # 00:00 local Nov 2: tomorrow
            assignment(3, "2026-11-01T03:59:00Z")])     # 23:59 local Oct 31: neither
        due = canvas.run("today", now=fall)["courses"][0]["due"]["items"]
        self.assertEqual([(row["assignment_id"], row["day"]) for row in due], [(1, "today"), (2, "tomorrow")])


def module(position, items=None, **fields):
    row = {"id": position * 10, "position": position, "name": "Week %d" % position, "published": True,
           "unlock_at": None, "items_count": len(items or []), "items": items or []}
    row.update(fields)
    return row


def item(kind, content_id, title="Item", **fields):
    row = {"id": content_id, "title": title, "type": kind, "content_id": content_id, "published": True}
    row.update(fields)
    return row


def base_dates(**fields):
    return {"base": True, "due_at": None, "unlock_at": None, "lock_at": None, **fields}


TODAY_DUE = "2026-12-01T20:00:00Z"        # 15:00 local, inside the local day
LATER = "2026-12-20T20:00:00Z"


class TestOutlookCovering(unittest.TestCase):
    def prep(self, assignments=(), **course):
        data = {"assignments": list(assignments), "enrollments": ROSTER, "students/submissions": []}
        data.update(course)
        canvas = OutlookCanvas([teaching(12)], c12=data)
        return canvas, canvas.run("today")["courses"][0]["prep"]["covering"]

    def test_current_by_an_item_date_a_module_unlock_and_the_assignments_base_date_not_content_details(self):
        a1 = assignment(1, LATER, all_dates=[base_dates(due_at=TODAY_DUE), {"due_at": LATER, "title": "Sec"}])
        modules = [module(1, [item("Assignment", 1, due_at=None, content_details={"due_at": LATER})]),
                   module(2, [item("Page", 5), item("File", 6, content_details={"unlock_at": "2026-12-01T12:00:00Z"})]),
                   module(3, unlock_at="2026-12-01T06:00:00Z"),
                   module(4, [item("File", 7, content_details={"due_at": "2026-12-03T12:00:00Z"})])]
        _, covering = self.prep([a1], modules=modules)
        self.assertEqual([m["position"] for m in covering["modules"]["items"]], [1, 2, 3])
        self.assertEqual(covering["modules"]["items"][0]["items"]["items"][0],
                         {"title": "Item", "type": "Assignment", "published": True, "due_at": TODAY_DUE})
        self.assertNotIn("syllabus_has_text", covering)

    def test_quiz_and_discussion_items_match_through_their_assignment_never_by_content_id(self):
        # assignment 5 is due today but is neither quiz 5 nor topic 5; quiz 9 and topic 8 point at assignments 20 and 21
        assignments = [assignment(5, TODAY_DUE), assignment(20, "2026-12-01T21:00:00Z", all_dates=[base_dates(due_at="2026-12-01T21:00:00Z")]),
                       assignment(21, "2026-12-01T22:00:00Z", all_dates=[base_dates(due_at="2026-12-01T22:00:00Z")])]
        quizzes = [{"id": 9, "assignment_id": 20}, {"id": 5, "assignment_id": None}]
        topics = [{"id": 8, "assignment": {"id": 21}}, {"id": 5}]
        modules = [module(1, [item("Quiz", 9)]), module(2, [item("Discussion", 8)]),
                   module(3, [item("Quiz", 5)]), module(4, [item("Discussion", 5)])]
        _, covering = self.prep(assignments, modules=modules, quizzes=quizzes, discussion_topics=topics)
        self.assertEqual([m["position"] for m in covering["modules"]["items"]], [1, 2])
        self.assertEqual(covering["modules"]["items"][0]["items"]["items"][0]["due_at"], "2026-12-01T21:00:00Z")

    def test_without_a_base_entry_the_top_level_date_is_used_and_marked(self):
        _, covering = self.prep([assignment(1, TODAY_DUE)], modules=[module(1, [item("Assignment", 1)])])
        self.assertEqual(covering["modules"]["items"][0]["items"]["items"][0],
                         {"title": "Item", "type": "Assignment", "published": True, "due_at": TODAY_DUE,
                          "dates_may_be_section_dates": True})

    def test_with_nothing_current_the_module_with_the_earliest_later_item_is_current(self):
        modules = [module(1, [item("File", 1, content_details={"due_at": "2026-11-20T12:00:00Z"})]),        # past
                   module(2, [item("File", 2, content_details={"due_at": "2026-12-09T12:00:00Z"})]),
                   module(3, [item("File", 3, content_details={"due_at": "2026-12-08T12:00:00Z"})]),
                   module(4, [item("File", 4, content_details={"due_at": "2026-12-08T12:00:00Z"})]),         # tie: lowest position
                   module(5, [item("File", 5, content_details={"due_at": "2026-12-02T12:00:00Z"})], unlock_at="2026-12-05T00:00:00Z")]  # still locked
        _, covering = self.prep(modules=modules)
        self.assertEqual([m["position"] for m in covering["modules"]["items"]], [3])
        _, none = self.prep(modules=[modules[0]])
        self.assertEqual(none["modules"]["items"], [])

    def test_more_than_three_current_modules_show_the_three_lowest_with_a_more_count(self):
        modules = [module(n, unlock_at="2026-12-01T12:00:00Z") for n in (5, 4, 3, 2, 1)]
        _, covering = self.prep(modules=modules)
        self.assertEqual([m["position"] for m in covering["modules"]["items"]], [1, 2, 3])
        self.assertEqual(covering["modules"]["more"], 2)

    def test_a_module_over_100_items_is_listed_without_them(self):
        big = module(1, unlock_at="2026-12-01T12:00:00Z", items_count=150)
        del big["items"]
        _, covering = self.prep(modules=[big])
        self.assertEqual(covering["modules"]["items"][0]["items_not_listed"], True)
        self.assertNotIn("items", covering["modules"]["items"][0])

    def test_events_drop_hidden_parents_and_office_hours_send_instants_and_clean_the_text(self):
        events = [{"title": "Lab", "start_at": "2026-12-01T14:00:00Z", "end_at": "2026-12-01T15:00:00Z", "all_day": False,
                   "location_name": "Rm 4", "description": "<p>Bring &amp; read " + "x" * 400 + "</p>"},
                  {"title": "Parent", "hidden": True, "start_at": "2026-12-01T14:00:00Z", "end_at": "2026-12-01T15:00:00Z"},
                  {"title": "Slot", "appointment_group_id": 3, "start_at": "2026-12-01T14:00:00Z", "end_at": "2026-12-01T15:00:00Z"},
                  {"title": "Slot2", "context_code": "appointment_group_4", "start_at": "2026-12-01T14:00:00Z", "end_at": "2026-12-01T15:00:00Z"},
                  {"title": "Holiday", "all_day": True, "all_day_date": "2026-12-01", "start_at": "2026-12-01T05:00:00Z", "end_at": "2026-12-01T05:00:00Z"},
                  {"title": "Tomorrow", "start_at": "2026-12-02T14:00:00Z", "end_at": "2026-12-02T15:00:00Z"}]
        canvas, covering = self.prep(calendar_events=events)
        rows = covering["events"]["items"]
        self.assertEqual([r["title"] for r in rows], ["Lab", "Holiday"])
        self.assertEqual(rows[0]["description"], ("Bring & read " + "x" * 400)[:300])
        self.assertEqual(rows[1]["all_day_date"], "2026-12-01")
        self.assertIn("start_date=2026-12-01T05:00:00Z&end_date=2026-12-02T04:59:59Z", canvas.reads("calendar_events")[0])

    def test_the_syllabus_is_read_only_when_modules_and_events_are_both_empty(self):
        canvas, covering = self.prep(syllabus="<p>Schedule</p>")
        self.assertEqual(covering["syllabus_has_text"], True)
        self.assertNotIn("Schedule", json.dumps(covering))
        self.assertEqual(len(canvas.reads("syllabus_body")), 1)
        canvas, _ = self.prep(modules=[module(1, unlock_at="2026-12-01T12:00:00Z")], syllabus="x")
        self.assertEqual(canvas.reads("syllabus_body"), [])
        _, covering = self.prep(syllabus=None)
        self.assertEqual(covering["syllabus_has_text"], False)

    def test_a_failed_read_keeps_the_rest_of_the_course(self):
        failed = operations.OperationError("API Only guard failed: 404 quizzes tab hidden")
        canvas, covering = self.prep(modules=failed, calendar_events=failed, quizzes=failed, discussion_topics=failed,
                                     syllabus=failed)
        self.assertEqual(covering["modules"], {"not_available": str(failed)})
        self.assertEqual(covering["events"], {"not_available": str(failed)})
        self.assertEqual(covering["syllabus_has_text"], {"not_available": "API Only guard failed: 404 quizzes tab hidden"})
        course = canvas.run("today")["courses"][0]
        self.assertIn("to_grade", course)
        self.assertEqual(canvas.run("today")["courses_skipped"], [])


def quiz(number, due, **fields):
    row = {"id": number, "title": "Quiz %d" % number, "quiz_type": "assignment", "due_at": due, "published": True,
           "question_count": 5, "points_possible": 10, "assignment_id": None}
    row.update(fields)
    return row


class TestOutlookPrep(unittest.TestCase):
    def prep(self, assignments=(), submissions=(), **course):
        data = {"assignments": list(assignments), "enrollments": ROSTER, "students/submissions": list(submissions)}
        data.update(course)
        return OutlookCanvas([teaching(12)], c12=data).run("today")["courses"][0]["prep"]

    def test_the_prep_carries_every_section(self):
        self.assertEqual(sorted(self.prep()), ["covering", "discuss", "ready_before_class", "tests_coming"])

    def test_tests_coming_names_each_kind_once_and_only_within_14_days(self):
        assignments = [assignment(1, "2026-12-03T20:00:00Z", name="Unit 3 Exam"),
                       assignment(2, "2026-12-04T20:00:00Z", name="Graded quiz assignment"),     # the classic quiz's own assignment
                       assignment(3, "2026-12-05T20:00:00Z", name="Reading", is_quiz_lti_assignment=True),
                       assignment(4, "2026-12-05T20:00:00Z", name="Final Project"),
                       assignment(5, "2026-12-05T20:00:00Z", name="Test your microphone"),
                       assignment(6, "2026-12-30T20:00:00Z", name="Far Exam"),
                       assignment(7, "2026-12-15T05:00:00Z", name="Edge Midterm"),               # local midnight, day 14: out
                       assignment(8, "2026-12-15T04:59:00Z", name="Last Midterm")]
        quizzes = [quiz(9, "2026-12-04T20:00:00Z", assignment_id=2),
                   quiz(10, "2026-12-06T20:00:00Z", quiz_type="practice_quiz"),
                   quiz(11, "2026-12-07T20:00:00Z", quiz_type="graded_survey"),
                   quiz(12, "2026-12-08T20:00:00Z", published=False, question_count=0)]
        rows = self.prep(assignments, quizzes=quizzes)["tests_coming"]["items"]
        self.assertEqual([(r["name"], r["kind"]) for r in rows], [
            ("Unit 3 Exam", "assignment"), ("Quiz 9", "quiz"), ("Reading", "new_quiz"), ("Quiz 12", "quiz"),
            ("Last Midterm", "assignment")])
        self.assertEqual(rows[0]["why"], "name")
        self.assertEqual({k: rows[1][k] for k in ("due_at", "published", "question_count", "points_possible")},
                         {"due_at": "2026-12-04T20:00:00Z", "published": True, "question_count": 5, "points_possible": 10})
        self.assertNotIn("question_count", rows[2])

    def test_ready_before_class_says_each_problem_in_plain_phrases(self):
        a = [assignment(1, "2026-12-02T20:00:00Z", name="Hidden Exam", published=False),
             assignment(2, "2026-12-02T20:00:00Z", name="Early Exam", unlock_at="2026-12-03T00:00:00Z",
                        all_dates=[base_dates(due_at="2026-12-02T20:00:00Z", unlock_at="2026-12-03T00:00:00Z")]),
             assignment(3, "2026-12-09T20:00:00Z", name="Later Exam", published=False)]       # not within 2 days
        modules = [module(1, [item("Page", 1, "Syllabus", published=False), item("File", 2, "Ok")],
                          published=False, unlock_at="2026-12-01T12:00:00Z")]
        quizzes = [quiz(4, "2026-12-02T20:00:00Z", question_count=0)]
        prep = self.prep(a, modules=modules, quizzes=quizzes)
        self.assertEqual(sorted(prep["ready_before_class"]["items"]), sorted([
            "module 'Week 1' is not published", "'Syllabus' in module 'Week 1' is not published",
            "'Hidden Exam' is not published", "'Early Exam' opens after it is due", "'Quiz 4' has no questions"]))

    def test_discuss_reports_what_closed_in_the_last_three_days_and_live_topics(self):
        a = [assignment(1, "2026-11-30T20:00:00Z", name="Closed", points_possible=10),
             assignment(2, "2026-11-27T20:00:00Z", name="Too old"),
             assignment(3, "2026-12-01T20:00:00Z", name="Not yet closed"),
             assignment(4, "2026-11-29T20:00:00Z", name="Ungraded", points_possible=0)]
        subs = [entry(ANA, 1, workflow_state="graded", submitted_at="2026-11-30T10:00:00Z", score=8),
                entry(BEN, 1, workflow_state="graded", submitted_at="2026-11-30T11:00:00Z", score=6),
                entry(103, 1, workflow_state="graded", excused=True, score=0),
                entry(104, 1, missing=True), entry(ANA, 4, workflow_state="graded", score=3)]
        roster = ROSTER + [student(103, "C"), student(104, "D")]
        modules = [module(1, [item("Discussion", 70)], unlock_at="2026-12-01T12:00:00Z")]
        topics = [{"id": 70, "title": "In module", "discussion_subentry_count": 4},
                  {"id": 71, "title": "Due tomorrow", "discussion_subentry_count": 0, "assignment": {"due_at": "2026-12-02T20:00:00Z"}},
                  {"id": 72, "title": "Due later", "assignment": {"due_at": "2026-12-04T20:00:00Z"}}]
        canvas = OutlookCanvas([teaching(12)], c12={"assignments": a, "enrollments": roster, "students/submissions": subs,
                                                    "modules": modules, "discussion_topics": topics})
        discussed = canvas.run("today")["courses"][0]["prep"]["discuss"]
        rows = {r["name"]: r for r in discussed["assignments"]["items"]}
        self.assertEqual(sorted(rows), ["Closed", "Ungraded"])
        self.assertEqual({k: rows["Closed"][k] for k in ("submitted", "missing", "graded", "mean_score_percent")},
                         {"submitted": 2, "missing": 1, "graded": 2, "mean_score_percent": 70.0})
        self.assertIsNone(rows["Ungraded"]["mean_score_percent"])
        self.assertEqual([t["title"] for t in discussed["topics"]["items"]], ["In module", "Due tomorrow"])

    def test_a_failed_quizzes_read_leaves_the_other_prep_and_says_what_was_not_checked(self):
        prep = self.prep([assignment(1, "2026-12-02T20:00:00Z", name="Exam")], quizzes=operations.OperationError("403 tab hidden"))
        self.assertEqual(prep["tests_coming"], {"not_available": "403 tab hidden"})
        self.assertEqual(prep["ready_before_class"]["not_checked"], ["quizzes"])
        self.assertIn("assignments", prep["discuss"])


class TestOutlookWeekPrep(unittest.TestCase):
    def week(self, assignments=(), submissions=(), roster=ROSTER, **course):
        data = {"assignments": list(assignments), "enrollments": roster, "students/submissions": list(submissions)}
        data.update(course)
        return OutlookCanvas([teaching(12)], c12=data).run("week")["courses"][0]

    def test_the_week_carries_the_new_sections(self):
        course = self.week()
        for key in ("covering_this_week", "tests_coming", "introduced_this_week", "class_trends"):
            self.assertIn(key, course)

    def test_covering_this_week_spans_seven_days(self):
        events = [{"title": "Fri lab", "start_at": "2026-12-04T15:00:00Z", "end_at": "2026-12-04T16:00:00Z"},
                  {"title": "Next week", "start_at": "2026-12-09T15:00:00Z", "end_at": "2026-12-09T16:00:00Z"}]
        modules = [module(1, [item("File", 1, content_details={"due_at": "2026-12-07T12:00:00Z"})])]
        covering = self.week(calendar_events=events, modules=modules)["covering_this_week"]
        self.assertEqual([e["title"] for e in covering["events"]["items"]], ["Fri lab"])
        self.assertEqual([m["position"] for m in covering["modules"]["items"]], [1])

    def test_tests_coming_looks_21_days_ahead(self):
        rows = self.week([assignment(1, "2026-12-20T20:00:00Z", name="Exam A"),
                          assignment(2, "2026-12-23T20:00:00Z", name="Exam B")])["tests_coming"]["items"]
        self.assertEqual([r["name"] for r in rows], ["Exam A"])

    def test_introduced_this_week_says_how_it_is_known_and_never_uses_created_at(self):
        assignments = [
            assignment(1, "2026-12-12T20:00:00Z", name="Own unlock", unlock_at="2026-12-03T12:00:00Z",
                       all_dates=[base_dates(due_at="2026-12-12T20:00:00Z", unlock_at="2026-12-03T12:00:00Z")]),
            assignment(2, "2026-12-30T20:00:00Z", name="In unlocking module"),
            assignment(3, "2026-12-05T20:00:00Z", name="Guess", all_dates=[base_dates(due_at="2026-12-05T20:00:00Z")]),
            assignment(4, "2026-12-10T20:00:00Z", name="Due but in no module"),
            assignment(5, "2026-12-30T20:00:00Z", name="Only created", created_at="2026-12-02T12:00:00Z"),
            assignment(6, "2026-12-30T20:00:00Z", name="Unlocks later", unlock_at="2026-12-20T12:00:00Z",
                       all_dates=[base_dates(due_at="2026-12-30T20:00:00Z", unlock_at="2026-12-20T12:00:00Z")]),
            assignment(7, "2026-12-05T20:00:00Z", name="Unpublished", published=False, unlock_at="2026-12-03T12:00:00Z",
                       all_dates=[base_dates(unlock_at="2026-12-03T12:00:00Z")]),
            assignment(8, "2026-12-30T20:00:00Z", name="New Quiz", is_quiz_lti_assignment=True, unlock_at="2026-12-04T12:00:00Z",
                       all_dates=[base_dates(unlock_at="2026-12-04T12:00:00Z")])]
        quizzes = [quiz(30, "2026-12-09T20:00:00Z", quiz_type="practice_quiz", unlock_at="2026-12-02T12:00:00Z"),
                   quiz(31, "2026-12-09T20:00:00Z", assignment_id=8, unlock_at="2026-12-02T12:00:00Z")]
        topics = [{"id": 40, "title": "Opens Wed", "published": True, "delayed_post_at": "2026-12-02T12:00:00Z"},
                  {"id": 41, "title": "Graded", "published": True, "delayed_post_at": "2026-12-02T12:00:00Z", "assignment_id": 3}]
        modules = [module(1, [item("Assignment", 2)], unlock_at="2026-12-04T05:00:00Z"),
                   module(2, [item("Assignment", 3)])]
        rows = self.week(assignments, quizzes=quizzes, discussion_topics=topics, modules=modules)["introduced_this_week"]["items"]
        self.assertEqual({(r["name"], r["kind"], r["how_known"]) for r in rows}, {
            ("Own unlock", "assignment", "unlock_at"), ("In unlocking module", "assignment", "module"),
            ("Guess", "assignment", "due_date_guess"), ("New Quiz", "new_quiz", "unlock_at"),
            ("Quiz 30", "quiz", "unlock_at"), ("Opens Wed", "discussion", "unlock_at")})
        self.assertEqual(next(r for r in rows if r["name"] == "Own unlock")["points_possible"], 10)

    def test_class_trends_gives_the_last_six_counted_assignments_with_percentages(self):
        assignments = [assignment(n, "2026-11-%02dT20:00:00Z" % (n + 3), name="Work %d" % n) for n in range(1, 9)]
        assignments[4]["submission_types"] = ["on_paper"]
        assignments.append(assignment(9, "2026-10-01T20:00:00Z", name="Too old"))
        subs = [entry(ANA, 8, workflow_state="graded", submitted_at="2026-11-11T10:00:00Z", score=5),
                entry(BEN, 8, workflow_state="submitted", submitted_at="2026-11-11T11:00:00Z", score=None),
                entry(103, 8, excused=True, workflow_state="graded", score=0),
                entry(104, 8),
                entry(ANA, 7), entry(ANA, 5, submitted_at="2026-11-09T10:00:00Z")]
        roster = ROSTER + [student(103, "C"), student(104, "D")]
        rows = self.week(assignments, subs, roster)["class_trends"]
        self.assertEqual([r["name"] for r in rows], ["Work %d" % n for n in (2, 3, 4, 6, 7, 8)])
        self.assertEqual({k: rows[-1][k] for k in ("submitted_percent", "mean_score_percent")}, {"submitted_percent": 66.7, "mean_score_percent": 50.0})
        self.assertEqual({k: rows[-2][k] for k in ("submitted_percent", "mean_score_percent")}, {"submitted_percent": 0.0, "mean_score_percent": None})
        self.assertIsNone(rows[0]["submitted_percent"])

    def test_a_failed_week_read_is_named_and_keeps_the_course(self):
        failed = operations.OperationError("403 hidden")
        course = self.week(modules=failed, quizzes=failed, discussion_topics=failed)
        self.assertEqual(course["tests_coming"], {"not_available": "403 hidden"})
        self.assertEqual(course["introduced_this_week"]["not_checked"], ["modules", "quizzes", "topics"])
        self.assertIn("students_to_contact", course)


class TestOutlookFixRound1(unittest.TestCase):
    DUE = "2026-12-08T20:00:00Z"

    def run_course(self, period, submissions=(), **course):
        data = {"assignments": [], "enrollments": ROSTER, "students/submissions": list(submissions)}
        data.update(course)
        return OutlookCanvas([teaching(12)], c12=data).run(period)["courses"][0]

    def graded_pair(self):
        a = [assignment(n, self.DUE, name=name, all_dates=[base_dates(due_at=self.DUE)])
             for n, name in ((20, "HW quiz"), (21, "Graded disc"), (22, "Plain"))]
        return a, [quiz(9, self.DUE, assignment_id=20)], [{"id": 8, "title": "GD", "published": True, "assignment_id": 21,
                                                           "assignment": {"id": 21, "due_at": self.DUE}}]

    def test_a_graded_quiz_and_discussion_are_found_in_their_module_by_their_assignment(self):
        a, quizzes, topics = self.graded_pair()
        items = [item("Quiz", 9), item("Discussion", 8), item("Assignment", 22)]
        current = module(1, items + [item("File", 3, content_details={"due_at": "2026-12-03T12:00:00Z"})])
        rows = self.run_course("week", assignments=a, quizzes=quizzes, discussion_topics=topics,
                               modules=[current])["introduced_this_week"]["items"]
        self.assertEqual({(r["name"], r["how_known"]) for r in rows},
                         {("HW quiz", "due_date_guess"), ("Graded disc", "due_date_guess"), ("Plain", "due_date_guess")})
        rows = self.run_course("week", assignments=a, quizzes=quizzes, discussion_topics=topics,
                               modules=[module(1, items, unlock_at="2026-12-04T05:00:00Z")])["introduced_this_week"]["items"]
        self.assertEqual({(r["name"], r["how_known"]) for r in rows},
                         {("HW quiz", "module"), ("Graded disc", "module"), ("Plain", "module")})

    def test_a_failed_topics_read_keeps_what_just_closed(self):
        closed = [assignment(1, "2026-11-30T20:00:00Z", name="Closed")]
        discussed = self.run_course("today", assignments=closed, discussion_topics=operations.OperationError("403"))["prep"]["discuss"]
        self.assertEqual([r["name"] for r in discussed["assignments"]["items"]], ["Closed"])
        self.assertEqual(discussed["topics"], {"not_available": "403"})

    def test_a_next_due_module_is_marked_and_never_nagged_about(self):
        later = [module(9, [item("File", 1, content_details={"due_at": "2027-01-20T12:00:00Z"})], published=False)]
        prep = self.run_course("today", modules=later)["prep"]
        self.assertEqual([m["basis"] for m in prep["covering"]["modules"]["items"]], ["next_due"])
        self.assertEqual(prep["ready_before_class"]["items"], [])
        window = [module(1, unlock_at="2026-12-01T12:00:00Z", published=False)]
        prep = self.run_course("today", modules=window)["prep"]
        self.assertEqual([m["basis"] for m in prep["covering"]["modules"]["items"]], ["window"])
        self.assertEqual(prep["ready_before_class"]["items"], ["module 'Week 1' is not published"])

    def test_every_list_cap_reports_one_more(self):
        events = [{"title": "E%d" % n, "start_at": "2026-12-01T14:00:00Z", "end_at": "2026-12-01T15:00:00Z"} for n in range(16)]
        items = [item("Page", n, "P%d" % n, published=False) for n in range(16)]
        exams = [assignment(100 + n, "2026-12-02T20:00:00Z", name="Exam %d" % n) for n in range(11)]
        closed = [assignment(200 + n, "2026-11-30T20:00:00Z", name="Work %d" % n) for n in range(11)]
        topics = [{"id": 300 + n, "title": "T%d" % n} for n in range(11)]
        modules = [module(1, items, unlock_at="2026-12-01T12:00:00Z") ]
        modules[0]["items"] += [item("Discussion", 300 + n) for n in range(11)]
        prep = self.run_course("today", assignments=exams + closed, calendar_events=events, modules=modules,
                               discussion_topics=topics)["prep"]
        self.assertEqual(prep["covering"]["events"]["more"], 1)
        self.assertEqual(prep["covering"]["modules"]["items"][0]["items"]["more"], 12)
        self.assertEqual(prep["tests_coming"]["more"], 1)
        self.assertEqual(prep["ready_before_class"]["more"], 1)
        self.assertEqual(prep["discuss"]["assignments"]["more"], 1)
        self.assertEqual(prep["discuss"]["topics"]["more"], 1)
        unlocking = [assignment(400 + n, "2026-12-30T20:00:00Z", name="New %d" % n, unlock_at="2026-12-03T12:00:00Z",
                                all_dates=[base_dates(unlock_at="2026-12-03T12:00:00Z")]) for n in range(16)]
        week = self.run_course("week", assignments=exams + unlocking)
        self.assertEqual(week["introduced_this_week"]["more"], 1)
        self.assertEqual(week["tests_coming"]["more"], 1)

    def test_discuss_missing_leaves_out_excused(self):
        subs = [entry(ANA, 1, missing=True), entry(BEN, 1, missing=True, excused=True)]
        rows = self.run_course("today", assignments=[assignment(1, "2026-11-30T20:00:00Z")],
                               submissions=subs)["prep"]["discuss"]["assignments"]["items"]
        self.assertEqual(rows[0]["missing"], 1)

    def test_a_test_already_past_today_is_not_coming(self):
        a = [assignment(1, "2026-12-01T12:00:00Z", name="Morning Exam", published=False),
             assignment(2, "2026-12-01T20:00:00Z", name="Evening Exam")]
        prep = self.run_course("today", assignments=a)["prep"]
        self.assertEqual([r["name"] for r in prep["tests_coming"]["items"]], ["Evening Exam"])
        self.assertEqual(prep["ready_before_class"]["items"], [])

    def test_section_dates_are_flagged_on_tests_and_topics(self):
        dates = [base_dates(due_at="2026-12-20T20:00:00Z"), {"title": "Sec A", "due_at": "2026-12-02T20:00:00Z"}]
        a = [assignment(1, "2026-12-20T20:00:00Z", name="Final Exam", all_dates=dates),
             assignment(2, "2026-12-02T20:00:00Z", name="Discussion work", all_dates=[
                 base_dates(due_at="2026-12-02T20:00:00Z"), {"title": "Sec", "due_at": "2026-12-09T20:00:00Z"}])]
        topics = [{"id": 5, "title": "Graded", "assignment_id": 2, "assignment": {"id": 2, "due_at": "2026-12-09T20:00:00Z"}}]
        quizzes = [quiz(30, "2026-12-03T20:00:00Z", all_dates=[base_dates(due_at="2026-12-03T20:00:00Z"),
                                                               {"title": "Sec", "due_at": "2026-12-04T20:00:00Z"}])]
        prep = self.run_course("today", assignments=a, discussion_topics=topics, quizzes=quizzes)["prep"]
        self.assertEqual([r.get("sections") for r in prep["tests_coming"]["items"]], [True, True])
        self.assertEqual(prep["tests_coming"]["items"][1]["name"], "Quiz 30")
        self.assertEqual(prep["tests_coming"]["items"][0]["due_at"], "2026-12-02T20:00:00Z")
        row = prep["discuss"]["topics"]["items"][0]
        self.assertEqual((row["due_at"], row["sections"]), ("2026-12-02T20:00:00Z", True))

    def test_section_event_children_are_listed_once(self):
        child = {"title": "Lab (Sec)", "start_at": "2026-12-01T14:00:00Z", "end_at": "2026-12-01T15:00:00Z"}
        events = [dict(child, context_code="course_section_%d" % n) for n in (1, 2, 3)]
        rows = self.run_course("today", calendar_events=events)["prep"]["covering"]["events"]["items"]
        self.assertEqual(len(rows), 1)

    def test_unexpected_shapes_do_not_crash_the_course(self):
        events = [{"title": "E", "start_at": "2026-12-01T14:00:00Z", "end_at": "2026-12-01T15:00:00Z", "description": 5}]
        topics = [{"id": 1, "title": "T", "assignment": "x", "published": True, "delayed_post_at": "2026-12-02T12:00:00Z"}]
        modules = [module(1, [item("Discussion", 1)], unlock_at="2026-12-01T12:00:00Z")]
        for period in ("today", "week"):
            course = self.run_course(period, calendar_events=events, discussion_topics=topics, modules=modules)
            self.assertIn("to_grade_total", course)

    def test_covering_says_when_quizzes_or_topics_could_not_be_read(self):
        failed = operations.OperationError("403")
        covering = self.run_course("today", quizzes=failed, discussion_topics=failed)["prep"]["covering"]
        self.assertEqual(covering["not_checked"], ["quizzes", "topics"])


class TestOutlookCost(unittest.TestCase):
    """The reviewer's course: 300 students, 40 assignments, one due every 3 days from 90 days ago,
    all with work waiting and a comment from every student."""
    def canvas(self):
        roster = [student(n, "S%03d" % n) for n in range(1000, 1300)]
        assignments = [assignment(n, (NOW + datetime.timedelta(days=3 * n - 90)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                  needs_grading_count=5) for n in range(1, 41)]
        subs = [entry(row["user_id"], a["id"], workflow_state="submitted", submitted_at=a["due_at"],
                      submission_comments=[{"author_id": row["user_id"], "created_at": a["due_at"]}])
                for a in assignments for row in roster]
        return OutlookCanvas([teaching(12)], c12={"assignments": assignments, "enrollments": roster,
                                                  "students/submissions": subs})

    def test_one_large_course_takes_25_guard_calls_or_fewer_for_either_period(self):
        for period in ("today", "week"):
            canvas = self.canvas()
            result = canvas.run(period)
            self.assertEqual(result["courses_skipped"], [])
            self.assertLessEqual(len(canvas.paths), 25, (period, len(canvas.paths)))
            self.assertTrue(all("grouped=1" in path for path in canvas.reads()))
            self.assertEqual(result["courses"][0]["to_grade_total"], 200)
            self.assertEqual(len(canvas.reads("enrollments")), 3)         # the roster is 300 students

    def test_the_class_prep_reads_cost_four_calls_a_course_and_a_fifth_only_for_the_syllabus(self):
        new = lambda canvas: [p for p in canvas.paths if re.search(r"/(modules|quizzes|discussion_topics)\?|^calendar_events|syllabus_body", p)]
        for period in ("today", "week"):
            for modules, expected in (([], 5), ([module(1, unlock_at="2026-12-01T12:00:00Z")], 4)):
                canvas = OutlookCanvas([teaching(12)], c12={"assignments": [], "enrollments": ROSTER,
                                                            "students/submissions": [], "modules": modules})
                canvas.run(period)
                self.assertEqual(len(new(canvas)), expected, (period, modules))

    def test_every_page_of_students_is_followed(self):
        canvas = self.canvas()
        late_row = [entry(1299, 40, late=True, submitted_at="2026-12-01T10:00:00Z")]
        canvas.by_course["c12"]["students/submissions"] += late_row
        late = canvas.run("today")["courses"][0]["late_since_yesterday"]["items"]
        self.assertEqual([(row["assignment_id"], row["late"]) for row in late], [(40, 1)])   # the 3rd page of students


class TestOutlookThroughTheRealGuard(GuardTestCase):
    """What the real guard prints for a `get -o json` read is what class-outlook parses: a list
    is {"items", "next"}, an object is {"object"}, and `next` is followed."""
    def test_class_outlook_reads_the_real_guards_output(self):
        base = "https://%s/api/v1/" % HOST
        roster = [student(n, "S%03d" % n) for n in range(1000, 1101)]            # 101 students: two pages
        secret = "SECRET COMMENT TEXT"
        rows = lambda users: [{"user_id": n, "submissions": [dict(entry(n, 7, workflow_state="submitted",
                              submitted_at="2026-11-30T12:00:00Z", submission_comments=[
                                  {"author_id": n, "created_at": "2026-12-01T10:00:00Z", "comment": secret}]))]}
                              for n in users]
        seen = []

        def canvas(request, *args, **kwargs):
            url = request.full_url
            seen.append(url)
            path = urllib.parse.urlsplit(url).path[len("/api/v1/"):]
            second = "page=2" in url
            if path == "courses":
                return FakeResponse(payload=[teaching(12)])
            if path == "users/self/profile":
                return FakeResponse(payload={"time_zone": "America/New_York"})
            if path == "conversations/unread_count":
                return FakeResponse(payload={"unread_count": "3"})
            if path.endswith("/assignments"):
                return FakeResponse(payload=[assignment(7, "2026-11-20T12:00:00Z", needs_grading_count=101)])
            if path.endswith("/enrollments"):
                return FakeResponse(payload=roster)
            if path.endswith(("/modules", "/quizzes", "/discussion_topics")) or path == "calendar_events":
                return FakeResponse(payload=[])
            if path == "courses/12":
                return FakeResponse(payload={"id": 12, "syllabus_body": "<p>Week 1</p>"})
            self.assertIn("grouped=1", url)
            nxt = {} if second else {"Link": '<%s%s?%s&page=2>; rel="next"' % (
                base, path, urllib.parse.urlsplit(url).query)}
            return FakeResponse(headers=nxt, payload=rows(range(1100, 1101) if second else range(1000, 1100)))

        def real_guard_get(path):
            code, out = self.run_main(["get", path, "-o", "json"])
            self.assertEqual(code, 0, self.last_stderr)
            return json.loads(out)

        args = mock.Mock(period="today", all_current=False, course_id=["12"])
        with mock.patch("urllib.request.urlopen", side_effect=canvas), \
                mock.patch.object(operations, "guard_get", side_effect=real_guard_get), \
                mock.patch.object(operations, "utcnow", return_value=NOW):
            result = operations.class_outlook(args)
        self.assertEqual(result["unread_messages"], 3)
        self.assertEqual(result["time_zone"]["name"], "America/New_York")
        self.assertEqual(result["courses"][0]["to_grade"]["items"][0]["needs_grading"], 101)
        self.assertEqual(result["courses"][0]["to_grade"]["items"][0]["oldest_waiting_since"], "2026-11-30T12:00:00Z")
        self.assertTrue(any("page=2" in url for url in seen))
        self.assertEqual(result["courses"][0]["prep"]["covering"]["syllabus_has_text"], True)
        self.assertNotIn(secret, json.dumps(result))

class TestAllItemsStopsRatherThanCutsShort(unittest.TestCase):
    def test_a_next_link_the_guard_could_not_follow_is_refused_not_taken_as_the_end(self):
        page = {"items": [{"id": 1}], "next": None, "next_error": "next-page link points off the pinned host"}
        with mock.patch.object(operations, "guard_get", return_value=page):
            with self.assertRaises(operations.OperationError) as caught:
                operations.all_items("courses/12/sections")
        self.assertIn("off the pinned host", str(caught.exception))

    def test_the_walk_stops_at_the_page_cap(self):
        pages = lambda path, *key: {"items": [{"id": path}], "next": path + "x"}
        with mock.patch.object(operations, "guard_get", side_effect=pages) as get, \
                mock.patch.object(operations, "PAGE_CAP", 3):
            with self.assertRaises(operations.OperationError) as caught:
                operations.all_items("p")
        self.assertEqual(get.call_count, 3)
        self.assertIn("more than 3 pages", str(caught.exception))


class TestQuizSubmissionsThroughTheRealGuard(GuardTestCase):
    RUN = staticmethod(subprocess.run)

    def real_guard(self, command, **kwargs):
        """subprocess.run with the guard's own argv sent to its main(); anything else (the guard's
        own parent-process lookup) runs for real."""
        if command[0] != operations.GUARD:
            return self.RUN(command, **kwargs)
        code, out = self.run_main(command[1:])
        return subprocess.CompletedProcess(command, code, out, self.last_stderr)

    def test_the_wrapped_list_is_read_page_by_page_by_the_real_guard(self):
        path = "courses/12/quizzes/5/submissions"
        link = {"Link": '<https://%s/api/v1/%s?per_page=100&page=2>; rel="next"' % (HOST, path)}
        pages = [FakeResponse(headers=link, payload={"quiz_submissions": [{"id": 55}, {"id": 56}]}),
                 FakeResponse(payload={"quiz_submissions": [{"id": 57}]})]

        with mock.patch("urllib.request.urlopen", side_effect=pages) as urlopen, \
                mock.patch.object(operations.subprocess, "run", side_effect=self.real_guard):
            found = operations.quiz_submissions("12", "5")
        self.assertEqual([row["id"] for row in found], [55, 56, 57])
        self.assertEqual(urlopen.call_count, 2)

    def test_an_off_host_next_link_stops_the_read_instead_of_cutting_the_class_short(self):
        link = {"Link": '<https://other.example.com/api/v1/courses/12/quizzes/5/submissions?page=2>; rel="next"'}

        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResponse(headers=link, payload={"quiz_submissions": [{"id": 55}]})), \
                mock.patch.object(operations.subprocess, "run", side_effect=self.real_guard):
            with self.assertRaises(operations.OperationError) as caught:
                operations.quiz_submissions("12", "5")
        self.assertIn("other.example.com", str(caught.exception))


SPRING = term("2027-01-11T05:00:00Z", "2027-05-08T04:00:00Z")     # Jan 11 - May 8, New York


class CheckCanvas(object):
    """A fake guard_get for course-check and course-copy: the course, the profile's zone, and one
    list per kind of object, keyed by course."""
    def __init__(self, courses=None, zone="America/New_York", **rows):
        self.courses = courses or {"12": {"id": 12, "name": "Bio 102", "term": SPRING}}
        self.zone, self.rows, self.paths = zone, rows, []

    def __call__(self, path):
        self.paths.append(path)
        if path.startswith("users/self/profile"):
            return {"object": {"time_zone": self.zone}}
        match = re.fullmatch(r"courses/(\d+)\?include\[\]=term", path)
        if match:
            if match.group(1) not in self.courses:
                raise operations.OperationError("API Only guard failed: 404 not found")
            return {"object": self.courses[match.group(1)]}
        if path in self.rows:
            value = self.rows[path]
            if isinstance(value, Exception):
                raise value
            return value() if callable(value) else value
        for kind, template in operations.CHECK_READS:
            if path == template % 12:
                return {"items": self.rows.get(kind, []), "next": None}
        raise AssertionError("unexpected read %s" % path)


def checked(canvas, start=None, end=None):
    args = mock.Mock(course_id="12", term_start=start, term_end=end)
    with mock.patch.object(operations, "guard_get", side_effect=canvas):
        return json.loads(json.dumps(operations.course_check(args)))


def found(report):
    return [(row["type"], row["field"], row["problem"]) for row in report["problems"]["items"]]


class TestCourseCheck(unittest.TestCase):
    def test_a_date_outside_the_term_is_flagged_and_one_inside_is_not(self):
        report = checked(CheckCanvas(assignments=[
            assignment(1, "2026-12-20T04:59:00Z"),                       # 23:59 Dec 19: before the term
            assignment(2, "2027-02-01T04:59:00Z"),
            assignment(3, "2027-05-09T03:59:00Z", peer_reviews_assign_at="2027-05-12T03:59:00Z")]))
        self.assertEqual(found(report), [("assignments", "due_at", "outside the term"),
                                         ("assignments", "due_at", "outside the term"),
                                         ("assignments", "peer_reviews_assign_at", "outside the term")])
        row = report["problems"]["items"][0]
        self.assertEqual((row["id"], row["name"], row["value"]), (1, "Work 1", "2026-12-20T04:59:00Z"))
        self.assertEqual(report["counts"]["assignments"], 3)

    def test_dates_out_of_order_are_flagged(self):
        report = checked(CheckCanvas(assignments=[
            assignment(1, "2027-02-01T04:59:00Z", unlock_at="2027-02-02T05:00:00Z"),
            assignment(2, "2027-02-01T04:59:00Z", lock_at="2027-01-31T05:00:00Z"),
            assignment(3, "2027-02-01T04:59:00Z", unlock_at="2027-01-25T05:00:00Z", lock_at="2027-02-08T05:00:00Z")]))
        self.assertEqual(found(report), [("assignments", "unlock_at", "opens after it is due"),
                                         ("assignments", "lock_at", "closes before it is due")])

    def test_only_unpublished_work_due_in_the_first_two_weeks_is_flagged(self):
        report = checked(CheckCanvas(assignments=[
            assignment(1, "2027-01-20T04:59:00Z", published=False),       # week 2, unpublished
            assignment(2, "2027-01-20T04:59:00Z"),                        # week 2, published
            assignment(3, "2027-02-10T04:59:00Z", published=False)],      # week 5, unpublished
            quizzes=[{"id": 5, "title": "Quiz 1", "due_at": "2027-01-14T04:59:00Z", "published": False}]))
        self.assertEqual([(row["type"], row["id"], row["problem"]) for row in report["problems"]["items"]],
                         [("assignments", 1, "due in the first two weeks and not published"),
                          ("quizzes", 5, "due in the first two weeks and not published")])

    def test_a_base_date_outside_the_term_is_checked_beside_a_section_date_inside_it(self):
        # the review's fix_overridden: the teacher view's top-level due_at is the section's date
        report = checked(CheckCanvas(assignments=[assignment(1, "2027-02-01T04:59:00Z", all_dates=[
            {"base": True, "title": "Everyone else", "due_at": "2026-12-10T04:59:00Z"},
            {"title": "Section 2", "due_at": "2027-02-01T04:59:00Z"}])]))
        self.assertEqual(found(report), [("assignments", "due_at", "outside the term")])
        self.assertEqual(report["problems"]["items"][0]["value"], "2026-12-10T04:59:00Z")
        # read with override_assignment_dates=false the top level is the base: still one row, not two
        report = checked(CheckCanvas(assignments=[assignment(1, "2026-12-10T04:59:00Z", all_dates=[
            {"base": True, "title": "Everyone else", "due_at": "2026-12-10T04:59:00Z"}])]))
        self.assertEqual(found(report), [("assignments", "due_at", "outside the term")])

    def test_an_assignment_with_only_section_dates_still_has_its_own_dates_checked(self):
        # Canvas lists no base entry for an assignment visible only to its overrides
        report = checked(CheckCanvas(assignments=[assignment(2, None, peer_reviews_assign_at="2027-06-01T04:59:00Z",
                                                             all_dates=[{"title": "Section 001", "due_at": "2027-02-01T04:59:00Z"}])]))
        self.assertEqual(found(report), [("assignments", "peer_reviews_assign_at", "outside the term")])

    def test_assignments_are_read_with_their_base_dates_not_the_teachers_overridden_view(self):
        self.assertIn("override_assignment_dates=false", operations.CHECK_READS[0][1])
        self.assertIn("include[]=all_dates", operations.CHECK_READS[0][1])
        self.assertIn("override_assignment_dates=false", operations.SOURCE_ASSIGNMENTS)
        self.assertIn("include[]=all_dates", operations.SOURCE_ASSIGNMENTS)

    def test_a_graded_quiz_is_reported_once_through_its_assignment(self):
        report = checked(CheckCanvas(
            assignments=[assignment(1, "2026-12-01T15:00:00Z")],
            quizzes=[{"id": 5, "title": "Quiz 1", "assignment_id": 1, "due_at": "2026-12-01T15:00:00Z"},
                     {"id": 6, "title": "Practice", "due_at": "2026-12-01T15:00:00Z"}]))
        self.assertEqual([(row["type"], row["id"]) for row in report["problems"]["items"]],
                         [("assignments", 1), ("quizzes", 6)])
        self.assertTrue(any("show_correct_answers_at" in line for line in report["not_checked"]))

    def test_an_override_date_outside_the_term_names_its_section(self):
        report = checked(CheckCanvas(assignments=[assignment(1, "2027-02-01T04:59:00Z", all_dates=[
            {"base": True, "due_at": "2027-02-01T04:59:00Z"},
            {"title": "Section 2", "due_at": "2027-06-01T04:59:00Z"}])]))
        self.assertEqual(found(report), [("assignments", "due_at (Section 2)", "outside the term")])

    def test_override_dates_canvas_will_not_list_are_named_as_not_checked(self):
        report = checked(CheckCanvas(assignments=[assignment(1, "2027-02-01T04:59:00Z", all_dates=[], all_dates_count=40)]))
        self.assertEqual(found(report), [("assignments", "all_dates_count", "has too many section and student dates for "
                                                                      "Canvas to list; not checked")])
        self.assertEqual(report["problems"]["items"][0]["value"], 40)

    def test_every_kind_of_object_is_read_and_its_dates_checked(self):
        before = "2026-12-01T15:00:00Z"
        report = checked(CheckCanvas(
            quizzes=[{"id": 5, "title": "Quiz 1", "unlock_at": before, "published": True}],
            announcements=[{"id": 6, "title": "Welcome", "delayed_post_at": before}],
            discussion_topics=[{"id": 7, "title": "Intros", "todo_date": before, "published": True}],
            calendar_events=[{"id": 8, "title": "Exam", "start_at": before, "end_at": before}],
            modules=[{"id": 9, "name": "Week 1", "unlock_at": before, "published": True}],
            pages=[{"page_id": 10, "title": "Syllabus", "url": "syllabus", "publish_at": before}]))
        self.assertEqual(found(report), [
            ("quizzes", "unlock_at", "outside the term"),
            ("discussion_topics", "todo_date", "outside the term"),
            ("announcements", "delayed_post_at", "outside the term"),
            ("calendar_events", "start_at", "outside the term"),
            ("calendar_events", "end_at", "outside the term"),
            ("modules", "unlock_at", "outside the term"),
            ("pages", "publish_at", "outside the term")])
        self.assertEqual(report["problems"]["items"][-1]["id"], 10)
        self.assertEqual(sorted(report["counts"]), sorted(kind for kind, _ in operations.CHECK_READS))
        self.assertTrue(any("text" in line for line in report["not_checked"]))
        self.assertTrue(any("New Quizzes" in line for line in report["not_checked"]))

    def test_problems_are_capped_at_50_with_a_more_count(self):
        report = checked(CheckCanvas(assignments=[assignment(n, "2026-12-01T15:00:00Z") for n in range(60)]))
        self.assertEqual((len(report["problems"]["items"]), report["problems"]["more"]), (50, 10))

    def test_the_term_comes_from_the_flags_read_as_whole_local_days(self):
        report = checked(CheckCanvas(assignments=[assignment(1, "2027-01-11T04:59:00Z"),     # 23:59 Jan 10
                                                  assignment(2, "2027-03-02T04:59:00Z")]),  # 23:59 Mar 1
                         "2027-01-11", "2027-03-01")
        self.assertEqual([row["id"] for row in report["problems"]["items"]], [1])
        self.assertEqual(report["term"]["start"], "2027-01-11T00:00:00-05:00")
        self.assertEqual(report["time_zone"], {"name": "America/New_York", "source": "your Canvas profile"})

    def test_the_term_defaults_to_the_course_dates_when_it_is_restricted_to_them(self):
        course = {"id": 12, "name": "Bio 102", "term": SPRING, "restrict_enrollments_to_course_dates": True,
                  "start_at": "2027-02-01T05:00:00Z", "end_at": "2027-03-01T05:00:00Z"}
        report = checked(CheckCanvas({"12": course}, assignments=[assignment(1, "2027-01-20T04:59:00Z")]))
        self.assertEqual(found(report), [("assignments", "due_at", "outside the term")])
        course = dict(course, restrict_enrollments_to_course_dates=False, term={})
        self.assertEqual(checked(CheckCanvas({"12": course}))["term"]["start"], "2027-02-01T05:00:00+00:00")

    def test_no_term_dates_anywhere_is_refused_with_the_flag_names(self):
        for course, flags in (({"id": 12, "term": {"start_at": None, "end_at": None}}, (None, None)),
                              ({"id": 12, "term": SPRING}, ("2027-01-11", None)),
                              ({"id": 12, "term": SPRING}, ("2027-01-11", "2027-01-10")),
                              ({"id": 12, "term": SPRING}, ("01/11/2027", "2027-05-01"))):
            with self.assertRaises(operations.OperationError) as caught:
                checked(CheckCanvas({"12": course}), *flags)
            self.assertIn("--term-start", str(caught.exception))

    def test_course_check_runs_without_a_prompt_and_is_parsed(self):
        args = operations.parser().parse_args(["course-check", "--course-id", "12", "--term-start", "2027-01-11",
                                               "--term-end", "2027-05-07"])
        self.assertEqual((args.term_start, args.term_end), ("2027-01-11", "2027-05-07"))
        self.assertIs(operations.OPERATIONS["course-check"], operations.course_check)

    def test_course_check_only_reads(self):
        with open(SOURCE) as handle:
            source = handle.read()
        body = source[source.index("# course-check:"):source.index("# course-copy:")]
        for write in ("guard_write", "guard_command", "guard_post_policy", "guard_hide_grades", "subprocess"):
            self.assertNotIn(write, body)


NEW_YORK = zoneinfo.ZoneInfo("America/New_York")
COPY = {"source_course_id": 7, "old_start": "2026-01-12", "old_end": "2026-05-08",     # Mon - Fri, 116 days
        "new_start": "2026-08-19", "new_end": "2026-12-11"}                            # Wed - Fri, 114 days


def utc(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def copy_dates(definition=COPY):
    return {key: datetime.date.fromisoformat(definition[key]) for key in ("old_start", "old_end", "new_start", "new_end")}


def copy_canvas(target=None, source_assignments=(), zone="America/New_York", **extra):
    rows = {"courses/12/%s?per_page=100" % kind: {"items": [], "next": None} for kind in operations.COPY_EMPTY}
    rows[operations.SOURCE_ASSIGNMENTS % 7] = {"items": list(source_assignments), "next": None}
    rows["courses/12/content_migrations?per_page=100"] = {"items": [], "next": None}
    for kind, items in (target or {}).items():
        rows["courses/12/%s?per_page=100" % kind] = {"items": items, "next": None}
    rows.update(extra)
    return CheckCanvas({"12": {"id": 12, "name": "Bio 102 Fall", "term": {"name": "Fall 2026"}},
                        "7": {"id": 7, "name": "Bio 102 Spring", "term": {"name": "Spring 2026"}}}, zone=zone, **rows)


def run_copy(canvas, definition=COPY, yes=False, expect=None, evidence=None):
    args = mock.Mock(course_id="12", definition="copy.json", dry_run=not yes, yes=yes, expect_plan=expect)
    with mock.patch.object(operations, "definition_file", return_value=copy.deepcopy(definition)), \
            mock.patch.object(operations, "guard_get", side_effect=canvas), \
            mock.patch.object(operations, "guard_write", return_value=evidence) as write, \
            mock.patch("sys.stdout", io.StringIO()) as out:
        result = operations.course_copy(args)
    return json.loads(out.getvalue().splitlines()[0]), write, result


class TestCourseCopyShift(unittest.TestCase):
    """Canvas's formula, worked by hand from app/models/importers/course_content_importer.rb#shift_date."""

    def test_a_monday_lands_on_a_monday_scaled_to_the_new_term_at_the_same_local_time(self):
        # Mon Feb 2 23:59 EST: 21 of 116 days in, so 114 * 21/116 = 20.6 -> 21 days: Wed Sep 9.
        # Not a Monday, so forward to Mon Sep 14, then back a week (Sep 7 is still in the term).
        moved = operations.shifted(utc("2026-02-03T04:59:00Z"), copy_dates(), {}, NEW_YORK)
        self.assertEqual(moved.astimezone(NEW_YORK).isoformat(), "2026-09-07T23:59:00-04:00")

    def test_a_substitution_moves_the_day(self):
        moved = operations.shifted(utc("2026-02-03T04:59:00Z"), copy_dates(), {"1": 2}, NEW_YORK)
        self.assertEqual(moved.astimezone(NEW_YORK).isoformat(), "2026-09-08T23:59:00-04:00")   # a Tuesday

    def test_the_day_is_taken_in_the_shift_zone_not_utc(self):
        # 23:59 on Mon Feb 2 in New York is already Tuesday in UTC: the weekday kept is Monday's
        moved = operations.shifted(utc("2026-02-03T04:59:00Z"), copy_dates(), {}, NEW_YORK)
        self.assertEqual(moved.astimezone(NEW_YORK).weekday(), 0)

    def test_rounding_is_rubys_half_away_from_zero_not_pythons_half_even(self):
        # Tue Jan 6 is half way through Jan 5-7, so 13 * 0.5 = 6.5 days into Jan 20 - Feb 2.
        # Ruby rounds that to 7: Tue Jan 27, already a Tuesday, so it stays. Half-even would give
        # 6: Mon Jan 26, forward to Tue Jan 27, then back a week to Jan 20.
        dates = {"old_start": datetime.date(2026, 1, 5), "old_end": datetime.date(2026, 1, 7),
                 "new_start": datetime.date(2026, 1, 20), "new_end": datetime.date(2026, 2, 2)}
        moved = operations.shifted(utc("2026-01-06T12:00:00Z"), dates, {}, datetime.timezone.utc)
        self.assertEqual(moved.isoformat(), "2026-01-27T12:00:00+00:00")

    def test_rounding_is_rubys_float_round_exactly(self):
        for value, rounded in ((0.49999999999999994, 0), (0.5, 1), (-0.5, -1), (2.5, 3), (-2.5, -3),
                               (-0.49999999999999994, 0), (6.4, 6), (-6.6, -7)):
            self.assertEqual(operations.ruby_round(value), rounded, repr(value))

    def test_the_reviews_compressed_term_case_matches_canvas(self):
        # 98 days onto 49, one day before the old start: 49 * (-1/98) = -0.49999999999999994, which
        # Ruby rounds to 0: Mon May 18, forward to Sun May 24 (back a week is before the start).
        # int(abs(x) + 0.5) gives -1: Sun May 17, a week early.
        dates = {"old_start": datetime.date(2026, 1, 12), "old_end": datetime.date(2026, 4, 20),
                 "new_start": datetime.date(2026, 5, 18), "new_end": datetime.date(2026, 7, 6)}
        moved = operations.shifted(utc("2026-01-12T04:59:00Z"), dates, {}, NEW_YORK)
        self.assertEqual(moved.astimezone(NEW_YORK).isoformat(), "2026-05-24T23:59:00-04:00")

    def test_a_shorter_term_compresses_the_dates(self):
        # Mon Apr 27: 105 of 116 days in; 53 * 105/116 = 47.97 -> 48 days into Jun 1 - Jul 24: Sun
        # Jul 19, forward to Mon Jul 20, back a week to Mon Jul 13. A constant offset is September.
        dates = dict(copy_dates(), new_start=datetime.date(2026, 6, 1), new_end=datetime.date(2026, 7, 24))
        moved = operations.shifted(utc("2026-04-28T03:59:00Z"), dates, {}, NEW_YORK)
        self.assertEqual(moved.astimezone(NEW_YORK).isoformat(), "2026-07-13T23:59:00-04:00")

    def test_a_date_before_the_old_term_lands_before_the_new_one_rounding_away_from_zero(self):
        # Mon Feb 23 is 7 days before Mar 2 - Mar 4: 3 * -7/2 = -10.5 -> Ruby -11: Mon Apr 20,
        # already a Monday. Rounding toward zero gives -10: Tue Apr 21, forward to Mon Apr 27, and
        # back a week would be before the May 1 start, so Apr 27.
        dates = {"old_start": datetime.date(2026, 3, 2), "old_end": datetime.date(2026, 3, 4),
                 "new_start": datetime.date(2026, 5, 1), "new_end": datetime.date(2026, 5, 4)}
        moved = operations.shifted(utc("2026-02-23T12:00:00Z"), dates, {}, datetime.timezone.utc)
        self.assertEqual(moved.isoformat(), "2026-04-20T12:00:00+00:00")


OVERRIDDEN = dict(assignment(31, "2026-02-03T04:59:00Z", has_overrides=True), name="Lab 1")


class TestCourseCopyPlan(unittest.TestCase):
    def test_the_dry_run_shows_the_plan_and_the_exact_post_and_sends_nothing(self):
        canvas = copy_canvas(source_assignments=[OVERRIDDEN, assignment(32, "2026-03-03T04:59:00Z"),
                                                 assignment(33, None)])
        plan, write, _ = run_copy(canvas, dict(COPY, day_substitutions={"1": "2"}))
        self.assertEqual((plan["source"]["name"], plan["source"]["term"], plan["target"]["name"], plan["target"]["term"]),
                         ("Bio 102 Spring", "Spring 2026", "Bio 102 Fall", "Fall 2026"))
        self.assertEqual(plan["time_zone"], {"name": "America/New_York", "source": "your Canvas profile"})
        self.assertEqual(plan["target_counts"], dict((kind, 0) for kind in operations.COPY_EMPTY))
        self.assertEqual(plan["not_copied_overrides"]["assignments"], [{"id": 31, "name": "Lab 1"}])
        self.assertIn("re-create", plan["not_copied_overrides"]["heading"])
        self.assertEqual(plan["samples"][0], {"id": 31, "name": "Lab 1", "due_at": "2026-02-02T23:59:00-05:00",
                                              "copied_due_at": "2026-09-08T23:59:00-04:00"})
        self.assertEqual(len(plan["samples"]), 2)
        self.assertEqual(len(plan["plan_digest"]), 64)
        write.assert_called_once()
        self.assertEqual(write.call_args[0][3], "dry-run")
        self.assertEqual(write.call_args[0][:3], ("post", "courses/12/content_migrations", {
            "migration_type": "course_copy_importer", "settings": {"source_course_id": 7},
            "date_shift_options": {"shift_dates": True, "old_start_date": "2026-01-12", "old_end_date": "2026-05-08",
                                   "new_start_date": "2026-08-19", "new_end_date": "2026-12-11",
                                   "day_substitutions": {"1": 2}, "time_zone": "America/New_York"}}))
        self.assertEqual(plan["body"], write.call_args[0][2])

    def test_section_and_student_dates_are_decided_from_all_dates(self):
        both = [{"base": True, "due_at": "2026-02-03T04:59:00Z"}, {"title": "Section 2", "due_at": "2026-02-05T04:59:00Z"}]
        rows = [dict(assignment(41, "2026-02-03T04:59:00Z", all_dates=both), has_overrides=False),
                dict(assignment(42, "2026-02-03T04:59:00Z", all_dates=[], all_dates_count=30)),
                dict(assignment(43, "2026-02-03T04:59:00Z", all_dates=[{"title": "Only Ana", "due_at": None}])),
                dict(assignment(44, "2026-02-03T04:59:00Z", all_dates=both[:1]), has_overrides=True)]
        plan, _, _ = run_copy(copy_canvas(source_assignments=rows))
        self.assertEqual([a["id"] for a in plan["not_copied_overrides"]["assignments"]], [41, 42, 43])
        self.assertEqual(plan["not_copied_overrides"]["overrides_unknown"], 0)
        self.assertNotIn("warning", plan["not_copied_overrides"])

    def test_a_concluded_source_that_shows_neither_field_is_warned_about_not_listed_as_empty(self):
        # what Canvas returns a teacher of a concluded course: no has_overrides (it needs manage
        # rights; source: lib/api/v1/assignment.rb#assignment_json) and here no all_dates either
        rows = [{key: value for key, value in assignment(n, "2026-02-03T04:59:00Z").items() if key != "has_overrides"}
                for n in (51, 52)]
        plan, write, _ = run_copy(copy_canvas(source_assignments=rows))
        overrides = plan["not_copied_overrides"]
        self.assertEqual((overrides["assignments"], overrides["overrides_unknown"]), ([], 2))
        self.assertEqual(overrides["warning"], "override information is not visible from the source course; "
                                               "check each assignment's Assign To before the term")
        write.assert_called_once()                     # still allowed

    def test_an_unfinished_copy_into_the_target_is_refused_naming_it(self):
        for state in ("pre_processing", "running", "queued", "waiting_for_select", None):
            canvas = copy_canvas(**{"courses/12/content_migrations?per_page=100": {"items": [
                {"id": 55, "migration_type": "course_copy_importer", "workflow_state": state}], "next": None}})
            with mock.patch.object(operations, "guard_write") as write:
                with self.assertRaises(operations.OperationError) as caught:
                    run_copy(canvas, dict(COPY, into_nonempty=True))
            write.assert_not_called()
            self.assertIn("55", str(caught.exception))
            self.assertIn(repr(state), str(caught.exception))

    def test_any_unfinished_migration_into_the_target_is_refused_whatever_its_type(self):
        for kind, state in (("zip_file_importer", "running"), ("common_cartridge_importer", "pre_processing"),
                            ("canvas_cartridge_importer", "waiting_for_select")):
            canvas = copy_canvas(**{"courses/12/content_migrations?per_page=100": {"items": [
                {"id": 61, "migration_type": kind, "workflow_state": state}], "next": None}})
            with mock.patch.object(operations, "guard_write") as write:
                with self.assertRaises(operations.OperationError) as caught:
                    run_copy(canvas, dict(COPY, into_nonempty=True))
            write.assert_not_called()
            self.assertIn("61 (%s) is %r" % (kind, state), str(caught.exception))

    def test_a_blocking_import_names_the_way_out_and_never_says_wait(self):
        canvas = copy_canvas(**{"courses/12/content_migrations?per_page=100": {"items": [
            {"id": 61, "migration_type": "zip_file_importer", "workflow_state": "waiting_for_select"}], "next": None}})
        with self.assertRaises(operations.OperationError) as caught:
            run_copy(canvas)
        message = str(caught.exception)
        for words in ("61 (zip_file_importer) is 'waiting_for_select'", "Settings > Import Course Content",
                      "ask Canvas support to clear it", "no API to cancel"):
            self.assertIn(words, message)
        self.assertNotIn("wait for", message)

    def test_a_completed_earlier_copy_counts_as_content_and_is_in_the_digest(self):
        earlier = {"courses/12/content_migrations?per_page=100": {"items": [
            {"id": 54, "migration_type": "course_copy_importer", "workflow_state": "completed"},
            {"id": 53, "migration_type": "course_copy_importer", "workflow_state": "failed"},
            {"id": 52, "migration_type": "zip_file_importer", "workflow_state": "completed"}], "next": None}}
        with mock.patch.object(operations, "guard_write") as write:
            with self.assertRaises(operations.OperationError) as caught:
                run_copy(copy_canvas(**earlier))
        write.assert_not_called()
        self.assertIn("54", str(caught.exception))
        plan, _, _ = run_copy(copy_canvas(**earlier), dict(COPY, into_nonempty=True))
        self.assertEqual(plan["target_copies"], [{"id": 54, "workflow_state": "completed"},
                                                 {"id": 53, "workflow_state": "failed"}])
        self.assertNotEqual(plan["plan_digest"], run_copy(copy_canvas(), dict(COPY, into_nonempty=True))[0]["plan_digest"])

    def test_no_substitutions_sends_none(self):
        _, write, _ = run_copy(copy_canvas())
        self.assertNotIn("day_substitutions", write.call_args[0][2]["date_shift_options"])

    def test_each_invalid_definition_is_refused_before_anything_is_sent(self):
        no_end = dict(COPY)
        del no_end["new_end"]
        for bad, message in ((no_end, "new_end"),
                             (dict(COPY, extra=1), "unsupported"),
                             (dict(COPY, old_start="01/12/2026"), "old_start must be a date"),
                             (dict(COPY, new_start=20260819), "new_start must be a date"),
                             (dict(COPY, old_end="2026-01-12"), "old_end must be after old_start"),
                             (dict(COPY, new_end="2026-08-01"), "new_end must be after new_start"),
                             (dict(COPY, source_course_id=12), "differ"),
                             (dict(COPY, source_course_id="x"), "source_course_id"),
                             (dict(COPY, day_substitutions={"7": 1}), "0-6"),
                             (dict(COPY, day_substitutions={"1": 9}), "0-6"),
                             (dict(COPY, day_substitutions={"1": True}), "0-6"),
                             (dict(COPY, day_substitutions={"1": "02"}), "0-6"),
                             (dict(COPY, day_substitutions=[1, 2]), "0-6"),
                             (dict(COPY, into_nonempty="yes"), "into_nonempty")):
            with self.assertRaises(operations.OperationError) as caught:
                run_copy(copy_canvas(), bad)
            self.assertIn(message, str(caught.exception))

    def test_an_unreadable_source_or_no_usable_zone_is_refused_before_anything_is_sent(self):
        with mock.patch.object(operations, "guard_write") as write:
            for definition, canvas, message in ((dict(COPY, source_course_id=8), copy_canvas(), "404"),
                                                (COPY, copy_canvas(zone=None), "time zone")):
                with self.assertRaises(operations.OperationError) as caught:
                    args = mock.Mock(course_id="12", definition="c.json", dry_run=True, yes=False)
                    with mock.patch.object(operations, "definition_file", return_value=definition), \
                            mock.patch.object(operations, "guard_get", side_effect=canvas):
                        operations.course_copy(args)
                self.assertIn(message, str(caught.exception))
        write.assert_not_called()

    def test_a_target_with_content_is_refused_with_its_counts_unless_into_nonempty(self):
        canvas = copy_canvas(target={"pages": [{"page_id": 1}, {"page_id": 2}]})
        with mock.patch.object(operations, "guard_write") as write:
            with self.assertRaises(operations.OperationError) as caught:
                run_copy(canvas)
        write.assert_not_called()
        self.assertIn("pages 2", str(caught.exception))
        self.assertIn("into_nonempty", str(caught.exception))
        plan, write, _ = run_copy(canvas, dict(COPY, into_nonempty=True))
        self.assertEqual(plan["target_counts"]["pages"], 2)
        write.assert_called_once()

    def test_the_digest_binds_the_definition_and_the_target_counts(self):
        digest = lambda canvas, definition=COPY: run_copy(canvas, definition)[0]["plan_digest"]
        first = digest(copy_canvas(), dict(COPY, into_nonempty=True))
        self.assertEqual(first, digest(copy_canvas(), dict(COPY, into_nonempty=True)))
        self.assertNotEqual(first, digest(copy_canvas(), dict(COPY, into_nonempty=True, new_end="2026-12-12")))
        self.assertNotEqual(first, digest(copy_canvas(target={"modules": [{"id": 1}]}), dict(COPY, into_nonempty=True)))

    def test_yes_with_a_digest_from_another_plan_sends_nothing(self):
        with mock.patch.object(operations, "guard_write") as write:
            with self.assertRaises(operations.OperationError) as caught:
                run_copy(copy_canvas(), yes=True, expect="0" * 64)
        write.assert_not_called()
        self.assertIn("not the plan that was approved", str(caught.exception))

    def test_course_copy_is_a_prompted_write_with_a_definition(self):
        args = operations.parser().parse_args(["course-copy", "--course-id", "12", "--definition", "c.json", "--dry-run"])
        self.assertTrue(args.dry_run)
        self.assertIs(operations.OPERATIONS["course-copy"], operations.course_copy)


MIGRATION = "courses/12/content_migrations/55"
STORED_OPTIONS = {"shift_dates": True, "old_start_date": "2026-01-12", "old_end_date": "2026-05-08",
                  "new_start_date": "2026-08-19", "new_end_date": "2026-12-11", "time_zone": "America/New_York"}


class Clock(object):
    """A fake time module: sleep advances monotonic, and nothing really waits."""
    def __init__(self):
        self.now, self.sleeps = 0.0, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def migration_canvas(states=("running", "completed"), issues=(), final="completed", stored=STORED_OPTIONS,
                     source=7, progress_url="https://canvas.test/api/v1/progress/9", **extra):
    states = list(states)
    migration = {"id": 55, "workflow_state": "running", "migration_type": "course_copy_importer",
                 "progress_url": progress_url, "settings": {"source_course_id": source}}
    if stored is not None:
        migration["audit_info"] = {"migration_settings": {"source_course_id": source, "date_shift_options": stored}}
    rows = {MIGRATION + "?include[]=audit_info": {"object": migration},
            "progress/9": lambda: {"object": {"workflow_state": states.pop(0) if len(states) > 1 else states[0]}},
            MIGRATION: {"object": {"id": 55, "workflow_state": final}},
            MIGRATION + "/migration_issues?per_page=100": {"items": list(issues), "next": None}}
    rows.update(extra)
    return copy_canvas(**rows)


def copied(canvas, definition=COPY):
    """Approve the dry run's digest, then run --yes with a guard that proves migration 55."""
    plan, _, _ = run_copy(canvas, definition)
    clock = Clock()
    with mock.patch.object(operations, "time", clock):
        plan, write, result = run_copy(canvas, definition, yes=True, expect=plan["plan_digest"],
                                       evidence={"verification": "passed", "object": {"id": 55}})
    return result, write, clock


class TestCourseCopyYes(unittest.TestCase):
    def test_the_result_points_to_course_reschedule_as_the_next_step(self):
        result, _, _ = copied(migration_canvas())
        self.assertIn("course-reschedule", result["next_step"])

    def test_a_completed_copy_is_watched_then_checked_against_the_new_term(self):
        warning = {"issue_type": "warning", "description": "Missing links found in imported content"}
        result, write, clock = copied(migration_canvas(states=("queued", "running", "completed"), issues=[warning]))
        write.assert_called_once()
        self.assertEqual(write.call_args[0][3], "yes")
        self.assertEqual(clock.sleeps, [10, 10])
        self.assertEqual((result["migration_id"], result["workflow_state"]), ("55", "completed"))
        self.assertEqual(result["read_back"], {"source_course_id": True, "date_shift_options": True})
        self.assertEqual(result["issues"], {"items": [warning], "more": 0})
        self.assertEqual(result["course_check"]["term"], {"start": "2026-08-19T00:00:00-04:00",
                                                          "end": "2026-12-11T23:59:59.999999-05:00"})

    def test_dates_left_outside_the_term_after_a_completed_copy_are_listed_not_an_error(self):
        canvas = migration_canvas()
        canvas.rows["assignments"] = [assignment(1, "2026-12-20T04:59:00Z")]
        result, _, _ = copied(canvas)
        self.assertEqual(found(result["course_check"]), [("assignments", "due_at", "outside the term")])

    def test_a_failed_copy_is_exit_3_with_its_issues(self):
        issue = {"issue_type": "error", "description": "The source course was not found."}
        with self.assertRaises(operations.GuardUncertain) as caught:
            copied(migration_canvas(states=("failed",), issues=[issue]))
        self.assertIn("failed", str(caught.exception))
        self.assertIn("The source course was not found.", str(caught.exception))

    def test_an_unknown_progress_state_is_never_success(self):
        for state in ("paused", None):
            with self.assertRaises(operations.GuardUncertain) as caught:
                copied(migration_canvas(states=(state,)))
            self.assertIn(repr(state), str(caught.exception))

    def test_still_running_after_15_minutes_is_exit_3_naming_course_check(self):
        with self.assertRaises(operations.GuardUncertain) as caught:
            copied(migration_canvas(states=("running",)))
        self.assertIn("still running", str(caught.exception))
        self.assertIn("course-check", str(caught.exception))

    def test_the_wait_is_15_minutes_polled_every_10_seconds(self):
        clock = Clock()
        canvas = migration_canvas(states=("running",))
        with mock.patch.object(operations, "time", clock), mock.patch.object(operations, "guard_get", side_effect=canvas):
            self.assertEqual(operations.watch_progress("progress/9"), "running")
        self.assertEqual((set(clock.sleeps), clock.now), ({10}, 900))

    def test_a_completed_copy_with_an_error_issue_is_exit_3(self):
        issues = [{"issue_type": "warning", "description": "w"}, {"issue_type": "error", "description": "Quiz 3 failed"}]
        with self.assertRaises(operations.GuardUncertain) as caught:
            copied(migration_canvas(issues=issues))
        self.assertIn("Quiz 3 failed", str(caught.exception))

    def test_progress_completed_but_the_migration_not_is_exit_3(self):
        with self.assertRaises(operations.GuardUncertain) as caught:
            copied(migration_canvas(final="failed"))
        self.assertIn("'failed'", str(caught.exception))

    def test_date_options_canvas_stored_other_than_sent_are_exit_3(self):
        for stored in (dict(STORED_OPTIONS, new_end_date="2026-12-12"),
                       {key: value for key, value in STORED_OPTIONS.items() if key != "time_zone"}):
            with self.assertRaises(operations.GuardUncertain) as caught:
                copied(migration_canvas(stored=stored))
            self.assertIn("date options", str(caught.exception))
        with self.assertRaises(operations.GuardUncertain) as caught:
            copied(migration_canvas(source=8))
        self.assertIn("source course 8", str(caught.exception))

    def test_stored_options_canvas_does_not_show_are_reported_unproved_not_assumed(self):
        result, _, _ = copied(migration_canvas(stored=None))
        self.assertEqual(result["read_back"], {"source_course_id": True, "date_shift_options":
                                               "not shown by this Canvas; the course-check below is the only check of the dates"})
        stored = dict(STORED_OPTIONS, shift_dates="true", day_substitutions={"1": "2"})
        result, _, _ = copied(migration_canvas(stored=stored), dict(COPY, day_substitutions={"1": 2}))
        self.assertTrue(result["read_back"]["date_shift_options"])

    def test_an_unknown_progress_state_exits_at_once_without_waiting(self):
        clock, canvas = Clock(), migration_canvas(states=("paused",))
        plan, _, _ = run_copy(canvas)
        with mock.patch.object(operations, "time", clock), self.assertRaises(operations.GuardUncertain):
            run_copy(canvas, yes=True, expect=plan["plan_digest"], evidence={"verification": "passed", "object": {"id": 55}})
        self.assertEqual(clock.sleeps, [])

    def test_canvas_saying_the_dates_were_not_adjusted_is_exit_3(self):
        for text in ("Couldn't adjust the due dates.", "Couldn't adjust dates on assignment Lab 1 (ID 4)"):
            with self.assertRaises(operations.GuardUncertain) as caught:
                copied(migration_canvas(issues=[{"issue_type": "warning", "description": text}]))
            self.assertIn("the copy completed but Canvas reports its dates were not shifted", str(caught.exception))
            self.assertIn(text, str(caught.exception))

    def test_an_audit_info_that_is_not_an_object_is_exit_3_not_a_traceback(self):
        for audit in ("oops", False, {"migration_settings": "oops"}, {"migration_settings": {"date_shift_options": []}}):
            canvas = migration_canvas()
            canvas.rows[MIGRATION + "?include[]=audit_info"]["object"]["audit_info"] = audit
            with self.assertRaises(operations.GuardUncertain) as caught:
                copied(canvas)
            self.assertIn("audit_info", str(caught.exception))

    def test_every_exit_3_after_the_post_names_the_migration_and_where_to_look(self):
        for canvas in (migration_canvas(states=("running",)), migration_canvas(states=("failed",)),
                       migration_canvas(source=8), migration_canvas(progress_url=None),
                       migration_canvas(issues=[{"issue_type": "error", "description": "x"}])):
            with self.assertRaises(operations.GuardUncertain) as caught:
                copied(canvas)
            self.assertIn("copy 55", str(caught.exception))
            self.assertIn("Settings > Import Course Content", str(caught.exception))
        canvas = migration_canvas()
        plan, _, _ = run_copy(canvas)
        with mock.patch.object(operations, "guard_write", side_effect=operations.GuardUncertain("read-back failed")):
            with self.assertRaises(operations.GuardUncertain) as caught:
                args = mock.Mock(course_id="12", definition="c.json", dry_run=False, yes=True, expect_plan=plan["plan_digest"])
                with mock.patch.object(operations, "definition_file", return_value=dict(COPY)), \
                        mock.patch.object(operations, "guard_get", side_effect=canvas), mock.patch("sys.stdout", io.StringIO()):
                    operations.course_copy(args)
        self.assertIn("course copy into course 12 was sent", str(caught.exception))
        self.assertIn("Settings > Import Course Content", str(caught.exception))

    def test_a_second_run_while_the_first_copy_is_queued_sends_nothing(self):
        """The review's two-POST reproduction: the first --yes times out with the copy queued, then
        the copy is tried again, with a fresh dry run or the same approved digest. Only one POST
        may reach Canvas."""
        canvas = migration_canvas(states=("queued",))
        listing = canvas.rows["courses/12/content_migrations?per_page=100"]
        posts = []

        def post(verb, path, body, phase):
            if phase == "yes":
                posts.append(path)
                listing["items"].append({"id": 55, "migration_type": "course_copy_importer", "workflow_state": "running"})
            return {"verification": "passed", "object": {"id": 55}}

        def attempt(digest):
            args = mock.Mock(course_id="12", definition="c.json", dry_run=digest is None, yes=digest is not None,
                             expect_plan=digest)
            with mock.patch.object(operations, "definition_file", return_value=dict(COPY)), \
                    mock.patch.object(operations, "guard_get", side_effect=canvas), \
                    mock.patch.object(operations, "guard_write", side_effect=post), \
                    mock.patch.object(operations, "time", Clock()), mock.patch("sys.stdout", io.StringIO()) as out:
                try:
                    operations.course_copy(args)
                except operations.OperationError as err:
                    return err
            return json.loads(out.getvalue().splitlines()[0])["plan_digest"]
        approved = attempt(None)
        self.assertIsInstance(attempt(approved), operations.GuardUncertain)      # sent, still queued
        again = attempt(None)                                                   # a fresh dry run
        self.assertIsInstance(again, operations.OperationError)
        self.assertIn("migration 55 (course_copy_importer) is 'running'", str(again))
        self.assertIsInstance(attempt(approved), operations.OperationError)     # the old approval
        self.assertEqual(len(posts), 1)

    def test_no_progress_to_watch_is_exit_3(self):
        with self.assertRaises(operations.GuardUncertain) as caught:
            copied(migration_canvas(progress_url=None))
        self.assertIn("progress", str(caught.exception))

    def test_a_failed_read_after_the_post_is_exit_3_and_a_refusal_before_it_exit_2(self):
        canvas = migration_canvas()
        plan, _, _ = run_copy(canvas)
        canvas.rows["progress/9"] = operations.OperationError("API Only guard failed: timeout")
        argv = ["course-copy", "--course-id", "12", "--definition", "c.json", "--yes", "--expect-plan", plan["plan_digest"]]
        with mock.patch.object(operations, "definition_file", return_value=dict(COPY)), \
                mock.patch.object(operations, "guard_get", side_effect=canvas), \
                mock.patch.object(operations, "guard_write", return_value={"verification": "passed", "object": {"id": 55}}), \
                mock.patch.object(operations, "time", Clock()), \
                mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(operations.main(argv), 3)
            self.assertIn("timeout", err.getvalue())
            self.assertEqual(operations.main(argv[:-1] + ["0" * 64]), 2)


# course-reschedule. Term Jan 11 - May 7 2027 in New York (SPRING). 2027-03-15 is a Monday; the clocks
# change on Sunday March 14. Class days Tuesday and Thursday, old class time 10:10-11:00, new 09:30-10:45.
RESCHEDULE = {"meetings": {"days": [2, 4], "start": "09:30", "end": "10:45"},
              "from_time": {"start": "10:10", "end": "11:00"},
              "holidays": [{"start": "2027-03-15", "end": "2027-03-19", "name": "Spring break"}]}
BEFORE_TERM = datetime.datetime(2027, 1, 4, 17, 0, tzinfo=datetime.timezone.utc)


def ny(text):
    """A New York wall-clock time 'YYYY-MM-DD HH:MM' as the UTC string Canvas holds."""
    return datetime.datetime.fromisoformat(text).replace(tzinfo=NEW_YORK).astimezone(
        datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def at_ny(text):
    return datetime.datetime.fromisoformat(text).replace(tzinfo=NEW_YORK).astimezone(datetime.timezone.utc)


def dated(number, kind="assignment", **fields):
    """A Canvas list entry for the reschedule reads: a plain published item with only its base dates."""
    names = {"assignment": "name", "quiz": "title", "discussion_topic": "title", "module": "name"}
    row = {"id": number, names[kind]: "%s %d" % (kind, number), "published": True}
    if kind == "assignment":
        row.update(due_at=None, unlock_at=None, lock_at=None, all_dates=[{"base": True}], has_submitted_submissions=False)
    elif kind == "quiz":
        row.update(due_at=None, unlock_at=None, lock_at=None, quiz_type="practice_quiz", assignment_id=None,
                   all_dates=[{"base": True}])
    elif kind == "discussion_topic":
        row.update(delayed_post_at=None, lock_at=None, assignment_id=None, ungraded_discussion_overrides=[])
    else:
        row.update(unlock_at=None)
    row.update(fields)
    return row


def reschedule_canvas(assignments=(), quizzes=(), topics=(), modules=(), workflow_state="available", **extra):
    reads = dict(operations.CHECK_READS)
    lists = {operations.RESCHEDULE_ASSIGNMENTS % 12: assignments, reads["quizzes"] % 12: quizzes,
             reads["discussion_topics"] % 12: topics, reads["modules"] % 12: modules}
    rows = {path: {"items": list(items), "next": None} for path, items in lists.items()}
    rows.update(extra)
    return CheckCanvas({"12": {"id": 12, "name": "Bio 102", "term": SPRING, "workflow_state": workflow_state}}, **rows)


def run_reschedule(canvas, definition=RESCHEDULE, yes=False, expect=None, now=BEFORE_TERM, write=None, term=(None, None)):
    args = mock.Mock(course_id="12", definition="r.json", dry_run=not yes, yes=yes, expect_plan=expect,
                     term_start=term[0], term_end=term[1])
    with mock.patch.object(operations, "definition_file", return_value=copy.deepcopy(definition)), \
            mock.patch.object(operations, "guard_get", side_effect=canvas), \
            mock.patch.object(operations, "guard_write", side_effect=write or (lambda *a, **k: {"verification": "passed"})) as sent, \
            mock.patch.object(operations, "utcnow", return_value=now), \
            mock.patch("sys.stdout", io.StringIO()) as out:
        result = operations.course_reschedule(args)
    return json.loads(out.getvalue().splitlines()[0]), sent, result


def plan_for(canvas, definition=RESCHEDULE, now=BEFORE_TERM):
    return run_reschedule(canvas, definition, now=now)[0]


def local_moves(plan):
    """{(type, id, field): the new local time as 'YYYY-MM-DD HH:MM'}"""
    return {(m["type"], m["id"], m["field"]): m["to"]["local"][:16].replace("T", " ") for m in plan["moves"]}


def reasons(plan):
    return [(row["type"], row["id"], row["reason"]) for row in plan["flagged"]]


def bodies(plan):
    return {step["path"]: step["body"] for step in plan["steps"]}


class TestCourseRescheduleDefinition(unittest.TestCase):
    def test_each_invalid_definition_is_refused_before_anything_is_read(self):
        meetings = RESCHEDULE["meetings"]
        bad = [
            ({"meetings": meetings}, "give from_time, holidays, or both"),
            ({"meetings": meetings, "holidays": []}, "give from_time, holidays, or both"),
            (dict(RESCHEDULE, extra=1), "unsupported field"),
            ({"from_time": RESCHEDULE["from_time"]}, "missing required field"),
            (dict(RESCHEDULE, meetings=dict(meetings, days=[])), "non-empty list"),
            (dict(RESCHEDULE, meetings=dict(meetings, days=[7])), "weekday numbers"),
            (dict(RESCHEDULE, meetings=dict(meetings, days=[True])), "weekday numbers"),
            (dict(RESCHEDULE, meetings=dict(meetings, start="00:00")), "neither may be 00:00"),
            (dict(RESCHEDULE, meetings=dict(meetings, end="00:00")), "neither may be 00:00"),
            (dict(RESCHEDULE, meetings=dict(meetings, start="10:45", end="09:30")), "start before they end"),
            (dict(RESCHEDULE, meetings=dict(meetings, start="9:30")), "HH:MM"),
            (dict(RESCHEDULE, meetings=dict(meetings, end="24:00")), "HH:MM"),
            (dict(RESCHEDULE, from_time={"start": "11:00", "end": "10:10"}), "from_time must start before"),
            (dict(RESCHEDULE, from_time={"start": "10:10"}), "missing required field"),
            (dict(RESCHEDULE, holidays=[{"start": "2027-03-19", "end": "2027-03-15", "name": "x"}]), "ends before it starts"),
            (dict(RESCHEDULE, holidays=[{"start": "2027-03-15", "end": "2027-03-19"}]), "missing required field"),
            (dict(RESCHEDULE, holidays=[{"start": "2027-03-15", "end": "2027-3-19", "name": "x"}]), "YYYY-MM-DD"),
            (dict(RESCHEDULE, holidays=[{"start": "2027-03-15", "end": "2027-03-15", "name": "x"}] * 41), "at most 40"),
        ]
        for definition, message in bad:
            with self.subTest(message=message, definition=json.dumps(definition)[:60]):
                canvas = reschedule_canvas()
                with self.assertRaises(operations.OperationError) as caught:
                    run_reschedule(canvas, definition)
                self.assertIn(message, str(caught.exception))
                self.assertEqual(canvas.paths, [])

    def test_a_holiday_only_and_a_time_only_definition_are_each_enough(self):
        canvas = reschedule_canvas()
        for definition in ({"meetings": RESCHEDULE["meetings"], "holidays": RESCHEDULE["holidays"]},
                           {"meetings": RESCHEDULE["meetings"], "from_time": RESCHEDULE["from_time"]}):
            self.assertEqual(plan_for(canvas, definition)["steps"], [])

    def test_the_operation_is_registered_prompted_and_takes_only_the_reviewed_write_flags(self):
        args = operations.parser().parse_args(["course-reschedule", "--course-id", "12", "--definition", "r.json",
                                               "--expect-plan", "abc", "--yes"])
        self.assertTrue(args.yes)
        self.assertIs(operations.OPERATIONS["course-reschedule"], operations.course_reschedule)

    def test_a_course_with_no_term_dates_is_refused_with_course_checks_message(self):
        canvas = reschedule_canvas()
        canvas.courses["12"] = {"id": 12, "name": "Bio 102", "workflow_state": "available"}
        with self.assertRaises(operations.OperationError) as caught:
            run_reschedule(canvas)
        self.assertIn("has no term or course dates", str(caught.exception))

    def test_the_no_dates_refusal_names_both_ways_out(self):
        canvas = reschedule_canvas()
        canvas.courses["12"] = {"id": 12, "name": "Bio 102", "workflow_state": "available"}
        with self.assertRaises(operations.OperationError) as caught:
            run_reschedule(canvas)
        text_ = str(caught.exception)
        self.assertIn("--term-start", text_)
        self.assertIn("Course Settings", text_)

    def test_term_flags_plan_a_course_canvas_gives_no_dates(self):
        """Some institutions' terms carry no start_at and course dates are not teacher-editable, so the
        instructor names the term; the bounds are shown and bound into the digest."""
        canvas = reschedule_canvas()
        dated = plan_for(canvas)
        canvas.courses["12"] = {"id": 12, "name": "Bio 102", "workflow_state": "available"}
        plan = run_reschedule(canvas, term=("2027-01-11", "2027-05-14"))[0]
        self.assertEqual(plan["term"]["start"][:10], "2027-01-11")
        self.assertEqual(plan["term"]["end"][:10], "2027-05-14")
        self.assertIn("term", dated)

    def test_the_term_flags_are_bound_into_the_digest(self):
        canvas = reschedule_canvas()
        canvas.courses["12"] = {"id": 12, "name": "Bio 102", "workflow_state": "available"}
        one = run_reschedule(canvas, term=("2027-01-11", "2027-05-14"))[0]["plan_digest"]
        two = run_reschedule(canvas, term=("2027-01-11", "2027-05-21"))[0]["plan_digest"]
        self.assertNotEqual(one, two)

    def test_a_yes_run_with_another_term_is_refused_before_any_write(self):
        canvas = reschedule_canvas()
        canvas.courses["12"] = {"id": 12, "name": "Bio 102", "workflow_state": "available"}
        digest = run_reschedule(canvas, term=("2027-01-11", "2027-05-14"))[0]["plan_digest"]
        with self.assertRaises(operations.OperationError) as caught:
            run_reschedule(canvas, yes=True, expect=digest, term=("2027-01-11", "2027-05-21"))
        self.assertIn("not the plan that was approved", str(caught.exception))

    def test_the_term_flags_win_over_the_dates_canvas_holds(self):
        plan = run_reschedule(reschedule_canvas(), term=("2027-02-01", "2027-03-01"))[0]
        self.assertEqual((plan["term"]["start"][:10], plan["term"]["end"][:10]), ("2027-02-01", "2027-03-01"))

    def test_one_term_flag_alone_is_refused(self):
        canvas = reschedule_canvas()
        with self.assertRaises(operations.OperationError) as caught:
            run_reschedule(canvas, term=("2027-01-11", None))
        self.assertIn("both --term-start and --term-end", str(caught.exception))

    def test_course_reschedule_takes_the_term_flags(self):
        args = operations.parser().parse_args(["course-reschedule", "--course-id", "12", "--definition", "r.json",
                                               "--term-start", "2027-01-11", "--term-end", "2027-05-14", "--dry-run"])
        self.assertEqual((args.term_start, args.term_end), ("2027-01-11", "2027-05-14"))

    def test_a_course_with_no_usable_zone_is_refused(self):
        canvas = reschedule_canvas()
        canvas.zone = None                               # no profile zone, and the course names none
        with self.assertRaises(operations.OperationError) as caught:
            run_reschedule(canvas)
        self.assertIn("time zone", str(caught.exception))


class TestCourseRescheduleRules(unittest.TestCase):
    def test_the_old_class_time_becomes_the_new_one_on_a_class_day_seconds_ignored(self):
        plan = plan_for(reschedule_canvas([
            dated(1, due_at=ny("2027-02-09 10:10"), unlock_at=ny("2027-02-02 11:00"), lock_at=ny("2027-02-11 23:00")),
            dated(2, due_at="2027-02-11T15:10:30Z")]))                 # Thursday 10:10:30 local
        self.assertEqual(local_moves(plan), {("assignment", 1, "due_at"): "2027-02-09 09:30",
                                             ("assignment", 1, "unlock_at"): "2027-02-02 10:45",
                                             ("assignment", 2, "due_at"): "2027-02-11 09:30"})
        self.assertEqual(bodies(plan)["courses/12/assignments/1"],
                         {"assignment": {"due_at": ny("2027-02-09 09:30"), "unlock_at": ny("2027-02-02 10:45")}})
        self.assertEqual({m["rule"] for m in plan["moves"]}, {"time"})
        self.assertEqual(plan["moves"][0]["from"], {"local": "2027-02-09T10:10:00-05:00", "utc": ny("2027-02-09 10:10")})

    def test_the_old_class_time_on_a_day_that_is_not_a_class_day_is_flagged_and_stops_the_whole_item(self):
        plan = plan_for(reschedule_canvas([
            dated(1, due_at=ny("2027-02-09 10:10"), unlock_at=ny("2027-02-10 10:10"))]))       # Tue due, Wed unlock
        self.assertEqual(plan["steps"], [])
        self.assertEqual(plan["moves"], [])
        self.assertEqual(reasons(plan), [("assignment", 1, "unlock_at is at the old class time on a day that is not a new class day")])

    def test_dates_at_other_times_and_dates_already_right_write_nothing(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=ny("2027-02-09 14:00")), dated(2, due_at=ny("2027-02-09 09:30"))]))
        self.assertEqual((plan["steps"], plan["flagged"], plan["moves"]), ([], [], []))

    def test_a_holiday_moves_the_due_date_to_the_next_class_day_and_the_window_by_the_same_days(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=ny("2027-03-17 14:00"), unlock_at=ny("2027-03-15 08:00"),
                                                 lock_at=ny("2027-03-19 23:00"))]))
        self.assertEqual(local_moves(plan), {("assignment", 1, "due_at"): "2027-03-23 14:00",
                                             ("assignment", 1, "unlock_at"): "2027-03-21 08:00",
                                             ("assignment", 1, "lock_at"): "2027-03-25 23:00"})
        self.assertEqual({m["rule"] for m in plan["moves"]}, {"holiday"})

    def test_a_single_holiday_and_two_holidays_in_a_row(self):
        friday = dict(RESCHEDULE, holidays=[{"start": "2027-04-02", "end": "2027-04-02", "name": "Good Friday"}])
        plan = plan_for(reschedule_canvas([dated(1, due_at=ny("2027-04-02 14:00"))]), friday)
        self.assertEqual(local_moves(plan), {("assignment", 1, "due_at"): "2027-04-06 14:00"})     # Sat, Sun, Mon, then Tuesday
        chained = dict(RESCHEDULE, holidays=RESCHEDULE["holidays"] + [{"start": "2027-03-23", "end": "2027-03-23", "name": "x"}])
        plan = plan_for(reschedule_canvas([dated(1, due_at=ny("2027-03-17 14:00"))]), chained)
        self.assertEqual(local_moves(plan), {("assignment", 1, "due_at"): "2027-03-25 14:00"})

    def test_a_holiday_move_across_the_clock_change_keeps_the_local_time(self):
        friday = dict(RESCHEDULE, holidays=[{"start": "2027-03-12", "end": "2027-03-12", "name": "x"}])
        plan = plan_for(reschedule_canvas([dated(1, due_at=ny("2027-03-12 14:00"))]), friday)
        self.assertEqual(ny("2027-03-12 14:00"), "2027-03-12T19:00:00Z")
        self.assertEqual(bodies(plan)["courses/12/assignments/1"], {"assignment": {"due_at": "2027-03-16T18:00:00Z"}})
        self.assertEqual(local_moves(plan), {("assignment", 1, "due_at"): "2027-03-16 14:00"})

    def test_the_old_class_time_on_a_holiday_takes_the_new_class_time_and_is_not_flagged(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=ny("2027-03-15 10:10"), lock_at=ny("2027-03-17 11:00"))]))   # Monday
        self.assertEqual(local_moves(plan), {("assignment", 1, "due_at"): "2027-03-23 09:30",
                                             ("assignment", 1, "lock_at"): "2027-03-25 10:45"})
        self.assertEqual(plan["flagged"], [])

    def test_a_date_moved_by_a_holiday_onto_a_day_that_is_not_a_class_day_keeps_its_time_unflagged(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=ny("2027-03-17 14:00"), unlock_at=ny("2027-03-16 10:10"))]))
        self.assertEqual(local_moves(plan)[("assignment", 1, "unlock_at")], "2027-03-22 10:10")      # Monday: not a class day
        self.assertEqual(plan["flagged"], [])

    def test_an_unlock_or_lock_alone_on_a_holiday_is_flagged_and_nothing_of_the_item_is_written(self):
        plan = plan_for(reschedule_canvas([
            dated(1, due_at=ny("2027-03-23 14:00"), lock_at=ny("2027-03-17 23:00")),
            dated(2, due_at=ny("2027-03-02 09:30"), unlock_at=ny("2027-03-16 08:00")),
            dated(3, unlock_at=ny("2027-03-16 08:00"))]))
        self.assertEqual(plan["steps"], [])
        self.assertEqual(sorted(row[1] for row in reasons(plan)), [1, 2, 3])
        self.assertTrue(all("is on a holiday and " in row[2] for row in reasons(plan)))

    def test_a_flagged_date_stops_the_whole_item_and_every_reason_is_listed(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=ny("2027-02-09 10:10"), unlock_at=ny("2027-03-16 10:10"),
                                                 lock_at=ny("2027-02-10 11:00"))]))
        self.assertEqual(plan["steps"], [])
        self.assertEqual([r[2].split(" is ")[0] for r in reasons(plan)], ["unlock_at", "lock_at"])

    def test_a_local_time_the_clocks_skip_is_flagged(self):
        sunday = {"meetings": {"days": [0], "start": "02:30", "end": "03:30"}, "from_time": RESCHEDULE["from_time"]}
        plan = plan_for(reschedule_canvas([dated(1, due_at=ny("2027-03-14 10:10"))]), sunday)
        self.assertEqual(plan["steps"], [])
        self.assertIn("does not exist on 2027-03-14", plan["flagged"][0]["reason"])

    def test_course_pacing_refuses_the_whole_run(self):
        for kind, key in (("assignment", "assignments"), ("quiz", "quizzes")):
            canvas = reschedule_canvas(**{key: [dated(1, kind, in_paced_course=True)]})
            with self.subTest(kind=kind), self.assertRaises(operations.OperationError) as caught:
                run_reschedule(canvas)
            self.assertIn("this course uses course pacing", str(caught.exception))


class TestCourseRescheduleNow(unittest.TestCase):
    MIDTERM = at_ny("2027-03-01 12:00")

    def test_an_open_item_with_a_past_unlock_still_gets_its_holiday_move_and_the_past_date_stays(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=ny("2027-03-17 14:00"), unlock_at=ny("2027-02-01 08:00"),
                                                 lock_at=ny("2027-03-19 23:00"))]), now=self.MIDTERM)
        self.assertEqual(local_moves(plan), {("assignment", 1, "due_at"): "2027-03-23 14:00",
                                             ("assignment", 1, "lock_at"): "2027-03-25 23:00"})
        self.assertEqual(plan["flagged"], [])
        self.assertNotIn("unlock_at", bodies(plan)["courses/12/assignments/1"]["assignment"])

    def test_a_date_already_past_is_never_moved_even_at_the_old_class_time(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=ny("2027-02-09 10:10")),
                                           dated(2, due_at=ny("2027-03-23 10:10"))]), now=self.MIDTERM)
        self.assertEqual(local_moves(plan), {("assignment", 2, "due_at"): "2027-03-23 09:30"})
        self.assertEqual(plan["flagged"], [])

    def test_a_move_into_the_past_is_flagged_and_the_item_is_not_written(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=ny("2027-03-02 10:10"))]), now=at_ny("2027-03-02 09:45"))
        self.assertEqual(plan["steps"], [])
        self.assertEqual(reasons(plan), [("assignment", 1, "due_at would move into the past")])

    def test_work_with_submissions_may_move_later_but_not_earlier(self):
        plan = plan_for(reschedule_canvas([
            dated(1, due_at=ny("2027-03-17 14:00"), has_submitted_submissions=True),                    # later: holiday
            dated(2, due_at=ny("2027-03-23 10:10"), has_submitted_submissions=True),                    # earlier: 09:30
            dated(3, due_at=ny("2027-03-23 11:00"), has_submitted_submissions=True)]),
            now=self.MIDTERM)
        self.assertEqual(local_moves(plan), {("assignment", 1, "due_at"): "2027-03-23 14:00"})
        self.assertEqual(reasons(plan), [("assignment", 2, "due_at has submissions, not moved earlier"),
                                         ("assignment", 3, "due_at has submissions, not moved earlier")])

    def test_the_digest_binds_what_now_is(self):
        canvas = reschedule_canvas([dated(1, due_at=ny("2027-03-23 10:10"))])
        first, second = (plan_for(canvas, now=at_ny(day)) for day in ("2027-03-01 12:00", "2027-03-23 10:00"))
        self.assertNotEqual(first["plan_digest"], second["plan_digest"])


class TestCourseRescheduleSkips(unittest.TestCase):
    HOLIDAY_DUE = ny("2027-03-17 14:00")

    def test_section_and_student_dates_are_flagged_on_an_assignment_a_quiz_and_a_topic(self):
        own = "has section or student dates: change them in Assign To"
        plan = plan_for(reschedule_canvas(
            [dated(1, due_at=self.HOLIDAY_DUE, all_dates=[{"base": True}, {"id": 5, "title": "Section 2"}]),
             dated(2, due_at=self.HOLIDAY_DUE, all_dates=[{"base": True}], all_dates_count=30),
             dated(3, due_at=self.HOLIDAY_DUE, only_visible_to_overrides=True)],
            [dated(4, "quiz", due_at=self.HOLIDAY_DUE, all_dates=[{"base": True}, {"id": 6, "title": "Section 2"}])],
            [dated(5, "discussion_topic", lock_at=ny("2027-03-17 23:00"), ungraded_discussion_overrides=[{"id": 1}])]))
        self.assertEqual(plan["steps"], [])
        self.assertEqual(sorted(reasons(plan)), sorted([("assignment", 1, own), ("assignment", 2, own), ("assignment", 3, own),
                                                        ("quiz", 4, own), ("discussion_topic", 5, own)]))

    def test_each_other_skip_has_its_one_fixed_reason(self):
        graded_topic = {"id": 900, "title": "Debate", "assignment_id": 4, "delayed_post_at": None, "lock_at": ny("2027-03-25 11:00")}
        plan = plan_for(reschedule_canvas(
            [dated(1, due_at=self.HOLIDAY_DUE, in_closed_grading_period=True),
             dated(2, due_at=self.HOLIDAY_DUE, has_sub_assignments=True),
             dated(3, due_at=self.HOLIDAY_DUE, restricted_by_master_course=True),
             dated(4, due_at=self.HOLIDAY_DUE)], topics=[graded_topic]))
        self.assertEqual(plan["steps"], [])
        self.assertEqual(reasons(plan), [("assignment", 1, "in a closed grading period"),
                                         ("assignment", 2, "checkpoint dates not moved"),
                                         ("assignment", 3, "locked by a blueprint"),
                                         ("assignment", 4, "topic has its own dates")])

    def test_a_skipped_item_that_would_not_change_is_not_flagged(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=ny("2027-02-09 14:00"), in_closed_grading_period=True)]))
        self.assertEqual((plan["flagged"], plan["steps"]), ([], []))

    def test_a_topic_whose_published_state_is_not_shown_is_not_moved(self):
        plan = plan_for(reschedule_canvas(topics=[dated(1, "discussion_topic", lock_at=ny("2027-02-09 10:10"), published=None)]))
        self.assertEqual((plan["steps"], reasons(plan)), ([], [("discussion_topic", 1, "published state not shown by Canvas")]))

    def test_a_new_quiz_that_moves_is_moved_and_listed_once_in_notes(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=self.HOLIDAY_DUE, is_quiz_lti_assignment=True),
                                           dated(2, due_at=self.HOLIDAY_DUE, is_quiz_lti_assignment=True),
                                           dated(3, due_at=ny("2027-02-09 14:00"))]))
        self.assertEqual(len(plan["steps"]), 2)
        self.assertEqual(plan["notes"].count(operations.NEW_QUIZ_NOTE), 1)
        self.assertNotIn(operations.NEW_QUIZ_NOTE, plan_for(reschedule_canvas([dated(3, due_at=ny("2027-02-09 14:00"))]))["notes"])

    def test_announcements_are_said_not_to_be_checked(self):
        self.assertIn("announcements", plan_for(reschedule_canvas())["notes"][0])


class TestCourseRescheduleWholeItem(unittest.TestCase):
    def test_a_date_that_would_leave_the_term_stops_the_item(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=ny("2027-05-05 14:00"), lock_at=ny("2027-05-06 23:00"))]),
                        dict(RESCHEDULE, holidays=[{"start": "2027-05-05", "end": "2027-05-07", "name": "x"}]))
        self.assertEqual(plan["steps"], [])
        self.assertIn(("assignment", 1, "due_at is outside the term"), reasons(plan))
        self.assertIn(("assignment", 1, "lock_at is outside the term"), reasons(plan))

    def test_an_untouched_date_outside_the_term_does_not_stop_a_move(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=ny("2027-02-09 10:10"), lock_at=ny("2027-06-01 23:00"))]))
        self.assertEqual(len(plan["steps"]), 1)

    def test_unlock_due_lock_must_stay_in_order(self):
        now = at_ny("2027-03-18 12:00")
        plan = plan_for(reschedule_canvas([dated(1, due_at=ny("2027-03-19 17:00"), lock_at=ny("2027-03-18 09:00"))]), now=now)
        self.assertEqual(plan["steps"], [])
        self.assertEqual(reasons(plan), [("assignment", 1, "lock_at closes before it is due")])
        plan = plan_for(reschedule_canvas(topics=[dated(2, "discussion_topic", delayed_post_at=ny("2027-03-20 08:00"),
                                                        lock_at=ny("2027-03-16 08:00"))]))
        self.assertEqual(reasons(plan)[0][1], 2)                       # lock_at on a holiday, alone: flagged
        plan = plan_for(reschedule_canvas(modules=[dated(3, "module", unlock_at=ny("2027-03-16 08:00"))]))
        self.assertEqual(local_moves(plan), {("module", 3, "unlock_at"): "2027-03-23 08:00"})

    def test_a_topic_that_would_open_after_it_closes_is_not_moved(self):
        plan = plan_for(reschedule_canvas(topics=[dated(1, "discussion_topic", delayed_post_at=ny("2027-02-09 10:10"),
                                                        lock_at=ny("2027-02-09 08:00"))]))
        self.assertEqual((plan["steps"], reasons(plan)), ([], [("discussion_topic", 1, "delayed_post_at opens after it closes")]))

    def test_a_show_correct_answers_or_peer_review_date_before_the_new_due_date_stops_the_item(self):
        due = ny("2027-03-17 14:00")
        plan = plan_for(reschedule_canvas(
            [dated(1, due_at=due, peer_reviews_assign_at=ny("2027-03-18 08:00")),
             dated(2, due_at=due, quiz_id=22), dated(3, due_at=due, peer_reviews_assign_at=ny("2027-03-30 08:00"))],
            [dated(22, "quiz", assignment_id=2, show_correct_answers_at=ny("2027-03-19 08:00")),
             dated(4, "quiz", due_at=due, show_correct_answers_at=ny("2027-03-19 08:00"))]))
        self.assertEqual(sorted(local_moves(plan)), [("assignment", 3, "due_at")])
        self.assertEqual(sorted(reasons(plan)), [("assignment", 1, "peer_reviews_assign_at is before the new due_at"),
                                                 ("assignment", 2, "show_correct_answers_at is before the new due_at"),
                                                 ("quiz", 4, "show_correct_answers_at is before the new due_at")])


class TestCourseRescheduleWrites(unittest.TestCase):
    DUE = ny("2027-03-17 14:00")

    def test_a_graded_quiz_is_written_once_through_its_assignment_and_an_ungraded_one_through_the_quiz(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=self.DUE, quiz_id=22)],
                                          [dated(22, "quiz", assignment_id=1, due_at=self.DUE, quiz_type="assignment"),
                                           dated(23, "quiz", due_at=self.DUE, lock_at=ny("2027-03-19 23:00"))]))
        self.assertEqual([(s["verb"], s["path"]) for s in plan["steps"]],
                         [("put", "courses/12/assignments/1"), ("put", "courses/12/quizzes/23")])
        self.assertEqual(plan["steps"][1]["body"], {"quiz": {"due_at": "2027-03-23T18:00:00Z", "lock_at": "2027-03-26T03:00:00Z"}})
        self.assertEqual([s["index"] for s in plan["steps"]], [1, 2])

    def test_an_ungraded_discussion_body_carries_its_current_published_state(self):
        topics = [dated(1, "discussion_topic", delayed_post_at=ny("2027-02-09 10:10"), published=False),
                  dated(2, "discussion_topic", lock_at=ny("2027-02-11 11:00"), published=True)]
        plan = plan_for(reschedule_canvas(topics=topics))
        self.assertEqual(bodies(plan), {
            "courses/12/discussion_topics/1": {"delayed_post_at": ny("2027-02-09 09:30"), "published": False},
            "courses/12/discussion_topics/2": {"lock_at": ny("2027-02-11 10:45"), "published": True}})

    def test_a_module_body_is_its_unlock_date_alone(self):
        plan = plan_for(reschedule_canvas(modules=[dated(1, "module", unlock_at=ny("2027-03-16 08:00"), published=False)]))
        self.assertEqual(bodies(plan), {"courses/12/modules/1": {"module": {"unlock_at": "2027-03-23T12:00:00Z"}}})

    def test_notifications_say_who_will_be_told_before_approval(self):
        assignments = [dated(1, due_at=self.DUE), dated(2, due_at=self.DUE, published=False),
                       dated(3, unlock_at=ny("2027-03-30 08:00")), dated(4, due_at=ny("2027-02-09 10:10")),
                       dated(5, due_at=ny("2027-03-02 14:00"), unlock_at=ny("2027-02-09 10:10"))]    # unlock moves, due does not
        said = lambda **kw: plan_for(reschedule_canvas(assignments, **kw), now=at_ny("2027-02-01 12:00"))["notifications"]
        self.assertEqual(said(), "course published and current in Canvas: students get a due-date-changed notice for each of "
                                 "these 2 published assignments")
        self.assertEqual(said(workflow_state="unpublished"), "course not published: nobody is notified")
        self.assertEqual(said(workflow_state="completed"), "course concluded: nobody is notified")
        past_term = plan_for(reschedule_canvas(assignments), now=at_ny("2027-06-01 12:00"))
        self.assertEqual(past_term["notifications"], "course published but past its Canvas dates: Canvas sends no due-date notices")

    def test_the_digest_changes_with_a_flagged_item_the_published_state_and_the_definition(self):
        assignments = [dated(1, due_at=self.DUE)]
        base = plan_for(reschedule_canvas(assignments))["plan_digest"]
        self.assertEqual(plan_for(reschedule_canvas(assignments))["plan_digest"], base)
        flagged = [dated(1, due_at=self.DUE), dated(2, unlock_at=ny("2027-03-16 08:00"))]
        self.assertNotEqual(plan_for(reschedule_canvas(flagged))["plan_digest"], base)
        self.assertNotEqual(plan_for(reschedule_canvas(assignments, workflow_state="unpublished"))["plan_digest"], base)
        renamed = dict(RESCHEDULE, holidays=[dict(RESCHEDULE["holidays"][0], name="Break")])
        self.assertNotEqual(plan_for(reschedule_canvas(assignments), renamed)["plan_digest"], base)
        wider = dict(RESCHEDULE, meetings=dict(RESCHEDULE["meetings"], days=[2, 3, 4]))      # the same moves, another plan
        self.assertNotEqual(plan_for(reschedule_canvas(assignments), wider)["plan_digest"], base)

    def test_more_than_200_objects_is_refused_with_the_count_and_exactly_200_is_not(self):
        many = lambda n: reschedule_canvas([dated(i, due_at=self.DUE) for i in range(1, n + 1)])
        self.assertEqual(len(plan_for(many(200))["steps"]), 200)
        with self.assertRaises(operations.OperationError) as caught:
            run_reschedule(many(201))
        self.assertIn("201 objects and the limit is 200", str(caught.exception))

    def test_a_dry_run_sends_nothing_and_prints_the_whole_plan(self):
        plan, sent, result = run_reschedule(reschedule_canvas([dated(1, due_at=self.DUE)]))
        sent.assert_not_called()
        self.assertIsNone(result)
        self.assertEqual(sorted(plan), sorted([
            "operation", "phase", "course_id", "time_zone", "term", "meetings", "from_time", "holidays", "moves", "flagged",
            "notes", "notifications", "counts", "steps", "plan_digest"]))
        self.assertEqual(plan["counts"], {"objects": 1, "dates": 1, "flagged": 0})
        self.assertEqual(plan["time_zone"]["name"], "America/New_York")


class TestCourseRescheduleFixRound1(unittest.TestCase):
    HOLIDAY = ny("2027-03-17 14:00")

    def test_section_and_student_dates_are_always_flagged_even_when_the_base_dates_would_not_change(self):
        own = "has section or student dates: change them in Assign To"
        plan = plan_for(reschedule_canvas(
            [dated(1, due_at=ny("2027-03-10 14:00"), all_dates=[{"base": True}, {"id": 5, "title": "Section 2", "due_at": self.HOLIDAY}]),
             dated(2, only_visible_to_overrides=True, all_dates=[{"id": 6, "title": "Section 3", "due_at": self.HOLIDAY}])],
            [dated(3, "quiz", due_at=ny("2027-02-09 14:00"),
                   all_dates=[{"base": True}, {"id": 7, "title": "Section 2", "due_at": ny("2027-02-09 10:10")}])],
            [dated(4, "discussion_topic", ungraded_discussion_overrides=[{"id": 1, "unlock_at": ny("2027-03-16 08:00")}])]))
        self.assertEqual((plan["steps"], sorted(reasons(plan))),
                         ([], [("assignment", 1, own), ("assignment", 2, own), ("discussion_topic", 4, own), ("quiz", 3, own)]))

    def test_a_due_or_lock_time_a_holiday_move_would_put_at_midnight_is_flagged_not_written(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=ny("2027-03-17 00:00")),
                                           dated(2, due_at=ny("2027-03-17 14:00"), lock_at=ny("2027-03-18 00:00")),
                                           dated(3, unlock_at=ny("2027-03-17 00:00"), due_at=ny("2027-03-17 14:00"))]))
        self.assertEqual(sorted(reasons(plan)), [
            ("assignment", 1, "due_at would be at midnight, which Canvas changes to 23:59"),
            ("assignment", 2, "lock_at would be at midnight, which Canvas changes to 23:59")])
        self.assertEqual(sorted(local_moves(plan)), [("assignment", 3, "due_at"), ("assignment", 3, "unlock_at")])

    def test_a_topic_closed_for_comments_is_skipped_and_flagged(self):
        plan = plan_for(reschedule_canvas(topics=[
            dated(1, "discussion_topic", lock_at=ny("2027-02-11 11:00"), locked=True),
            dated(2, "discussion_topic", lock_at=ny("2027-02-11 11:00"), locked=False)]))
        self.assertEqual(reasons(plan), [("discussion_topic", 1, "closed for comments: change its dates in Canvas")])
        self.assertEqual(list(bodies(plan)), ["courses/12/discussion_topics/2"])

    def test_work_with_submissions_may_not_have_its_lock_moved_earlier(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=ny("2027-03-23 14:00"), lock_at=ny("2027-03-23 11:00"),
                                                 has_submitted_submissions=True)]), now=at_ny("2027-03-01 12:00"))
        self.assertEqual((plan["steps"], reasons(plan)), ([], [("assignment", 1, "lock_at has submissions, not moved earlier")]))

    def test_a_missing_submissions_field_is_treated_as_having_submissions(self):
        gone = dated(1, due_at=ny("2027-03-23 10:10"))
        del gone["has_submitted_submissions"]
        plan = plan_for(reschedule_canvas([gone]), now=at_ny("2027-03-01 12:00"))
        self.assertEqual(reasons(plan), [("assignment", 1, "due_at has submissions, not moved earlier")])

    def test_a_lock_moved_past_a_dependent_date_is_flagged(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=self.HOLIDAY, lock_at=ny("2027-03-19 23:00"),
                                                 peer_reviews_assign_at=ny("2027-03-24 08:00"))]))
        self.assertEqual(reasons(plan), [("assignment", 1, "peer_reviews_assign_at is before the new lock_at")])

    def test_a_past_due_date_on_a_past_holiday_does_not_move_the_items_future_dates(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=self.HOLIDAY, lock_at=ny("2027-03-30 23:00"))]),
                        now=at_ny("2027-03-20 12:00"))
        self.assertEqual((plan["steps"], plan["flagged"]), ([], []))

    def test_the_new_quiz_note_appears_only_when_a_new_quiz_moves(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=self.HOLIDAY)]))
        self.assertEqual(len(plan["steps"]), 1)
        self.assertNotIn(operations.NEW_QUIZ_NOTE, plan["notes"])

    def test_a_date_on_a_holiday_of_an_item_with_no_due_date_says_so(self):
        plan = plan_for(reschedule_canvas(topics=[dated(1, "discussion_topic", delayed_post_at=ny("2027-03-16 08:00"))]))
        self.assertIn("the item has no due date to move it by", plan["flagged"][0]["reason"])


class TestCourseRescheduleYes(unittest.TestCase):
    DUE = ny("2027-03-17 14:00")

    def approved(self, canvas, **kw):
        plan = plan_for(canvas)
        return run_reschedule(canvas, yes=True, expect=plan["plan_digest"], **kw)

    def test_each_step_is_one_put_in_order_then_the_term_is_checked(self):
        canvas = reschedule_canvas([dated(1, due_at=self.DUE), dated(2, due_at=ny("2027-03-18 14:00"))])
        plan, sent, result = self.approved(canvas)
        self.assertEqual([c[0][:2] for c in sent.call_args_list],
                         [("put", "courses/12/assignments/1"), ("put", "courses/12/assignments/2")])
        self.assertEqual({c[0][3] for c in sent.call_args_list}, {"yes"})
        self.assertEqual((result["steps_written"], result["steps_total"]), (2, 2))
        self.assertEqual(result["course_check"]["counts"]["assignments"], 0)       # the fake holds no such list
        self.assertEqual(plan["phase"], "yes")

    def test_yes_without_the_digest_or_with_another_is_refused_before_any_write(self):
        canvas = reschedule_canvas([dated(1, due_at=self.DUE)])
        for expect, message in ((None, "--yes is refused without it"), ("0" * 64, "not the plan that was approved")):
            with self.subTest(expect=expect), self.assertRaises(operations.OperationError) as caught:
                sent = run_reschedule(canvas, yes=True, expect=expect)[1]
            self.assertIn(message, str(caught.exception))

    def test_canvas_changing_after_the_dry_run_is_refused_with_nothing_sent(self):
        plan = plan_for(reschedule_canvas([dated(1, due_at=self.DUE)]))
        for changed in (reschedule_canvas([dated(1, due_at=self.DUE, all_dates=[{"base": True}, {"id": 1}])]),
                        reschedule_canvas([dated(1, due_at=self.DUE)], workflow_state="unpublished")):
            with mock.patch.object(operations, "guard_write") as sent, self.assertRaises(operations.OperationError) as caught:
                run_reschedule(changed, yes=True, expect=plan["plan_digest"], write=sent)
            self.assertIn("not the plan that was approved", str(caught.exception))
            sent.assert_not_called()

    def test_it_stops_at_the_first_uncertain_write_and_never_retries(self):
        def write(verb, path, body, phase, extra=None):
            if path.endswith("/2"):
                raise operations.GuardUncertain("WRITE STATUS UNCERTAIN: read-back mismatch")
            return {"verification": "passed"}
        canvas = reschedule_canvas([dated(n, due_at=self.DUE) for n in (1, 2, 3)])
        with self.assertRaises(operations.GuardUncertain) as caught:
            self.approved(canvas, write=write)
        self.assertIn("stopped after 1 of 3 steps", str(caught.exception))

    def test_the_uncertain_write_is_attempted_once(self):
        calls = []
        def write(verb, path, body, phase, extra=None):
            calls.append(path)
            raise operations.GuardUncertain("WRITE STATUS UNCERTAIN")
        with self.assertRaises(operations.GuardUncertain):
            self.approved(reschedule_canvas([dated(n, due_at=self.DUE) for n in (1, 2)]), write=write)
        self.assertEqual(calls, ["courses/12/assignments/1"])

    def test_a_refused_first_write_is_an_ordinary_refusal_exit_2_and_an_unproved_one_exit_3(self):
        canvas = reschedule_canvas([dated(1, due_at=self.DUE)])
        digest = plan_for(canvas)["plan_digest"]
        argv = ["course-reschedule", "--course-id", "12", "--definition", "r.json", "--yes", "--expect-plan", digest]
        for error, code in ((operations.OperationError("API Only guard failed: 403"), 2),
                            (operations.GuardUncertain("WRITE STATUS UNCERTAIN"), 3)):
            with self.subTest(code=code), mock.patch.object(operations, "definition_file", return_value=dict(RESCHEDULE)), \
                    mock.patch.object(operations, "guard_get", side_effect=canvas), \
                    mock.patch.object(operations, "utcnow", return_value=BEFORE_TERM), \
                    mock.patch.object(operations, "guard_write", side_effect=error), \
                    mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(operations.main(argv), code)

    def test_a_check_that_cannot_run_is_reported_and_the_reschedule_is_not_failed(self):
        canvas = reschedule_canvas([dated(1, due_at=self.DUE)])
        canvas.rows[operations.CHECK_READS[3][1] % 12] = operations.OperationError("API Only guard failed: timeout")
        _, sent, result = self.approved(canvas)
        self.assertEqual(sent.call_count, 1)
        self.assertEqual(result["steps_written"], 1)
        self.assertEqual(result["course_check"], "check not run: API Only guard failed: timeout")


class TestCourseRescheduleThroughTheRealGuard(GuardTestCase):
    """Every PUT the operation plans must be one the real guard can prove from the read-back it makes:
    a write that always exited 3 would stop a run on its first correct step."""
    DUE = ny("2027-03-17 14:00")

    def planned(self):
        canvas = reschedule_canvas(
            [dated(1, due_at=self.DUE, unlock_at=ny("2027-03-16 08:00"))],
            [dated(2, "quiz", due_at=self.DUE)],
            [dated(3, "discussion_topic", lock_at=ny("2027-02-11 11:00"), published=False)],
            [dated(4, "module", unlock_at=ny("2027-03-16 08:00"))])
        return plan_for(canvas)["steps"]

    def put(self, step, before, after, expected):
        with mock.patch("urllib.request.urlopen", side_effect=[FakeResponse(payload=before), FakeResponse(payload=after),
                                                               FakeResponse(payload=after)]):
            code, captured = self.run_main(["put", step["path"], "--yes", "-o", "json", "-d", json.dumps(step["body"])])
        self.assertEqual(code, expected, self.last_stderr)
        return captured

    def test_the_four_planned_puts_are_proved_by_reading_the_object_back(self):
        steps = self.planned()
        self.assertEqual(len(steps), 4)
        read_backs = [
            {"id": 1, "due_at": "2027-03-23T18:00:00Z", "unlock_at": "2027-03-22T12:00:00Z", "lock_at": None},
            {"id": 2, "due_at": "2027-03-23T18:00:00Z", "lock_at": None, "unlock_at": None},
            {"id": 3, "lock_at": ny("2027-02-11 10:45"), "delayed_post_at": None, "published": False},
            {"id": 4, "unlock_at": "2027-03-23T12:00:00Z", "published": False}]
        for step, after in zip(steps, read_backs):
            with self.subTest(path=step["path"]):
                captured = self.put(step, dict(after, due_at=self.DUE) if "due_at" in after else dict(after), after, 0)
                completed = mock.Mock(returncode=0, stdout=captured, stderr="")
                with mock.patch.object(operations.subprocess, "run", return_value=completed), mock.patch("sys.stdout", io.StringIO()):
                    evidence = operations.guard_write("put", step["path"], step["body"], "yes")
                self.assertEqual(evidence["verification"], "passed")
                self.assertTrue(all(row["match"] is True for row in evidence["changes"]), evidence["changes"])

    def test_the_guard_proves_the_published_state_and_a_topic_Canvas_published_is_exit_3(self):
        step = self.planned()[2]
        self.assertEqual(step["body"]["published"], False)
        published = {"id": 3, "lock_at": ny("2027-02-11 10:45"), "delayed_post_at": None, "published": True}
        self.put(step, published, published, 3)


# appointment-group: a fake Canvas that reads like guard_get and writes like guard_write, by changing
# its own state, so the operation's read-back of the group is tested against what was "stored".
AG_NOW = utc("2026-12-01T12:00:00Z")
Z = lambda text_: utc(text_ + "Z")        # an instant written in UTC


def ag_slot(slot_id, start, end, reserved=0, limit=1):
    return {"id": slot_id, "start_at": start, "end_at": end, "child_events_count": reserved,
            "participants_per_appointment": limit}


def ag_group(group_id=543, slots=None, state="pending", **extra):
    group = {"id": group_id, "title": "Office hours", "description": None, "location_name": "Lab 214",
             "location_address": None, "context_codes": ["course_12"], "sub_context_codes": ["course_section_7012"],
             "participants_per_appointment": 1, "min_appointments_per_participant": 0,
             "max_appointments_per_participant": 1, "participant_visibility": "private", "participant_type": "User",
             "workflow_state": state,
             "appointments": [ag_slot(9001, "2027-01-12T15:00:00Z", "2027-01-12T15:15:00Z"),
                              ag_slot(9002, "2027-01-12T15:15:00Z", "2027-01-12T15:30:00Z")] if slots is None else slots}
    return dict(group, **extra)


class AGCanvas(object):
    """Course 12 (America/New_York, published), sections 7012 and 7013, group set 5, and groups by id.
    `ignore` names a stored field Canvas silently drops: limit, slots, publish."""
    def __init__(self, groups=(), ignore=(), course=None, fail_at=None, zone="America/New_York", tamper=None):
        self.groups = {item["id"]: copy.deepcopy(item) for item in groups}
        self.ignore, self.fail_at, self.writes, self.next_id, self.log = set(ignore), fail_at, [], 700, []
        self.zone, self.tamper = zone, tamper
        self.course = dict({"id": 12, "name": "Bio 102", "workflow_state": "available", "time_zone": zone}, **(course or {}))

    def __call__(self, path):
        self.log.append(("read", path))
        if path == "courses/12":
            return {"object": self.course}
        if path == "users/self/profile":
            return {"object": {"time_zone": self.zone}}
        if path == "courses/12/sections?per_page=100":
            return {"items": [{"id": 7012, "name": "001"}, {"id": 7013, "name": "002"}], "next": None}
        if path.startswith("group_categories/"):
            return {"object": {"id": 5, "name": "Lab teams", "course_id": 12 if path.endswith("/5") else 99}}
        match = re.fullmatch(r"appointment_groups/(\d+)", path)
        if match and int(match.group(1)) in self.groups:
            return {"object": copy.deepcopy(self.groups[int(match.group(1))])}
        raise operations.OperationError("API Only guard failed: 404 %s" % path)

    def write(self, verb, path, body, phase, extra=None):
        self.writes.append((verb, path, body, phase))
        if phase == "dry-run":
            return None
        self.log.append(("write", verb, path))
        if self.fail_at == len([w for w in self.writes if w[3] != "dry-run"]):
            raise operations.GuardUncertain("API Only sent the write but did not prove it")
        if verb == "delete":
            slot_id = int(path.rsplit("/", 1)[1])
            for group in self.groups.values():
                group["appointments"] = [row for row in group["appointments"] if row["id"] != slot_id]
                if not group["appointments"]:
                    group["workflow_state"] = "deleted"
            return {"verification": "passed", "object": {"id": slot_id}}
        sent = body["appointment_group"]
        if verb == "post":
            self.next_id += 1
            group = ag_group(self.next_id, slots=[], sub_context_codes=[], participants_per_appointment=None,
                             max_appointments_per_participant=None, title=None, location_name=None)
            self.groups[self.next_id] = group
            group_id = self.next_id
        else:
            group_id = int(path.rsplit("/", 1)[1])
            group = self.groups[group_id]
        for key, value in sent.items():
            if key == "new_appointments" and "slots" not in self.ignore:
                for pair in value.values():
                    self.next_id += 1
                    group["appointments"].append(ag_slot(self.next_id, pair[0], pair[1], 0, group["participants_per_appointment"]))
            elif key == "publish":
                if value == "1" and "publish" not in self.ignore:
                    group["workflow_state"] = "active"
            elif key in ("participants_per_appointment",) and "limit" in self.ignore:
                continue
            elif key != "new_appointments":
                group[key] = value
        group["appointments"].sort(key=lambda row: row["start_at"])
        if group["sub_context_codes"] and group["sub_context_codes"][0].startswith("group_category"):
            group["participant_type"] = "Group"
        if self.tamper:
            self.tamper(group)             # what Canvas "stored" differently from what was sent
        return {"verification": "passed", "object": {"id": group_id}}


def ag_plan_for(canvas, builder, value):
    with mock.patch.object(operations, "guard_get", side_effect=canvas):
        return builder(copy.deepcopy(value), "12", NEW_YORK, AG_NOW)


AG_CREATE = {"title": "Office hours", "location_name": "Lab 214", "who": {"sections": [7013, 7012]},
             "participants_per_appointment": 1, "max_appointments_per_participant": 1,
             "slots": [{"date": "2027-01-12", "from": "10:00", "to": "12:00", "minutes": 15}], "publish": False}


class TestAppointmentGroupDefinition(unittest.TestCase):
    def create(self, **changes):
        value = dict(AG_CREATE, **changes)
        value = {key: item for key, item in value.items() if item is not ...}
        return ag_plan_for(AGCanvas(), operations.ag_create, value)

    def refused(self, builder, canvas, value, fragment):
        with self.assertRaises(operations.OperationError) as caught:
            ag_plan_for(canvas, builder, value)
        self.assertIn(fragment, str(caught.exception))

    def test_a_block_is_cut_into_consecutive_slots_in_the_instructors_zone(self):
        slots = self.create()["slots"]
        self.assertEqual(len(slots), 8)
        self.assertEqual((slots[0][0], slots[0][1]), (Z("2027-01-12T15:00:00"), Z("2027-01-12T15:15:00")))   # EST
        self.assertEqual(slots[-1][1], Z("2027-01-12T17:00:00"))
        self.assertEqual(self.create()["fields"]["participant_visibility"], "private")    # stated, not left to Canvas
        one = self.create(slots=[{"date": "2027-01-12", "from": "10:00", "to": "11:00"}])["slots"]
        self.assertEqual(one, [(Z("2027-01-12T15:00:00"), Z("2027-01-12T16:00:00"))])

    def test_a_block_that_does_not_divide_by_its_slot_length_is_refused(self):
        self.refused(operations.ag_create, AGCanvas(), dict(AG_CREATE, slots=[
            {"date": "2027-01-12", "from": "10:00", "to": "10:50", "minutes": 15}]), "whole number of 15-minute slots")

    def test_a_local_time_a_daylight_saving_change_skips_or_repeats_is_refused(self):
        for day, clock in (("2027-03-14", "02:30"), ("2027-11-07", "01:30")):    # skipped / happens twice
            with self.subTest(day=day):
                self.refused(operations.ag_create, AGCanvas(), dict(AG_CREATE, slots=[
                    {"date": day, "from": clock, "to": "04:00" if day == "2027-03-14" else "03:00"}]),
                    "daylight-saving")

    def test_overlapping_empty_past_and_too_many_slots_are_refused(self):
        slots = lambda *items: dict(AG_CREATE, slots=[dict(zip(("date", "from", "to"), item)) for item in items])
        self.refused(operations.ag_create, AGCanvas(), slots(("2027-01-12", "10:00", "11:00"), ("2027-01-12", "10:30", "11:30")),
                     "slots overlap")
        self.create(slots=[{"date": "2027-01-12", "from": "10:00", "to": "11:00"},
                           {"date": "2027-01-12", "from": "11:00", "to": "12:00"}])      # adjacent is fine
        self.refused(operations.ag_create, AGCanvas(), slots(("2027-01-12", "10:00", "10:00")), "`to` must be after `from`")
        self.refused(operations.ag_create, AGCanvas(), slots(("2026-11-30", "10:00", "11:00")), "at or before now")
        self.refused(operations.ag_create, AGCanvas(), dict(AG_CREATE, slots=[
            {"date": "2027-01-12", "from": "00:00", "to": "23:59", "minutes": 1}] * 1), "limited to 200")

    def test_the_critical_fields_are_required_and_checked(self):
        for key in ("title", "participants_per_appointment", "max_appointments_per_participant", "slots", "publish"):
            with self.subTest(missing=key):
                self.refused(operations.ag_create, AGCanvas(), {k: v for k, v in AG_CREATE.items() if k != key}, key)
        for key, bad in (("participants_per_appointment", 0), ("participants_per_appointment", True),
                         ("max_appointments_per_participant", "2"), ("min_appointments_per_participant", -1),
                         ("participant_visibility", "public"), ("publish", "yes")):
            with self.subTest(key=key):
                self.refused(operations.ag_create, AGCanvas(), dict(AG_CREATE, **{key: bad}), "")
        unlimited = self.create(participants_per_appointment=None, max_appointments_per_participant=None)
        self.assertEqual((unlimited["fields"]["participants_per_appointment"], unlimited["fields"]["max_appointments_per_participant"]),
                         (None, None))
        with self.assertRaises(operations.OperationError) as caught:
            run_ag(AGCanvas(), {"create": dict(AG_CREATE, min_appointments_per_participant=2)})
        self.assertIn("more than", str(caught.exception))

    def test_who_is_sections_of_this_course_or_a_group_set_of_it_never_both(self):
        plan = self.create()
        self.assertEqual(plan["who"], (["course_section_7012", "course_section_7013"], "Sections: 001, 002", "User"))
        self.assertEqual(self.create(who=None)["who"], ([], "everyone in the course", "User"))
        self.assertEqual(self.create(who={"group_category_id": 5})["who"],
                         (["group_category_5"], "Group set: Lab teams (groups sign up)", "Group"))
        for who, fragment in (({"sections": [7012, 9999]}, "9999 are not sections of course 12"),
                              ({"group_category_id": 6}, "not a group set of course 12"),
                              ({"sections": [7012], "group_category_id": 5}, "never both"),
                              ({}, "exactly one"), ({"sections": []}, "non-empty")):
            with self.subTest(who=who):
                self.refused(operations.ag_create, AGCanvas(), dict(AG_CREATE, who=who), fragment)

    def test_a_duplicate_carries_the_group_shifts_local_time_and_warns_about_a_slots_own_limit(self):
        source = ag_group(slots=[ag_slot(9001, "2027-03-09T15:00:00Z", "2027-03-09T15:15:00Z", reserved=1),
                                 ag_slot(9002, "2027-03-09T15:15:00Z", "2027-03-09T15:30:00Z", limit=3)],
                          description="Bring questions", max_appointments_per_participant=2)
        plan = ag_plan_for(AGCanvas([source]), operations.ag_duplicate, {"source_id": 543, "shift_days": 7})
        # March 16 is after the March 14 clock change: 10:00 local is 14:00Z, not 15:00Z
        self.assertEqual(plan["slots"][0], (Z("2027-03-16T14:00:00"), Z("2027-03-16T14:15:00")))
        self.assertEqual(plan["fields"], {"title": "Office hours", "description": "Bring questions", "location_name": "Lab 214",
                                          "participants_per_appointment": 1, "min_appointments_per_participant": 0,
                                          "max_appointments_per_participant": 2, "participant_visibility": "private"})
        self.assertEqual(plan["who"][0], ["course_section_7012"])
        self.assertEqual(plan["warnings"], ["slot Tue 2027-03-09 10:15-10:30 had its own limit 3; the copy uses the group limit"])
        self.assertFalse(plan["publish"])
        renamed = ag_plan_for(AGCanvas([source]), operations.ag_duplicate,
                              {"source_id": 543, "shift_days": 7, "title": "Week 2", "who": {"sections": [7013]}, "publish": True})
        self.assertEqual((renamed["fields"]["title"], renamed["who"][0], renamed["publish"]),
                         ("Week 2", ["course_section_7013"], True))

    def test_a_duplicate_with_any_past_slot_or_a_source_of_another_course_is_refused_whole(self):
        source = ag_group(slots=[ag_slot(9001, "2027-01-12T15:00:00Z", "2027-01-12T15:15:00Z"),
                                 ag_slot(9002, "2027-01-19T15:00:00Z", "2027-01-19T15:15:00Z")])
        self.refused(operations.ag_duplicate, AGCanvas([source]), {"source_id": 543, "shift_days": -60},
                     "are refused (2): Fri 2026-11-13 10:00-10:15, Fri 2026-11-20 10:00-10:15")
        self.refused(operations.ag_duplicate, AGCanvas([dict(source, appointments=[
            ag_slot(9001, "2027-01-12T15:00:00Z", "2027-01-12T15:00:00Z")])]), {"source_id": 543, "shift_days": 7},
            "no length")
        self.refused(operations.ag_duplicate, AGCanvas([dict(source, context_codes=["course_99"])]),
                     {"source_id": 543, "shift_days": 7}, "not a group of course 12 alone")
        self.refused(operations.ag_duplicate, AGCanvas([dict(source, context_codes=["course_12", "course_99"])]),
                     {"source_id": 543, "shift_days": 7}, "not a group of course 12 alone")

    def test_an_edit_refuses_who_removal_of_booked_slots_without_a_reason_and_unpublishing(self):
        group = ag_group(slots=[ag_slot(9001, "2027-01-12T15:00:00Z", "2027-01-12T15:15:00Z", reserved=2),
                                ag_slot(9002, "2027-01-12T15:15:00Z", "2027-01-12T15:30:00Z")])
        edit = lambda **value: dict({"id": 543}, **value)
        for value in (edit(who={"sections": [7013]}), edit(set={"sub_context_codes": ["course_section_7013"]}),
                      edit(set={"who": {"sections": [7013]}})):
            self.refused(operations.ag_edit, AGCanvas([group]), value, "cannot be changed after creation")
        self.refused(operations.ag_edit, AGCanvas([group]), edit(remove_slots=[9001]), "needs cancel_reason")
        self.refused(operations.ag_edit, AGCanvas([group]), edit(remove_slots=[8888]), "not slots of group 543")
        self.refused(operations.ag_edit, AGCanvas([group]), edit(), "changes nothing")
        self.refused(operations.ag_edit, AGCanvas([dict(group, workflow_state="active")]), edit(publish=False),
                     "cannot unpublish")
        plan = ag_plan_for(AGCanvas([group]), operations.ag_edit, edit(remove_slots=[9001], cancel_reason="Room closed"))
        self.assertEqual((plan["removing"], plan["reason"], plan["publish"]), ([9001], "Room closed", False))
        active = ag_plan_for(AGCanvas([dict(group, workflow_state="active")]), operations.ag_edit,
                             edit(publish=True, set={"participants_per_appointment": 1}))
        self.assertFalse(active["publish"])
        self.assertTrue(any("no publish write" in line for line in active["warnings"]))
        lowered = ag_plan_for(AGCanvas([group]), operations.ag_edit, edit(set={"participants_per_appointment": 1}))
        self.assertIn("2 booked, above the new limit 1", lowered["warnings"][0])


def run_ag(canvas, definition, yes=False, expect=None):
    args = mock.Mock(course_id="12", definition="group.json", dry_run=not yes, yes=yes, expect_plan=expect)
    with mock.patch.object(operations, "definition_file", return_value=copy.deepcopy(definition)), \
            mock.patch.object(operations, "guard_get", side_effect=canvas), \
            mock.patch.object(operations, "guard_write", side_effect=canvas.write), \
            mock.patch.object(operations, "utcnow", return_value=AG_NOW), \
            mock.patch("sys.stdout", io.StringIO()) as out:
        try:
            result = operations.appointment_group(args)
        finally:
            lines = out.getvalue().splitlines()
    return json.loads(lines[0]), result


AG_TWO = [ag_slot(9001, "2027-01-12T15:00:00Z", "2027-01-12T15:15:00Z"),
          ag_slot(9002, "2027-01-12T15:15:00Z", "2027-01-12T15:30:00Z")]
AG_EDIT = lambda **value: {"edit": dict({"id": 543}, **value)}


class TestAppointmentGroupDryRun(unittest.TestCase):
    def refused(self, canvas, definition, fragment, **kw):
        with self.assertRaises(operations.OperationError) as caught:
            run_ag(canvas, definition, **kw)
        self.assertIn(fragment, str(caught.exception))
        return canvas

    def test_a_create_shows_the_calendar_who_limits_slots_notifications_and_the_exact_write(self):
        canvas = AGCanvas()
        plan, _ = run_ag(canvas, {"create": AG_CREATE})
        self.assertEqual(plan["calendar"], {"id": 12, "name": "Bio 102"})
        self.assertEqual(plan["who"], "Sections: 001, 002")
        self.assertEqual(plan["limits"], "1 student per slot; each student books at most 1, at least 0")
        self.assertEqual(plan["visibility"], "private (students cannot see who else signed up)")
        self.assertEqual(len(plan["slots"]), 8)
        self.assertEqual(plan["slots"][0], {"id": None, "when": "Tue 2027-01-12 10:00-10:15", "start": "2027-01-12T15:00:00Z",
                                            "end": "2027-01-12T15:15:00Z", "reserved": 0, "change": "new"})
        self.assertEqual(plan["time_zone"]["name"], "America/New_York")
        self.assertEqual(plan["notifications"], [operations.ag_notifications({"workflow_state": "available"}, False, [], False, 0, None, "student")[0]])
        self.assertIn("nobody is notified", plan["notifications"][0])
        (step,) = plan["steps"]
        body = step["body"]["appointment_group"]
        self.assertEqual((step["verb"], step["path"]), ("post", "appointment_groups"))
        self.assertEqual(body["context_codes"], ["course_12"])
        self.assertEqual(body["sub_context_codes"], ["course_section_7012", "course_section_7013"])
        self.assertEqual(body["new_appointments"]["0"], ["2027-01-12T15:00:00Z", "2027-01-12T15:15:00Z"])
        self.assertEqual(body["participant_visibility"], "private")
        self.assertNotIn("publish", body)                    # a group is always created pending
        self.assertEqual(canvas.writes, [])
        self.assertEqual(canvas.next_id, 700)                # nothing was stored

    def test_unlimited_limits_and_a_group_set_are_said_in_words_and_publishing_is_a_last_pending_step(self):
        value = dict(AG_CREATE, who={"group_category_id": 5}, participants_per_appointment=None,
                     max_appointments_per_participant=None, participant_visibility="protected", publish=True)
        plan, _ = run_ag(AGCanvas(), {"create": value})
        self.assertEqual(plan["who"], "Group set: Lab teams (groups sign up)")
        self.assertEqual(plan["limits"], "any number of groups per slot; each group books any number, at least 0")
        self.assertEqual(plan["visibility"], "protected (groups can see who else signed up)")
        self.assertEqual([s["what"] for s in plan["steps"]], ["create group", "publish group (cannot be undone)"])
        publish = plan["steps"][-1]
        self.assertEqual((publish["path"], publish["body"]), ("appointment_groups/{id}", {"appointment_group": {"publish": "1", "title": "Office hours"}}))
        self.assertIn("publishing notifies every student who can sign up, and cannot be undone", plan["notifications"])
        self.assertNotIn("participants_per_appointment", plan["steps"][0]["body"]["appointment_group"])   # null: Canvas's own default

    def test_an_unpublished_course_notifies_nobody_and_a_concluded_one_is_refused(self):
        plan, _ = run_ag(AGCanvas(course={"workflow_state": "unpublished"}), {"create": dict(AG_CREATE, publish=True)})
        self.assertEqual(plan["notifications"], ["nobody is notified about the group: the course is not published"])
        for course in ({"workflow_state": "completed"}, {"concluded": True}):
            self.refused(AGCanvas(course=course), {"create": AG_CREATE}, "is concluded")

    def test_slot_times_need_a_real_time_zone(self):
        self.refused(AGCanvas(zone=None), {"create": AG_CREATE}, "no usable time zone")

    def test_the_definition_needs_exactly_one_of_create_duplicate_or_edit(self):
        self.refused(AGCanvas(), {}, "exactly one of create, duplicate or edit")
        self.refused(AGCanvas(), {"create": AG_CREATE, "edit": {"id": 1}}, "exactly one of create, duplicate or edit")

    def test_a_duplicate_is_one_create_of_shifted_slots_and_names_the_source_it_read(self):
        source = ag_group(slots=[ag_slot(9001, "2027-01-12T15:00:00Z", "2027-01-12T15:15:00Z", reserved=2)])
        plan, _ = run_ag(AGCanvas([source]), {"duplicate": {"source_id": 543, "shift_days": 7}})
        self.assertEqual(plan["steps"][0]["body"]["appointment_group"]["new_appointments"],
                         {"0": ["2027-01-19T15:00:00Z", "2027-01-19T15:15:00Z"]})
        self.assertEqual(plan["group"]["slots"], [{"id": 9001, "start": "2027-01-12T15:00:00Z", "end": "2027-01-12T15:15:00Z",
                                                   "reserved": 2, "limit": 1}])
        self.assertEqual(plan["kind"], "duplicate")

    def test_an_edit_sends_title_only_when_set_is_empty_never_context_codes_and_no_empty_adds(self):
        canvas = AGCanvas([ag_group()])
        add = {"add_slots": [{"date": "2027-01-12", "from": "10:30", "to": "11:00", "minutes": 15}]}
        plan, _ = run_ag(canvas, AG_EDIT(**add))
        (step,) = plan["steps"]
        self.assertEqual(step["body"], {"appointment_group": {"title": "Office hours", "new_appointments": {
            "0": ["2027-01-12T15:30:00Z", "2027-01-12T15:45:00Z"], "1": ["2027-01-12T15:45:00Z", "2027-01-12T16:00:00Z"]}}})
        plan, _ = run_ag(canvas, AG_EDIT(set={"location_name": "Lab 216"}))
        self.assertEqual(plan["steps"][0]["body"], {"appointment_group": {"location_name": "Lab 216"}})
        self.assertNotIn("new_appointments", plan["steps"][0]["body"]["appointment_group"])
        for edit in (AG_EDIT(**add), AG_EDIT(set={"title": "x"}), AG_EDIT(remove_slots=[9002]),
                     AG_EDIT(publish=True, set={"title": "y"})):
            self.assertNotIn("context_codes", json.dumps(run_ag(canvas, edit)[0]["steps"]))

    def test_an_edit_that_only_removes_or_only_publishes_sends_no_group_put(self):
        canvas = AGCanvas([ag_group()])
        plan, _ = run_ag(canvas, AG_EDIT(remove_slots=[9002]))
        self.assertEqual([(s["verb"], s["path"], s["body"]) for s in plan["steps"]],
                         [("delete", "calendar_events/9002", {})])
        plan, _ = run_ag(canvas, AG_EDIT(publish=True))
        self.assertEqual([(s["verb"], s["path"]) for s in plan["steps"]], [("put", "appointment_groups/543")])
        self.assertEqual(plan["steps"][0]["body"], {"appointment_group": {"publish": "1", "title": "Office hours"}})

    def test_the_step_order_removes_overlapped_unbooked_slots_first_and_booked_ones_last(self):
        # 15-minute slots become 20-minute slots: the new ones overlap the old, so the old go first
        canvas = AGCanvas([ag_group(slots=AG_TWO + [ag_slot(9003, "2027-01-12T16:00:00Z", "2027-01-12T16:15:00Z", reserved=1)])])
        edit = AG_EDIT(remove_slots=[9001, 9002, 9003], cancel_reason="New times", add_slots=[
            {"date": "2027-01-12", "from": "10:00", "to": "10:40", "minutes": 20}])
        plan, _ = run_ag(canvas, edit)
        self.assertEqual([(s["verb"], s["path"]) for s in plan["steps"]],
                         [("delete", "calendar_events/9001"), ("delete", "calendar_events/9002"),
                          ("put", "appointment_groups/543"), ("delete", "calendar_events/9003")])
        self.assertEqual(plan["steps"][0]["body"], {"cancel_reason": "New times"})
        self.assertEqual([row["change"] for row in plan["slots"]], ["remove", "add", "remove", "add", "remove"])

    def test_a_step_that_would_overlap_or_empty_the_group_is_refused_naming_it(self):
        booked = ag_group(slots=[ag_slot(9001, "2027-01-12T15:00:00Z", "2027-01-12T15:15:00Z", reserved=2)])
        add = [{"date": "2027-01-12", "from": "10:00", "to": "10:30"}]
        self.refused(AGCanvas([booked]), AG_EDIT(remove_slots=[9001], cancel_reason="r", add_slots=add),
                     "remove the booked slot in one run, then add the new one in a second")
        self.refused(AGCanvas([ag_group()]), AG_EDIT(add_slots=add), "new slot Tue 2027-01-12 10:00-10:30 overlaps slot 9001")
        # every old slot overlapped by the new one goes first: the group would hold no slot between the steps
        self.refused(AGCanvas([ag_group(slots=AG_TWO[:1])]), AG_EDIT(remove_slots=[9001], add_slots=add),
                     "add a slot at another time first")
        self.refused(AGCanvas([ag_group()]), AG_EDIT(remove_slots=[9001, 9002]), "remove every slot")

    def test_a_group_with_no_slots_can_be_edited_and_given_slots(self):
        empty = AGCanvas([ag_group(slots=[])])
        self.assertEqual(run_ag(empty, AG_EDIT(set={"title": "x"}))[0]["steps"][0]["verb"], "put")
        plan, _ = run_ag(empty, AG_EDIT(add_slots=[{"date": "2027-01-12", "from": "10:00", "to": "10:15"}]))
        self.assertEqual([row["change"] for row in plan["slots"]], ["add"])

    def test_the_digest_binds_the_definition_and_the_bookings_read_and_not_the_phase(self):
        canvas = AGCanvas([ag_group()])
        first, _ = run_ag(canvas, AG_EDIT(remove_slots=[9002]))
        again, _ = run_ag(canvas, AG_EDIT(remove_slots=[9002]))
        self.assertEqual(first["plan_digest"], again["plan_digest"])
        self.assertNotEqual(first["plan_digest"], run_ag(canvas, AG_EDIT(remove_slots=[9001]))[0]["plan_digest"])
        canvas.groups[543]["appointments"][1]["child_events_count"] = 1       # a student books after the dry run
        self.assertNotEqual(first["plan_digest"], run_ag(canvas, AG_EDIT(remove_slots=[9002], cancel_reason="r"))[0]["plan_digest"])
        # the booking alone, same definition, moves the digest too
        canvas = AGCanvas([ag_group()])
        quiet, _ = run_ag(canvas, AG_EDIT(set={"title": "New"}))
        canvas.groups[543]["appointments"][0]["child_events_count"] = 1
        self.assertNotEqual(quiet["plan_digest"], run_ag(canvas, AG_EDIT(set={"title": "New"}))[0]["plan_digest"])

    def test_the_notifications_say_who_is_told_what(self):
        active = ag_group(state="active", slots=AG_TWO[:1] + [ag_slot(9002, "2027-01-12T15:15:00Z", "2027-01-12T15:30:00Z", reserved=3)])
        plan, _ = run_ag(AGCanvas([active]), AG_EDIT(remove_slots=[9002], cancel_reason="Room closed", add_slots=[
            {"date": "2027-01-19", "from": "10:00", "to": "10:15"}]))
        self.assertEqual(plan["notifications"], ["adding slots to a published group notifies every student who can sign up",
                                                 "removing booked slots notifies their 3 student(s), with the reason: Room closed"])
        plan, _ = run_ag(AGCanvas([ag_group()]), AG_EDIT(set={"participants_per_appointment": 3}))
        self.assertIn("nobody is notified", plan["notifications"][0])
        self.assertEqual(plan["limits"], "3 students per slot; each student books at most 1, at least 0")

    def test_a_dry_run_sends_nothing_and_there_is_no_yes_without_the_plan(self):
        canvas = AGCanvas([ag_group()])
        run_ag(canvas, AG_EDIT(remove_slots=[9002], set={"title": "x"}))
        run_ag(canvas, {"create": dict(AG_CREATE, publish=True)})
        self.assertEqual(canvas.writes, [])
        self.refused(AGCanvas(), {"create": AG_CREATE}, "--yes is refused without it", yes=True, expect=None)
        self.refused(AGCanvas(), {"create": AG_CREATE}, "not the plan that was approved", yes=True, expect="0" * 64)

    def test_the_operation_is_a_prompted_write_with_a_definition(self):
        args = operations.parser().parse_args(["appointment-group", "--course-id", "12", "--definition", "g.json", "--dry-run"])
        self.assertTrue(args.dry_run)
        self.assertIs(operations.OPERATIONS["appointment-group"], operations.appointment_group)


def approved(canvas, definition):
    """The dry run's digest, then the --yes run that names it."""
    plan, _ = run_ag(canvas, definition)
    return run_ag(canvas, definition, yes=True, expect=plan["plan_digest"])[1]


def sent(canvas):
    return [(verb, path) for verb, path, body, phase in canvas.writes if phase == "yes"]


class TestAppointmentGroupYes(unittest.TestCase):
    def test_a_create_is_one_post_then_a_read_proving_the_slots_and_the_pending_state(self):
        canvas = AGCanvas()
        result = approved(canvas, {"create": AG_CREATE})
        self.assertEqual(sent(canvas), [("post", "appointment_groups")])
        self.assertEqual(result["workflow_state"], "pending")
        self.assertEqual((result["group_id"], result["slots"]), (701, 8))
        self.assertEqual(canvas.log[-1], ("read", "appointment_groups/701"))
        self.assertEqual(canvas.groups[701]["workflow_state"], "pending")

    def test_publish_is_the_last_write_and_only_after_the_comparison_passes(self):
        canvas = AGCanvas()
        result = approved(canvas, {"create": dict(AG_CREATE, publish=True)})
        self.assertEqual(sent(canvas), [("post", "appointment_groups"), ("put", "appointment_groups/701")])
        self.assertEqual(canvas.writes[-1][2], {"appointment_group": {"publish": "1", "title": "Office hours"}})
        self.assertEqual(result["workflow_state"], "active")
        yes = [entry for entry in canvas.log[canvas.log.index(("write", "post", "appointment_groups")):]]
        self.assertEqual(yes, [("write", "post", "appointment_groups"), ("read", "appointment_groups/701"),
                               ("write", "put", "appointment_groups/701"), ("read", "appointment_groups/701")])

    def test_a_failed_comparison_sends_no_publish_write(self):
        for flaw, fragment in (("slots", "the slots read back differently"), ("limit", "participants_per_appointment reads None")):
            with self.subTest(flaw=flaw):
                canvas = AGCanvas(ignore={flaw})
                with self.assertRaises(operations.GuardUncertain) as caught:
                    approved(canvas, {"create": dict(AG_CREATE, publish=True)})
                self.assertIn(fragment, str(caught.exception))
                self.assertEqual(sent(canvas), [("post", "appointment_groups")])      # never the publish
                self.assertEqual(canvas.groups[701]["workflow_state"], "pending")
                self.assertIn("Not sent or refused: publish group", str(caught.exception))

    def test_a_publish_canvas_ignores_is_caught_by_its_own_read(self):
        canvas = AGCanvas(ignore={"publish"})
        with self.assertRaises(operations.GuardUncertain) as caught:
            approved(canvas, {"create": dict(AG_CREATE, publish=True)})
        self.assertIn("workflow_state reads 'pending', expected 'active'", str(caught.exception))
        self.assertEqual(len(sent(canvas)), 2)

    def test_an_edit_writes_in_order_and_reads_the_result_back(self):
        group = ag_group(slots=AG_TWO + [ag_slot(9003, "2027-01-12T16:00:00Z", "2027-01-12T16:15:00Z", reserved=1)])
        canvas = AGCanvas([group])
        approved(canvas, AG_EDIT(remove_slots=[9001, 9002, 9003], cancel_reason="New times", set={"participants_per_appointment": 2},
                                 add_slots=[{"date": "2027-01-12", "from": "10:00", "to": "10:40", "minutes": 20}], publish=True))
        self.assertEqual(sent(canvas), [("delete", "calendar_events/9001"), ("delete", "calendar_events/9002"),
                                        ("put", "appointment_groups/543"), ("delete", "calendar_events/9003"),
                                        ("put", "appointment_groups/543")])
        stored = canvas.groups[543]
        self.assertEqual([(row["start_at"], row["end_at"]) for row in stored["appointments"]],
                         [("2027-01-12T15:00:00Z", "2027-01-12T15:20:00Z"), ("2027-01-12T15:20:00Z", "2027-01-12T15:40:00Z")])
        self.assertEqual((stored["workflow_state"], stored["participants_per_appointment"]), ("active", 2))

    def test_an_ignored_limit_on_an_edit_is_exit_3_and_the_publish_is_not_sent(self):
        canvas = AGCanvas([ag_group()], ignore={"limit"})
        with self.assertRaises(operations.GuardUncertain) as caught:
            approved(canvas, AG_EDIT(set={"participants_per_appointment": 3}, publish=True))
        self.assertIn("participants_per_appointment reads 1, expected 3", str(caught.exception))
        self.assertEqual(sent(canvas), [("put", "appointment_groups/543")])

    def test_a_publish_only_edit_still_compares_before_it_publishes(self):
        canvas = AGCanvas([ag_group()])
        canvas.groups[543]["participants_per_appointment"] = 5     # changed by someone else after the dry run
        plan, _ = run_ag(AGCanvas([ag_group()]), AG_EDIT(publish=True))
        with self.assertRaises(operations.OperationError) as caught:
            run_ag(canvas, AG_EDIT(publish=True), yes=True, expect=plan["plan_digest"])
        self.assertNotIsInstance(caught.exception, operations.GuardUncertain)       # nothing was sent: a refusal
        self.assertEqual(sent(canvas), [])

    def test_a_write_that_fails_is_not_retried_and_stops_the_rest(self):
        canvas = AGCanvas([ag_group()], fail_at=2)
        with self.assertRaises(operations.GuardUncertain) as caught:
            approved(canvas, AG_EDIT(set={"title": "New title"}, remove_slots=[9002]))
        self.assertIn("Sent: edit group, remove slot 9002 (the last could not be proved)", str(caught.exception))
        self.assertEqual(len(sent(canvas)), 2)
        # the guard refusing (exit 2) the first write sent nothing; refusing a later one is exit 3
        for index, expected in ((1, False), (2, True)):
            canvas = AGCanvas([ag_group()])
            definition = AG_EDIT(set={"title": "New title"}, remove_slots=[9002])
            plan, _ = run_ag(canvas, definition)
            args = mock.Mock(course_id="12", definition="g.json", dry_run=False, yes=True, expect_plan=plan["plan_digest"])
            seen = []

            def refusing(verb, path, body, phase, extra=None):
                seen.append(path)
                if len(seen) == index:
                    raise operations.OperationError("API Only guard failed: 422 refused")
                return canvas.write(verb, path, body, phase, extra)
            with mock.patch.object(operations, "definition_file", return_value=definition), \
                    mock.patch.object(operations, "guard_get", side_effect=canvas), \
                    mock.patch.object(operations, "guard_write", side_effect=refusing), \
                    mock.patch.object(operations, "utcnow", return_value=AG_NOW), \
                    mock.patch("sys.stdout", io.StringIO()):
                with self.assertRaises(operations.OperationError) as caught:
                    operations.appointment_group(args)
            self.assertEqual(isinstance(caught.exception, operations.GuardUncertain), expected)
            self.assertEqual(len(seen), index)                      # nothing after the refusal, nothing retried

    def test_a_created_group_whose_id_does_not_come_back_is_exit_3_naming_where_to_look(self):
        canvas = AGCanvas()
        plan, _ = run_ag(canvas, {"create": AG_CREATE})
        for created in ({}, {"id": True}, {"id": 0}, {"id": -1}, {"id": "543"}, {"id": 5.0}):    # only a real positive int
            with self.subTest(created=created), \
                    mock.patch.object(operations, "definition_file", return_value=copy.deepcopy({"create": AG_CREATE})), \
                    mock.patch.object(operations, "guard_get", side_effect=canvas), \
                    mock.patch.object(operations, "guard_write", return_value={"verification": "passed", "object": created}), \
                    mock.patch.object(operations, "utcnow", return_value=AG_NOW), \
                    mock.patch("sys.stdout", io.StringIO()):
                with self.assertRaises(operations.GuardUncertain) as caught:
                    operations.appointment_group(mock.Mock(course_id="12", definition="g.json", dry_run=False, yes=True,
                                                           expect_plan=plan["plan_digest"]))
                self.assertIn("its id did not come back", str(caught.exception))
                self.assertIn("Calendar (Scheduler)", str(caught.exception))

    def test_a_booking_made_after_the_dry_run_refuses_the_yes_run_with_nothing_sent(self):
        canvas = AGCanvas([ag_group()])
        definition = AG_EDIT(remove_slots=[9002], cancel_reason="Closed")
        plan, _ = run_ag(canvas, definition)
        canvas.groups[543]["appointments"][1]["child_events_count"] = 1
        with self.assertRaises(operations.OperationError) as caught:
            run_ag(canvas, definition, yes=True, expect=plan["plan_digest"])
        self.assertIn("not the plan that was approved", str(caught.exception))
        self.assertEqual(sent(canvas), [])

    def test_the_exit_codes_through_main(self):
        canvas = AGCanvas(fail_at=1)
        plan, _ = run_ag(canvas, {"create": AG_CREATE})
        argv = ["appointment-group", "--course-id", "12", "--definition", "g.json", "--yes", "--expect-plan", plan["plan_digest"]]
        with mock.patch.object(operations, "definition_file", return_value=copy.deepcopy({"create": AG_CREATE})), \
                mock.patch.object(operations, "guard_get", side_effect=canvas), \
                mock.patch.object(operations, "guard_write", side_effect=canvas.write), \
                mock.patch.object(operations, "utcnow", return_value=AG_NOW), \
                mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(operations.main(argv), 3)                       # sent, not proved
            self.assertEqual(operations.main(argv[:-1] + ["0" * 64]), 2)      # not the approved plan
            self.assertEqual(operations.main(argv[:-2]), 2)                   # no --expect-plan at all


class TestAppointmentGroupThroughTheRealGuard(GuardTestCase):
    """Every write the operation plans, sent through the real guard with Canvas-shaped answers: each
    must pass the guard's own read-back (exit 0), or an honest run would end in exit 3. What the guard
    proves is only the settings; the slots and publish are the operation's own read (above)."""

    def through_guard(self, step, answers, ok=True):
        body = json.dumps(step["body"]) if step["body"] is not None else None
        argv = [step["verb"], step["path"], "--yes", "-o", "json"] + (["-d", body] if body is not None else [])
        with mock.patch("urllib.request.urlopen", side_effect=[answer if isinstance(answer, Exception) else FakeResponse(**answer)
                                                                  for answer in answers]) as urlopen:
            code, out = self.run_main(argv, stdout_is_tty=False)
        self.assertEqual(code, 0 if ok else 3, self.last_stderr)
        return json.loads(out.splitlines()[-1]), urlopen

    def test_every_planned_write_passes_the_guards_read_back(self):
        full = dict(AG_CREATE, publish=True)
        plan, _ = run_ag(AGCanvas(), {"create": full})
        created = ag_group(701, slots=[], title="Office hours", sub_context_codes=["course_section_7012", "course_section_7013"])
        evidence, urlopen = self.through_guard(plan["steps"][0], [{"status": 201, "payload": created}, {"payload": created}])
        proved = {row["field"]: row["match"] for row in evidence["changes"]}
        self.assertEqual((evidence["verification"], evidence["object"]["id"]), ("passed", 701))
        self.assertIs(proved["title"], True)
        self.assertIs(proved["sub_context_codes"], True)
        self.assertIsNone(proved["0"])                                       # the slots: not visible to the guard
        self.assertTrue(urlopen.call_args_list[1][0][0].full_url.endswith("/api/v1/appointment_groups/701"))
        publish = dict(plan["steps"][1], path="appointment_groups/701")
        active = dict(created, workflow_state="active")
        evidence, _ = self.through_guard(publish, [{"payload": created}, {"payload": active}, {"payload": active}])
        self.assertEqual({row["field"]: row["match"] for row in evidence["changes"]}, {"publish": None, "title": True})

        group = ag_group()
        edit, _ = run_ag(AGCanvas([group]), AG_EDIT(set={"location_name": "Lab 216", "participants_per_appointment": None},
                                                    add_slots=[{"date": "2027-01-19", "from": "10:00", "to": "10:15"}],
                                                    remove_slots=[9002], cancel_reason="Room closed"))
        changed = dict(group, location_name="Lab 216", participants_per_appointment=None)
        put, delete = edit["steps"]
        evidence, _ = self.through_guard(put, [{"payload": group}, {"payload": changed}, {"payload": changed}])
        self.assertEqual(evidence["verification"], "passed")
        adding, _ = run_ag(AGCanvas([group]), AG_EDIT(add_slots=[{"date": "2027-01-19", "from": "10:00", "to": "10:15"}]))
        evidence, _ = self.through_guard(adding["steps"][0], [{"payload": group}, {"payload": group}, {"payload": group}])
        self.assertEqual({row["field"]: row["match"] for row in evidence["changes"]}, {"0": None, "title": True})
        slot = {"id": 9002, "workflow_state": "deleted", "title": "Office hours"}
        for after in ({"payload": slot}, urllib.error.HTTPError("https://" + HOST, 404, "Not Found", {}, io.BytesIO(b""))):
            evidence, urlopen = self.through_guard(delete, [{"payload": dict(slot, workflow_state="active")}, {"payload": {}}, after])
            self.assertEqual(evidence["verification"], "passed")
        self.assertEqual(json.loads(urlopen.call_args_list[1][0][0].data), {"cancel_reason": "Room closed"})

    def test_the_guard_would_not_prove_a_group_canvas_left_unchanged(self):
        group = ag_group()
        plan, _ = run_ag(AGCanvas([group]), AG_EDIT(set={"participants_per_appointment": 3}))
        self.through_guard(plan["steps"][0], [{"payload": group}, {"payload": group}, {"payload": group}], ok=False)


class TestAppointmentGroupFixRound1(unittest.TestCase):
    def test_replacing_an_only_slot_with_an_overlapping_one_works_by_the_advice_given(self):
        canvas = AGCanvas([ag_group(slots=AG_TWO[:1])])
        change = AG_EDIT(remove_slots=[9001], add_slots=[{"date": "2027-01-12", "from": "10:00", "to": "10:30"}])
        with self.assertRaises(operations.OperationError) as caught:
            run_ag(canvas, change)
        self.assertIn("add a slot at another time first", str(caught.exception))
        approved(canvas, AG_EDIT(add_slots=[{"date": "2027-01-12", "from": "14:00", "to": "14:15"}]))      # step 1 of the advice
        temp = [row["id"] for row in canvas.groups[543]["appointments"] if row["id"] != 9001]
        approved(canvas, change)                                                                           # step 2
        approved(canvas, AG_EDIT(remove_slots=temp))                                                       # step 3
        self.assertEqual([(r["start_at"], r["end_at"]) for r in canvas.groups[543]["appointments"]],
                         [("2027-01-12T15:00:00Z", "2027-01-12T15:30:00Z")])

    def test_every_comparison_of_the_read_back_stops_the_publish(self):
        tampers = {"sub_context_codes": lambda g: g["sub_context_codes"].append("course_section_9"),
                   "participant_type": lambda g: g.update(participant_type="Group"),
                   "workflow_state": lambda g: g.update(workflow_state="active"),
                   "context_codes": lambda g: g.update(context_codes=["course_12", "course_13"]),
                   "extra slot": lambda g: g["appointments"].append(ag_slot(1, "2027-02-01T15:00:00Z", "2027-02-01T15:15:00Z")),
                   "max limit": lambda g: g.update(max_appointments_per_participant=5),
                   "min limit": lambda g: g.update(min_appointments_per_participant=3)}
        for name, tamper in tampers.items():
            for kind in ("create", "edit"):
                with self.subTest(read_back=name, kind=kind):
                    if kind == "create":
                        canvas = AGCanvas(tamper=tamper)
                        definition = {"create": dict(AG_CREATE, publish=True)}
                    else:
                        canvas = AGCanvas([ag_group()], tamper=tamper)
                        definition = AG_EDIT(set={"title": "New"}, publish=True)
                    if kind == "create" and name == "min limit":
                        continue                   # an omitted minimum is not compared on a create
                    with self.assertRaises(operations.GuardUncertain):
                        approved(canvas, definition)
                    self.assertFalse(any("publish" in json.dumps(w[2]) for w in canvas.writes if w[3] == "yes"))

    def test_the_edit_checks_that_minimum_and_cap_and_the_exact_now_hold(self):
        canvas = AGCanvas([ag_group()])
        with self.assertRaises(operations.OperationError) as caught:
            run_ag(canvas, AG_EDIT(set={"min_appointments_per_participant": 3}))        # the group's max is 1
        self.assertIn("more than", str(caught.exception))
        many = ag_group(slots=[ag_slot(8000 + n, "2027-02-%02dT%02d:00:00Z" % (1 + n // 20, n % 20), "2027-02-%02dT%02d:30:00Z" % (1 + n // 20, n % 20))
                               for n in range(150)])
        with self.assertRaises(operations.OperationError) as caught:
            run_ag(AGCanvas([many]), AG_EDIT(add_slots=[{"date": "2027-04-01", "from": "10:00", "to": "20:00", "minutes": 10}]))
        self.assertIn("limited to 200 slots", str(caught.exception))
        starts = lambda clock: {"create": dict(AG_CREATE, slots=[{"date": "2026-12-01", "from": clock, "to": "08:00"}])}
        with self.assertRaises(operations.OperationError) as caught:
            run_ag(AGCanvas(), starts("07:00"))          # 07:00 New York is exactly AG_NOW
        self.assertIn("at or before now", str(caught.exception))
        run_ag(AGCanvas(), starts("07:01"))
        gone = ag_group(state="deleted")
        with self.assertRaises(operations.OperationError) as caught:
            run_ag(AGCanvas([gone]), AG_EDIT(set={"title": "x"}))
        self.assertIn("'deleted'", str(caught.exception))

    def test_an_exit_3_says_what_was_sent_what_was_not_and_the_state_of_the_group(self):
        canvas = AGCanvas(ignore={"slots"})
        with self.assertRaises(operations.GuardUncertain) as caught:
            approved(canvas, {"create": dict(AG_CREATE, publish=True)})
        text_ = str(caught.exception)
        for fragment in ("group 701 ('Office hours') on course 12", "Sent: create group.", "Not sent or refused: publish group",
                         "this run sent no publish; the last read showed workflow_state 'pending'", "do not run this again"):
            self.assertIn(fragment, text_)
        self.assertNotIn("no student can see it", text_)
        canvas = AGCanvas(fail_at=2)
        with self.assertRaises(operations.GuardUncertain) as caught:
            approved(canvas, {"create": dict(AG_CREATE, publish=True)})
        text_ = str(caught.exception)
        for fragment in ("the publish could not be proved", "may now be published", "students may have been notified", "Not sent or refused: nothing"):
            self.assertIn(fragment, text_)
        canvas = AGCanvas(fail_at=1)
        with self.assertRaises(operations.GuardUncertain) as caught:
            approved(canvas, {"create": AG_CREATE})
        for fragment in ("id is not known here", "'Office hours'", "course 12", "do not run this again"):
            self.assertIn(fragment, str(caught.exception))
        canvas = AGCanvas([ag_group(state="active")], fail_at=1)
        with self.assertRaises(operations.GuardUncertain) as caught:
            approved(canvas, AG_EDIT(set={"title": "New"}))
        self.assertIn("the group was active when the plan read it", str(caught.exception))
        self.assertIn("may be visible to its students", str(caught.exception))

    def test_a_block_that_crosses_a_daylight_saving_change_is_refused(self):
        for day, start, end in (("2027-11-07", "00:00", "03:00"), ("2027-03-14", "01:00", "04:00")):
            with self.subTest(day=day), self.assertRaises(operations.OperationError) as caught:
                run_ag(AGCanvas(), {"create": dict(AG_CREATE, slots=[{"date": day, "from": start, "to": end, "minutes": 60}])})
            self.assertIn("daylight-saving", str(caught.exception))
        run_ag(AGCanvas(), {"create": dict(AG_CREATE, slots=[{"date": "2027-11-07", "from": "03:00", "to": "05:00", "minutes": 60}])})

    def test_a_slot_with_no_booking_count_counts_as_booked_and_an_empty_source_is_not_duplicated(self):
        row = ag_slot(9001, "2027-01-12T15:00:00Z", "2027-01-12T15:15:00Z")
        del row["child_events_count"]
        with self.assertRaises(operations.OperationError) as caught:
            run_ag(AGCanvas([ag_group(slots=[row])]), AG_EDIT(remove_slots=[9001]))
        self.assertIn("cannot read", str(caught.exception))
        with self.assertRaises(operations.OperationError) as caught:
            run_ag(AGCanvas([ag_group(slots=[])]), {"duplicate": {"source_id": 543, "shift_days": 7}})
        self.assertIn("has no slots", str(caught.exception))

    def test_a_group_signup_says_groups_in_the_booked_removal_notice(self):
        booked = [ag_slot(9001, "2027-01-12T15:00:00Z", "2027-01-12T15:15:00Z", reserved=2), AG_TWO[1]]
        plan, _ = run_ag(AGCanvas([ag_group(slots=booked, sub_context_codes=["group_category_5"], participant_type="Group")]),
                         AG_EDIT(remove_slots=[9001], cancel_reason="Closed"))
        self.assertEqual(plan["notifications"], ["removing booked slots notifies their 2 group(s), with the reason: Closed"])


class TestAppointmentGroupSlotCap(unittest.TestCase):
    def test_a_definition_expanding_past_the_cap_is_refused_before_it_is_expanded(self):
        zone = zoneinfo.ZoneInfo("America/New_York")
        block = lambda day: {"date": "2027-01-%02d" % day, "from": "00:00", "to": "23:59", "minutes": 1}
        started = time.time()
        with mock.patch.object(operations, "ag_instant", wraps=operations.ag_instant) as calls:
            with self.assertRaises(operations.OperationError) as caught:
                operations.ag_slots([block(day) for day in range(1, 29)] * 40, zone)
        self.assertIn("limited to 200 slots", str(caught.exception))
        self.assertLess(calls.call_count, 3000)          # not the ~1.6 million edges the definition spells out
        self.assertLess(time.time() - started, 2)


class TestAppointmentGroupFixRound2(unittest.TestCase):
    def test_the_exit_3_message_claims_only_what_this_run_sent_and_last_read(self):
        # someone else publishes between our write and our read: the message must not say unpublished
        canvas = AGCanvas([ag_group()], tamper=lambda g: g.update(workflow_state="active"))
        with self.assertRaises(operations.GuardUncertain) as caught:
            approved(canvas, AG_EDIT(set={"title": "New"}, publish=True))
        text_ = str(caught.exception)
        self.assertIn("the last read showed workflow_state 'active'", text_)
        for claim in ("unpublished", "no student can see it"):
            self.assertNotIn(claim, text_)
        # an unproved create: the group may not exist, and nothing says it does
        canvas = AGCanvas(fail_at=1)
        with self.assertRaises(operations.GuardUncertain) as caught:
            approved(canvas, {"create": AG_CREATE})
        text_ = str(caught.exception)
        self.assertIn("if the create went through it was created unpublished", text_)
        self.assertIn("a group, if it exists, whose id is not known here", text_)
        self.assertNotIn("no student can see it", text_)

    def test_an_edit_message_names_the_title_as_read_not_the_new_one(self):
        canvas = AGCanvas([ag_group()], fail_at=1)
        with self.assertRaises(operations.GuardUncertain) as caught:
            approved(canvas, AG_EDIT(set={"title": "Renamed"}))
        self.assertIn("group 543 ('Office hours')", str(caught.exception))

    def test_a_duplicates_slots_are_only_the_new_ones(self):
        source = ag_group(slots=[ag_slot(9001, "2027-01-12T15:00:00Z", "2027-01-12T15:15:00Z", reserved=2)])
        plan, _ = run_ag(AGCanvas([source]), {"duplicate": {"source_id": 543, "shift_days": 7}})
        self.assertEqual([(r["id"], r["change"], r["reserved"]) for r in plan["slots"]], [(None, "new", 0)])
        self.assertEqual(plan["group"]["slots"][0]["reserved"], 2)          # the source stays bound in the digest

    def test_any_removal_from_a_published_group_needs_a_reason(self):
        active = ag_group(state="active")
        with self.assertRaises(operations.OperationError) as caught:
            run_ag(AGCanvas([active]), AG_EDIT(remove_slots=[9002]))
        self.assertIn("needs cancel_reason", str(caught.exception))
        plan, _ = run_ag(AGCanvas([active]), AG_EDIT(remove_slots=[9002], cancel_reason="Closed"))
        self.assertEqual(plan["steps"][0]["body"], {"cancel_reason": "Closed"})
        self.assertIn("nobody is notified", plan["notifications"][0])       # nobody was booked
        run_ag(AGCanvas([ag_group()]), AG_EDIT(remove_slots=[9002]))         # a pending group cannot have bookings

    def test_a_group_set_signup_is_proved_as_group_participants(self):
        canvas = AGCanvas()
        approved(canvas, {"create": dict(AG_CREATE, who={"group_category_id": 5})})
        self.assertEqual(canvas.groups[701]["participant_type"], "Group")
        canvas = AGCanvas(tamper=lambda g: g.update(participant_type="User"))
        with self.assertRaises(operations.GuardUncertain):
            approved(canvas, {"create": dict(AG_CREATE, who={"group_category_id": 5})})


class TestRunPlanThroughTheRealGuard(GuardTestCase):
    """The documented quiz build (create the quiz, capture {quiz}, change it) with every write sent
    through the real guard. Found live: a real quiz's id is not in the first 10 sorted keys, so the
    guard's summary dropped it and the capture could never succeed."""

    def guard_write(self, verb, path, body, phase, extra=None):
        code, out = self.run_main([verb, path, "--yes", "-o", "json", "-d", json.dumps(body)], stdout_is_tty=False)
        self.assertEqual(code, 0, out)
        return json.loads(out)

    def test_a_captured_quiz_id_reaches_step_two(self):
        quiz = dict(guard_tests.TestGuard124.QUIZ)
        renamed = dict(quiz, title="Week 3 (final)")
        plan = {"steps": [
            {"verb": "post", "path": "courses/12/quizzes", "body": {"quiz": {"title": "Week 3"}},
             "capture": {"quiz": "id"}},
            {"verb": "put", "path": "courses/12/quizzes/{quiz}", "body": {"quiz": {"title": "Week 3 (final)"}}}]}
        answers = [FakeResponse(status=201, payload=quiz), FakeResponse(payload=quiz),          # create, read back
                   FakeResponse(payload=quiz), FakeResponse(payload=renamed), FakeResponse(payload=renamed)]
        with mock.patch.object(operations, "guard_write", side_effect=self.guard_write), \
                mock.patch("urllib.request.urlopen", side_effect=answers) as urlopen:
            done, captured = operations.run_steps(operations.plan_steps(plan), "yes")
        self.assertEqual((done, captured), ([1, 2], {"quiz": 5501}))
        self.assertEqual(urlopen.call_args_list[2][0][0].full_url,
                         "https://" + HOST + "/api/v1/courses/12/quizzes/5501")


class TaskFixtures(object):
    """Run a named task the way a person does: a dry run prints the plan and its digest, and the
    --yes run names that digest. Nothing here reaches Canvas; the guard calls are mocks."""
    COURSE = "12"

    def args(self, yes=False, expect=None):
        args = Args()
        args.definition, args.dry_run, args.yes, args.expect_plan = "unused", not yes, yes, expect
        return args

    def go(self, operation, definition, yes=False, expect=None, get=None, write=None):
        """Returns (result, printed plan or None, writes, reads)."""
        with mock.patch.object(operations, "definition_file", return_value=definition), \
                mock.patch.object(operations, "guard_get", side_effect=get or (lambda path: {"object": {}})) as reads, \
                mock.patch.object(operations, "guard_write",
                                  side_effect=write or (lambda *a, **k: {"verification": "passed"} if a[3] == "yes" else None)) as writes, \
                mock.patch("sys.stdout", io.StringIO()) as out:
            try:
                result = operations.OPERATIONS[operation](self.args(yes, expect))
            finally:
                lines = out.getvalue().splitlines()
        return result, (json.loads(lines[0]) if lines else None), writes, reads

    def approved(self, operation, definition, **kwargs):
        plan = self.go(operation, definition, **kwargs)[1]
        return plan["plan_digest"]

    def refused(self, operation, definition, message, **kwargs):
        with self.assertRaises(operations.OperationError) as caught:
            self.go(operation, definition, **kwargs)
        self.assertIn(message, str(caught.exception))
        return caught.exception


class TestTaskHelpers(unittest.TestCase):
    def test_definition_ids_are_ascii_positive_and_canonical(self):
        self.assertEqual([operations.definition_id(v, "x") for v in ("5", "0001", 5, " 7 ")],
                         ["5", "1", "5", "7"])
        self.assertEqual(operations.definition_id("9" * 19, "x"), "9" * 19)
        self.assertEqual(operations.definition_id("0" * 5 + "7", "x"), "7")      # the cap is on the canonical id
        for bad in ("5/sections/2/foo", "5?x=1", "../../7", "-5", "0", "\u00b2", "+5", "00", "", None,
                    True, 5.0, "\u0663", "9" * 20, 10 ** 19):
            with self.subTest(bad=bad), self.assertRaises(operations.OperationError) as caught:
                operations.definition_id(bad, "user_id")
            self.assertEqual(str(caught.exception), "user_id must be a positive Canvas numeric ID")

    def test_instant_reads_any_fraction_and_no_zone_is_no_instant(self):
        utc = datetime.timezone.utc
        for raw, want in (("2026-09-28T03:59:00Z", datetime.datetime(2026, 9, 28, 3, 59, tzinfo=utc)),
                          ("2026-09-28T03:59:00.5Z", datetime.datetime(2026, 9, 28, 3, 59, 0, 500000, tzinfo=utc)),
                          ("2026-09-28T03:59:00.123456789-04:00",
                           datetime.datetime(2026, 9, 28, 7, 59, 0, 123456, tzinfo=utc))):
            with self.subTest(raw=raw):
                self.assertEqual(operations.instant(raw), want)
        for raw in ("2026-09-28T03:59:00", "2026-09-28", None, "", "soon"):
            with self.subTest(raw=raw):
                self.assertIsNone(operations.instant(raw))

    def test_invisible_characters_are_refused_but_newline_and_tab_are_not(self):
        operations.refuse_invisible("a\nb\tc", "title")
        for bad, code in (("a\u200bb", "U+200B"), ("a\u202eb", "U+202E"), ("a\x07b", "U+0007")):
            with self.subTest(code=code), self.assertRaises(operations.OperationError) as caught:
                operations.refuse_invisible(bad, "title")
            self.assertEqual(str(caught.exception), "title contains an invisible control or formatting "
                             "character (%s); send plain text without it" % code)

    def test_private_use_surrogate_and_blank_rendering_characters_are_refused_too(self):
        for char in ("\ue000", "\U000f0000", "\ud800", "\udfff",
                     "\u034f", "\u115f", "\u1160", "\u3164", "\uffa0", "\u2800"):
            with self.subTest(code="U+%04X" % ord(char)), self.assertRaises(operations.OperationError) as caught:
                operations.refuse_invisible("a%sb" % char, "title")
            self.assertIn("(U+%04X)" % ord(char), str(caught.exception))
        operations.refuse_invisible("caf\u00e9 \u2603 \U0001f600 \u2764\ufe0f \u0915\u094d\u0937 \n\t", "title")   # emoji selectors stay
        # unknown to this Python's Unicode tables (unassigned, or newer than them): refused, named as such
        for char in ("\u0378", "\U0010ffff", "\U0001fae0"):
            with self.subTest(code="U+%04X" % ord(char)), self.assertRaises(operations.OperationError) as caught:
                operations.refuse_invisible("a%sb" % char, "title")
            self.assertIn("do not know (U+%04X)" % ord(char), str(caught.exception))

    def test_canvas_iso_takes_an_instant_and_names_the_field_in_its_refusals(self):
        for good in ("2026-10-30T23:59:00-04:00", "2026-10-30T23:59:00Z", "2026-10-30T23:59:00.5-04:00",
                     "  2026-10-30T23:59:00+05:30  "):
            self.assertEqual(operations.canvas_iso(good, "lock_at"), good.strip())
        for bad in ("2026-10-30", "2026-10-30T23:59", "2026-10-30T23:59:00", "2026-10-30 23:59:00Z",
                    "2026-13-30T23:59:00Z", "2026-10-30T24:00:00Z", "2026-10-30T23:59:00+99:99", 5,
                    "\u0662026-10-30T23:59:00Z"):
            with self.subTest(bad=bad), self.assertRaises(operations.OperationError) as caught:
                operations.canvas_iso(bad, "lock_at")
            self.assertIn("lock_at must be YYYY-MM-DDTHH:MM:SS with Z or an offset like -04:00", str(caught.exception))
        for blank in (None, "", "   "):
            with self.assertRaises(operations.OperationError) as caught:
                operations.canvas_iso(blank, "lock_at")
            self.assertEqual(str(caught.exception), "missing: lock_at")
        for year in ("1066", "2101"):
            with self.assertRaises(operations.OperationError) as caught:
                operations.canvas_iso(year + "-10-30T23:59:00Z", "lock_at")
            self.assertEqual(str(caught.exception), "lock_at year %s is out of range" % year)

    def test_due_has_passed_compares_instants_and_is_false_for_what_it_cannot_read(self):
        now = datetime.datetime(2026, 10, 30, 12, 0, tzinfo=datetime.timezone.utc)
        with mock.patch.object(operations, "utcnow", return_value=now):
            # the same instant written in two zones: 11:59 UTC-4 is 15:59 UTC, still ahead of 12:00 UTC
            self.assertFalse(operations.due_has_passed("2026-10-30T11:59:00-04:00"))
            self.assertTrue(operations.due_has_passed("2026-10-30T07:59:00-04:00"))
            self.assertTrue(operations.due_has_passed("2026-10-30T11:59:59Z"))
            self.assertTrue(operations.due_has_passed("2026-10-30T11:59:59"))        # no zone: Canvas's is UTC
            for unread in (None, "", "   ", "soon", 5, "2026-13-45T00:00:00Z"):
                self.assertFalse(operations.due_has_passed(unread), unread)
            self.assertTrue(operations.due_has_passed("0001-01-01T00:00:00+05:00"))   # no OverflowError
            self.assertFalse(operations.due_has_passed("9999-12-31T23:59:59-05:00"))
            # Python 3.9's fromisoformat reads only 3- or 6-digit fractions: the gate must pad, as canvas_iso does
            for fraction in (".5", ".12", ".1234", ".12345"):
                self.assertTrue(operations.due_has_passed("2020-01-01T00:00:00%sZ" % fraction), fraction)
                self.assertFalse(operations.due_has_passed("2099-01-01T00:00:00%s-04:00" % fraction), fraction)
            for fraction in (".1234567", ".0000001", ".123456789012"):      # longer than 6 digits: truncated, still read
                self.assertTrue(operations.due_has_passed("2020-01-01T00:00:00%sZ" % fraction), fraction)
                self.assertFalse(operations.due_has_passed("2099-01-01T00:00:00%s-04:00" % fraction), fraction)

    def test_instructions_are_escaped_plain_text_in_paragraphs(self):
        paragraphs = operations.instruction_paragraphs("Print at 11x17\r\nUse <b>CMYK</b> &  bleed\n \n\n  Done\t.")
        self.assertEqual(paragraphs, [["Print at 11x17", "Use <b>CMYK</b> & bleed"], ["Done ."]])
        self.assertEqual(operations.instructions_html(paragraphs),
                         "<p>Print at 11x17<br>Use &lt;b&gt;CMYK&lt;/b&gt; &amp; bleed</p><p>Done .</p>")

    def test_instruction_refusals_name_the_text_and_the_task(self):
        for bad in (None, "", "  \n ", 5):
            with self.assertRaises(operations.OperationError) as caught:
                operations.instruction_paragraphs(bad, "message", "post-announcement")
            self.assertEqual(str(caught.exception), "message must be non-empty plain text")
        with self.assertRaises(operations.OperationError) as caught:
            operations.instruction_paragraphs("ok\u200bno")
        self.assertIn("instructions contains an invisible control or formatting character (U+200B)",
                      str(caught.exception))
        with self.assertRaises(operations.OperationError) as caught:
            operations.instruction_paragraphs("x" * 1501, "description", "edit-calendar-event")
        self.assertEqual(str(caught.exception),
                         "description is too long for the approval card: 1501 characters where the limit is 1500, and "
                         "the person must be able to read all of it before approving. Shorten it, or split it "
                         "into a shorter text now and a second edit-calendar-event call later.")
        operations.instruction_paragraphs("x" * 1500)                     # exactly the limit
        with self.assertRaises(operations.OperationError) as caught:      # blank lines and line breaks count as read
            operations.instruction_paragraphs("\n\n".join(["y" * 750] * 2))
        self.assertIn("1502 characters", str(caught.exception))
        operations.instruction_paragraphs("\\`\U0001F600" * 400)         # a backslash or an emoji is one character here


class TestTaskPlan(TaskFixtures, unittest.TestCase):
    REQUESTS = [{"method": "put", "path": "courses/12/assignments/5", "body": {"assignment": {"a": 1}}},
                {"method": "delete", "path": "courses/12/assignments/6", "body": None}]

    def plan(self, args, requests=None, **kwargs):
        with mock.patch.object(operations, "guard_write",
                               return_value={"verification": "passed"} if args.yes else None) as write, \
                mock.patch("sys.stdout", io.StringIO()) as out:
            result = operations.task_plan(args, "demo", requests or self.REQUESTS, **kwargs)
        return result, (json.loads(out.getvalue()) if out.getvalue() else None), write

    def test_a_dry_run_prints_the_plan_and_sends_each_request_to_the_guard_as_a_dry_run(self):
        result, plan, write = self.plan(self.args())
        self.assertIsNone(result)
        self.assertEqual(plan["operation"], "demo")
        self.assertEqual(plan["phase"], "dry-run")
        self.assertEqual(plan["requests"], self.REQUESTS)
        self.assertNotIn("bound", plan)
        self.assertNotIn("context", plan)
        self.assertEqual([c[0] for c in write.call_args_list],
                         [("put", "courses/12/assignments/5", {"assignment": {"a": 1}}, "dry-run"),
                          ("delete", "courses/12/assignments/6", None, "dry-run")])

    def test_the_digest_is_the_operation_and_requests_plus_bound_and_never_context_or_phase(self):
        _, plan, _ = self.plan(self.args(), context={"name": "Essay"}, bound={"due": "x"})
        self.assertEqual(plan["context"], {"name": "Essay"})
        self.assertEqual(plan["bound"], {"due": "x"})
        self.assertEqual(plan["plan_digest"], operations.plan_digest(
            {"operation": "demo", "requests": self.REQUESTS, "bound": {"due": "x"}}))
        plain = self.plan(self.args())[1]["plan_digest"]
        self.assertEqual(plain, operations.plan_digest({"operation": "demo", "requests": self.REQUESTS}))
        self.assertEqual(self.plan(self.args(), context={"name": "Other"})[1]["plan_digest"], plain)
        self.assertNotEqual(self.plan(self.args(), bound={"due": "y"})[1]["plan_digest"], plain)
        self.assertNotEqual(self.plan(self.args(), requests=self.REQUESTS[:1])[1]["plan_digest"], plain)
        self.assertEqual(self.plan(self.args(yes=True, expect=plain))[1]["plan_digest"], plain)   # phase is not in it

    def test_yes_sends_exactly_the_approved_requests_in_order_and_returns_the_evidence(self):
        digest = self.plan(self.args())[1]["plan_digest"]
        result, _, write = self.plan(self.args(yes=True, expect=digest))
        self.assertEqual([c[0][:2] + (c[0][3],) for c in write.call_args_list],
                         [("put", "courses/12/assignments/5", "yes"), ("delete", "courses/12/assignments/6", "yes")])
        self.assertEqual(result["requests_sent"], 2)
        self.assertEqual(result["operation"], "demo")
        self.assertEqual([e["verification"] for e in result["evidence"]], ["passed", "passed"])

    def test_yes_with_another_digest_or_none_sends_nothing(self):
        for expect, message in (("0" * 64, "this is not the plan that was approved"), (None, "--yes is refused without it")):
            with self.subTest(expect=expect), mock.patch.object(operations, "guard_write") as write, \
                    mock.patch("sys.stdout", io.StringIO()), self.assertRaises(operations.OperationError) as caught:
                operations.task_plan(self.args(yes=True, expect=expect), "demo", self.REQUESTS)
            self.assertIn(message, str(caught.exception))
            write.assert_not_called()

    def test_a_refusal_before_the_first_send_is_exit_2_and_after_it_is_uncertain_with_a_count(self):
        digest = self.plan(self.args())[1]["plan_digest"]
        args = self.args(yes=True, expect=digest)
        with mock.patch.object(operations, "guard_write", side_effect=operations.OperationError("HTTP 400")), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(operations.OperationError) as first:
                operations.task_plan(args, "demo", self.REQUESTS)
        self.assertNotIsInstance(first.exception, operations.GuardUncertain)
        for second_failure in (operations.OperationError("HTTP 400"), operations.GuardUncertain("not proved")):
            with mock.patch.object(operations, "guard_write",
                                   side_effect=[{"verification": "passed"}, second_failure]) as write, \
                    mock.patch("sys.stdout", io.StringIO()), self.assertRaises(operations.GuardUncertain) as caught:
                operations.task_plan(args, "demo", self.REQUESTS)
            self.assertEqual(write.call_count, 2)
            self.assertIn("2 of 2 requests were sent" if isinstance(second_failure, operations.GuardUncertain)
                          else "1 of 2 requests were sent", str(caught.exception))
        with mock.patch.object(operations, "guard_write", side_effect=operations.GuardUncertain("not proved")), \
                mock.patch("sys.stdout", io.StringIO()), self.assertRaises(operations.GuardUncertain) as caught:
            operations.task_plan(args, "demo", self.REQUESTS)
        self.assertIn("1 of 2 requests were sent", str(caught.exception))

    def test_a_delete_goes_to_the_guard_with_a_null_body(self):
        with mock.patch.object(operations.subprocess, "run", return_value=mock.Mock(
                returncode=0, stdout='{"verification": "not-run"}\n', stderr="")) as run, \
                mock.patch("sys.stdout", io.StringIO()):
            operations.task_plan(self.args(), "demo", self.REQUESTS[1:])
        self.assertEqual(run.call_args[0][0][:5], [operations.GUARD, "delete", "courses/12/assignments/6", "-d", "null"])


class TestSubmissionAndAssignmentTasks(TaskFixtures, unittest.TestCase):
    PUBLISHED_AT = "courses/12/assignments/5"
    SMUGGLED = ("5/sections/2/foo", "5?x=1", "../../7", "-5", "0", "\u00b2", "+5", "00")

    def only_request(self, plan):
        self.assertEqual(len(plan["requests"]), 1)
        return plan["requests"][0]

    def test_a_set_published_id_that_would_change_the_path_is_refused(self):
        for bad in self.SMUGGLED:
            self.refused("set-published", {"assignment_id": bad, "published": False},
                         "assignment_id must be a positive Canvas numeric ID")

    def test_definitions_are_exact(self):
        self.refused("set-published", {"assignment_id": "5", "published": True, "name": "x"}, "unsupported field(s): name")

    def test_a_missing_or_blank_id_is_named(self):
        for given in ({}, {"assignment_id": ""}, {"assignment_id": None}, {"assignment_id": "  "}):
            with self.subTest(given=given):
                self.refused("set-published", dict(given, published=False), "missing: assignment_id")

    def test_yes_with_a_malformed_or_foreign_expect_plan_sends_nothing(self):
        definition = {"assignment_id": "5", "published": False}
        foreign = self.approved("set-published", {"assignment_id": "6", "published": False})
        for expect in ("not-a-digest", "0" * 64, foreign, "", None):
            with self.subTest(expect=expect), mock.patch.object(operations, "guard_write") as write:
                with self.assertRaises(operations.OperationError):
                    self.go("set-published", definition, yes=True, expect=expect)
            write.assert_not_called()

    def test_a_dry_run_shows_the_guard_a_dry_run(self):
        _, plan, writes, _ = self.go("set-published", {"assignment_id": "5", "published": False})
        self.assertEqual([c[0][3] for c in writes.call_args_list], ["dry-run"])
        self.assertEqual(plan["phase"], "dry-run")

    def test_yes_with_the_digest_sends_exactly_the_request_and_another_digest_sends_nothing(self):
        definition = {"assignment_id": "5", "published": False}
        digest = self.approved("set-published", definition)
        result, _, writes, _ = self.go("set-published", definition, yes=True, expect=digest)
        self.assertEqual(writes.call_args_list[0][0], ("put", "courses/12/assignments/5",
                                                       {"assignment": {"published": False}}, "yes"))
        self.assertEqual((result["operation"], result["requests_sent"]), ("set-published", 1))
        with self.assertRaises(operations.OperationError) as caught:
            self.go("set-published", dict(definition, assignment_id="6"), yes=True, expect=digest)
        self.assertIn("this is not the plan that was approved", str(caught.exception))

    def assignment(self, **fields):
        return lambda path: {"object": dict({"id": 5, "name": "Essay", "due_at": "2099-01-01T00:00:00Z",
                                             "published": False, "submission_types": ["online_text_entry"]}, **fields)}

    def test_publishing_reads_the_assignment_and_puts_only_the_published_field(self):
        _, plan, _, reads = self.go("set-published", {"assignment_id": "5", "published": True},
                                     get=self.assignment())
        self.assertEqual(self.only_request(plan), {"method": "put", "path": self.PUBLISHED_AT,
                                                   "body": {"assignment": {"published": True}}})
        self.assertEqual(reads.call_args_list[0][0], (self.PUBLISHED_AT,))
        self.assertEqual(plan["context"]["name"], "Essay")
        self.assertEqual(plan["context"]["due_at"], "2099-01-01T00:00:00Z")
        self.assertIs(plan["context"]["published"], False)
        self.assertIn("submissions", plan["context"]["note"])

    def test_unpublishing_reads_nothing_and_says_canvas_may_refuse(self):
        _, plan, _, reads = self.go("set-published", {"assignment_id": "5", "published": False})
        self.assertEqual(self.only_request(plan)["body"], {"assignment": {"published": False}})
        reads.assert_not_called()
        self.assertIn("refuses to unpublish an assignment with submissions", plan["context"]["note"])

    def test_published_must_be_a_real_boolean(self):
        for bad in ("true", "false", 1, 0, None, [], {}):
            with self.subTest(bad=bad):
                self.refused("set-published", {"assignment_id": "5", "published": bad}, "published must be true or false")

    def test_set_published_checks_the_ids_before_the_boolean_and_before_any_read(self):
        with mock.patch.object(operations, "guard_get") as get:
            with self.assertRaises(operations.OperationError) as caught:
                self.go("set-published", {"assignment_id": "5/x", "published": "yes"})
        self.assertIn("assignment_id must be a positive Canvas numeric ID", str(caught.exception))
        get.assert_not_called()
        for bad in self.SMUGGLED:
            self.refused("set-published", {"assignment_id": bad, "published": False},
                         "assignment_id must be a positive Canvas numeric ID")

    def test_publishing_something_already_past_due_is_refused_before_any_write(self):
        with mock.patch.object(operations, "utcnow", return_value=datetime.datetime(2026, 10, 30, 12, tzinfo=datetime.timezone.utc)):
            error = self.refused("set-published", {"assignment_id": "5", "published": True},
                                 "won't publish: the due date (", get=self.assignment(due_at="2020-01-15T12:00:00Z"))
        self.assertIn("Jan 2020", str(error))
        self.assertIn(") has already passed - change the date first", str(error))
        with mock.patch.object(operations, "guard_write") as write:
            with self.assertRaises(operations.OperationError):
                self.go("set-published", {"assignment_id": "5", "published": True}, get=self.assignment(due_at="2020-01-15T12:00:00Z"))
        write.assert_not_called()

    def test_a_quiz_is_not_published_as_an_assignment_but_unpublishing_is_untouched(self):
        """Canvas syncs a classic quiz from its assignment, and a New Quiz is its assignment; the guard's
        empty-quiz check only runs on the quizzes/ path."""
        for fields, message in (({"submission_types": ["online_quiz"], "quiz_id": 9},
                                 "this assignment is a quiz; publish the quiz itself, where the guard checks it has questions"),
                                ({"submission_types": ["online_text_entry", "online_quiz"]}, "publish the quiz itself"),
                                ({"submission_types": ["external_tool"], "is_quiz_lti_assignment": True},
                                 "this assignment is a New Quiz; publish it in Canvas")):
            with self.subTest(fields=fields), mock.patch.object(operations, "guard_write") as write:
                self.refused("set-published", {"assignment_id": "5", "published": True}, message,
                             get=self.assignment(**fields))
                write.assert_not_called()
        self.go("set-published", {"assignment_id": "5", "published": True},        # an ordinary assignment, and a tool that is not a quiz
                get=self.assignment(submission_types=["external_tool"], is_quiz_lti_assignment=False))
        _, plan, _, reads = self.go("set-published", {"assignment_id": "5", "published": False})
        reads.assert_not_called()                                                  # unpublishing reads nothing

    def test_a_past_due_date_with_a_seven_digit_fraction_refuses_a_publish(self):
        with mock.patch.object(operations, "utcnow", return_value=datetime.datetime(2026, 10, 30, 12, tzinfo=datetime.timezone.utc)):
            self.refused("set-published", {"assignment_id": "5", "published": True}, "won't publish: the due date (",
                         get=self.assignment(due_at="2020-01-15T12:00:00.1234567Z"))

    def test_publishing_refuses_when_the_submission_types_cannot_be_read(self):
        """Fails closed, like the published-state check: not proved not to be a quiz."""
        for bad in (None, "online_quiz", 5, {"a": 1}, [5], [None], ["online_text_entry", 5]):
            with self.subTest(bad=bad), mock.patch.object(operations, "guard_write") as write:
                self.refused("set-published", {"assignment_id": "5", "published": True},
                             "the assignment's submission types could not be read, so it is not proved not to be a quiz",
                             get=self.assignment(submission_types=bad))
                write.assert_not_called()
        def missing(path):
            answer = self.assignment()(path)
            del answer["object"]["submission_types"]
            return answer
        self.refused("set-published", {"assignment_id": "5", "published": True}, "not proved not to be a quiz", get=missing)

    def test_the_past_due_gate_compares_instants_not_strings(self):
        # Canvas answers in UTC: the string "2026-10-31T01:00:00Z" sorts after "2026-10-30T23:59:00-04:00",
        # but it is 21:00 UTC-4 on the 30th, ahead of an 22:00 UTC "now", so the gate must see the instant
        now = datetime.datetime(2026, 10, 31, 0, 0, tzinfo=datetime.timezone.utc)
        with mock.patch.object(operations, "utcnow", return_value=now):
            self.go("set-published", {"assignment_id": "5", "published": True},
                     get=self.assignment(due_at="2026-10-31T00:30:00Z"))
            self.refused("set-published", {"assignment_id": "5", "published": True}, "already passed",
                         get=self.assignment(due_at="2026-10-30T23:30:00Z"))

    def test_no_due_date_and_an_unreadable_one_do_not_refuse_a_publish(self):
        for due in (None, "", "   ", "soon", "2026-13-45T00:00:00Z"):
            with self.subTest(due=due):
                self.go("set-published", {"assignment_id": "5", "published": True}, get=self.assignment(due_at=due))

    def test_an_answer_with_no_object_is_unreadable_not_a_non_assignment(self):
        for answer in ({}, {"items": []}):
            with self.subTest(answer=answer):
                self.refused("set-published", {"assignment_id": "5", "published": True},
                             "could not read the assignment, so its due date is not proved current - try again",
                             get=lambda path, answer=answer: answer)

    def test_a_present_object_that_is_not_an_assignment_is_named_as_such(self):
        for body in (None, {}, []):
            error = self.refused("set-published", {"assignment_id": "5", "published": True},
                                 "was not an assignment", get=lambda path, body=body: {"object": body})
            self.assertNotIn("try again", str(error))

    def test_an_unreadable_assignment_or_one_that_is_not_an_assignment_is_not_proved_current(self):
        def unreadable(path):
            raise operations.OperationError("API Only guard failed: HTTP 500")
        self.refused("set-published", {"assignment_id": "5", "published": True},
                     "could not read the assignment, so its due date is not proved current - try again", get=unreadable)
        for body in ({}, {"published": None, "due_at": None}, {"published": "true"}, {"published": 1}, None, []):
            with self.subTest(body=body):
                self.refused("set-published", {"assignment_id": "5", "published": True},
                             "the response for this assignment was not an assignment (no published state), "
                             "so its due date is not proved current", get=lambda path, body=body: {"object": body})

    def test_an_out_of_range_due_date_still_refuses_or_passes_cleanly(self):
        self.refused("set-published", {"assignment_id": "5", "published": True}, "already passed",
                     get=self.assignment(due_at="0001-01-01T00:00:00+05:00"))
        self.go("set-published", {"assignment_id": "5", "published": True}, get=self.assignment(due_at="9999-12-31T23:59:59-05:00"))

    def test_an_already_published_assignment_is_not_refused(self):
        _, plan, _, _ = self.go("set-published", {"assignment_id": "5", "published": True},
                                 get=self.assignment(published=True))
        self.assertIs(plan["context"]["published"], True)

    def test_yes_reruns_the_publish_gate_so_a_deadline_that_passed_since_the_dry_run_refuses(self):
        definition = {"assignment_id": "5", "published": True}
        before = datetime.datetime(2026, 10, 30, tzinfo=datetime.timezone.utc)
        with mock.patch.object(operations, "utcnow", return_value=before):
            digest = self.approved("set-published", definition, get=self.assignment(due_at="2026-10-30T23:59:00Z"))
        now = datetime.datetime(2026, 10, 31, tzinfo=datetime.timezone.utc)
        with mock.patch.object(operations, "utcnow", return_value=now), mock.patch.object(operations, "guard_write") as write:
            with self.assertRaises(operations.OperationError) as caught:
                self.go("set-published", definition, yes=True, expect=digest, get=self.assignment(due_at="2026-10-30T23:59:00Z"))
        self.assertIn("already passed", str(caught.exception))
        write.assert_not_called()


class TestContentTasks(TaskFixtures, unittest.TestCase):
    ASSIGNMENTS = "courses/12/assignments"
    DUE = "2026-10-30T23:59:00-04:00"

    def only_request(self, plan):
        self.assertEqual(len(plan["requests"]), 1)
        return plan["requests"][0]

    def site(self, listing=(), group=None, assignment=None):
        """What Canvas answers: the course's assignment list, one assignment group, one assignment."""
        def get(path):
            if path == "courses/12/assignments?per_page=100":
                return {"items": list(listing), "next": None}
            if path.startswith("courses/12/assignment_groups/"):
                return {"object": group}
            if path.startswith("courses/12/assignments/"):
                return {"object": assignment}
            raise AssertionError("unexpected read of " + path)
        return get

    # ---- post-announcement

    def test_the_announcement_is_posted_now_as_an_announcement_and_reads_nothing(self):
        _, plan, writes, reads = self.go("post-announcement", {"title": "Exam moved", "message": "Room 3 now."})
        self.assertEqual(self.only_request(plan), {"method": "post", "path": "courses/12/discussion_topics", "body": {
            "title": "Exam moved", "message": "<p>Room 3 now.</p>", "is_announcement": True}})
        self.assertEqual(writes.call_args[0][3], "dry-run")
        reads.assert_not_called()
        self.assertIn("everyone in the course", plan["context"]["effect"])

    def test_the_announcement_message_is_plain_text_so_what_is_approved_is_what_students_get(self):
        _, plan, _, _ = self.go("post-announcement", {"title": "  Exam \n moved ", "message":
                                                      "Read <b>this</b> & <script>x</script>\nthen that\n\nSecond"})
        body = self.only_request(plan)["body"]
        self.assertEqual(body["message"], "<p>Read &lt;b&gt;this&lt;/b&gt; &amp; &lt;script&gt;x&lt;/script&gt;"
                                          "<br>then that</p><p>Second</p>")
        self.assertEqual(body["title"], "Exam moved")

    def test_the_announcement_needs_a_title_and_a_message(self):
        for definition in ({}, {"title": "T"}, {"message": "M"}, {"title": "", "message": "M"},
                           {"title": "T", "message": "   "}, {"title": None, "message": None},
                           {"title": 5, "message": "M"}, {"title": "T", "message": ["x"]}):
            with self.subTest(definition=definition):
                self.refused("post-announcement", definition, "missing: title, message")

    def test_the_announcement_refuses_invisible_characters_and_a_title_over_255(self):
        self.refused("post-announcement", {"title": "Hi\u202e", "message": "M"}, "title contains an invisible control")
        self.refused("post-announcement", {"title": "T", "message": "a\u200bb"}, "message contains an invisible control")
        self.go("post-announcement", {"title": "t" * 255, "message": "M"})
        self.refused("post-announcement", {"title": "t" * 256, "message": "M"}, "title is longer than 255 characters")

    def test_an_announcement_too_long_to_read_in_full_is_refused_and_names_its_task(self):
        error = self.refused("post-announcement", {"title": "T", "message": "x" * 1600},
                             "message is too long for the approval card")
        self.assertIn("a second post-announcement call later", str(error))
        self.go("post-announcement", {"title": "T", "message": "x" * 1499})

    def test_the_announcement_definition_is_exact(self):
        self.refused("post-announcement", {"title": "T", "message": "M", "delayed_post_at": "2027-01-01T00:00:00Z"},
                     "unsupported field(s): delayed_post_at")

    def test_the_announcement_yes_run_sends_exactly_what_was_approved(self):
        definition = {"title": "T", "message": "M"}
        digest = self.approved("post-announcement", definition)
        result, _, writes, _ = self.go("post-announcement", definition, yes=True, expect=digest)
        self.assertEqual(writes.call_args[0], ("post", "courses/12/discussion_topics", {
            "title": "T", "message": "<p>M</p>", "is_announcement": True}, "yes"))
        self.assertEqual(result["requests_sent"], 1)
        with mock.patch.object(operations, "guard_write") as write:
            with self.assertRaises(operations.OperationError):
                self.go("post-announcement", {"title": "T", "message": "M2"}, yes=True, expect=digest)
        write.assert_not_called()

    # ---- create-assignment

    def definition(self, **fields):
        return dict({"name": "Poster Critique", "points": 20, "due_at": self.DUE}, **fields)

    def create(self, definition=None, **kwargs):
        kwargs.setdefault("get", self.site())
        return self.go("create-assignment", definition or self.definition(), **kwargs)

    def test_the_body_uses_canvas_field_names_and_is_always_unpublished(self):
        _, plan, _, _ = self.create(self.definition(
            instructions="Upload your poster as a PDF.\n\n1. Print at 11x17\nUse <b>CMYK</b> & bleed",
            submission_types=["online_upload"], allowed_extensions=["pdf"], assignment_group_id="3"),
            get=self.site(group={"id": 3, "name": "Projects"}))
        self.assertEqual(self.only_request(plan), {"method": "post", "path": self.ASSIGNMENTS, "body": {"assignment": {
            "name": "Poster Critique", "points_possible": 20, "due_at": self.DUE, "submission_types": ["online_upload"],
            "allowed_extensions": ["pdf"], "assignment_group_id": 3, "published": False,
            "description": "<p>Upload your poster as a PDF.</p><p>1. Print at 11x17<br>Use &lt;b&gt;CMYK&lt;/b&gt; &amp; bleed</p>"}}})
        self.assertEqual(plan["context"]["group"], "Projects")

    def test_there_is_no_published_key(self):
        self.refused("create-assignment", self.definition(published=True), "unsupported field(s): published",
                     get=self.site())

    def test_defaults_are_a_file_upload_with_no_extensions_group_or_instructions(self):
        _, plan, _, _ = self.create()
        self.assertEqual(self.only_request(plan)["body"], {"assignment": {
            "name": "Poster Critique", "points_possible": 20, "due_at": self.DUE,
            "submission_types": ["online_upload"], "published": False}})
        self.assertEqual(plan["context"]["group"], "the course's default group")
        for blank in (None, "", "   "):
            _, plan, _, _ = self.create(self.definition(instructions=blank))
            self.assertNotIn("description", self.only_request(plan)["body"]["assignment"])

    def test_a_dry_run_sends_nothing_and_a_yes_sends_exactly_the_request(self):
        _, plan, writes, _ = self.create()
        self.assertEqual([c[0][3] for c in writes.call_args_list], ["dry-run"])
        result, _, writes, _ = self.create(yes=True, expect=plan["plan_digest"])
        self.assertEqual(writes.call_args[0], ("post", self.ASSIGNMENTS, plan["requests"][0]["body"], "yes"))
        self.assertEqual(result["requests_sent"], 1)
        with mock.patch.object(operations, "guard_write") as write:
            with self.assertRaises(operations.OperationError):
                self.create(self.definition(points=21), yes=True, expect=plan["plan_digest"])
        write.assert_not_called()

    def test_a_past_due_date_is_flagged_in_the_context_not_refused(self):
        with mock.patch.object(operations, "utcnow",
                               return_value=datetime.datetime(2026, 11, 1, tzinfo=datetime.timezone.utc)):
            _, plan, _, _ = self.create()
            self.assertIs(plan["context"]["due_date_passed"], True)
        with mock.patch.object(operations, "utcnow",
                               return_value=datetime.datetime(2026, 10, 1, tzinfo=datetime.timezone.utc)):
            _, plan, _, _ = self.create()
            self.assertIs(plan["context"]["due_date_passed"], False)

    def test_the_name_is_required_one_line_and_at_most_255(self):
        for definition in ({"points": 1, "due_at": self.DUE}, self.definition(name=""), self.definition(name="  "),
                           self.definition(name=None), self.definition(name=5)):
            self.refused("create-assignment", definition, "missing: name", get=self.site())
        self.refused("create-assignment", self.definition(name="a" * 256), "name is longer than 255 characters",
                     get=self.site())
        _, plan, _, _ = self.create(self.definition(name=" " + "a" * 250 + "  b "))
        self.assertEqual(self.only_request(plan)["body"]["assignment"]["name"], "a" * 250 + " b")
        self.create(self.definition(name="a" * 255))
        self.refused("create-assignment", self.definition(name="Poster\u200bCritique"),
                     "name contains an invisible control or formatting character (U+200B)", get=self.site())

    def test_points_are_a_plain_number_of_at_most_two_decimals(self):
        for good, sent in ((20, 20), (20.0, 20), (12.5, 12.5), ("12.5", 12.5), (" 7 ", 7), (0, 0), (999999999, 999999999),
                           ("0.25", 0.25)):
            with self.subTest(good=good):
                _, plan, _, _ = self.create(self.definition(points=good))
                self.assertEqual(self.only_request(plan)["body"]["assignment"]["points_possible"], sent)
                self.assertIs(type(self.only_request(plan)["body"]["assignment"]["points_possible"]), type(sent))
        for bad, message in ((None, "points must be a number"), (True, "points must be a number"),
                             (float("nan"), "points must be a finite number"), (float("inf"), "points must be a finite number"),
                             (1.234, "points may have at most two decimals"),
                             ("1e3", "points must be a plain number like 20 or 12.5"), ("1_000", "points must be a plain number"),
                             ("\u0661\u0660", "points must be a plain number"), ("-5", "points must be a plain number"),
                             ("1,5", "points must be a plain number"), ("", "points must be a plain number"),
                             ([], "points must be a plain number"), ("1.234", "points must be a plain number"),
                             (-1, "points must be between 0 and 999999999, got -1"),
                             (1000000000, "points must be between 0 and 999999999, got 1000000000"),
                             (10 ** 400, "points must be")):
            with self.subTest(bad=bad):
                self.refused("create-assignment", self.definition(points=bad), message, get=self.site())
        definition = self.definition()
        del definition["points"]
        self.refused("create-assignment", definition, "points must be a number", get=self.site())

    def test_due_at_is_required_and_names_an_instant(self):
        definition = self.definition()
        del definition["due_at"]
        self.refused("create-assignment", definition, "missing: due_at", get=self.site())
        for blank in (None, "", "  "):
            self.refused("create-assignment", self.definition(due_at=blank), "missing: due_at", get=self.site())
        for bad in ("2026-10-30", "2026-10-30T23:59:00", "2026-10-30T23:59", "tomorrow", 5, "2026-10-30T24:00:00Z",
                    "2026-02-30T10:00:00Z"):
            with self.subTest(bad=bad):
                self.refused("create-assignment", self.definition(due_at=bad), "due_at must be YYYY-MM-DDTHH:MM:SS",
                             get=self.site())
        self.refused("create-assignment", self.definition(due_at="1066-10-30T23:59:00Z"), "due_at year 1066 is out of range",
                     get=self.site())
        for good in ("2026-10-30T23:59:00Z", "2026-10-30T23:59:00.5-04:00", " 2026-10-30T23:59:00+05:30 "):
            _, plan, _, _ = self.create(self.definition(due_at=good))
            self.assertEqual(self.only_request(plan)["body"]["assignment"]["due_at"], good.strip())

    def test_submission_types_are_a_checked_allowlist(self):
        for bad in ([], "online_upload", [5], [None], ["online_upload", 3]):
            with self.subTest(bad=bad):
                self.refused("create-assignment", self.definition(submission_types=bad),
                             "submission_types must be a non-empty list", get=self.site())
        self.refused("create-assignment", self.definition(submission_types=["online_upload", "carrier_pigeon"]),
                     "submission_types may only be online_upload, online_text_entry, online_url, media_recording, "
                     "on_paper, none; got 'carrier_pigeon'", get=self.site())
        self.refused("create-assignment", self.definition(submission_types=["online_url", " online_url "]),
                     "submission_types lists a type twice", get=self.site())
        for combined in (["on_paper", "online_url"], ["online_text_entry", "none"]):
            self.refused("create-assignment", self.definition(submission_types=combined),
                         "on_paper and none cannot be combined with other submission types", get=self.site())
        for alone in (["on_paper"], ["none"], ["online_text_entry", "online_url"]):
            _, plan, _, _ = self.create(self.definition(submission_types=alone))
            self.assertEqual(self.only_request(plan)["body"]["assignment"]["submission_types"], alone)
        _, plan, _, _ = self.create(self.definition(submission_types=[" online_text_entry "]))
        self.assertEqual(self.only_request(plan)["body"]["assignment"]["submission_types"], ["online_text_entry"])

    def test_allowed_extensions_are_checked_and_cleaned_in_order(self):
        for bad in ([], "pdf", {}):
            self.refused("create-assignment", self.definition(allowed_extensions=bad),
                         'allowed_extensions must be a non-empty list, e.g. ["pdf"]', get=self.site())
        self.refused("create-assignment", self.definition(allowed_extensions=["a%d" % n for n in range(11)]),
                     "at most 10 allowed extensions", get=self.site())
        self.refused("create-assignment", self.definition(allowed_extensions=["pdf"], submission_types=["online_url"]),
                     "allowed_extensions only applies to online_upload submissions", get=self.site())
        self.refused("create-assignment", self.definition(allowed_extensions=["pdf", 5]),
                     'each allowed extension must be text, e.g. "pdf"; got 5', get=self.site())
        for bad in ("p/df", "..pdf", "", "a" * 11, "p df", "p\u00e9"):
            with self.subTest(bad=bad):
                self.refused("create-assignment", self.definition(allowed_extensions=[bad]),
                             "each allowed extension must be letters or digits only, e.g. pdf", get=self.site())
        _, plan, _, _ = self.create(self.definition(allowed_extensions=[" .PDF", "docx", "pdf", "Docx"]))
        self.assertEqual(self.only_request(plan)["body"]["assignment"]["allowed_extensions"], ["pdf", "docx"])

    def test_instructions_are_plain_text_and_refuse_invisible_characters_and_excess(self):
        self.refused("create-assignment", self.definition(instructions="a\u202eb"),
                     "instructions contains an invisible control or formatting character (U+202E)", get=self.site())
        self.refused("create-assignment", self.definition(instructions="x" * 1600),
                     "instructions is too long for the approval card", get=self.site())
        self.refused("create-assignment", self.definition(instructions=5), "instructions must be non-empty plain text",
                     get=self.site())

    def test_ids_are_ids_and_nothing_else_and_are_canonical(self):
        for bad in ("5/x", "5?x=1", "../../7", "-5", "0", "\u00b2", "+5", "00", "x"):
            with self.subTest(bad=bad):
                self.refused("create-assignment", self.definition(assignment_group_id=bad),
                             "assignment_group_id must be a positive Canvas numeric ID", get=self.site())
        reads = []
        _, plan, _, reads = self.create(self.definition(assignment_group_id="0003"),
                                        get=self.site(group={"id": 3, "name": "Projects"}))
        self.assertEqual(self.only_request(plan)["body"]["assignment"]["assignment_group_id"], 3)
        self.assertIn("courses/12/assignment_groups/3", [c[0][0] for c in reads.call_args_list])

    def test_a_group_that_is_not_in_this_course_is_refused(self):
        for answer in (None, {}, {"name": "x"}, {"id": None, "name": "x"}, []):
            with self.subTest(answer=answer):
                self.refused("create-assignment", self.definition(assignment_group_id="3"),
                             "assignment group 3 could not be read in course 12, so the assignment would not land "
                             "where asked. Nothing was written.", get=self.site(group=answer))

        def unreadable(path):
            if "assignment_groups" in path:
                raise operations.OperationError("API Only guard failed: HTTP 404")
            return {"items": [], "next": None}
        self.refused("create-assignment", self.definition(assignment_group_id="3"),
                     "assignment group 3 could not be read in course 12", get=unreadable)
        _, plan, _, _ = self.create(self.definition(assignment_group_id="3"), get=self.site(group={"id": 3}))
        self.assertEqual(plan["context"]["group"], "group 3")

    def test_a_name_already_in_the_course_is_refused_even_when_it_only_looks_the_same(self):
        for existing in ("Poster Critique", "POSTER  CRITIQUE", "Poster\u200b Critique", "\uff30oster Critique", "poster\tcritique", "Poster\x01Critique"):
            with self.subTest(existing=existing):
                self.refused("create-assignment", self.definition(),
                             "ALREADY IN PLACE: this course already has an assignment named 'Poster Critique' (id 9). "
                             "Nothing was written. If you created it earlier, it is done: do not call this tool "
                             "again for it. To make a separate assignment, give it a different name.",
                             get=self.site(listing=[{"id": 8, "name": "Other"}, {"id": 9, "name": existing}]))
        self.create(self.definition(), get=self.site(listing=[{"id": 8, "name": "Poster Critique 2"}, {"id": 9, "name": None}, 7]))

    def test_a_name_that_only_case_folding_equates_is_a_duplicate(self):
        """"ß" lowers to itself and casefolds to "ss": .lower() would let "Straße" and "STRASSE" through."""
        self.assertEqual(operations.name_key("Stra\u00dfe"), operations.name_key("STRASSE"))
        self.refused("create-assignment", self.definition(name="Stra\u00dfe Poster"), "ALREADY IN PLACE",
                     get=self.site(listing=[{"id": 9, "name": "STRASSE POSTER"}]))

    def test_the_duplicate_check_reads_every_page_and_runs_on_the_yes_pass_too(self):
        pages = {"courses/12/assignments?per_page=100": {"items": [{"id": 1, "name": "A"}], "next": "page2"},
                 "page2": {"items": [{"id": 2, "name": "Poster Critique"}], "next": None}}
        self.refused("create-assignment", self.definition(), "ALREADY IN PLACE", get=lambda path: pages[path])
        _, plan, _, _ = self.create()
        with mock.patch.object(operations, "guard_write") as write:
            with self.assertRaises(operations.OperationError) as caught:
                self.create(yes=True, expect=plan["plan_digest"],
                            get=self.site(listing=[{"id": 2, "name": "Poster Critique"}]))
        self.assertIn("ALREADY IN PLACE", str(caught.exception))
        write.assert_not_called()

    def test_an_assignment_list_that_cannot_be_read_refuses_rather_than_risk_a_second_assignment(self):
        def down(path):
            raise operations.OperationError("API Only guard failed: HTTP 500")
        self.refused("create-assignment", self.definition(),
                     "could not list this course's assignments, so a duplicate is not ruled out "
                     "(API Only guard failed: HTTP 500). Nothing was written - try again.", get=down)
        for answer in ({"object": {}}, {"items": "none", "next": None}, {}):
            with self.subTest(answer=answer):
                self.refused("create-assignment", self.definition(),
                             "could not list this course's assignments, so a duplicate is not ruled out",
                             get=lambda path, answer=answer: answer)

    def test_validation_happens_before_any_read(self):
        with mock.patch.object(operations, "guard_get") as get:
            with self.assertRaises(operations.OperationError):
                self.go("create-assignment", self.definition(points="lots", assignment_group_id="3"))
        get.assert_not_called()

    # ---- edit-assignment-instructions

    PATH = "courses/12/assignments/5"

    def current(self, **fields):
        return self.site(assignment=dict({"id": 5, "name": "Essay", "description": "<p>Old text</p>", "published": False}, **fields))

    def edit(self, text="Write 750 words.\n\nCite three sources.", **kwargs):
        kwargs.setdefault("get", self.current())
        return self.go("edit-assignment-instructions", {"assignment_id": "0005", "instructions": text}, **kwargs)

    def test_it_puts_the_description_and_nothing_else(self):
        _, plan, writes, reads = self.edit()
        self.assertEqual(self.only_request(plan), {"method": "put", "path": self.PATH, "body": {"assignment": {
            "description": "<p>Write 750 words.</p><p>Cite three sources.</p>"}}})
        self.assertEqual(reads.call_args_list[0][0], (self.PATH,))
        self.assertEqual(writes.call_args[0][3], "dry-run")

    def test_the_plan_binds_the_current_text_and_the_published_state_and_shows_them(self):
        _, plan, _, _ = self.edit(get=self.current(published=True))
        self.assertEqual(plan["bound"], {"current": {"description": "<p>Old text</p>", "published": True}})
        self.assertEqual(plan["context"], {"name": "Essay", "published": True, "description": "<p>Old text</p>"})
        _, plan, _, _ = self.edit(get=self.current(description=None))
        self.assertEqual(plan["bound"]["current"]["description"], "")

    def test_instructions_rewritten_or_publishing_after_the_dry_run_refuse_the_yes(self):
        digest = self.edit()[1]["plan_digest"]
        for moved in ({"description": "<p>Someone else's text</p>"}, {"published": True}):
            with self.subTest(moved=moved), mock.patch.object(operations, "guard_write") as write:
                with self.assertRaises(operations.OperationError) as caught:
                    self.edit(yes=True, expect=digest, get=self.current(**moved))
                self.assertIn("this is not the plan that was approved", str(caught.exception))
            write.assert_not_called()
        result, _, writes, _ = self.edit(yes=True, expect=digest)
        self.assertEqual(writes.call_args[0], ("put", self.PATH, {"assignment": {
            "description": "<p>Write 750 words.</p><p>Cite three sources.</p>"}}, "yes"))
        self.assertEqual(result["requests_sent"], 1)

    def test_instructions_already_in_place_are_refused_by_the_guards_own_rule_for_same(self):
        same = "<P>Write 750 words.</P><p>cite three sources.</p>"
        error = self.refused("edit-assignment-instructions", {"assignment_id": "5", "instructions":
                             "Write 750 words.\n\nCite three sources."}, "ALREADY IN PLACE: assignment 'Essay' already "
                             "has exactly these instructions. Nothing was written. "
                             "If you made this change earlier, it is done: do not call this tool again for it.",
                             get=self.current(description="  " + same + " "))
        digest = self.edit()[1]["plan_digest"]
        error = self.refused("edit-assignment-instructions", {"assignment_id": "5", "instructions":
                             "Write 750 words.\n\nCite three sources."}, "Nothing was written (they were already in "
                             "place when the approval was run). If you made this change earlier",
                             get=self.current(description=same), yes=True, expect=digest)

    def test_an_unreadable_assignment_is_refused(self):
        def down(path):
            raise operations.OperationError("API Only guard failed: HTTP 404")
        for get in (down, self.site(assignment=None), self.site(assignment={"id": 5}), self.site(assignment=[]),
                    lambda path: {}):
            self.refused("edit-assignment-instructions", {"assignment_id": "5", "instructions": "x"},
                         "could not read assignment 5 in course 12, so its current instructions cannot be shown. "
                         "Nothing was written.", get=get)

    def test_ids_and_instructions_are_validated_before_any_request(self):
        with mock.patch.object(operations, "guard_get") as get:
            for bad in ("5/x", "0", "\u00b2", "-5", "+5"):
                with self.assertRaises(operations.OperationError) as caught:
                    self.go("edit-assignment-instructions", {"assignment_id": bad, "instructions": "x"})
                self.assertIn("assignment_id must be a positive Canvas numeric ID", str(caught.exception))
            for bad in ("", "   ", None, 7, "a\u200bb"):
                with self.assertRaises(operations.OperationError):
                    self.go("edit-assignment-instructions", {"assignment_id": "5", "instructions": bad})
            with self.assertRaises(operations.OperationError) as caught:
                self.go("edit-assignment-instructions", {"assignment_id": "5", "instructions": "x" * 1600})
            self.assertIn("instructions is too long for the approval card", str(caught.exception))
            with self.assertRaises(operations.OperationError) as caught:
                self.go("edit-assignment-instructions", {"instructions": "x"})
            self.assertEqual(str(caught.exception), "missing: assignment_id")
        get.assert_not_called()

    def test_the_definition_is_exact(self):
        self.refused("edit-assignment-instructions", {"assignment_id": "5", "instructions": "x", "published": True},
                     "unsupported field(s): published", get=self.current())

    def test_yes_with_a_malformed_or_foreign_expect_plan_sends_nothing_on_each_content_task(self):
        definitions = (("post-announcement", {"title": "T", "message": "M"}, None),
                       ("create-assignment", self.definition(), self.site()),
                       ("edit-assignment-instructions", {"assignment_id": "5", "instructions": "New"}, self.current()))
        for operation, definition, get in definitions:
            foreign = self.approved("set-published", {"assignment_id": "5", "published": False})
            for expect in ("not-a-digest", "0" * 64, foreign, "", None):
                with self.subTest(operation=operation, expect=expect), mock.patch.object(operations, "guard_write") as write:
                    with self.assertRaises(operations.OperationError):
                        self.go(operation, definition, yes=True, expect=expect, get=get)
                write.assert_not_called()


class TestCalendarTasks(TaskFixtures, unittest.TestCase):
    """create-, edit- and delete-calendar-event. The clock is fixed at Mon 2026-10-19 12:00Z (8:00 AM
    in New York), so no test depends on today's date."""
    NOW = datetime.datetime(2026, 10, 19, 12, 0, tzinfo=datetime.timezone.utc)
    START, END = "2026-10-30T11:00", "2026-10-30T12:00"
    WIRE_START, WIRE_END = "2026-10-30T11:00:00-04:00", "2026-10-30T12:00:00-04:00"

    def setUp(self):
        patch = mock.patch.object(operations, "utcnow", return_value=self.NOW)
        patch.start()
        self.addCleanup(patch.stop)

    def event(self, **over):
        return dict({"id": 500, "title": "Review session", "start_at": "2026-10-30T15:00:00Z",
                     "end_at": "2026-10-30T16:00:00Z", "all_day": False, "context_code": "course_12",
                     "workflow_state": "active"}, **over)

    def site(self, event=None, profile_zone="America/New_York", course_zone=None, me=42, replies=None):
        """What Canvas answers. `replies` overrides a path with an answer or an exception to raise."""
        replies = replies or {}

        def get(path):
            if path in replies:
                if isinstance(replies[path], Exception):
                    raise replies[path]
                return replies[path]
            if path == "users/self":
                return {"object": {"id": me}}
            if path == "users/self/profile":
                return {"object": {"time_zone": profile_zone}}
            if path == "courses/12":
                return {"object": {"id": 12, "name": "GC 3800", "time_zone": course_zone}}
            if path == "calendar_events/500":
                return {"object": event if event is not None else self.event()}
            raise AssertionError("unexpected read of " + path)
        return get

    def create(self, definition=None, **kwargs):
        kwargs.setdefault("get", self.site())
        base = {"course_id": "12", "title": "Review session", "start_at": self.START, "end_at": self.END}
        return self.go("create-calendar-event", dict(base, **definition) if definition is not None else base, **kwargs)

    def create_refused(self, definition, message, **kwargs):
        kwargs.setdefault("get", self.site())
        base = {"course_id": "12", "title": "Review session", "start_at": self.START, "end_at": self.END}
        return self.refused("create-calendar-event", dict(base, **definition), message, **kwargs)

    def edit(self, change, event=None, **kwargs):
        kwargs.setdefault("get", self.site(event))
        return self.go("edit-calendar-event", dict({"event_id": "500"}, **change), **kwargs)

    def edit_refused(self, change, message, event=None, **kwargs):
        kwargs.setdefault("get", self.site(event))
        return self.refused("edit-calendar-event", dict({"event_id": "500"}, **change), message, **kwargs)

    def body(self, plan):
        self.assertEqual(len(plan["requests"]), 1)
        return plan["requests"][0]["body"]["calendar_event"]

    # ---- create-calendar-event

    def test_a_course_event_posts_one_event_in_the_instructors_zone(self):
        _, plan, writes, reads = self.create({"location": "Lee 1-100"})
        self.assertEqual(plan["requests"], [{"method": "post", "path": "calendar_events", "body": {"calendar_event": {
            "context_code": "course_12", "title": "Review session", "location_name": "Lee 1-100",
            "start_at": self.WIRE_START, "end_at": self.WIRE_END}}}])
        self.assertEqual(plan["context"]["time_zone"], {"name": "America/New_York", "source": "your Canvas profile"})
        self.assertEqual([c[0][0] for c in reads.call_args_list], ["courses/12", "users/self/profile"])
        self.assertEqual([c[0][3] for c in writes.call_args_list], ["dry-run"])

    def test_the_course_calendars_zone_is_used_when_the_profile_has_none(self):
        _, plan, _, _ = self.create(get=self.site(profile_zone=None, course_zone="America/Chicago"))
        self.assertEqual(self.body(plan)["start_at"], "2026-10-30T11:00:00-05:00")
        self.assertEqual(plan["context"]["time_zone"], {"name": "America/Chicago", "source": "the course"})

    def test_a_personal_event_uses_this_accounts_own_id_and_reads_no_course(self):
        _, plan, _, reads = self.create({"course_id": None, "personal": True}, get=self.site(me=42))
        self.assertEqual(self.body(plan)["context_code"], "user_42")
        self.assertEqual([c[0][0] for c in reads.call_args_list], ["users/self", "users/self/profile"])
        self.assertIn("Only you", plan["context"]["effect"])
        self.assertNotIn("notif", plan["context"]["effect"])

    def test_exactly_one_calendar_is_named(self):
        message = "give exactly one of course_id (a course calendar) or personal: true (your own calendar)"
        for override in ({"personal": True}, {"course_id": None}, {"course_id": "  "}, {"course_id": None, "personal": False},
                         {"course_id": None, "personal": None}):
            with self.subTest(override=override):
                self.create_refused(override, message)
        self.create_refused({"personal": "true", "course_id": None}, "personal must be true or false")
        self.create_refused({"personal": 1}, "personal must be true or false")

    def test_the_course_id_is_canonical_and_a_bad_one_changes_no_path(self):
        _, plan, _, _ = self.create({"course_id": "0012"})
        self.assertEqual(self.body(plan)["context_code"], "course_12")
        for bad in ("12/x", "../7", "-5", "0", "²", "+5", "1" * 20):
            with self.subTest(bad=bad):
                self.create_refused({"course_id": bad}, "course_id must be a positive Canvas numeric ID")

    def test_the_course_must_be_readable_and_a_course_object(self):
        self.create_refused({}, "could not read the course (API Only guard failed: 404)",
                            get=self.site(replies={"courses/12": operations.OperationError("API Only guard failed: 404")}))
        for answer in ({"object": None}, {"object": {"name": "x"}}, {"object": []}, {}):
            with self.subTest(answer=answer):
                self.create_refused({}, "could not read the course: the answer was not a Canvas object",
                                    get=self.site(replies={"courses/12": answer}))

    def test_the_personal_calendar_needs_a_readable_numeric_user_id(self):
        personal = {"course_id": None, "personal": True}
        self.create_refused(personal, "could not read your Canvas profile (API Only guard failed: 500)",
                            get=self.site(replies={"users/self": operations.OperationError("API Only guard failed: 500")}))
        for answer in ({"object": None}, {"object": {"name": "me"}}):
            with self.subTest(answer=answer):
                self.create_refused(personal, "could not read your Canvas profile: the answer was not a Canvas object",
                                    get=self.site(replies={"users/self": answer}))
        for uid in ("abc", "4²", "-4", "", "4/5", "0", 0):
            with self.subTest(uid=uid):
                self.create_refused(personal, "your Canvas user id must be a positive Canvas numeric ID", get=self.site(me=uid))
        _, plan, _, _ = self.create(personal, get=self.site(me="0042"))
        self.assertEqual(self.body(plan)["context_code"], "user_42")

    def test_the_title_is_required_one_line_and_at_most_120(self):
        for title in (None, "", "   ", 5, ["x"]):
            with self.subTest(title=title):
                self.create_refused({"title": title}, "missing: title")
        self.refused("create-calendar-event", {"course_id": "12", "start_at": self.START, "end_at": self.END},
                     "missing: title", get=self.site())
        for title in ("a\nb", "a\tb"):
            self.create_refused({"title": title}, "title must be one line")
        self.create_refused({"title": "a" * 121}, "title is longer than 120 characters")
        self.create_refused({"title": "Rev‮iew"}, "title contains an invisible control or formatting character (U+202E)")
        _, plan, _, _ = self.create({"title": " " + "a" * 120 + " "})
        self.assertEqual(self.body(plan)["title"], "a" * 120)

    def test_a_time_that_does_not_parse_is_refused_in_both_forms(self):
        shape = "must be a local time like 2026-10-30T11:15 (or carry Z or an offset like -04:00)"
        for field in ("start_at", "end_at"):
            for bad in (None, "", "  ", 5, "tomorrow", "2026-10-30 11:00", "2026-10-30T24:00", "2026-13-40T11:00",
                        "2026-10-30T11:00+99:00", "2026-10-30T11:00Z+01", "2026-10-30"):
                with self.subTest(field=field, bad=bad):
                    error = self.create_refused({field: bad}, field + " " + shape)
                    self.assertIn("got %r" % (bad,), str(error))

    def test_a_year_out_of_range_is_refused_with_or_without_an_offset(self):
        for field in ("start_at", "end_at"):
            for bad, year in (("2101-01-01T10:00", 2101), ("1999-12-31T23:00", 1999), ("2101-01-01T10:00-04:00", 2101)):
                with self.subTest(field=field, bad=bad):
                    self.create_refused({field: bad}, "%s year %d is out of range" % (field, year))

    def test_a_time_is_trimmed_before_it_is_read(self):
        _, plan, _, _ = self.create({"start_at": " 2026-10-30T11:00 ", "end_at": "\t2026-10-30T12:00\n"})
        self.assertEqual(self.body(plan)["start_at"], self.WIRE_START)

    def test_a_canvas_time_with_no_zone_means_utc(self):
        _, plan, _, _ = self.edit({"start_at": "2026-10-30T11:00", "end_at": "2026-10-30T12:00"},
                                  event=self.event(start_at="2026-10-30T15:00:00", end_at="2026-10-30T16:00:00"))
        self.assertNotIn("notifies", plan["context"]["effect"])

    def test_an_offset_is_kept_and_z_is_sent_as_plus_zero(self):
        _, plan, _, _ = self.create({"start_at": "2026-10-30T11:00-07:00", "end_at": "2026-10-30T19:30:15Z"})
        self.assertEqual(self.body(plan)["start_at"], "2026-10-30T11:00:00-07:00")
        self.assertEqual(self.body(plan)["end_at"], "2026-10-30T19:30:15+00:00")

    def test_the_end_must_be_after_the_start(self):
        self.create_refused({"end_at": self.START}, "end_at must be after start_at")
        self.create_refused({"end_at": "2026-10-30T10:59"}, "end_at must be after start_at")

    def test_a_start_at_or_before_now_is_refused_and_shown_in_the_calendars_zone(self):
        for start in ("2026-10-19T08:00", "2026-10-19T07:59", "2026-10-19T12:00Z"):
            with self.subTest(start=start):
                self.create_refused({"start_at": start, "end_at": "2026-10-20T08:00"}, "is in the past. Nothing was written - check the date.")
        self.create_refused({"start_at": "2026-10-19T08:00", "end_at": "2026-10-20T08:00"},
                            "start_at (Mon Oct 19 2026, 8:00 AM) is in the past")
        self.create({"start_at": "2026-10-19T08:01", "end_at": "2026-10-20T08:00"})

    def test_a_wall_clock_time_in_a_daylight_saving_gap_or_overlap_is_refused(self):
        message = "%s (%s) does not exist or happens twice on a daylight-saving change; choose another time"
        for naive, other in (("2027-03-14 02:30", ("2027-03-14T01:00", "2027-03-14T05:00")),     # spring forward
                             ("2026-11-01 01:30", ("2026-11-01T00:30", "2026-11-01T05:00"))):     # fall back
            gap = naive.replace(" ", "T")
            with self.subTest(naive=naive):
                self.create_refused({"start_at": gap, "end_at": other[1]}, message % ("start_at", naive))
                self.create_refused({"start_at": other[0], "end_at": gap}, message % ("end_at", naive))
        self.create({"start_at": "2027-03-14T03:00", "end_at": "2027-03-14T04:00"})

    def test_a_wall_clock_time_with_no_zone_found_is_refused_but_an_offset_still_works(self):
        message = ("give the time with an offset, e.g. 2026-10-30T11:00-04:00; "
                   "no time zone was found for this calendar")
        for field in ("start_at", "end_at"):
            with self.subTest(field=field):
                self.create_refused({}, message, get=self.site(profile_zone="Not/AZone", course_zone="Also/Not"))
                self.create_refused({field: "2026-10-30T13:00" if field == "end_at" else "2026-10-30T10:00"}, message,
                                    get=self.site(profile_zone=None, course_zone=None,
                                                  replies={"users/self/profile": operations.OperationError("down")}))
        _, plan, _, _ = self.create({"start_at": "2026-10-30T11:00-04:00", "end_at": "2026-10-30T12:00-04:00"},
                                    get=self.site(profile_zone=None))
        self.assertEqual(self.body(plan)["start_at"], "2026-10-30T11:00:00-04:00")
        self.assertEqual(plan["context"]["time_zone"]["source"], "UTC (no usable time zone was found)")

    def test_the_description_is_plain_text_escaped_and_never_blank(self):
        _, plan, _, _ = self.create({"description": "Bring <b>notes</b> & a pen\nlines\n\nSecond"})
        self.assertEqual(self.body(plan)["description"],
                         "<p>Bring &lt;b&gt;notes&lt;/b&gt; &amp; a pen<br>lines</p><p>Second</p>")
        for blank in ("", "   ", 5):
            with self.subTest(blank=blank):
                self.create_refused({"description": blank}, "description must be non-empty plain text")
        self.create_refused({"description": "a​b"}, "description contains an invisible control")
        _, plan, _, _ = self.create({"description": None})
        self.assertNotIn("description", self.body(plan))

    def test_a_description_too_long_to_read_in_full_names_edit_calendar_event(self):
        error = self.create_refused({"description": "x" * 1600}, "description is too long for the approval card")
        self.assertIn("a second edit-calendar-event call later", str(error))
        self.assertNotIn("assignment", str(error))
        self.create({"description": "x" * 1499})

    def test_the_location_is_one_short_line_and_blank_is_left_out(self):
        for place in ("a\tb", "a\nb", "x" * 121):
            with self.subTest(place=place):
                self.create_refused({"location": place}, "location must be one line of at most 120 characters")
        self.create_refused({"location": "Lee‮"}, "location contains an invisible control")
        for place in ("", "  ", None):
            _, plan, _, _ = self.create({"location": place})
            self.assertNotIn("location_name", self.body(plan))
        _, plan, _, _ = self.create({"location": " " + "x" * 120 + " "})
        self.assertEqual(self.body(plan)["location_name"], "x" * 120)

    def test_the_definition_is_exact(self):
        self.create_refused({"all_day": True}, "unsupported field(s): all_day")
        self.refused("edit-calendar-event", {"event_id": "500", "context_code": "course_1"}, "unsupported field(s): context_code",
                     get=self.site())
        self.refused("delete-calendar-event", {"event_id": "500", "title": "x"}, "unsupported field(s): title", get=self.site())

    def test_a_course_event_says_who_is_notified(self):
        _, plan, _, _ = self.create()
        self.assertIn("Everyone in the course sees it", plan["context"]["effect"])
        self.assertIn("notifies", plan["context"]["effect"])

    def test_a_create_yes_run_sends_exactly_what_was_approved(self):
        digest = self.approved("create-calendar-event", {"course_id": "12", "title": "T", "start_at": self.START, "end_at": self.END},
                               get=self.site())
        result, _, writes, _ = self.go("create-calendar-event", {"course_id": "12", "title": "T", "start_at": self.START,
                                                               "end_at": self.END}, yes=True, expect=digest, get=self.site())
        self.assertEqual(writes.call_args[0][:2], ("post", "calendar_events"))
        self.assertEqual(writes.call_args[0][3], "yes")
        self.assertEqual(result["requests_sent"], 1)
        with mock.patch.object(operations, "guard_write") as write:
            with self.assertRaises(operations.OperationError):
                self.go("create-calendar-event", {"course_id": "12", "title": "T2", "start_at": self.START, "end_at": self.END},
                        yes=True, expect=digest, get=self.site())
        write.assert_not_called()

    def test_a_foreign_or_malformed_plan_digest_sends_nothing_on_each_calendar_task(self):
        definitions = {"create-calendar-event": {"course_id": "12", "title": "T", "start_at": self.START, "end_at": self.END},
                       "edit-calendar-event": {"event_id": "500", "location": "Lee"},
                       "delete-calendar-event": {"event_id": "500"}}
        foreign = self.approved("edit-calendar-event", {"event_id": "500", "location": "Other"}, get=self.site())
        for operation, definition in definitions.items():
            for expect in ("not-a-digest", "0" * 64, foreign, "", None):
                with self.subTest(operation=operation, expect=expect), mock.patch.object(operations, "guard_write") as write:
                    with self.assertRaises(operations.OperationError):
                        self.go(operation, definition, yes=True, expect=expect, get=self.site())
                write.assert_not_called()

    # ---- edit-calendar-event

    def test_an_edit_sends_only_the_named_fields(self):
        _, plan, _, _ = self.edit({"location": "Lee 2-111"})
        self.assertEqual(plan["requests"], [{"method": "put", "path": "calendar_events/500",
                                             "body": {"calendar_event": {"location_name": "Lee 2-111"}}}])
        _, plan, _, _ = self.edit({"title": " New title "})
        self.assertEqual(self.body(plan), {"title": "New title"})
        _, plan, _, _ = self.edit({"description": "Hi <i>"})
        self.assertEqual(self.body(plan), {"description": "<p>Hi &lt;i&gt;</p>"})

    def test_an_empty_location_clears_it_but_a_description_cannot_be_cleared(self):
        _, plan, _, _ = self.edit({"location": ""})
        self.assertEqual(self.body(plan), {"location_name": ""})
        self.edit_refused({"description": ""}, "description must be non-empty plain text")
        self.edit_refused({"title": "  "}, "missing: title")
        self.edit_refused({"title": "a\nb"}, "title must be one line")
        self.edit_refused({"title": "a" * 121}, "title is longer than 120 characters")
        self.edit_refused({"location": "a\tb"}, "location must be one line of at most 120 characters")

    def test_an_edit_with_one_new_time_resends_both_and_keeps_the_other_in_local_time(self):
        _, plan, _, _ = self.edit({"end_at": "2026-10-30T13:00"})
        self.assertEqual(self.body(plan), {"start_at": self.WIRE_START, "end_at": "2026-10-30T13:00:00-04:00"})
        _, plan, _, _ = self.edit({"start_at": "2026-10-30T10:00"})
        self.assertEqual(self.body(plan), {"start_at": "2026-10-30T10:00:00-04:00", "end_at": self.WIRE_END})

    def test_an_edit_reads_the_zone_of_the_events_own_calendar(self):
        _, plan, _, reads = self.edit({"end_at": "2026-10-30T13:00"}, get=self.site(profile_zone=None, course_zone="America/Chicago"))
        self.assertEqual(self.body(plan)["start_at"], "2026-10-30T10:00:00-05:00")
        self.assertIn("courses/12", [c[0][0] for c in reads.call_args_list])
        _, plan, _, reads = self.edit({"end_at": "2026-10-30T13:00"}, event=self.event(context_code="user_42"))
        self.assertNotIn("courses/12", [c[0][0] for c in reads.call_args_list])
        self.assertEqual(plan["context"]["time_zone"]["source"], "your Canvas profile")

    def test_an_edit_needs_something_to_change_and_an_event_id(self):
        self.edit_refused({}, "nothing to change: give at least one of title, start_at, end_at, location, description")
        self.edit_refused({"title": None, "location": None}, "nothing to change")
        self.refused("edit-calendar-event", {"title": "x"}, "missing: event_id", get=self.site())
        self.refused("edit-calendar-event", {"event_id": "", "title": "x"}, "missing: event_id", get=self.site())
        self.refused("delete-calendar-event", {}, "missing: event_id", get=self.site())
        self.refused("delete-calendar-event", {"event_id": None}, "missing: event_id", get=self.site())

    def test_an_event_id_is_canonical_and_a_bad_one_changes_no_path(self):
        _, plan, _, _ = self.edit({"event_id": "0500", "location": "x"})
        self.assertEqual(plan["requests"][0]["path"], "calendar_events/500")
        for bad in ("5/sections/2", "5?x=1", "../../7", "-5", "0", "²", "+5", "00", "1" * 20):
            for operation, extra in (("edit-calendar-event", {"location": "x"}), ("delete-calendar-event", {})):
                with self.subTest(bad=bad, operation=operation):
                    self.refused(operation, dict({"event_id": bad}, **extra), "event_id must be a positive Canvas numeric ID",
                                 get=self.site())

    def test_an_end_only_edit_is_judged_on_the_end_not_the_start(self):
        begun = self.event(start_at="2026-10-19T11:00:00Z", end_at="2026-10-19T14:00:00Z")      # began at 7:00 AM
        _, plan, _, _ = self.edit({"end_at": "2026-10-19T15:00"}, event=begun)
        self.assertEqual(self.body(plan), {"start_at": "2026-10-19T07:00:00-04:00", "end_at": "2026-10-19T15:00:00-04:00"})
        self.edit_refused({"end_at": "2026-10-19T07:30"}, "end_at (Mon Oct 19 2026, 7:30 AM) is in the past", event=begun)
        self.edit_refused({"start_at": "2026-10-19T07:00"}, "start_at (Mon Oct 19 2026, 7:00 AM) is in the past", event=begun)

    def test_a_canvas_instant_outside_what_python_can_convert_is_an_unreadable_time(self):
        # "0001-01-01T00:00:00Z" parses, but moving it into New York's zone overflows; it is no time at all
        for edge in ("0001-01-01T00:00:00Z", "9999-12-31T23:59:59-23:59"):
            with self.subTest(edge=edge):
                self.edit_refused({"end_at": "2026-10-30T13:00"},
                                  "this event has no start or end time to keep; give both start_at and end_at",
                                  event=self.event(start_at=edge))
        self.assertIsNone(operations.canvas_instant("0001-01-01T00:00:00+23:59"))

    def test_a_location_that_is_not_text_is_refused_not_read_as_clearing_it(self):
        for bad in (5, False, 0, ["Lee"], {}):
            with self.subTest(bad=bad):
                self.edit_refused({"location": bad}, "location must be text")
                self.create_refused({"location": bad}, "location must be text")

    def test_an_edited_end_must_still_be_after_the_start(self):
        self.edit_refused({"end_at": "2026-10-30T10:00"}, "end_at must be after start_at")
        self.edit_refused({"start_at": "2026-10-30T12:30"}, "end_at must be after start_at")

    def test_edit_times_are_checked_like_create_times(self):
        self.edit_refused({"start_at": "soon"}, "start_at must be a local time like")
        self.edit_refused({"end_at": "2101-01-01T00:00"}, "end_at year 2101 is out of range")
        self.edit_refused({"end_at": "2027-03-14T02:30"}, "end_at (2027-03-14 02:30) does not exist or happens twice")
        self.edit_refused({"end_at": "2026-10-30T13:00"}, "no time zone was found for this calendar",
                          get=self.site(profile_zone=None))
        _, plan, _, _ = self.edit({"end_at": "2026-10-30T13:00-04:00"}, get=self.site(profile_zone=None))
        self.assertEqual(self.body(plan)["end_at"], "2026-10-30T13:00:00-04:00")

    def test_one_new_time_on_an_event_with_no_start_or_end_is_refused(self):
        message = "this event has no start or end time to keep; give both start_at and end_at"
        end_only, start_only = {"end_at": "2026-10-30T13:00"}, {"start_at": "2026-10-30T10:00"}
        for event, change in ((self.event(start_at=None, end_at=None), end_only), (self.event(start_at=None, end_at=None), start_only),
                              (self.event(start_at=None), end_only), (self.event(end_at=""), start_only),
                              (self.event(start_at="garbage"), end_only)):
            with self.subTest(event=event, change=change):
                self.edit_refused(change, message, event=event)
        _, plan, _, _ = self.edit({"start_at": "2026-10-30T10:00", "end_at": "2026-10-30T13:00"},
                                  event=self.event(start_at=None, end_at=None))
        self.assertEqual(self.body(plan), {"start_at": "2026-10-30T10:00:00-04:00", "end_at": "2026-10-30T13:00:00-04:00"})
        _, plan, _, _ = self.edit({"location": "x"}, event=self.event(start_at=None, end_at=None))
        self.assertEqual(self.body(plan), {"location_name": "x"})

    def test_a_resent_time_claims_no_notice_and_a_real_move_in_a_course_does(self):
        _, plan, _, _ = self.edit({"start_at": self.START, "end_at": self.END})
        self.assertNotIn("notifies", plan["context"]["effect"])
        self.assertEqual(self.body(plan), {"start_at": self.WIRE_START, "end_at": self.WIRE_END})
        _, plan, _, _ = self.edit({"start_at": "2026-10-30T11:00-04:00", "end_at": "2026-10-30T16:00:00Z"})
        self.assertNotIn("notifies", plan["context"]["effect"])
        for change in ({"start_at": "2026-10-30T10:00"}, {"end_at": "2026-10-30T13:00"}):
            _, plan, _, _ = self.edit(change)
            self.assertIn("notifies", plan["context"]["effect"])
        _, plan, _, _ = self.edit({"location": "x"})
        self.assertNotIn("notifies", plan["context"]["effect"])
        _, plan, _, _ = self.edit({"end_at": "2026-10-30T13:00"}, event=self.event(context_code="user_42"))
        self.assertNotIn("notifies", plan["context"]["effect"])

    def test_the_edit_context_names_the_event_as_it_stands(self):
        _, plan, _, _ = self.edit({"location": "x"})
        self.assertEqual(plan["context"]["event"], {
            "title": "Review session", "start_at": "2026-10-30T15:00:00Z", "end_at": "2026-10-30T16:00:00Z",
            "all_day": False, "context_code": "course_12"})
        self.assertEqual(plan["context"]["time_zone"], {"name": "America/New_York", "source": "your Canvas profile"})

    # ---- refusals shared by edit and delete

    FOREIGN = (
        ({"id": "assignment_5"}, "this is an assignment's due date, not a calendar event"),
        ({"type": "assignment"}, "this is an assignment's due date, not a calendar event"),
        ({"assignment": {"id": 5}}, "this is an assignment's due date, not a calendar event"),
        ({"appointment_group_id": 9}, "this is a Scheduler sign-up slot or booking"),
        ({"appointment_group_url": "https://x/api/v1/appointment_groups/9"}, "this is a Scheduler sign-up slot or booking"),
        ({"reserve_url": "https://x/reserve"}, "this is a Scheduler sign-up slot or booking"),
        ({"parent_event_id": 4}, "this event has different dates for different sections"),
        ({"child_events_count": 2}, "this event has different dates for different sections"),
        ({"series_uuid": "abc"}, "this is a repeating event"),
        ({"context_code": "group_5"}, "only course and personal calendar events are changed here; this one is on 'group_5'"),
        ({"context_code": ""}, "only course and personal calendar events are changed here"),
        ({"context_code": "course_x"}, "only course and personal calendar events are changed here"),
        ({"context_code": "course_12/x"}, "only course and personal calendar events are changed here"),
        ({"workflow_state": "deleted"}, "this event is already deleted"),
    )

    def test_edit_and_delete_refuse_what_is_not_an_ordinary_event_and_write_nothing(self):
        for operation, change in (("edit-calendar-event", {"location": "x"}), ("delete-calendar-event", {})):
            for over, message in self.FOREIGN:
                with self.subTest(operation=operation, over=over), mock.patch.object(operations, "guard_write") as write:
                    error = self.refused(operation, dict({"event_id": "500"}, **change), message + "", get=self.site(self.event(**over)))
                    self.assertIn("Nothing was written.", str(error))
                write.assert_not_called()

    def test_edit_and_delete_refuse_another_persons_calendar_but_not_ones_own(self):
        for operation, change in (("edit-calendar-event", {"location": "x"}), ("delete-calendar-event", {})):
            with self.subTest(operation=operation):
                self.refused(operation, dict({"event_id": "500"}, **change),
                             "this event is on another person's calendar; only your own and your courses' calendars are changed here",
                             get=self.site(self.event(context_code="user_999")))
                self.refused(operation, dict({"event_id": "500"}, **change), "another person's calendar",
                             get=self.site(self.event(context_code="user_42"), me=43))
                self.go(operation, dict({"event_id": "500"}, **change), get=self.site(self.event(context_code="user_42")))

    def test_edit_and_delete_refuse_an_event_that_cannot_be_read_as_a_canvas_object(self):
        for operation, change in (("edit-calendar-event", {"location": "x"}), ("delete-calendar-event", {})):
            definition = dict({"event_id": "500"}, **change)
            with self.subTest(operation=operation):
                self.refused(operation, definition, "could not read the calendar event (API Only guard failed: 404). Nothing was written.",
                             get=self.site(replies={"calendar_events/500": operations.OperationError("API Only guard failed: 404")}))
                for answer in ({"object": None}, {"object": {"title": "x"}}, {"object": "x"}, {}):
                    with self.subTest(answer=answer):
                        self.refused(operation, definition, "could not read the calendar event: the answer was not a Canvas object. "
                                     "Nothing was written.", get=self.site(replies={"calendar_events/500": answer}))

    def test_a_profile_answer_that_is_not_an_object_is_no_profile_zone_not_a_crash(self):
        for answer in ({"object": ["x"]}, {"object": "x"}, {"object": 5}, {"object": {"time_zone": ["x"]}}):
            with self.subTest(answer=answer):
                _, plan, _, _ = self.create(get=self.site(course_zone="America/Chicago",
                                                          replies={"users/self/profile": answer}))
                self.assertEqual(plan["context"]["time_zone"], {"name": "America/Chicago", "source": "the course"})

    def test_an_edit_needs_the_events_calendar_to_be_readable(self):
        self.edit_refused({"end_at": "2026-10-30T13:00"}, "could not read the course (API Only guard failed: 403)",
                          get=self.site(replies={"courses/12": operations.OperationError("API Only guard failed: 403")}))

    # ---- delete-calendar-event

    def test_a_delete_sends_delete_with_no_body_and_no_query(self):
        _, plan, writes, _ = self.go("delete-calendar-event", {"event_id": "0500"}, get=self.site())
        self.assertEqual(plan["requests"], [{"method": "delete", "path": "calendar_events/500", "body": None}])
        self.assertEqual(writes.call_args[0], ("delete", "calendar_events/500", None, "dry-run"))
        self.assertEqual(plan["context"]["event"], {
            "title": "Review session", "start_at": "2026-10-30T15:00:00Z", "end_at": "2026-10-30T16:00:00Z",
            "all_day": False, "context_code": "course_12"})

    def test_a_delete_says_canvas_notifies_no_one_and_reads_no_zone(self):
        _, plan, _, reads = self.go("delete-calendar-event", {"event_id": "500"}, get=self.site())
        self.assertIn("does NOT notify anyone", plan["context"]["effect"])
        self.assertIn("cannot be undone", plan["context"]["effect"])
        self.assertEqual([c[0][0] for c in reads.call_args_list], ["calendar_events/500"])

    def test_a_delete_yes_run_sends_exactly_the_approved_delete(self):
        digest = self.approved("delete-calendar-event", {"event_id": "500"}, get=self.site())
        result, _, writes, _ = self.go("delete-calendar-event", {"event_id": "500"}, yes=True, expect=digest, get=self.site())
        self.assertEqual(writes.call_args[0], ("delete", "calendar_events/500", None, "yes"))
        self.assertEqual(result["requests_sent"], 1)

    def test_a_yes_run_refuses_an_event_that_changed_since_the_dry_run_and_sends_nothing(self):
        """The person approved "delete/edit THIS event": a changed title, time, place or description is a
        different event, and the refusal comes from bind, before any write."""
        for operation, definition in (("delete-calendar-event", {"event_id": "500"}),
                                      ("edit-calendar-event", {"event_id": "500", "title": "New"}),
                                      ("edit-calendar-event", {"event_id": "500", "description": "New text"})):
            digest = self.approved(operation, definition, get=self.site())
            for over in ({"title": "FINAL EXAM"}, {"start_at": "2026-11-30T15:00:00Z"}, {"end_at": "2026-10-30T17:00:00Z"},
                         {"all_day": True}, {"context_code": "user_42"}, {"workflow_state": "locked"},
                         {"location_name": "Elsewhere"}, {"description": "<p>edited</p>"}):
                if over.get("description") and "description" not in definition:
                    continue                        # an edit that leaves the description alone does not bind it
                with self.subTest(operation=operation, over=over), mock.patch.object(operations, "guard_write") as write:
                    self.refused(operation, definition, "this is not the plan that was approved", yes=True,
                                 expect=digest, get=self.site(self.event(**over)))
                    write.assert_not_called()
            self.go(operation, definition, yes=True, expect=digest, get=self.site())       # unchanged: it goes through

    def test_an_all_day_event_is_shown_as_such(self):
        _, plan, _, _ = self.go("delete-calendar-event", {"event_id": "500"}, get=self.site(
            self.event(all_day=True, all_day_date="2026-11-26")))
        self.assertIs(plan["context"]["event"]["all_day"], True)

    def test_a_write_operation_lists_course_id_first_as_it_always_has(self):
        """--help of every operation that existed before the named tasks must not change."""
        subs = next(action for action in operations.parser()._actions if isinstance(action, argparse._SubParsersAction))
        for name in ("run-plan", "create-rubric", "grade-with-rubric", "grade-batch", "course-copy",
                     "course-reschedule", "regrade-quiz-question", "appointment-group", "set-published"):
            with self.subTest(name=name):
                options = [o for action in subs.choices[name]._actions for o in action.option_strings]
                self.assertEqual(options[:4], ["-h", "--help", "--course-id", "--definition"])

    def test_the_calendar_tasks_have_no_course_id_option(self):
        subs = next(action for action in operations.parser()._actions if isinstance(action, argparse._SubParsersAction))
        for name in ("create-calendar-event", "edit-calendar-event", "delete-calendar-event"):
            with self.subTest(name=name):
                options = [o for action in subs.choices[name]._actions for o in action.option_strings]
                self.assertNotIn("--course-id", options)
                for needed in ("--definition", "--expect-plan", "--dry-run", "--yes"):
                    self.assertIn(needed, options)
                args = operations.parser().parse_args([name, "--definition", "d", "--dry-run"])
                self.assertEqual(args.operation, name)
                self.assertIn(name, operations.OPERATIONS)
