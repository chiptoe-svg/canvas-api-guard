#!/usr/bin/env python3
"""Offline behavior tests for the optional Level 2 analysis program."""

import argparse
import copy
import datetime
import hashlib
import importlib.util
import io
import json
import os
import re
import unittest
import urllib.parse
import zoneinfo
from unittest import mock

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
        self.assertEqual(checked, 16)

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
            "class-outlook", "course-check", "course-copy", "course-reschedule", "create-rubric",
            "download-assignment-submissions", "grade-with-rubric",
            "prepare-submission-review", "regrade-quiz-question", "run-plan", "student-attention"])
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


class QuizRegradeFixtures(object):
    """Shared fixtures for the regrade tests. A plain mixin, not a TestCase: subclassing a
    TestCase would rerun every inherited test under the child's name."""

    def args(self, dry_run=True):
        args = Args()
        args.definition, args.dry_run, args.yes = "unused", dry_run, not dry_run
        return args

    def reads(self, path):
        if path.startswith("courses/12/quizzes/5/questions/789"):
            return {"object": QUESTION}
        if path == "courses/12/quizzes/5":
            return {"object": QUIZ}
        if path.startswith("courses/12/quizzes/5/submissions?page=1"):
            return {"object": SUBMISSIONS}
        if path.startswith("courses/12/quizzes/5/submissions?page="):
            return {"object": {"quiz_submissions": []}}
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
                mock.patch.object(operations, "all_items", return_value=names):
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
        def reads(path):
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

    def test_the_submission_list_envelope_is_paged_explicitly(self):
        pages = []

        def reads(path):
            pages.append(path)
            return self.reads(path)

        with mock.patch.object(operations, "guard_get", side_effect=reads):
            found = operations.quiz_submissions("12", "5")
        self.assertEqual([row["id"] for row in found], [55, 56, 57])
        self.assertEqual(pages, ["courses/12/quizzes/5/submissions?page=1&per_page=100",
                                 "courses/12/quizzes/5/submissions?page=2&per_page=100"])

    def test_more_attempts_than_the_cap_is_refused_before_any_write(self):
        many = {"quiz_submissions": [
            dict(SUBMISSIONS["quiz_submissions"][0], id=100 + n, user_id=100 + n)
            for n in range(operations.QUIZ_REGRADE_LIMIT + 1)]}
        history = {"attempt": 1, "score": 6.0, "submission_history": [
            {"attempt": 1, "score": 6.0, "submission_data": [
                {"question_id": 789, "answer_id": 1003, "points": 0.0}]}]}

        def reads(path):
            if path.startswith("courses/12/quizzes/5/submissions?page=1"):
                return {"object": many}
            if path.startswith("courses/12/assignments/77/submissions/"):
                return {"object": history}
            return self.reads(path)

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

        def reads(path):
            if "?attempt=" in path:
                submission_id = path.split("/submissions/")[1].split("?")[0]
                return {"object": {"quiz_submissions": [
                    {"id": int(submission_id), "attempt": int(path.split("attempt=")[1]),
                     "score": read_backs[submission_id]}]}}
            if path.startswith("courses/12/quizzes/5/questions/789") and questions_written:
                return {"object": after}
            return self.reads(path)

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
                mock.patch.object(operations, "all_items", return_value=names), \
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

        def reads(path):
            if path.startswith("courses/12/quizzes/5/questions/789"):
                return {"object": QUESTION}
            if path == "courses/12/quizzes/5":
                return {"object": QUIZ}
            if path.startswith("courses/12/quizzes/5/submissions?page=1"):
                return {"object": {"quiz_submissions": [
                    {"id": 55, "user_id": 34, "attempt": 1, "score": 10.0, "workflow_state": "complete"},
                    {"id": 56, "user_id": 35, "attempt": 2, "score": 8.0, "workflow_state": "complete"}]}}
            if path.startswith("courses/12/quizzes/5/submissions?page="):
                return {"object": {"quiz_submissions": []}}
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
                mock.patch.object(operations, "all_items", return_value=names):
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


def run_reschedule(canvas, definition=RESCHEDULE, yes=False, expect=None, now=BEFORE_TERM, write=None):
    args = mock.Mock(course_id="12", definition="r.json", dry_run=not yes, yes=yes, expect_plan=expect)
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
        self.assertEqual(said(), "course published and in term: students get a due-date-changed notice for each of "
                                 "these 2 published assignments")
        self.assertEqual(said(workflow_state="unpublished"), "course not published: nobody is notified")
        self.assertEqual(said(workflow_state="completed"), "course concluded: nobody is notified")
        past_term = plan_for(reschedule_canvas(assignments), now=at_ny("2027-06-01 12:00"))
        self.assertEqual(past_term["notifications"], "course published but not in term: Canvas sends no due-date notices")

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
            "operation", "phase", "course_id", "time_zone", "meetings", "from_time", "holidays", "moves", "flagged",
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


