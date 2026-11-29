#!/usr/bin/env python3
"""Offline behavior tests for the optional Level 2 analysis program."""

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
            "class-outlook", "create-rubric", "download-assignment-submissions", "grade-with-rubric",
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

    def test_an_excused_submission_is_refused_with_and_without_the_flag(self):
        for definition in ({"grades": [{"student_id": 4, "grade": 14, "criteria": {"_1": {"points": 8}}}]},
                           {"grades": [{"student_id": 4, "criteria": {"_1": {"points": 8}}}]}):
            for replace in (False, True):
                with self.subTest(grade=definition["grades"][0].get("grade"), replace=replace):
                    excused = {4: dict(self.submission(4), excused=True)}      # score null
                    message = self.refusal(self.args(definition=definition, replace=replace), excused)
                    self.assertIn("student 4 is excused", message)
                    self.assertIn("un-excuse", message)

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
        number, kind = re.match(r"courses/(\d+)/(assignments|enrollments|students/submissions)", path).groups()
        course = self.by_course["c" + number]
        if isinstance(course[kind], Exception):
            raise course[kind]
        if kind == "assignments":
            assert "include[]=all_dates" in path, path
        if kind == "students/submissions":
            return self.page(self.grouped(course, path, course["assignments"]), path)
        return self.page(course[kind], path)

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

    def test_one_large_course_takes_20_guard_calls_or_fewer_for_either_period(self):
        for period in ("today", "week"):
            canvas = self.canvas()
            result = canvas.run(period)
            self.assertEqual(result["courses_skipped"], [])
            self.assertLessEqual(len(canvas.paths), 20, (period, len(canvas.paths)))
            self.assertTrue(all("grouped=1" in path for path in canvas.reads()))
            self.assertEqual(result["courses"][0]["to_grade_total"], 200)
            self.assertEqual(len(canvas.reads("enrollments")), 3)         # the roster is 300 students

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
        self.assertNotIn(secret, json.dumps(result))
