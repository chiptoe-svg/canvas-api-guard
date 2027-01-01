#!/usr/bin/env python3
"""Tests for canvas_api_guard. Stdlib unittest only: python3 -m unittest -v

Every test that touches the request path replaces urllib.request.urlopen, so the suite
never reaches the network. Two tests prove that directly.
"""

import argparse
import base64
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import ssl
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest import mock

import canvas_api_guard as guard

TOKEN = "SECRET-TOKEN-DO-NOT-LEAK-9d41"
HOST = "canvas.example.edu"

OPERATIONS_SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "level2",
                                 "canvas_api_operations.py")


def load_operations():
    """Load the Level 2 program from the source tree, the way its own tests do."""
    spec = importlib.util.spec_from_file_location("canvas_api_operations", OPERATIONS_SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def subcommand_names(parser):
    """Every subcommand an argparse parser accepts. The rules matrix is driven from this, so a
    command nobody classified cannot slip through."""
    names = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            names.extend(action.choices)
    return sorted(set(names))


class FakeResponse(object):
    """The parts of an http.client.HTTPResponse that send_request uses."""

    def __init__(self, status=200, headers=None, payload=None):
        self.status = status
        self.headers = headers or {}
        self._payload = json.dumps(payload if payload is not None else {}).encode("utf-8")

    def read(self, amt=None):
        return self._payload if amt is None else self._payload[:amt]

    def close(self):
        pass


class FakeStdout(io.StringIO):
    """Captured stdout that can claim to be a terminal, so the guard's -o default applies."""

    def __init__(self, is_tty):
        io.StringIO.__init__(self)
        self.is_tty = is_tty

    def isatty(self):
        return self.is_tty


class GuardTestCase(unittest.TestCase):
    def setUp(self):
        guard._SOURCE = None
        guard._RUN_ID = None
        self.state_dir = tempfile.mkdtemp(prefix="cag-test-state-")
        os.chmod(self.state_dir, 0o700)
        self.addCleanup(shutil.rmtree, self.state_dir, True)
        self.log_path = os.path.join(self.state_dir, "audit.jsonl")
        with open(self.log_path, "w"):
            pass
        os.chmod(self.log_path, 0o600)
        self.log_patch = mock.patch.object(guard, "DEFAULT_LOG", self.log_path)
        self.log_patch.start()
        self.addCleanup(self.log_patch.stop)
        self.config_path = self.temp_config(HOST)
        self.pin_config(self.config_path)
        # a token that must never appear in the log or on stdout
        self.token_patcher = mock.patch.object(guard, "read_token", lambda: TOKEN)
        self.token_patcher.start()
        self.addCleanup(self.token_patcher.stop)

    def temp_config(self, host=None, profile="level-1"):
        """A private throwaway system config; never the real installed config."""
        path = os.path.join(self.state_dir, "config-%d.json" % len(os.listdir(self.state_dir)))
        if host is not None:
            with open(path, "w") as handle:
                json.dump({"host": host, "profile": profile}, handle)
            os.chmod(path, 0o600)
        return path

    def pin_config(self, path):
        patcher = mock.patch.object(guard, "CONFIG_PATH", path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_main(self, argv, stdin_is_tty=False, stdout_is_tty=True):
        """Run main() with private fixed config/log paths and captured output."""
        return self.run_argv(list(argv), stdin_is_tty, stdout_is_tty)

    def run_argv(self, argv, stdin_is_tty=False, stdout_is_tty=True):
        """Run main() on exactly this argv, with the same patches run_main uses."""
        out, err = FakeStdout(stdout_is_tty), io.StringIO()
        stdin = io.StringIO()          # StringIO.isatty() is False
        if stdin_is_tty:
            stdin = mock.Mock()
            stdin.isatty.return_value = True
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err), \
                mock.patch("sys.stdin", stdin):
            code = guard.main(argv)
        self.last_stderr = err.getvalue()
        return code, out.getvalue()

    def log_lines(self):
        with open(self.log_path) as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def log_text(self):
        with open(self.log_path) as handle:
            return handle.read()


class TestHostPinning(GuardTestCase):
    def test_rejects_a_path_with_a_scheme_or_netloc(self):
        for bad in ("https://evil.example.com/api/v1/courses/1",
                    "//evil.example.com/api/v1/courses/1",
                    "http://evil.example.com"):
            with self.assertRaises(guard.GuardError):
                guard.canvas_url(HOST, bad)

    def test_rejects_traversal(self):
        for bad in ("api/v1/../../etc/passwd", "courses/../../..", "/api/v1/courses/../1"):
            with self.assertRaises(guard.GuardError):
                guard.canvas_url(HOST, bad)

    def test_rejects_a_host_that_is_not_a_bare_hostname(self):
        for bad in ("https://canvas.example.edu", "canvas.example.edu/x", "a@b.example.edu"):
            with self.assertRaises(guard.GuardError):
                guard.canvas_url(bad, "courses/1")

    def test_every_url_stays_on_the_configured_host(self):
        url = guard.canvas_url(HOST, "courses/1")
        self.assertTrue(url.startswith("https://" + HOST + "/"))

    def test_the_verb_refuses_before_any_log_line_is_written(self):
        code, _ = self.run_main(["get", "https://evil.example.com/api/v1/courses/1"])
        self.assertEqual(code, 2)
        self.assertEqual(self.log_lines(), [])


class TestRubricAssessmentVerification(GuardTestCase):
    """A rubric_assessment-only PUT: the body key IS the response field, one level deeper,
    keyed by criterion id. flatten_leaves would reduce it to the leaf "points", which is not a
    field of the submission object, and the write would be UNVERIFIABLE on every student."""

    PATH = "courses/12/assignments/22/submissions/34?include[]=rubric_assessment&include[]=user"
    BODY = {"rubric_assessment": {"_1234": {"points": 8, "comments": "Clear thesis."},
                                  "_1235": {"points": 6}}}
    STORED = {"_1234": {"points": 8.0, "comments": "Clear thesis.", "rating_id": "blank"},
              "_1235": {"points": 6.0, "comments": None}}
    BEFORE = {"id": 34, "user_id": 34, "score": None, "user": {"id": 34, "name": "Casey Kim"}}

    def run_put(self, after):
        responses = [FakeResponse(payload=self.BEFORE), FakeResponse(payload=after),
                     FakeResponse(payload=after)]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            return self.run_main(["put", self.PATH, "--yes", "-o", "json",
                                  "-d", json.dumps(self.BODY)])

    def test_an_assessment_only_write_verifies_one_row_per_criterion(self):
        code, out = self.run_put(dict(self.BEFORE, rubric_assessment=self.STORED))
        self.assertEqual(code, 0, self.last_stderr)
        evidence = json.loads(out)
        self.assertEqual(evidence["verification"], "passed")
        rows = {row["field"]: row for row in evidence["changes"]}
        self.assertEqual(sorted(rows), ["rubric_assessment._1234", "rubric_assessment._1235"])
        self.assertTrue(all(row["match"] is True for row in rows.values()))
        self.assertEqual(rows["rubric_assessment._1234"]["read_field"], "rubric_assessment._1234")
        self.assertIsNone(rows["rubric_assessment._1234"]["before"])
        self.assertEqual(rows["rubric_assessment._1234"]["after"]["points"], 8.0)
        self.assertEqual(rows["rubric_assessment._1234"]["requested"],
                         {"points": 8, "comments": "Clear thesis."})

    def test_one_criterion_reading_back_wrong_is_uncertain_and_named(self):
        wrong = dict(self.STORED, _1235={"points": 3.0})
        code, _ = self.run_put(dict(self.BEFORE, rubric_assessment=wrong))
        self.assertEqual(code, 3)
        self.assertIn("WRITE STATUS UNCERTAIN", self.last_stderr)
        self.assertIn("rubric_assessment._1235", self.last_stderr)
        self.assertNotIn("did not match requested field(s): rubric_assessment._1234",
                         self.last_stderr)

    def test_a_read_back_without_the_assessment_proves_nothing(self):
        code, _ = self.run_put(self.BEFORE)          # as if include[] had been left off
        self.assertEqual(code, 3)
        self.assertIn("exposed none", self.last_stderr)

    def test_a_criterion_missing_from_an_exposed_assessment_is_disproved(self):
        """Canvas returned the assessment without one of the criteria we sent: that criterion
        did not land, and one proved neighbour must not carry the write."""
        partial = {"_1234": self.STORED["_1234"]}            # _1235 absent
        code, _ = self.run_put(dict(self.BEFORE, rubric_assessment=partial))
        self.assertEqual(code, 3)
        self.assertIn("rubric_assessment._1235", self.last_stderr)
        self.assertIn("did not match", self.last_stderr)

    def test_the_confirmation_lines_name_each_criterion(self):
        """confirm() prints the requested changes to stderr under -o json, for every student
        in a run; each row must carry its criterion id, not a bare "points"."""
        code, _ = self.run_put(dict(self.BEFORE, rubric_assessment=self.STORED))
        self.assertEqual(code, 0, self.last_stderr)
        self.assertIn("rubric_assessment._1234", self.last_stderr)
        self.assertIn("rubric_assessment._1235", self.last_stderr)
        self.assertNotRegex(self.last_stderr, r"\n\s+points\s")

    def test_wrappers_still_resolve_by_leaf_name(self):
        rows = guard.compare_fields({"submission": {"posted_grade": 95}}, {"score": 60.0},
                                    {"score": 95.0, "entered_score": 95.0})
        self.assertEqual([(r["field"], r["read_field"], r["match"]) for r in rows],
                         [("posted_grade", "entered_score", True)])
        mixed = guard.compare_fields(
            {"submission": {"posted_grade": 95}, "rubric_assessment": {"_1": {"points": 5}}},
            {}, {"entered_score": 95.0, "rubric_assessment": {"_1": {"points": 5.0}}})
        self.assertEqual(sorted(r["field"] for r in mixed), ["posted_grade", "rubric_assessment._1"])
        self.assertTrue(all(r["match"] is True for r in mixed))


class TestLoggedValueCap(GuardTestCase):
    """Rubric comments are instructor free text about a named student. The audit log is
    append-only and long-lived, so its copy of a changes row (and of the request body) keeps
    enough to recognise the value and no more. Stdout, which the instructor reads, is whole."""

    def test_a_long_comment_is_truncated_in_the_log_and_whole_on_stdout(self):
        long = "x" * (guard.LOG_VALUE_CHARS + 50)
        body = {"rubric_assessment": {"_1": {"points": 5, "comments": long}}}
        after = {"id": 34, "rubric_assessment": {"_1": {"points": 5.0, "comments": long}}}
        with mock.patch("urllib.request.urlopen", side_effect=[
                FakeResponse(payload={"id": 34}), FakeResponse(payload=after),
                FakeResponse(payload=after)]):
            code, out = self.run_main([
                "put", "courses/1/assignments/2/submissions/34?include[]=rubric_assessment",
                "--yes", "-o", "json", "-d", json.dumps(body)])
        self.assertEqual(code, 0, self.last_stderr)
        self.assertIn(long, out)                       # the instructor sees the whole comment
        self.assertNotIn(long, self.log_text())        # neither the request nor the evidence record
        self.assertIn("...[truncated]", self.log_text())
        evidence = [r for r in self.log_lines() if r.get("event") == "evidence"][-1]
        logged = evidence["changes"][0]["requested"]["comments"]
        self.assertEqual(logged, "x" * guard.LOG_VALUE_CHARS + "...[truncated]")
        request = [r for r in self.log_lines() if r.get("event") == "request"][-1]
        self.assertEqual(request["request_body"]["rubric_assessment"]["_1"]["comments"], logged)

    def test_short_and_numeric_values_are_logged_unchanged(self):
        self.assertEqual(guard.cap_logged(95), 95)
        self.assertEqual(guard.cap_logged(None), None)
        self.assertEqual(guard.cap_logged("x" * guard.LOG_VALUE_CHARS), "x" * guard.LOG_VALUE_CHARS)
        self.assertEqual(guard.cap_logged({"points": 8, "comments": "ok", "ids": [1, "b"]}),
                         {"points": 8, "comments": "ok", "ids": [1, "b"]})
        self.assertEqual(guard.logged_changes(None), None)
        self.assertEqual(guard.logged_changes([]), [])


class TestPostPolicy(GuardTestCase):
    """One fixed GraphQL mutation, the only non-REST request this program can send; pre-read
    and read-back are the REST assignment object, whose post_manually is always serialised."""

    ARGS = ["post-policy", "--course-id", "12", "--assignment-id", "22", "manual"]
    ASSIGNMENT = {"id": 22, "name": "Essay 1", "post_manually": False}
    ACCEPTED = {"data": {"setAssignmentPostPolicy": {"postPolicy": {"postManually": True}}}}

    def run_switch(self, after, graphql=None):
        responses = [FakeResponse(payload=self.ASSIGNMENT),
                     FakeResponse(payload=self.ACCEPTED if graphql is None else graphql),
                     FakeResponse(payload=after)]
        with mock.patch("urllib.request.urlopen", side_effect=responses) as opened:
            code, out = self.run_main(self.ARGS + ["--yes", "-o", "json"])
        return code, out, opened

    def test_the_switch_sends_the_fixed_document_and_reads_the_assignment_back(self):
        code, out, opened = self.run_switch(dict(self.ASSIGNMENT, post_manually=True))
        self.assertEqual(code, 0, self.last_stderr)
        evidence = json.loads(out)
        self.assertEqual(evidence["verification"], "passed")
        self.assertEqual(evidence["verb"], "POST-POLICY")
        self.assertEqual(evidence["url"], "https://" + HOST + "/api/graphql")
        self.assertEqual(evidence["changes"], [
            {"field": "post_manually", "read_field": "post_manually", "requested": True,
             "before": False, "after": True, "match": True}])
        self.assertEqual(evidence["target"]["assignment_name"], "Essay 1")
        requests = [call[0][0] for call in opened.call_args_list]
        self.assertEqual([r.get_method() for r in requests], ["GET", "POST", "GET"])
        self.assertEqual(requests[1].full_url, "https://" + HOST + "/api/graphql")
        self.assertEqual(json.loads(requests[1].data.decode("utf-8")),
                         {"query": guard.POST_POLICY_MUTATION,
                          "variables": {"id": "22", "manual": True}})
        self.assertTrue(requests[0].full_url.endswith("/api/v1/courses/12/assignments/22"))
        self.assertEqual(requests[0].full_url, requests[2].full_url)
        self.assertNotIn(TOKEN, out)
        self.assertNotIn(TOKEN, self.log_text())

    def test_automatic_sends_false(self):
        args = self.ARGS[:-1] + ["automatic"]
        responses = [FakeResponse(payload=dict(self.ASSIGNMENT, post_manually=True)),
                     FakeResponse(payload=self.ACCEPTED), FakeResponse(payload=self.ASSIGNMENT)]
        with mock.patch("urllib.request.urlopen", side_effect=responses) as opened:
            code, out = self.run_main(args + ["--yes", "-o", "json"])
        self.assertEqual(code, 0, self.last_stderr)
        sent = json.loads(opened.call_args_list[1][0][0].data.decode("utf-8"))
        self.assertEqual(sent["variables"], {"id": "22", "manual": False})

    def test_a_graphql_error_is_a_refusal_with_the_message_and_no_read_back(self):
        code, _, opened = self.run_switch(
            self.ASSIGNMENT,
            graphql={"errors": [{"message": "Anonymous assignments must be manually posted"}]})
        self.assertEqual(code, 2)
        self.assertIn("Anonymous assignments must be manually posted", self.last_stderr)
        self.assertEqual(opened.call_count, 2)              # pre-read, mutation; no read-back
        refusal = [r for r in self.log_lines() if r.get("event") == "refusal"][-1]
        self.assertEqual(refusal["confirmation"], "refused-by-canvas")
        self.assertEqual(refusal["verb"], "POST-POLICY")

    def test_a_read_back_still_showing_the_old_policy_is_uncertain(self):
        code, _, _ = self.run_switch(self.ASSIGNMENT)     # post_manually still False
        self.assertEqual(code, 3)
        self.assertIn("WRITE STATUS UNCERTAIN", self.last_stderr)
        self.assertIn("post_manually", self.last_stderr)

    def test_a_read_back_without_the_field_is_uncertain(self):
        code, _, _ = self.run_switch({"id": 22, "name": "Essay 1"})
        self.assertEqual(code, 3)
        self.assertIn("exposed none", self.last_stderr)

    def test_a_dry_run_sends_nothing_and_shows_the_document(self):
        with mock.patch("urllib.request.urlopen") as opened:
            code, out = self.run_main(self.ARGS + ["--dry-run", "-o", "json"])
        self.assertEqual(code, 0, self.last_stderr)
        opened.assert_not_called()
        evidence = json.loads(out)
        self.assertEqual(evidence["verification"], "not-run")
        self.assertEqual(evidence["body"]["query"], guard.POST_POLICY_MUTATION)
        self.assertEqual(evidence["body"]["variables"], {"id": "22", "manual": True})
        self.assertEqual(evidence["url"], "https://" + HOST + "/api/graphql")

    def test_without_a_terminal_or_yes_it_is_refused_before_any_request(self):
        with mock.patch("urllib.request.urlopen") as opened:
            code, _ = self.run_main(self.ARGS)
        self.assertEqual(code, 2)
        opened.assert_not_called()
        self.assertIn("refused-no-tty", self.log_text())

    def test_ids_are_validated_before_any_request(self):
        with mock.patch("urllib.request.urlopen") as opened:
            code, _ = self.run_main(["post-policy", "--course-id", "12", "--assignment-id",
                                     "22; drop", "manual", "--yes"])
        self.assertEqual(code, 2)
        opened.assert_not_called()
        self.assertIn("assignment id must be a positive Canvas numeric ID", self.last_stderr)

    def test_post_cannot_reach_the_graphql_endpoint(self):
        """normalise_path prefixes api/v1/ to everything, so the model's post verb lands on a
        REST 404, never on GraphQL; only the graphql keyword builds that URL."""
        for spelling in ("api/graphql", "/api/graphql", "graphql"):
            self.assertTrue(guard.canvas_url(HOST, spelling).startswith(
                "https://" + HOST + "/api/v1/"), spelling)
        self.assertEqual(guard.canvas_url(HOST, "ignored", graphql=True),
                         "https://" + HOST + "/api/graphql")


class TestHideGrades(GuardTestCase):
    """The second fixed GraphQL mutation: hide named students' posted grades. Canvas runs it
    as a job, so the read-back polls each student's posted_at until it is null."""

    ARGS = ["hide-grades", "--course-id", "12", "--assignment-id", "22",
            "--student-id", "4", "--student-id", "5"]
    ACCEPTED = {"data": {"hideAssignmentGrades": {"progress": {"state": "queued"}}}}

    def setUp(self):
        GuardTestCase.setUp(self)
        patcher = mock.patch.object(guard.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def listing(self, four, five="2026-11-07T05:10:53Z"):
        return FakeResponse(payload=[{"user_id": 4, "posted_at": four},
                                     {"user_id": 5, "posted_at": five}])

    def run_hide(self, responses, extra=("--yes", "-o", "json")):
        with mock.patch("urllib.request.urlopen", side_effect=responses) as opened:
            code, out = self.run_main(self.ARGS + list(extra))
        return code, out, opened

    def test_the_hide_sends_the_fixed_document_and_reads_posted_at_back(self):
        code, out, opened = self.run_hide([self.listing("2026-11-07T05:10:53Z"),
                                           FakeResponse(payload=self.ACCEPTED),
                                           self.listing(None, None)])
        self.assertEqual(code, 0, self.last_stderr)
        evidence = json.loads(out)
        self.assertEqual((evidence["verb"], evidence["verification"]), ("HIDE-GRADES", "passed"))
        self.assertEqual([row["match"] for row in evidence["changes"]], [True, True])
        requests = [call[0][0] for call in opened.call_args_list]
        self.assertEqual([r.get_method() for r in requests], ["GET", "POST", "GET"])
        self.assertEqual(requests[1].full_url, "https://" + HOST + "/api/graphql")
        self.assertEqual(json.loads(requests[1].data.decode("utf-8")),
                         {"query": guard.HIDE_GRADES_MUTATION,
                          "variables": {"id": "22", "students": ["4", "5"]}})
        self.assertIn("/api/v1/courses/12/students/submissions?assignment_ids[]=22"
                      "&student_ids[]=4&student_ids[]=5", requests[0].full_url)
        self.sleep.assert_not_called()
        self.assertNotIn(TOKEN, self.log_text())

    def test_the_read_back_waits_for_canvas_to_finish_the_job(self):
        code, _, opened = self.run_hide([self.listing("x"), FakeResponse(payload=self.ACCEPTED),
                                         self.listing(None), self.listing(None, None)])
        self.assertEqual(code, 0, self.last_stderr)
        self.assertEqual(opened.call_count, 4)
        self.sleep.assert_called_once_with(guard.HIDE_WAITS[0])

    def test_a_grade_still_posted_after_every_wait_is_uncertain(self):
        polls = [self.listing(None) for _ in range(len(guard.HIDE_WAITS) + 1)]
        code, _, _ = self.run_hide([self.listing("x"), FakeResponse(payload=self.ACCEPTED)] + polls)
        self.assertEqual(code, 3)
        self.assertIn("student(s) 5", self.last_stderr)

    def test_a_student_missing_from_the_read_back_is_uncertain(self):
        missing = FakeResponse(payload=[{"user_id": 4, "posted_at": None}])
        polls = [missing] * (len(guard.HIDE_WAITS) + 1)
        code, _, _ = self.run_hide([self.listing("x"), FakeResponse(payload=self.ACCEPTED)] + polls)
        self.assertEqual(code, 3)

    def test_a_graphql_error_is_a_refusal_with_no_read_back(self):
        code, _, opened = self.run_hide([self.listing("x"),
                                         FakeResponse(payload={"errors": [{"message": "denied"}]})])
        self.assertEqual(code, 2)
        self.assertIn("denied", self.last_stderr)
        self.assertEqual(opened.call_count, 2)

    def test_a_dry_run_sends_nothing_and_shows_the_document(self):
        with mock.patch("urllib.request.urlopen") as opened:
            code, out = self.run_main(self.ARGS + ["--dry-run", "-o", "json"])
        self.assertEqual(code, 0, self.last_stderr)
        opened.assert_not_called()
        self.assertEqual(json.loads(out)["body"]["query"], guard.HIDE_GRADES_MUTATION)

    def test_bad_student_lists_are_refused_before_any_request(self):
        for students in (["4; x"], ["4", "4"], [str(n) for n in range(1, 52)], ["\u0661\u0662"]):
            argv = ["hide-grades", "--course-id", "12", "--assignment-id", "22", "--yes"]
            for student in students:
                argv += ["--student-id", student]
            with self.subTest(students=students[:3]):
                with mock.patch("urllib.request.urlopen") as opened:
                    code, _ = self.run_main(argv)
                self.assertEqual(code, 2)
                opened.assert_not_called()


class TestFixedProductionConfig(GuardTestCase):
    """The host and audit destination are fixed outside the agent-controlled arguments."""

    def no_keychain(self):
        def explode():
            raise AssertionError("the credential store was touched before the refusal")
        return mock.patch.object(guard, "read_token", explode)

    def no_network(self):
        def explode(*args, **kwargs):
            raise AssertionError("a request was made before the refusal")
        return mock.patch("urllib.request.urlopen", side_effect=explode)

    def test_no_configured_host_refuses_a_real_request(self):
        self.pin_config(self.temp_config())                  # path does not exist
        with self.no_keychain(), self.no_network():
            code, _ = self.run_argv(["get", "courses"])
        self.assertEqual(code, 2)
        self.assertIn("no Canvas configuration", self.last_stderr)
        self.assertEqual([line for line in self.log_lines() if line["event"] == "request"], [])

    def test_the_fixed_host_and_log_are_used(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload={"id": 1})
            code, _ = self.run_argv(["get", "courses/1"])
        self.assertEqual(code, 0)
        self.assertTrue(urlopen.call_args[0][0].full_url.startswith("https://" + HOST + "/"),
                        urlopen.call_args[0][0].full_url)
        self.assertTrue(self.log_lines())

    def test_a_group_writable_config_is_refused(self):
        os.chmod(self.config_path, 0o620)
        with self.no_keychain(), self.no_network():
            code, _ = self.run_argv(["get", "courses"])
        self.assertEqual(code, 2)
        self.assertIn("not writable by group or others", self.last_stderr)

    def test_a_symlinked_config_is_refused(self):
        link = os.path.join(self.state_dir, "config-link.json")
        os.symlink(self.config_path, link)
        self.pin_config(link)
        with self.no_keychain(), self.no_network():
            code, _ = self.run_argv(["get", "courses"])
        self.assertEqual(code, 2)
        self.assertIn("regular file, not a link", self.last_stderr)

    def test_a_group_writable_config_directory_is_refused(self):
        os.chmod(self.state_dir, 0o770)
        with self.no_keychain(), self.no_network():
            code, _ = self.run_argv(["get", "courses"])
        self.assertEqual(code, 2)
        self.assertIn("configuration directory", self.last_stderr)
        self.assertIn("not writable by group or others", self.last_stderr)

    def test_an_unknown_profile_is_refused(self):
        self.pin_config(self.temp_config(HOST, profile="not-a-profile"))
        with self.no_keychain(), self.no_network():
            code, _ = self.run_argv(["get", "courses"])
        self.assertEqual(code, 2)
        self.assertIn("unsupported policy profile", self.last_stderr)

    def test_the_level_2_profile_keeps_level_1_available(self):
        self.pin_config(self.temp_config(HOST, profile="level-2"))
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload={"id": 1})
            code, _ = self.run_argv(["get", "courses/1"])
        self.assertEqual(code, 0)


class TestTrustedInterpreter(GuardTestCase):
    """The guard proves its own file is root-owned; the interpreter executing that file has to
    clear the same bar, or PATH still chooses the code that reads the keychain."""

    def test_a_user_owned_interpreter_is_refused(self):
        fake = os.path.join(self.state_dir, "python3")
        with open(fake, "w"):
            pass
        os.chmod(fake, 0o755)
        with mock.patch.object(guard.sys, "executable", fake):
            with self.assertRaises(guard.GuardError) as caught:
                guard.trusted_interpreter()
        self.assertIn("Python interpreter", str(caught.exception))

    def test_a_root_owned_interpreter_is_accepted(self):
        with mock.patch.object(guard.sys, "executable", "/bin/sh"):
            self.assertEqual(guard.trusted_interpreter(), os.path.realpath("/bin/sh"))

    def test_an_unset_interpreter_is_refused(self):
        with mock.patch.object(guard.sys, "executable", ""):
            with self.assertRaises(guard.GuardError) as caught:
                guard.trusted_interpreter()
        self.assertIn("sys.executable", str(caught.exception))

    def test_provenance_checks_the_interpreter_when_the_config_is_the_installed_one(self):
        """check_provenance runs before read_token and before the network; the interpreter
        check has to sit inside it, not beside it."""
        fake = os.path.join(self.state_dir, "python3")
        with open(fake, "w"):
            pass
        os.chmod(fake, 0o755)
        with mock.patch.object(guard, "INSTALLED_CONFIG_PATH", guard.CONFIG_PATH), \
                mock.patch.object(guard, "installed_guard_file", lambda: "/bin/sh"), \
                mock.patch.object(guard.sys, "executable", fake):
            with self.assertRaises(guard.GuardError) as caught:
                guard.check_provenance()
        self.assertIn("Python interpreter", str(caught.exception))

    def test_both_programs_name_an_absolute_interpreter(self):
        root = os.path.dirname(os.path.abspath(__file__))
        for name in ("canvas_api_guard.py", os.path.join("level2", "canvas_api_operations.py")):
            with open(os.path.join(root, name)) as handle:
                first = handle.readline().strip()
            self.assertEqual(first, "#!/usr/bin/python3", name)


class TestPathNormalisation(GuardTestCase):
    def test_all_three_forms_normalise_to_one(self):
        for given in ("/api/v1/courses/123", "api/v1/courses/123", "courses/123",
                      "/courses/123", "courses/123/"):
            self.assertEqual(guard.normalise_path(given), "/api/v1/courses/123")

    def test_query_strings_are_preserved(self):
        self.assertEqual(guard.normalise_path("courses/1/students?per_page=100"),
                         "/api/v1/courses/1/students?per_page=100")

    def test_empty_and_whitespace_paths_are_refused(self):
        for bad in ("", "   ", "courses/1 2", "courses\\1"):
            with self.assertRaises(guard.GuardError):
                guard.normalise_path(bad)

    def test_percent_encoding_in_the_path_is_refused_but_allowed_in_query(self):
        with self.assertRaises(guard.GuardError):
            guard.normalise_path("accounts%2f1/users")
        with self.assertRaises(guard.GuardError):
            guard.normalise_path("developer_keys%2f1")
        # Percent-encoding in query string is allowed
        self.assertEqual(guard.normalise_path("courses/1?search_term=a%20b"),
                         "/api/v1/courses/1?search_term=a%20b")


class TestOutOfScopePaths(GuardTestCase):
    """Account administration and developer keys are outside a faculty pilot. Refused for every
    verb, reads included, because that needs no judgement about which are dangerous."""

    def test_an_account_path_is_refused_on_read(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["get", "accounts/1/users"])
        self.assertEqual(code, 2)
        self.assertIn("outside its scope", self.last_stderr)
        urlopen.assert_not_called()

    def test_an_account_path_is_refused_on_write(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["post", "accounts/1/courses", "-d", "{}", "--yes"])
        self.assertEqual(code, 2)
        urlopen.assert_not_called()

    def test_a_developer_key_path_is_refused(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["get", "developer_keys"])
        self.assertEqual(code, 2)
        urlopen.assert_not_called()

    def test_a_course_path_naming_accounts_further_down_is_allowed(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload={"id": 1})
            code, _ = self.run_main(["get", "courses/1/accounts"])
        self.assertEqual(code, 0)

    def test_the_refusal_happens_before_any_network_or_log_line(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["get", "accounts/1"])
        self.assertEqual(code, 2)
        urlopen.assert_not_called()
        self.assertEqual([line for line in self.log_lines() if line.get("event") == "read"], [])

    def test_percent_encoded_account_path_is_refused(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["get", "accounts%2f1/users"])
        self.assertEqual(code, 2)
        urlopen.assert_not_called()

    def test_percent_encoded_developer_key_path_is_refused(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["get", "developer_keys%2f1"])
        self.assertEqual(code, 2)
        urlopen.assert_not_called()

    def test_percent_encoding_in_query_string_is_allowed(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload=[{"id": 1}])
            code, _ = self.run_main(["get", "courses/1?search_term=a%20b"])
        self.assertEqual(code, 0)
        urlopen.assert_called_once()

    def test_a_refused_read_leaves_exactly_one_refusal_record(self):
        """I4: docs/IT-REVIEW.md presents the account refusal as a security control; a control
        that leaves no trace is weaker than that implies."""
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["get", "accounts/1/users"])
        self.assertEqual(code, 2)
        urlopen.assert_not_called()
        refusals = [line for line in self.log_lines() if line["event"] == "refusal"]
        self.assertEqual(len(refusals), 1)
        self.assertEqual(refusals[0]["kind"], "read")
        self.assertIn("refused", refusals[0]["confirmation"])

    def test_a_refused_write_leaves_exactly_one_refusal_record(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["post", "accounts/1/courses", "-d", "{}", "--yes"])
        self.assertEqual(code, 2)
        urlopen.assert_not_called()
        refusals = [line for line in self.log_lines() if line["event"] == "refusal"]
        self.assertEqual(len(refusals), 1)
        self.assertEqual(refusals[0]["kind"], "write")
        self.assertIn("refused", refusals[0]["confirmation"])

    def test_a_refused_percent_encoded_path_leaves_exactly_one_refusal_record(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["get", "courses/1/pages%2fsyllabus"])
        self.assertEqual(code, 2)
        urlopen.assert_not_called()
        refusals = [line for line in self.log_lines() if line["event"] == "refusal"]
        self.assertEqual(len(refusals), 1)
        self.assertIn("percent", refusals[0]["confirmation"])

    def test_a_scheme_refusal_still_leaves_no_log_line_at_all(self):
        """Every other normalise_path refusal - a scheme, a host, '..', whitespace - is a
        malformed argument, not a scoped-path or percent-encoding refusal, and stays unlogged,
        as TestHostPinning.test_the_verb_refuses_before_any_log_line_is_written already covers."""
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["get", "https://evil.example.com/api/v1/courses/1"])
        self.assertEqual(code, 2)
        urlopen.assert_not_called()
        self.assertEqual(self.log_lines(), [])


class TestConfirmation(GuardTestCase):
    def test_a_write_without_a_tty_and_without_yes_is_refused(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload={"id": 7, "grade": "88",
                                                          "entered_grade": "88",
                                                          "score": 88.0, "entered_score": 88.0})
            code, output = self.run_main(
                ["put", "courses/1/assignments/2/submissions/3",
                 "-d", '{"submission": {"posted_grade": 95}}'])
        self.assertEqual(code, 2)
        self.assertNotIn("confirmation:  yes-flag", output)
        self.assertIn("stdin is not a terminal", self.last_stderr)
        self.assertIn("pass --yes", self.last_stderr)
        requests = [line for line in self.log_lines() if line["event"] == "request"]
        self.assertEqual(requests, [])          # not even the pre-read was sent

    def test_the_refusal_precedes_the_keychain_and_every_network_call(self):
        """The property this tool exists for, demonstrable with no token and no account."""
        def no_keychain():
            raise AssertionError("the keychain was touched before the refusal")

        def no_network(*args, **kwargs):
            raise AssertionError("a request was made before the refusal")

        with mock.patch.object(guard, "read_token", no_keychain), \
                mock.patch("urllib.request.urlopen", side_effect=no_network):
            for verb, extra in (("post", ["-d", "{}"]), ("put", ["-d", "{}"]),
                                ("patch", ["-d", "{}"]), ("delete", [])):
                code, _ = self.run_main([verb, "courses/1/assignments/2"] + extra)
                self.assertEqual(code, 2, verb)
        events = [(line["event"], line["confirmation"]) for line in self.log_lines()]
        self.assertEqual(events, [("refusal", "refused-no-tty")] * 4)

    def test_the_yes_flag_is_recorded_as_the_confirmation_mode(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload={"id": 3, "grade": "95",
                                                          "entered_grade": "95",
                                                          "score": 95.0, "entered_score": 95.0})
            code, _ = self.run_main(
                ["put", "courses/1/assignments/2/submissions/3", "--yes",
                 "-d", '{"submission": {"posted_grade": 95}}'])
        self.assertEqual(code, 0)
        writes = [line for line in self.log_lines()
                  if line["event"] == "request" and line["kind"] == "write"]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["confirmation"], "yes-flag")

    def test_a_human_at_a_tty_is_recorded_as_human_tty(self):
        with mock.patch("urllib.request.urlopen") as urlopen, \
                mock.patch.object(guard, "input", create=True, return_value="yes"):
            urlopen.return_value = FakeResponse(payload={"id": 3, "grade": "95",
                                                          "entered_grade": "95",
                                                          "score": 95.0, "entered_score": 95.0})
            code, _ = self.run_main(
                ["put", "courses/1/assignments/2/submissions/3",
                 "-d", '{"submission": {"posted_grade": 95}}'], stdin_is_tty=True)
        self.assertEqual(code, 0)
        writes = [line for line in self.log_lines()
                  if line["event"] == "request" and line["kind"] == "write"]
        self.assertEqual(writes[0]["confirmation"], "human-tty")

    def test_a_read_needs_no_confirmation(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload={"id": 1})
            code, _ = self.run_main(["get", "courses/1"])
        self.assertEqual(code, 0)

    def test_json_output_keeps_the_confirmation_preamble_off_stdout(self):
        """Under -o json stdout is machine-read: the preamble a person needs goes to stderr."""
        graded = {"id": 3, "grade": "95", "entered_grade": "95", "score": 95.0,
                  "entered_score": 95.0}
        responses = [FakeResponse(payload=dict(graded, grade="60", entered_grade="60",
                                               score=60.0, entered_score=60.0)),
                     FakeResponse(payload=graded), FakeResponse(payload=graded)]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, output = self.run_main(
                ["put", "courses/1/assignments/2/submissions/3", "--yes", "-o", "json",
                 "-d", '{"submission": {"posted_grade": 95}}'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["verification"], "passed")
        self.assertIn("about to PUT", self.last_stderr)
        self.assertIn("requested changes", self.last_stderr)
        self.assertIn("confirmation: --yes was passed explicitly", self.last_stderr)

    def test_text_output_still_shows_the_preamble_on_stdout(self):
        graded = {"id": 3, "grade": "95", "entered_grade": "95", "score": 95.0,
                  "entered_score": 95.0}
        with mock.patch("urllib.request.urlopen",
                        side_effect=[FakeResponse(payload=graded)] * 3):
            code, output = self.run_main(
                ["put", "courses/1/assignments/2/submissions/3", "--yes", "-o", "text",
                 "-d", '{"submission": {"posted_grade": 95}}'])
        self.assertEqual(code, 0)
        self.assertIn("about to PUT", output)
        self.assertIn("confirmation: --yes was passed explicitly", output)


class TestLogBeforeRequest(GuardTestCase):
    def test_the_write_request_line_is_on_disk_before_urlopen_is_called(self):
        seen = {}

        def inspect_the_log(request, timeout=None):
            if request.get_method() != "PUT":
                return FakeResponse(payload={"id": 3, "grade": "60", "score": 60.0})
            # runs INSIDE urlopen: whatever is in the log now was written beforehand
            seen["lines"] = self.log_lines()
            raise OSError("no network in tests")

        with mock.patch("urllib.request.urlopen", side_effect=inspect_the_log):
            code, _ = self.run_main(["put", "courses/1/assignments/2/submissions/3", "--yes",
                                     "-d", '{"submission": {"posted_grade": 95}}'])
        self.assertEqual(code, 3)          # a transport failure on a write may have applied it
        self.assertEqual([line["event"] for line in seen["lines"]], ["read", "request"])
        self.assertEqual(seen["lines"][-1]["verb"], "PUT")
        self.assertEqual(seen["lines"][-1]["path"], "/api/v1/courses/1/assignments/2/submissions/3")
        self.assertEqual(seen["lines"][-1]["request_body"], {"submission": {"posted_grade": 95}})

    def test_a_failed_write_still_leaves_its_request_line(self):
        responses = [FakeResponse(payload={"id": 3, "grade": "60", "score": 60.0}),
                     OSError("no network in tests")]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, _ = self.run_main(["put", "courses/1/assignments/2/submissions/3", "--yes",
                                     "-d", '{"submission": {"posted_grade": 95}}'])
        self.assertEqual(code, 3)
        events = [(line["event"], line.get("verb")) for line in self.log_lines()]
        self.assertEqual(events, [("read", "GET"), ("request", "PUT"), ("response", "PUT"),
                                  ("evidence", "PUT")])
        self.assertFalse(self.log_lines()[2]["ok"])
        self.assertEqual(self.log_lines()[2]["error"], "OSError")

    def test_a_read_is_one_line_written_after_the_response(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload={"id": 1})
            code, _ = self.run_main(["get", "courses/1"])
        self.assertEqual(code, 0)
        lines = self.log_lines()
        self.assertEqual([line["event"] for line in lines], ["read"])
        self.assertEqual(lines[0]["verb"], "GET")
        self.assertEqual(lines[0]["path"], "/api/v1/courses/1")
        self.assertEqual(lines[0]["status"], 200)
        self.assertTrue(lines[0]["ok"])
        self.assertEqual(lines[0]["bytes"], len(json.dumps({"id": 1})))
        self.assertNotIn("timing_ms", self.log_text())

    def test_a_write_keeps_its_three_lines_and_its_read_backs_keep_one_each(self):
        graded = {"id": 3, "user_id": 3, "grade": "95", "entered_grade": "95",
                  "score": 95.0, "entered_score": 95.0}
        responses = [FakeResponse(payload=dict(graded, grade="60", entered_grade="60",
                                               score=60.0, entered_score=60.0)),
                     FakeResponse(payload=graded), FakeResponse(payload=graded)]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, _ = self.run_main(["put", "courses/1/assignments/2/submissions/3", "--yes",
                                     "-d", '{"submission": {"posted_grade": 95}}'])
        self.assertEqual(code, 0)
        self.assertEqual([(line["event"], line["verb"]) for line in self.log_lines()],
                         [("read", "GET"), ("request", "PUT"), ("response", "PUT"),
                          ("read", "GET"), ("evidence", "PUT")])

    def test_the_log_file_and_its_directory_are_created_private(self):
        """The fixed audit path is created with private directory and file modes."""
        parent = tempfile.mkdtemp(prefix="cag-test-logdir-")
        self.addCleanup(shutil.rmtree, parent, True)
        directory = os.path.join(parent, "sub")
        log_path = os.path.join(directory, "audit.jsonl")
        with mock.patch.object(guard, "DEFAULT_LOG", log_path), \
                mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload={"id": 1})
            code, _ = self.run_argv(["get", "courses/1"])
        self.assertEqual(code, 0)
        self.assertEqual(os.stat(log_path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(directory).st_mode & 0o777, 0o700)

    def test_an_insecure_existing_log_is_refused(self):
        os.chmod(self.log_path, 0o644)
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["get", "courses/1"])
        self.assertEqual(code, 2)
        self.assertIn("mode 0600", self.last_stderr)
        urlopen.assert_not_called()

    def test_a_symlinked_audit_directory_is_refused(self):
        parent = tempfile.mkdtemp(prefix="cag-test-loglink-")
        self.addCleanup(shutil.rmtree, parent, True)
        real_dir = os.path.join(parent, "real")
        link_dir = os.path.join(parent, "link")
        os.mkdir(real_dir, 0o700)
        os.symlink(real_dir, link_dir)
        with mock.patch.object(guard, "DEFAULT_LOG", os.path.join(link_dir, "audit.jsonl")), \
                mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_argv(["get", "courses/1"])
        self.assertEqual(code, 2)
        self.assertIn("real directory", self.last_stderr)
        urlopen.assert_not_called()


class TestTokenIsNeverExposed(GuardTestCase):
    def test_the_token_is_absent_from_the_log_and_from_stdout(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload={"id": 3, "grade": "95",
                                                          "entered_grade": "95",
                                                          "score": 95.0, "entered_score": 95.0})
            code, output = self.run_main(
                ["put", "courses/1/assignments/2/submissions/3", "--yes",
                 "-d", '{"submission": {"posted_grade": 95}}'])
        self.assertEqual(code, 0)
        self.assertNotIn(TOKEN, self.log_text())
        self.assertNotIn(TOKEN, output)
        # the token did reach the header of the request that was actually sent
        sent = urlopen.call_args[0][0]
        self.assertEqual(sent.get_header("Authorization"), "Bearer " + TOKEN)

    def test_dry_run_redacts_the_header_and_never_reads_the_token(self):
        def explode():
            raise AssertionError("--dry-run must not read the token")

        with mock.patch.object(guard, "read_token", explode):
            code, output = self.run_main(
                ["put", "courses/1/assignments/2/submissions/3", "--dry-run",
                 "-d", '{"submission": {"posted_grade": 95}}'])
        self.assertEqual(code, 0)
        self.assertIn("Authorization: Bearer <redacted>", output)
        self.assertNotIn(TOKEN, output)
        self.assertNotIn(TOKEN, self.log_text())


class TestDryRunOutput(GuardTestCase):
    """Under -o json stdout is machine-read, so a dry run is one JSON object there too - not
    four lines of prose in front of one. Text output is for a person and does not change."""

    def test_a_json_dry_run_is_one_object_and_never_reads_the_token(self):
        def explode():
            raise AssertionError("--dry-run must not read the token")

        with mock.patch.object(guard, "read_token", explode), \
                mock.patch("urllib.request.urlopen") as urlopen:
            code, output = self.run_main(
                ["put", "courses/1/assignments/2/submissions/3", "--dry-run", "-o", "json",
                 "-d", '{"submission": {"posted_grade": 95}}'])
        self.assertEqual(code, 0)
        urlopen.assert_not_called()
        shown = json.loads(output)                       # the whole of stdout, once
        self.assertIs(shown["dry_run"], True)
        self.assertEqual(shown["method"], "PUT")
        self.assertEqual(shown["url"],
                         "https://" + HOST + "/api/v1/courses/1/assignments/2/submissions/3")
        self.assertEqual(shown["headers"]["Authorization"], guard.REDACTED)
        self.assertEqual(shown["body"], {"submission": {"posted_grade": 95}})
        self.assertNotIn(TOKEN, output)
        self.assertNotIn(TOKEN, self.log_text())

    def test_a_json_dry_run_read_is_one_object_too(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, output = self.run_main(["get", "courses/1", "--dry-run", "-o", "json"])
        self.assertEqual(code, 0)
        urlopen.assert_not_called()
        self.assertEqual(json.loads(output)["method"], "GET")

    def test_the_text_dry_run_is_unchanged(self):
        with mock.patch("urllib.request.urlopen"):
            code, output = self.run_main(["get", "courses/1", "--dry-run", "-o", "text"])
        self.assertEqual(code, 0)
        self.assertIn("DRY RUN - nothing is sent and no token is read", output)
        self.assertIn("  header   Authorization: Bearer <redacted>", output)
        self.assertIn("  body     (none)", output)


class TestDryRunSendsNothing(GuardTestCase):
    def test_every_verb_runs_under_dry_run_without_touching_the_network(self):
        def never(*args, **kwargs):
            raise AssertionError("--dry-run made a network call")

        cases = [["get", "courses/1"],
                 ["post", "courses/1/assignments", "-d", '{"assignment": {"name": "Lab"}}'],
                 ["put", "courses/1/assignments/2", "-d", '{"assignment": {"name": "Lab"}}'],
                 ["patch", "courses/1/assignments/2", "-d", '{"assignment": {"name": "L"}}'],
                 ["delete", "courses/1/assignments/2"]]
        with mock.patch("urllib.request.urlopen", side_effect=never):
            for case in cases:
                code, output = self.run_main(case + ["--dry-run"])
                self.assertEqual(code, 0, case)
                self.assertIn("DRY RUN", output)
                self.assertIn("https://" + HOST + "/api/v1/", output)
        for line in self.log_lines():
            if line["event"] == "request":
                self.assertTrue(line["dry_run"])


class TestEvidence(GuardTestCase):
    def test_put_reports_before_and_after_and_whether_they_match(self):
        student = {"id": 3, "name": "Student Example"}
        graded = {"id": 3, "user_id": 3, "user": student, "grade": "95",
                  "entered_grade": "95", "score": 95.0, "entered_score": 95.0,
                  "excused": False, "workflow_state": "graded"}
        ungraded = dict(graded, grade="60", entered_grade="60", score=60.0,
                        entered_score=60.0)
        responses = [FakeResponse(payload=ungraded),                       # before
                     FakeResponse(payload=dict(graded, user=None)),        # the write
                     FakeResponse(payload=graded)]                         # read-back
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, output = self.run_main(
                ["put", "courses/1/assignments/2/submissions/3", "--yes",
                 "-d", '{"submission": {"posted_grade": 95}}'])
        self.assertEqual(code, 0)
        self.assertIn("posted_grade (read entered_score)", output)
        self.assertIn("60.0 -> 95.0", output)
        self.assertIn("match: True", output)
        self.assertIn("Student Example", output)
        evidence = [line for line in self.log_lines() if line["event"] == "evidence"][-1]
        self.assertEqual(evidence["target"], {"student_name": "Student Example", "user_id": 3})
        self.assertEqual(evidence["verification"], "passed")

    def test_pass_fail_grades_match_canvas_complete_incomplete(self):
        """Canvas records posted_grade "pass"/"fail" as entered_grade "complete"/"incomplete"."""
        self.assertTrue(guard.compare_fields({"submission": {"posted_grade": "pass"}}, {},
                                             {"entered_grade": "complete"})[0]["match"])
        self.assertTrue(guard.compare_fields({"submission": {"posted_grade": "fail"}}, {},
                                             {"entered_grade": "incomplete"})[0]["match"])
        self.assertFalse(guard.compare_fields({"submission": {"posted_grade": "pass"}}, {},
                                              {"entered_grade": "incomplete"})[0]["match"])

    def test_clearing_a_grade_is_proved_by_a_null_read_back_and_only_by_that(self):
        """posted_grade "" clears a grade; Canvas then returns entered_grade and grade as null."""
        self.assertTrue(guard.matches("", None))
        self.assertTrue(guard.matches(" ", ""))
        self.assertFalse(guard.matches("", "18"))
        held = {"id": 3, "user_id": 3, "grade": "18", "entered_grade": "18", "score": 18.0,
                "entered_score": 18.0, "excused": False}
        cleared = dict(held, grade=None, entered_grade=None, score=None, entered_score=None)
        for after, code in ((cleared, 0), (held, 3)):          # a clear Canvas ignored stays a mismatch
            with mock.patch("urllib.request.urlopen",
                            side_effect=[FakeResponse(payload=held), FakeResponse(payload=cleared),
                                         FakeResponse(payload=after)]):
                result, _ = self.run_main(["put", "courses/1/assignments/2/submissions/3", "--yes",
                                           "-d", '{"submission": {"posted_grade": ""}}'])
            self.assertEqual(result, code)

    def test_before_and_after_are_read_from_the_same_field(self):
        """The before object may lack the field the after object proved the grade with;
        honestly report no before value rather than one read from a different field."""
        rows = guard.compare_fields({"submission": {"posted_grade": 95}},
                                    {"score": 60.0},
                                    {"entered_score": 95.0, "score": 95.0})
        self.assertEqual(rows[0]["read_field"], "entered_score")
        self.assertIsNone(rows[0]["before"])

    def test_a_numeric_posted_grade_is_proved_by_the_score_canvas_recorded(self):
        """Canvas rounds a score to two decimals; canvas-cli's verifyGradeReadBack allows it."""
        rows = guard.compare_fields({"submission": {"posted_grade": 95}},
                                    {"grade": "60", "score": 60.0, "entered_score": 60.0},
                                    {"grade": "95", "score": 94.999, "entered_score": 94.999})
        self.assertEqual(rows, [{"field": "posted_grade", "read_field": "entered_score",
                                 "requested": 95, "before": 60.0, "after": 94.999,
                                 "match": True}])

    def test_a_letter_posted_grade_is_proved_by_the_grade_canvas_recorded(self):
        rows = guard.compare_fields({"submission": {"posted_grade": "A-"}}, {},
                                    {"entered_grade": "a-", "grade": "a-", "score": 91.0})
        self.assertEqual(rows[0]["read_field"], "entered_grade")
        self.assertTrue(rows[0]["match"])

    def test_a_grade_canvas_did_not_record_is_still_a_mismatch(self):
        rows = guard.compare_fields({"submission": {"posted_grade": 95}}, {},
                                    {"grade": "60", "score": 60.0})
        self.assertFalse(rows[0]["match"])

    def test_submission_excuse_verifies_canvas_excused_response_field(self):
        responses = [FakeResponse(payload={"id": 3, "user_id": 3, "excused": False}),
                     FakeResponse(payload={"id": 3, "user_id": 3, "excused": True}),
                     FakeResponse(payload={"id": 3, "user_id": 3, "excused": True})]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, output = self.run_main(
                ["put", "courses/1/assignments/2/submissions/3", "--yes",
                 "-d", '{"submission": {"excuse": true}}'])
        self.assertEqual(code, 0)
        self.assertIn("false -> true", output.lower())

    def test_post_without_an_id_or_location_is_uncertain_and_nonzero(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(status=201, headers={}, payload={"ok": True})
            code, output = self.run_main(
                ["post", "courses/1/assignments", "--yes",
                 "-d", '{"assignment": {"name": "Lab 4"}}'])
        self.assertEqual(code, 3)
        self.assertIn("neither an id nor a usable Location header", output)
        self.assertIn("WRITE STATUS UNCERTAIN", output)

    def test_a_post_to_an_off_host_location_is_refused_and_uncertain(self):
        """The create was sent, so a Location pointing elsewhere is uncertain, not a refusal -
        and the guard reads back nothing at all rather than following it."""
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(
                status=201, headers={"Location": "https://evil.example.com/api/v1/x"},
                payload={"ok": True})
            code, output = self.run_main(
                ["post", "courses/1/assignments", "--yes",
                 "-d", '{"assignment": {"name": "Lab 4"}}'])
        self.assertEqual(code, 3)
        self.assertIn("WRITE STATUS UNCERTAIN", output)
        self.assertIn("evil.example.com", self.last_stderr)
        self.assertEqual(urlopen.call_count, 1)          # the POST, and nothing after it

    def test_a_post_whose_created_id_cannot_round_trip_is_uncertain_not_refused(self):
        """C1: created_object_id percent-encodes the created object's id (a Canvas slug can
        carry a non-ASCII character); the normalise_path % rule then refuses that read-back
        path. The write already happened, so this must be reported uncertain (exit 3, with an
        evidence record), never as an ordinary refusal (exit 2, nothing logged)."""
        responses = [FakeResponse(status=201, headers={},
                                  payload={"url": "café-notes", "page_id": 1})]
        with mock.patch("urllib.request.urlopen", side_effect=responses) as urlopen:
            code, output = self.run_main(
                ["post", "courses/1/pages", "--created-id", "url", "--yes",
                 "-d", '{"wiki_page": {"title": "x"}}'])
        self.assertEqual(code, 3)
        self.assertIn("WRITE STATUS UNCERTAIN", output)
        self.assertIn("read-back at", output)
        self.assertEqual(urlopen.call_count, 1)           # the POST, and nothing after it
        evidence = [line for line in self.log_lines() if line["event"] == "evidence"]
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]["verification"], "failed")

    def test_a_post_read_back_via_a_percent_encoded_location_header_is_uncertain_not_refused(self):
        """Same failure, reached through the Location-header fallback instead of --created-id."""
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(
                status=201,
                headers={"Location": "https://" + HOST + "/api/v1/courses/1/pages/caf%C3%A9"},
                payload={"ok": True})
            code, output = self.run_main(
                ["post", "courses/1/pages", "--yes", "-d", '{"wiki_page": {"title": "x"}}'])
        self.assertEqual(code, 3)
        self.assertIn("WRITE STATUS UNCERTAIN", output)
        self.assertEqual(urlopen.call_count, 1)
        evidence = [line for line in self.log_lines() if line["event"] == "evidence"]
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]["verification"], "failed")

    def rubric_create(self, read_back):
        """One create-rubric POST, with the exact body Level 2's rubric_body() builds."""
        operations = load_operations()
        body = operations.rubric_body({"title": "Lab rubric", "criteria": [
            {"description": "Craft", "points": 10,
             "ratings": [{"description": "Complete", "points": 10},
                         {"description": "Incomplete", "points": 0}]}]})
        body["rubric_association"] = {"association_type": "Assignment", "association_id": 1,
                                      "purpose": "grading", "use_for_grading": True}
        responses = [FakeResponse(status=201, payload={"rubric": {"id": 42}}),
                     FakeResponse(payload=read_back)]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            return self.run_main(["post", "courses/1/rubrics", "--yes", "-o", "json",
                                  "--created-id", "rubric.id", "-d", json.dumps(body)])

    CANVAS_RUBRIC = {"id": 42, "title": "Lab rubric", "free_form_criterion_comments": False,
                     "points_possible": 10,
                     "data": [{"id": "_1234", "description": "Craft", "points": 10,
                               "ratings": [{"description": "Complete", "points": 10},
                                           {"description": "Incomplete", "points": 0}]}]}

    def test_a_whole_create_rubric_body_verifies_on_the_leaves_canvas_exposes(self):
        code, output = self.rubric_create(self.CANVAS_RUBRIC)
        self.assertEqual(code, 0)
        rows = {row["field"]: row["match"] for row in json.loads(output)["changes"]}
        # ratings is an index-keyed hash now, so the guard descends into it: its leaves are
        # the same names as the criterion's, description and points
        self.assertEqual(rows, {"title": True, "description": None, "points": None,
                                "association_type": None, "purpose": None,
                                "association_id": None, "use_for_grading": None})

    def test_a_nested_leaf_the_created_object_happens_to_expose_still_fails_closed(self):
        """A criterion's "description" and a rubric's own top-level "description" are the same
        NAME. The rule is by name, so the collision is checked, and a contradiction fails."""
        code, output = self.rubric_create(dict(self.CANVAS_RUBRIC, description=None))
        self.assertEqual(code, 3)
        self.assertIn("WRITE STATUS UNCERTAIN: created object did not match requested "
                      "field(s): description", output)

    def test_post_reads_back_the_created_object_by_id(self):
        responses = [FakeResponse(status=201, payload={"id": 42, "name": "Lab 4"}),
                     FakeResponse(payload={"id": 42, "name": "Lab 4"})]
        with mock.patch("urllib.request.urlopen", side_effect=responses) as urlopen:
            code, output = self.run_main(
                ["post", "courses/1/assignments", "--yes",
                 "-d", '{"assignment": {"name": "Lab 4"}}'])
        self.assertEqual(code, 0)
        self.assertIn("Lab 4", output)
        self.assertEqual(urlopen.call_args[0][0].full_url,
                         "https://" + HOST + "/api/v1/courses/1/assignments/42")

    def test_post_can_read_back_a_documented_nested_create_response(self):
        responses = [FakeResponse(status=201, payload={"rubric": {"id": 42, "title": "Lab"}}),
                     FakeResponse(payload={"id": 42, "title": "Lab", "data": []})]
        with mock.patch("urllib.request.urlopen", side_effect=responses) as urlopen:
            code, output = self.run_main(
                ["post", "courses/1/rubrics", "--yes", "--created-id", "rubric.id",
                 "-d", '{"rubric": {"title": "Lab"}}'])
        self.assertEqual(code, 0)
        self.assertIn("verification:  passed", output)
        self.assertEqual(urlopen.call_args[0][0].full_url,
                         "https://" + HOST + "/api/v1/courses/1/rubrics/42")

    def test_a_created_object_that_contradicts_the_body_is_uncertain(self):
        responses = [FakeResponse(status=201, payload={"id": 42, "name": "Lab 4"}),
                     FakeResponse(payload={"id": 42, "name": "Different name"})]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, output = self.run_main(
                ["post", "courses/1/assignments", "--yes",
                 "-d", '{"assignment": {"name": "Lab 4"}}'])
        self.assertEqual(code, 3)
        self.assertIn("WRITE STATUS UNCERTAIN", output)
        self.assertIn("created object did not match requested field", output)

    def test_a_created_id_the_response_does_not_carry_is_uncertain_not_a_refusal(self):
        """The POST was already sent by then, so an unresolvable --created-id cannot be an
        ordinary refusal: the object may exist and could not be read back."""
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(status=201, payload={"rubric": {"title": "Lab"}})
            code, output = self.run_main(
                ["post", "courses/1/rubrics", "--yes", "--created-id", "rubric.id",
                 "-d", '{"rubric": {"title": "Lab"}}'])
        self.assertEqual(code, 3)
        self.assertIn("WRITE STATUS UNCERTAIN", output)
        self.assertIn("rubric.id", output)

    def test_created_id_is_a_post_only_flag(self):
        parser = guard.build_parser()
        parser.parse_args(["post", "courses/1/rubrics", "--created-id", "rubric.id"])
        with mock.patch("sys.stderr", io.StringIO()):
            for verb in ("get", "put", "patch", "delete"):
                with self.assertRaises(SystemExit):
                    parser.parse_args([verb, "courses/1", "--created-id", "id"])

    def test_a_put_body_that_is_not_a_json_object_is_refused_before_anything_is_sent(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, output = self.run_main(
                ["put", "courses/1/assignments/2", "--yes", "-d", '[1, 2]'])
        self.assertEqual(code, 2)
        urlopen.assert_not_called()
        self.assertNotIn("about to PUT", output)
        self.assertIn("JSON object", self.last_stderr)

    def test_a_single_item_list_is_not_reported_as_1_items(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload=[{"id": 1}])
            code, output = self.run_main(["get", "courses"])
        self.assertEqual(code, 0)
        self.assertIn("1 item returned", output)
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload=[{"id": 1}, {"id": 2}])
            code, output = self.run_main(["get", "courses"])
        self.assertEqual(code, 0)
        self.assertIn("2 items returned", output)

    def test_json_get_preserves_full_object_for_specialized_validation(self):
        payload = {"id": 2, "name": "Lab", "rubric_settings": {"id": 9,
                   "rubric_association_id": 10}, "field_1": 1, "field_2": 2,
                   "field_3": 3, "field_4": 4, "field_5": 5, "field_6": 6,
                   "field_7": 7, "field_8": 8, "field_9": 9}
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(payload=payload)):
            code, output = self.run_main(["get", "courses/1/assignments/2", "-o", "json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["object"]["rubric_settings"]["id"], 9)

    def test_delete_reports_that_the_object_is_gone(self):
        responses = [FakeResponse(payload={"id": 2, "name": "Lab 4"}),  # before
                     FakeResponse(status=200, payload={"id": 2}),       # the delete
                     urllib.error.HTTPError("https://" + HOST, 404, "Not Found", {}, io.BytesIO(b""))]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, output = self.run_main(["delete", "courses/1/assignments/2", "--yes"])
        self.assertEqual(code, 0)
        self.assertIn("read-back after delete: 404 gone", output)

    def test_update_readback_failure_is_uncertain_and_nonzero(self):
        responses = [FakeResponse(payload={"id": 3, "grade": "60", "score": 60.0,
                                           "entered_score": 60.0}),
                     FakeResponse(payload={"id": 3, "grade": "95", "score": 95.0,
                                           "entered_score": 95.0}),
                     OSError("network unavailable")]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, output = self.run_main(
                ["put", "courses/1/assignments/2/submissions/3", "--yes",
                 "-d", '{"submission": {"posted_grade": 95}}'])
        self.assertEqual(code, 3)
        self.assertIn("WRITE STATUS UNCERTAIN", output)
        self.assertIn("read-back failed", output)

    def test_update_mismatch_is_uncertain_and_nonzero(self):
        responses = [FakeResponse(payload={"id": 3, "grade": "60", "score": 60.0,
                                           "entered_score": 60.0}),
                     FakeResponse(payload={"id": 3, "grade": "95", "score": 95.0,
                                           "entered_score": 95.0}),
                     FakeResponse(payload={"id": 3, "grade": "60", "score": 60.0,
                                           "entered_score": 60.0})]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, output = self.run_main(
                ["put", "courses/1/assignments/2/submissions/3", "--yes",
                 "-d", '{"submission": {"posted_grade": 95}}'])
        self.assertEqual(code, 3)
        self.assertIn("did not match", output)

    def test_delete_of_a_soft_deleted_object_is_verified_by_its_deleted_state(self):
        """Seen live: Canvas returned the deleted quiz and its assignment on the read-back,
        marked deleted, and the guard called a completed deletion uncertain."""
        for marker in ({"workflow_state": "deleted"}, {"deleted_at": "2026-09-09T22:10:00Z"}):
            with self.subTest(marker=marker):
                responses = [FakeResponse(payload={"id": 2, "name": "Lab 4", "workflow_state": "published"}),
                             FakeResponse(status=200, payload={"id": 2}),
                             FakeResponse(payload=dict({"id": 2, "name": "Lab 4"}, **marker))]
                with mock.patch("urllib.request.urlopen", side_effect=responses):
                    code, output = self.run_main(["delete", "courses/1/assignments/2", "--yes"])
                self.assertEqual(code, 0, output)
                self.assertIn("object marked deleted", output)

    def test_delete_whose_read_back_is_still_live_is_uncertain(self):
        responses = [FakeResponse(payload={"id": 2, "name": "Lab 4", "workflow_state": "published"}),
                     FakeResponse(status=200, payload={"id": 2}),
                     FakeResponse(payload={"id": 2, "name": "Lab 4", "workflow_state": "published"})]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, output = self.run_main(["delete", "courses/1/assignments/2", "--yes"])
        self.assertEqual(code, 3)
        self.assertIn("not marked deleted (workflow_state 'published')", output)

    def test_delete_transport_failure_is_not_reported_as_gone(self):
        responses = [FakeResponse(payload={"id": 2, "name": "Lab 4"}),
                     FakeResponse(status=200, payload={"id": 2}),
                     OSError("network unavailable")]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, output = self.run_main(["delete", "courses/1/assignments/2", "--yes"])
        self.assertEqual(code, 3)
        self.assertIn("WRITE STATUS UNCERTAIN", output)
        self.assertNotIn("404 gone", output)

    def flaky_token_on_third_call(self):
        """A token reader that behaves normally for the pre-write read and the write itself,
        then raises a bare GuardError - never a RequestFailure - on the post-write read-back,
        the way a keychain failure or a mid-run audit-log rotation (secure_log_fd) would."""
        calls = {"n": 0}
        def flaky():
            calls["n"] += 1
            if calls["n"] == 3:
                raise guard.GuardError("keychain rotated mid-run: no token")
            return TOKEN
        return mock.patch.object(guard, "read_token", flaky)

    def test_a_put_whose_post_write_read_back_raises_guarderror_is_uncertain_not_refused(self):
        """C1 follow-up (do_update): the post-write read-back must catch any GuardError, not
        only RequestFailure - a completed PUT must never report exit 2/nothing applied."""
        responses = [FakeResponse(payload={"id": 1, "name": "A"}),        # pre-read
                     FakeResponse(payload={"id": 1, "name": "X"})]        # the write
        with self.flaky_token_on_third_call(), \
                mock.patch("urllib.request.urlopen", side_effect=responses):
            code, output = self.run_main(
                ["put", "courses/1", "-d", '{"course": {"name": "X"}}', "--yes"])
        self.assertEqual(code, 3)
        self.assertIn("WRITE STATUS UNCERTAIN", output)
        self.assertIn("read-back failed", output)
        evidence = [line for line in self.log_lines() if line["event"] == "evidence"]
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]["verification"], "failed")

    def test_a_delete_whose_post_write_read_back_raises_guarderror_is_uncertain_not_refused(self):
        """C1 follow-up (do_delete): same as the PUT case, and must not be swallowed or
        mis-handled by the 404-means-gone branch, which a bare GuardError never satisfies."""
        responses = [FakeResponse(payload={"id": 2, "name": "Lab 4"}),    # pre-read
                     FakeResponse(status=200, payload={"id": 2})]         # the delete
        with self.flaky_token_on_third_call(), \
                mock.patch("urllib.request.urlopen", side_effect=responses):
            code, output = self.run_main(["delete", "courses/1/assignments/2", "--yes"])
        self.assertEqual(code, 3)
        self.assertIn("WRITE STATUS UNCERTAIN", output)
        self.assertIn("read-back failed", output)
        self.assertNotIn("404 gone", output)
        evidence = [line for line in self.log_lines() if line["event"] == "evidence"]
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]["verification"], "failed")


class TestTimestampMatching(GuardTestCase):
    """Canvas stores and returns UTC; a request may carry an offset. The same instant written
    two ways must prove, or every correct date write reports WRITE STATUS UNCERTAIN - seen
    live 2026-09-22 on a due_at change (requested -04:00, read back Z, "match: false")."""

    def test_the_same_instant_in_another_offset_matches(self):
        self.assertTrue(guard.matches("2026-09-27T23:59:00-04:00", "2026-09-28T03:59:00Z"))
        self.assertTrue(guard.matches("2026-09-28T03:59:00Z", "2026-09-28T03:59:00.000Z"))
        self.assertTrue(guard.matches("2026-09-28T03:59:00+00:00", "2026-09-28T03:59:00Z"))

    def test_a_different_instant_still_fails(self):
        self.assertFalse(guard.matches("2026-09-27T23:59:00-04:00", "2026-09-27T23:59:00Z"))
        self.assertFalse(guard.matches("2026-09-28T03:59:00Z", "2026-09-28T03:59:01Z"))

    def test_only_timezone_aware_timestamps_compare_as_instants(self):
        """A value without a zone names no instant - Canvas chooses its zone - so the string
        rule stands for it, as for every other string and every number."""
        self.assertFalse(guard.matches("2026-09-27T23:59:00", "2026-09-28T03:59:00Z"))
        self.assertTrue(guard.matches("2026-09-28T03:59:00", "2026-09-28T03:59:00"))
        self.assertFalse(guard.matches("2026-09-28", "2026-09-28T00:00:00Z"))
        self.assertTrue(guard.matches("Lab 4", "lab 4"))
        self.assertTrue(guard.matches(95, "95.0"))
        self.assertIsNone(guard.matches({"a": 1}, "2026-09-28T03:59:00Z"))

    def test_a_due_date_written_in_local_time_verifies_end_to_end(self):
        before = {"id": 9, "name": "Essay", "due_at": "2026-10-19T03:59:00Z"}
        after = dict(before, due_at="2026-09-28T03:59:00Z")
        with mock.patch("urllib.request.urlopen", side_effect=[
                FakeResponse(payload=before), FakeResponse(payload=after), FakeResponse(payload=after)]):
            code, out = self.run_main(["put", "courses/1/assignments/9", "--yes", "-o", "json", "-d",
                                       json.dumps({"assignment": {"due_at": "2026-09-27T23:59:00-04:00"}})])
        self.assertEqual(code, 0, self.last_stderr)
        evidence = json.loads(out)
        self.assertEqual(evidence["verification"], "passed")
        self.assertEqual([(r["field"], r["match"]) for r in evidence["changes"]], [("due_at", True)])


class TestCanvasExplainsARefusedWrite(GuardTestCase):
    """A 4xx on a write is Canvas refusing it, usually with a reason in the body ("Can't
    unpublish if there are student submissions"). The person sees that reason on stderr; the
    audit log never does, because a write 4xx is re-raised as a refusal, not recorded as
    evidence, and response bodies never reach the log."""

    def refused_put(self, body_bytes, status=400, reason="Bad Request"):
        error = urllib.error.HTTPError("https://" + HOST, status, reason, {}, io.BytesIO(body_bytes))
        with mock.patch("urllib.request.urlopen", side_effect=[
                FakeResponse(payload={"id": 9, "published": True}), error]):
            return self.run_main(["put", "courses/1/assignments/9", "--yes", "-d",
                                  '{"assignment": {"published": false}}'])

    def test_a_json_errors_body_is_shown_as_canvas_s_own_words(self):
        body = json.dumps({"errors": [{"message": "Can't unpublish if there are student submissions"}]})
        code, _ = self.refused_put(body.encode("utf-8"))
        self.assertEqual(code, 2)
        self.assertIn("HTTP Error 400", self.last_stderr)
        self.assertIn("Canvas says: Can't unpublish if there are student submissions", self.last_stderr)
        self.assertNotIn("unpublish", self.log_text())
        self.assertEqual([r for r in self.log_lines() if r.get("event") == "evidence"], [])

    def test_field_keyed_errors_name_the_field(self):
        body = json.dumps({"errors": {"due_at": [{"attribute": "due_at", "type": "invalid",
                                                  "message": "must be between the lock dates"}]}})
        code, _ = self.refused_put(body.encode("utf-8"), 422, "Unprocessable Entity")
        self.assertEqual(code, 2)
        self.assertIn("Canvas says: due_at: must be between the lock dates", self.last_stderr)

    def test_a_non_json_body_is_truncated_text(self):
        code, _ = self.refused_put(b"<html><body>" + b"x" * 2000)
        self.assertEqual(code, 2)
        self.assertIn("Canvas says: <html><body>", self.last_stderr)
        self.assertLess(len(self.last_stderr), 600)

    def test_an_empty_body_adds_nothing(self):
        code, _ = self.refused_put(b"")
        self.assertEqual(code, 2)
        self.assertNotIn("Canvas says", self.last_stderr)

    def test_a_5xx_body_is_never_surfaced_because_its_note_reaches_the_log(self):
        error = urllib.error.HTTPError("https://" + HOST, 500, "Server Error", {},
                                       io.BytesIO(b'{"errors":[{"message":"internal detail"}]}'))
        with mock.patch("urllib.request.urlopen", side_effect=[FakeResponse(payload={"id": 9}), error]):
            code, _ = self.run_main(["put", "courses/1/assignments/9", "--yes", "-d",
                                     '{"assignment": {"name": "x"}}'])
        self.assertEqual(code, 3)
        self.assertNotIn("internal detail", self.last_stderr)
        self.assertNotIn("internal detail", self.log_text())

    def test_a_read_4xx_is_unchanged(self):
        """A read-back 4xx can be recorded as evidence (do_post's uncertain note), so reads
        keep the bare status line and no body."""
        error = urllib.error.HTTPError("https://" + HOST, 403, "Forbidden", {},
                                       io.BytesIO(b'{"errors":[{"message":"user not authorized"}]}'))
        with mock.patch("urllib.request.urlopen", side_effect=[error]):
            code, _ = self.run_main(["get", "courses/1"])
        self.assertEqual(code, 2)
        self.assertIn("HTTP Error 403", self.last_stderr)
        self.assertNotIn("user not authorized", self.last_stderr)


class TestARefusedToken(GuardTestCase):
    """Canvas answering 401 means the token, not the request: expired, revoked, or deleted
    from Approved Integrations. The message must say so and name the one command that fixes
    it, or the agent's skill treats it like any other 4xx and rewrites the request instead."""

    def test_a_401_names_the_token_and_the_set_token_command(self):
        error = urllib.error.HTTPError("https://" + HOST, 401, "Unauthorized", {}, io.BytesIO(b""))
        with mock.patch("urllib.request.urlopen", side_effect=[error]):
            code, _ = self.run_main(["get", "courses/1"])
        self.assertEqual(code, 2)
        self.assertIn("Canvas refused the stored token (401)", self.last_stderr)
        self.assertIn("https://" + HOST + "/profile/settings", self.last_stderr)
        self.assertIn("/usr/local/libexec/canvas_api_guard.py --set-token", self.last_stderr)
        self.assertNotIn(TOKEN, self.last_stderr)
        read = [line for line in self.log_lines() if line.get("event") == "read"][-1]
        self.assertEqual((read["status"], read["ok"]), (401, False))

    def test_a_403_is_still_an_ordinary_failure(self):
        error = urllib.error.HTTPError("https://" + HOST, 403, "Forbidden", {}, io.BytesIO(b""))
        with mock.patch("urllib.request.urlopen", side_effect=[error]):
            code, _ = self.run_main(["get", "courses/1"])
        self.assertEqual(code, 2)
        self.assertNotIn("refused the stored token", self.last_stderr)
        self.assertIn("HTTP Error 403", self.last_stderr)


class TestAFailedWriteRequest(GuardTestCase):
    """Canvas answering 4xx means it did not apply the write; anything else - a timeout, a
    transport error, a 5xx - may have applied it, and the outcome is uncertain."""

    def put(self, failure):
        responses = [FakeResponse(payload={"id": 3, "grade": "60", "score": 60.0,
                                           "entered_score": 60.0}), failure]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            return self.run_main(["put", "courses/1/assignments/2/submissions/3", "--yes",
                                  "-d", '{"submission": {"posted_grade": 95}}'])

    def evidence_lines(self):
        return [line for line in self.log_lines() if line["event"] == "evidence"]

    def test_a_timed_out_write_is_uncertain_with_an_evidence_line(self):
        code, output = self.put(TimeoutError("timed out"))
        self.assertEqual(code, 3)
        self.assertIn("WRITE STATUS UNCERTAIN", output)
        self.assertEqual(len(self.evidence_lines()), 1)

    def test_a_5xx_write_is_uncertain(self):
        error = urllib.error.HTTPError("https://" + HOST, 500, "Server Error", {}, io.BytesIO(b""))
        code, output = self.put(error)
        error.close()
        self.assertEqual(code, 3)
        self.assertIn("WRITE STATUS UNCERTAIN", output)
        self.assertEqual(len(self.evidence_lines()), 1)

    def test_a_4xx_write_stays_a_plain_failure_with_no_evidence_line(self):
        error = urllib.error.HTTPError("https://" + HOST, 403, "Forbidden", {}, io.BytesIO(b""))
        code, output = self.put(error)
        error.close()
        self.assertEqual(code, 2)
        self.assertNotIn("WRITE STATUS UNCERTAIN", output)
        self.assertEqual(self.evidence_lines(), [])
        self.assertIn("403", self.last_stderr)


class TestThrottleRetry(GuardTestCase):
    """Canvas's throttle (403 by default, 429 where configured, X-Rate-Limit-Remaining 0.0)
    applied nothing, so any request is retried. A 5xx is retried only for a read."""

    def setUp(self):
        GuardTestCase.setUp(self)
        patcher = mock.patch.object(guard.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def throttle(self, status=403, remaining="0.0"):
        headers = {"X-Rate-Limit-Remaining": remaining} if remaining is not None else {}
        error = urllib.error.HTTPError("https://" + HOST, status, "Forbidden", headers,
                                       io.BytesIO(b"403 Forbidden (Rate Limit Exceeded)\n"))
        self.addCleanup(error.close)
        return error

    def server_error(self):
        error = urllib.error.HTTPError("https://" + HOST, 500, "Server Error", {}, io.BytesIO(b""))
        self.addCleanup(error.close)
        return error

    def get(self, responses):
        with mock.patch("urllib.request.urlopen", side_effect=responses) as opened:
            code, _ = self.run_main(["get", "courses/1"])
        return code, opened.call_count

    def put(self, responses):
        with mock.patch("urllib.request.urlopen", side_effect=responses) as opened:
            code, _ = self.run_main(["put", "courses/1/assignments/2", "--yes",
                                     "-d", '{"assignment": {"name": "New"}}'])
        return code, opened.call_count

    def test_a_throttled_read_is_retried(self):
        code, calls = self.get([self.throttle(), FakeResponse(payload={"id": 1})])
        self.assertEqual((code, calls), (0, 2))
        self.sleep.assert_called_once_with(guard.RETRY_WAITS[0])
        self.assertTrue(any(line.get("will_retry") for line in self.log_lines()))

    def test_a_429_throttle_is_retried(self):
        code, calls = self.get([self.throttle(429), FakeResponse(payload={"id": 1})])
        self.assertEqual((code, calls), (0, 2))

    def test_a_throttled_write_is_retried_and_verified(self):
        before, after = {"id": 2, "name": "Old"}, {"id": 2, "name": "New"}
        code, calls = self.put([FakeResponse(payload=before), self.throttle(),
                                FakeResponse(payload=after), FakeResponse(payload=after)])
        self.assertEqual((code, calls), (0, 4))

    def test_a_plain_403_is_a_refusal_and_not_retried(self):
        code, calls = self.put([FakeResponse(payload={"id": 2, "name": "Old"}),
                                self.throttle(remaining=None)])
        self.assertEqual((code, calls), (2, 2))
        self.sleep.assert_not_called()

    def test_a_403_with_quota_left_is_not_retried(self):
        code, calls = self.get([self.throttle(remaining="412.5"), FakeResponse(payload={})])
        self.assertEqual(calls, 1)
        self.assertNotEqual(code, 0)

    def test_a_403_from_a_request_canvas_ran_is_not_retried(self):
        # Canvas ran it (X-Request-Cost is set) and the quota went to or below zero anyway.
        error = self.throttle(remaining="-12.0")
        error.headers["X-Request-Cost"] = "30.5"
        code, calls = self.put([FakeResponse(payload={"id": 2, "name": "Old"}), error])
        self.assertEqual((code, calls), (2, 2))
        self.sleep.assert_not_called()

    def test_a_write_5xx_is_never_resent(self):
        code, calls = self.put([FakeResponse(payload={"id": 2, "name": "Old"}),
                                self.server_error(), FakeResponse(payload={})])
        self.assertEqual((code, calls), (3, 2))
        self.sleep.assert_not_called()

    def test_a_read_5xx_is_retried(self):
        code, calls = self.get([self.server_error(), FakeResponse(payload={"id": 1})])
        self.assertEqual((code, calls), (0, 2))

    def test_retries_stop_after_the_last_wait(self):
        throttles = [self.throttle() for _ in range(len(guard.RETRY_WAITS) + 1)]
        code, calls = self.get(throttles + [FakeResponse(payload={"id": 1})])
        self.assertEqual(calls, len(guard.RETRY_WAITS) + 1)
        self.assertNotEqual(code, 0)
        self.assertEqual([c[0][0] for c in self.sleep.call_args_list], list(guard.RETRY_WAITS))


class TestOneVerificationRule(GuardTestCase):
    """One rule for every write, POST and PUT/PATCH alike: a requested leaf the read-back
    object exposes must match; a leaf it does not expose is reported with a null match and
    cannot fail; if it exposed none of them, nothing about the write could be verified."""

    def test_a_leaf_the_created_object_does_not_expose_is_null_not_a_failure(self):
        created = {"id": 42, "title": "Lab"}
        responses = [FakeResponse(status=201, payload=created), FakeResponse(payload=created)]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, output = self.run_main(
                ["post", "courses/1/rubrics", "--yes", "-o", "json",
                 "-d", '{"title": "Lab", "association_type": "Course"}'])
        self.assertEqual(code, 0)
        self.assertEqual({row["field"]: row["match"] for row in json.loads(output)["changes"]},
                         {"title": True, "association_type": None})

    def test_a_write_whose_read_back_exposes_no_requested_leaf_is_uncertain(self):
        created = {"id": 42}
        responses = [FakeResponse(status=201, payload=created), FakeResponse(payload=created)]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, output = self.run_main(
                ["post", "courses/1/rubrics", "--yes", "-d", '{"title": "Lab"}'])
        self.assertEqual(code, 3)
        self.assertIn("nothing about the write could be verified", output)
        self.assertIn("WRITE STATUS UNCERTAIN", output)

    def test_an_unexposed_leaf_does_not_fail_a_put_whose_grade_verified(self):
        graded = {"id": 3, "grade": "95", "entered_grade": "95", "score": 95.0,
                  "entered_score": 95.0}
        with mock.patch("urllib.request.urlopen",
                        side_effect=[FakeResponse(payload=graded)] * 3):
            code, output = self.run_main(
                ["put", "courses/1/assignments/2/submissions/3", "--yes", "-o", "json",
                 "-d", '{"submission": {"posted_grade": 95}, "rubric_assessment": '
                       '{"criterion_1": {"points": 8}}}'])
        self.assertEqual(code, 0)
        self.assertEqual({row["field"]: row["match"] for row in json.loads(output)["changes"]},
                         {"posted_grade": True, "rubric_assessment.criterion_1": None})

    def test_a_leaf_the_object_exposes_and_contradicts_still_fails(self):
        graded = {"id": 3, "grade": "60", "entered_grade": "60", "score": 60.0,
                  "entered_score": 60.0}
        with mock.patch("urllib.request.urlopen",
                        side_effect=[FakeResponse(payload=graded)] * 3):
            code, output = self.run_main(
                ["put", "courses/1/assignments/2/submissions/3", "--yes",
                 "-d", '{"submission": {"posted_grade": 95}}'])
        self.assertEqual(code, 3)
        self.assertIn("read-back did not match requested field(s): posted_grade", output)


class TestRedirectsAreRefused(unittest.TestCase):
    @staticmethod
    def urllib_prepared(request):
        """Run the stdlib step that adds Host as an unredirected header before sending."""
        opener = urllib.request.build_opener()
        https = next(handler for handler in opener.handlers
                     if isinstance(handler, urllib.request.HTTPSHandler))
        return https.do_request_(request)

    """urllib forwards the Authorization header across a redirect, to another host or an
    http:// downgrade included. Every redirect is refused instead, so the URL that carries
    the token is always the one canvas_url() built."""

    def redirect_to(self, newurl, code=302):
        request = urllib.request.Request("https://%s/api/v1/courses" % HOST)
        return guard.RefuseRedirects().redirect_request(request, None, code, "Found", {}, newurl)

    def test_a_redirect_to_another_host_is_refused_and_names_the_url(self):
        with self.assertRaises(guard.GuardError) as caught:
            self.redirect_to("http://attacker.example.com/x")
        self.assertIn("attacker.example.com", str(caught.exception))
        self.assertIn("redirect", str(caught.exception))

    def test_a_redirect_on_the_pinned_host_is_refused_too(self):
        with self.assertRaises(guard.GuardError) as caught:
            self.redirect_to("https://%s/api/v1/courses?page=2" % HOST, code=301)
        self.assertIn(HOST, str(caught.exception))

    def test_the_refusing_opener_is_the_installed_one(self):
        opener = urllib.request._opener
        self.assertIsNotNone(opener)
        self.assertTrue(any(isinstance(handler, guard.RefuseRedirects)
                            for handler in opener.handlers))

    def test_no_attachment_hop_carries_a_credential_or_a_stale_host(self):
        """The first hop carries none of these, so no hop may reintroduce one."""
        handler = guard.AttachmentRedirects(HOST, [])
        prepared = self.urllib_prepared(
            urllib.request.Request("https://%s/files/9/download" % HOST))
        self.assertIn("host", {name.lower() for name, _ in prepared.header_items()})
        supplied = urllib.request.Request("https://%s/files/9/download" % HOST, headers={
            "Authorization": "Bearer must-not-leave-canvas", "Cookie": "not-forwarded",
            "Host": "stale.example.edu", "Proxy-Authorization": "Basic not-forwarded",
            "User-Agent": "canvas-api-guard-test"})
        for request in (prepared, supplied):
            for destination in ("https://%s/files/9/again" % HOST,
                                "https://cdn.example.edu/file"):
                with self.subTest(destination=destination):
                    redirected = handler.redirect_request(
                        request, None, 302, "Found", {}, destination)
                    sent = {name.lower() for name, _ in redirected.header_items()}
                    self.assertEqual(sent & {"authorization", "cookie", "host",
                                             "proxy-authorization"}, set())
        self.assertEqual(dict(supplied.header_items()).get("User-agent"),
                         "canvas-api-guard-test")

    def test_a_non_https_attachment_redirect_is_refused(self):
        request = urllib.request.Request("https://%s/files/9/download" % HOST)
        with self.assertRaises(guard.GuardError):
            guard.AttachmentRedirects(HOST, []).redirect_request(
                request, None, 302, "Found", {}, "http://cdn.example.edu/file")

    def test_attachment_redirect_trace_has_only_status_hostname_and_scope(self):
        trace = []
        request = urllib.request.Request("https://%s/files/9/download" % HOST)
        guard.AttachmentRedirects(HOST, trace).redirect_request(
            request, None, 307, "Temporary Redirect", {},
            "https://cdn.example.edu/file?signature=do-not-log")
        self.assertEqual(trace, [{"status": 307, "host": "cdn.example.edu",
                                  "scope": "external"}])
        self.assertNotIn("signature", json.dumps(trace))

    def test_the_guard_keeps_exactly_one_credential_free_opener(self):
        """The dead credential-free opener and its parameter are gone."""
        self.assertFalse(hasattr(guard, "CredentialFreeRedirects"))
        self.assertFalse(hasattr(guard, "_CREDENTIAL_FREE_OPENER"))
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "canvas_api_guard.py")) as handle:
            source = handle.read()
        self.assertEqual(source.count("urllib.request.urlopen("), 1)
        self.assertNotIn("credential_free_redirects", source)

    def test_attachment_download_error_records_status_not_signed_url(self):
        signed_url = "https://cdn.example.edu/file?X-Amz-Signature=do-not-log"
        error = urllib.error.HTTPError(signed_url, 403, "Forbidden", {}, io.BytesIO(b""))
        failure = guard.safe_download_failure(error)
        error.close()
        self.assertEqual(failure, {"error": "HTTPError", "http_status": 403,
                                   "response_host": "cdn.example.edu"})
        self.assertNotIn("X-Amz-Signature", json.dumps(failure))
        self.assertIsNone(guard.safe_download_failure(OSError("unavailable"))["http_status"])


class TestEdgeSeam(GuardTestCase):
    """The seven names an importing edge replaces. read_token, confirm, check_provenance,
    CONFIG_PATH, DEFAULT_LOG, and REVIEW_DIR are each looked up on the module at call time, so
    replacing one changes what the guard does; build_opener is called once at import instead, so
    an edge installs its own opener with urllib.request.install_opener rather than replacing the
    name. Nothing else about the host path moves."""

    SEAM = ("read_token", "confirm", "check_provenance", "CONFIG_PATH", "DEFAULT_LOG",
            "REVIEW_DIR", "build_opener")

    def test_the_seam_names_exist_and_are_named_in_the_header(self):
        for name in self.SEAM:
            self.assertTrue(hasattr(guard, name), name)
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "canvas_api_guard.py")) as handle:
            header = handle.read().split("import argparse")[0]
        self.assertIn("EDGE SEAM", header)
        for name in self.SEAM:
            self.assertIn(name, header, "%s is not named in the header's edge seam paragraph" % name)

    def test_the_installed_opener_refuses_redirects_and_uses_no_environment_proxy(self):
        # A ProxyHandler built with an explicit {} registers no protocol hooks, so the stdlib
        # OpenerDirector never lists it in .handlers - inspect what build_opener() constructs
        # with instead, the same way test_attachment_opener_disables_proxy_use does.
        opener = urllib.request._opener
        self.assertTrue(any(isinstance(h, guard.RefuseRedirects) for h in opener.handlers))
        with mock.patch("urllib.request.build_opener") as build:
            guard.build_opener()
        handlers = build.call_args[0]
        proxy = next(h for h in handlers if isinstance(h, urllib.request.ProxyHandler))
        self.assertEqual(proxy.proxies, {})
        self.assertIn(guard.RefuseRedirects, handlers)

    def test_a_credential_read_of_none_sends_no_bearer_and_logs_the_same_line(self):
        with mock.patch.object(guard, "read_token", lambda: None), \
                mock.patch("urllib.request.urlopen", return_value=FakeResponse(payload={"id": 1})) as urlopen:
            code, _ = self.run_main(["get", "courses/1"])
        self.assertEqual(code, 0)
        sent = urlopen.call_args[0][0]
        self.assertNotIn("authorization", {name.lower() for name, _ in sent.header_items()})
        line = self.log_lines()[-1]
        self.assertEqual(sorted(line), ["bytes", "event", "ok", "path", "pid", "run", "source",
                                        "status", "timestamp", "verb"])

    def test_the_host_credential_read_is_still_the_bearer(self):
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(payload={"id": 1})) as urlopen:
            self.run_main(["get", "courses/1"])
        sent = urlopen.call_args[0][0]
        self.assertEqual(sent.get_header("Authorization"), "Bearer " + TOKEN)

    def test_check_provenance_and_confirm_are_looked_up_at_call_time(self):
        def refuse():
            raise guard.GuardError("edge provenance refused")
        with mock.patch.object(guard, "check_provenance", refuse), \
                mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["get", "courses/1"])
        self.assertEqual(code, 2)
        self.assertIn("edge provenance refused", self.last_stderr)
        urlopen.assert_not_called()

        def approve(cfg, lines):
            return "edge:test"
        responses = [FakeResponse(payload={"id": 1, "name": "A"}),
                     FakeResponse(payload={"id": 1, "name": "X"}),
                     FakeResponse(payload={"id": 1, "name": "X"})]
        with mock.patch.object(guard, "confirm", approve), \
                mock.patch("urllib.request.urlopen", side_effect=responses):
            code, _ = self.run_main(["put", "courses/1", "--yes",
                                     "-d", '{"course": {"name": "X"}}'])
        self.assertEqual(code, 0)
        self.assertEqual([l["confirmation"] for l in self.log_lines() if l["event"] == "request"],
                         ["edge:test"])

    def test_the_path_seam_is_read_at_call_time(self):
        """DEFAULT_LOG and REVIEW_DIR are looked up when they are used, not captured once at
        import - an edge that patches them after import still lands its log lines and its
        review directory in the patched locations."""
        log_path = os.path.join(self.state_dir, "edge-audit.jsonl")
        with open(log_path, "w"):
            pass
        os.chmod(log_path, 0o600)
        review_dir = os.path.join(self.state_dir, "edge-reviews")
        with mock.patch.object(guard, "DEFAULT_LOG", log_path), \
                mock.patch.object(guard, "REVIEW_DIR", review_dir), \
                mock.patch("urllib.request.urlopen",
                          return_value=FakeResponse(payload={"id": 1})):
            code, _ = self.run_main(["get", "courses/1"])
            self.assertEqual(code, 0)
            self.assertEqual(guard.secure_review_dir(), review_dir)
        with open(log_path) as handle:
            lines = [json.loads(line) for line in handle if line.strip()]
        self.assertTrue(lines)
        self.assertEqual(lines[-1]["event"], "read")


class TestGatewayMode(GuardTestCase):
    """Gateway mode, turned on only by the fixed config: the guard reads no token and sends its
    pinned requests through a loopback credential-injecting gateway, as the identity in the
    environment, into a per-group log. The environment chooses whose credential and which of
    the guard's own folders, never where traffic goes."""

    IDENTITY = "x:aoc_GATEWAY-IDENTITY-DO-NOT-LEAK"

    def setUp(self):
        super().setUp()
        self.bundle = os.path.join(self.state_dir, "gateway-ca.pem")
        with open(self.bundle, "w") as handle:
            handle.write("not parsed by these tests\n")
        os.chmod(self.bundle, 0o600)
        self.addCleanup(urllib.request.install_opener, urllib.request._opener)

    def gateway_config(self, gateway=None):
        path = self.temp_config()
        gateway = gateway or {"address": "127.0.0.1:10255", "ca_bundle": self.bundle}
        with open(path, "w") as handle:
            json.dump({"host": HOST, "profile": "level-1", "gateway": gateway}, handle)
        os.chmod(path, 0o600)
        self.pin_config(path)

    def env(self, identity=IDENTITY, group="linda"):
        values = {"CANVAS_GUARD_IDENTITY": identity, "CANVAS_GUARD_GROUP": group}
        return mock.patch.dict(os.environ, {k: v for k, v in values.items() if v is not None})

    def run_get(self, sent):
        def urlopen(request, timeout):
            sent.append(request)
            return FakeResponse(payload={"id": 1})
        with mock.patch("urllib.request.urlopen", side_effect=urlopen), \
                mock.patch("ssl.create_default_context") as context:
            code, out = self.run_main(["get", "courses/1"], stdout_is_tty=False)
        return code, out, context

    def test_off_by_default_and_a_caller_identity_without_gateway_mode_is_refused(self):
        """Otherwise a host service whose config lost its gateway object would run every group
        as whoever's token is in the host user's keychain."""
        sent = []
        code, _, _ = self.run_get(sent)                      # no variables: stock, unchanged
        self.assertEqual(code, 0)
        self.assertEqual(sent[0].get_header("Authorization"), "Bearer " + TOKEN)
        for identity, group in ((self.IDENTITY, "linda"), (self.IDENTITY, None), (None, "linda")):
            with self.subTest(identity=identity, group=group):
                sent = []
                with self.env(identity, group), mock.patch.object(
                        guard, "read_token", side_effect=AssertionError("token read")):
                    code, out, _ = self.run_get(sent)
                self.assertEqual(code, 2)
                self.assertEqual(sent, [])
                self.assertIn("gateway mode is off", self.last_stderr)
                self.assertNotIn(self.IDENTITY.split(":", 1)[1], self.last_stderr + out)

    def test_no_token_is_read_and_the_log_is_the_groups_own(self):
        self.gateway_config()
        sent = []
        with self.env(), mock.patch.object(guard, "read_token",
                                           side_effect=AssertionError("token read")):
            code, out, _ = self.run_get(sent)
        self.assertEqual(code, 0, self.last_stderr)
        self.assertIsNone(sent[0].get_header("Authorization"))
        group_log = os.path.join(self.state_dir, "groups", "linda", "audit.jsonl")
        with open(group_log) as handle:
            self.assertIn('"read"', handle.read())
        self.assertEqual(self.log_text(), "")                  # the default log is untouched
        self.assertEqual(os.stat(os.path.dirname(group_log)).st_mode & 0o777, 0o700)

    def test_the_opener_is_pinned_to_the_gateway_with_its_bundle_and_refuses_redirects(self):
        self.gateway_config()
        with self.env():
            _, _, context = self.run_get([])
        context.assert_called_once_with(cafile=self.bundle)
        handlers = urllib.request._opener.handlers
        self.assertTrue(any(isinstance(h, guard.RefuseRedirects) for h in handlers))
        with mock.patch("urllib.request.build_opener") as build, \
                mock.patch("ssl.create_default_context"):
            guard.gateway_opener({"address": "127.0.0.1:10255", "ca_bundle": self.bundle},
                                 self.IDENTITY)
        args = build.call_args[0]
        proxy = next(h for h in args if isinstance(h, urllib.request.ProxyHandler))
        self.assertEqual(proxy.proxies, {})                  # urllib's own proxy logic is off
        tunnel = next(h for h in args if isinstance(h, guard.GatewayProxy))
        self.assertEqual(tunnel.address, "127.0.0.1:10255")
        self.assertTrue(any(h is guard.RefuseRedirects or isinstance(h, guard.RefuseRedirects)
                            for h in args))
        self.assertTrue(any(isinstance(h, urllib.request.HTTPSHandler) for h in args))

    def test_only_a_loopback_address_and_a_bundle_are_accepted(self):
        for gateway in ({"address": "10.0.0.5:10255", "ca_bundle": self.bundle},
                        {"address": "evil.example.com:443", "ca_bundle": self.bundle},
                        {"address": "127.0.0.1:0", "ca_bundle": self.bundle},
                        {"address": "127.0.0.1:99999", "ca_bundle": self.bundle},
                        {"address": "x@127.0.0.1:10255", "ca_bundle": self.bundle},
                        {"address": "127.0.0.1:10255"},
                        {"address": "127.0.0.1:10255", "ca_bundle": "relative.pem"},
                        {"address": "127.0.0.1:10255", "ca_bundle": self.bundle + ".missing"},
                        {"address": "127.0.0.1:10255", "ca_bundle": self.bundle, "extra": 1},
                        "127.0.0.1:10255"):
            with self.subTest(gateway=gateway):
                self.gateway_config(gateway)
                sent = []
                with self.env():
                    code, _, _ = self.run_get(sent)
                self.assertEqual(code, 2)
                self.assertEqual(sent, [])

    def test_a_missing_or_malformed_identity_or_group_is_refused_before_anything_is_sent(self):
        self.gateway_config()
        for identity, group in ((None, "linda"), ("", "linda"), ("x:tok@evil.example.com", "linda"),
                                ("x:tok/../", "linda"), ("x:a:b", "linda"), ("notoken", "linda"),
                                ("x:tok ok", "linda"), (self.IDENTITY, None), (self.IDENTITY, ""),
                                (self.IDENTITY, "../other"), (self.IDENTITY, "Linda"),
                                (self.IDENTITY, "a" * 65)):
            with self.subTest(identity=identity, group=group):
                sent = []
                with self.env(identity, group):
                    code, out, _ = self.run_get(sent)
                self.assertEqual(code, 2)
                self.assertEqual(sent, [])
                if identity:
                    self.assertNotIn(identity, self.last_stderr + out)

    def test_set_token_is_refused(self):
        self.gateway_config()
        with mock.patch.object(guard, "credential_command",
                               side_effect=AssertionError("keychain touched")):
            code, _ = self.run_main(["--set-token"], stdin_is_tty=True)
        self.assertEqual(code, 2)
        self.assertIn("gateway", self.last_stderr)

    def test_the_identity_never_reaches_the_log_or_output_on_a_write(self):
        self.gateway_config()
        responses = [FakeResponse(payload={"id": 9, "name": "old"}),
                     FakeResponse(payload={"id": 9, "name": "new"}),
                     FakeResponse(payload={"id": 9, "name": "new"})]
        with self.env(), mock.patch("urllib.request.urlopen", side_effect=responses), \
                mock.patch("ssl.create_default_context"):
            code, out = self.run_main(["put", "courses/1/assignments/9", "-d",
                                       '{"assignment": {"name": "new"}}', "--yes"],
                                      stdout_is_tty=False)
        self.assertEqual(code, 0, self.last_stderr)
        with open(os.path.join(self.state_dir, "groups", "linda", "audit.jsonl")) as handle:
            logged = handle.read()
        secret = self.IDENTITY.split(":", 1)[1]
        for text in (logged, out, self.last_stderr):
            self.assertNotIn(secret, text)

    def test_the_installed_config_holds_the_bundle_to_the_root_owned_bar(self):
        self.gateway_config()
        checked = []
        real = guard.trusted_path
        with mock.patch.object(guard, "INSTALLED_CONFIG_PATH", guard.CONFIG_PATH), \
                mock.patch.object(guard, "trusted_path",
                                  side_effect=lambda path, label: checked.append(path)):
            guard.read_config()
        self.assertIn(self.bundle, checked)
        self.assertIs(guard.trusted_path, real)

    def test_attachment_downloads_still_use_no_proxy_in_gateway_mode(self):
        self.gateway_config()
        with self.env(), mock.patch("ssl.create_default_context"):
            guard.make_config(argparse.Namespace(output="json", dry_run=False, yes=False,
                                                 all_pages=False, fields=None))
        with mock.patch("urllib.request.build_opener") as build:
            build.return_value.open.return_value = io.BytesIO(b"")
            guard.open_attachment_request(
                urllib.request.Request("https://%s/files/9/download" % HOST), HOST, [])
        proxy = next(h for h in build.call_args[0] if isinstance(h, urllib.request.ProxyHandler))
        self.assertEqual(proxy.proxies, {})

    def test_no_proxy_in_the_environment_cannot_bypass_the_gateway(self):
        seen = {}

        class Stop(Exception):
            pass

        class Connection(object):
            def __init__(self, host, **kwargs):
                seen["connect"] = host
            def set_debuglevel(self, level):
                pass
            def set_tunnel(self, host, headers=None):
                seen["tunnel"], seen["headers"] = host, dict(headers or {})
            def request(self, *args, **kwargs):
                raise Stop()
            def close(self):
                pass

        with mock.patch("ssl.create_default_context"):
            opener = guard.gateway_opener({"address": "127.0.0.1:10255", "ca_bundle": self.bundle},
                                          self.IDENTITY)
        for name in ("NO_PROXY", "no_proxy"):
            with self.subTest(variable=name), mock.patch.dict(os.environ, {name: "*"}), \
                    mock.patch("http.client.HTTPSConnection", Connection):
                seen.clear()
                with self.assertRaises(Exception):
                    opener.open(urllib.request.Request("https://%s/api/v1/courses" % HOST))
                self.assertEqual(seen.get("connect"), "127.0.0.1:10255")
                self.assertEqual(seen.get("tunnel"), HOST)
                self.assertEqual(seen["headers"].get("Proxy-Authorization"),
                                 "Basic " + base64.b64encode(self.IDENTITY.encode()).decode())

    def test_the_base_folder_must_be_private_before_a_group_folder_is_made(self):
        loose = os.path.join(self.state_dir, "loose")
        os.mkdir(loose)
        os.chmod(loose, 0o777)
        link = os.path.join(self.state_dir, "link")
        os.symlink(loose, link)
        self.gateway_config()
        for base in (loose, link):
            with self.subTest(base=base), \
                    mock.patch.object(guard, "DEFAULT_LOG", os.path.join(base, "audit.jsonl")):
                sent = []
                with self.env():
                    code, _, _ = self.run_get(sent)
                self.assertEqual(code, 2)
                self.assertEqual(sent, [])
                self.assertFalse(os.path.exists(os.path.join(loose, "groups")))

    def test_a_group_name_cannot_land_in_the_stock_folders(self):
        self.gateway_config()
        with self.env(group="submission-reviews"):
            code, _, _ = self.run_get([])
        self.assertEqual(code, 0, self.last_stderr)
        self.assertTrue(os.path.exists(os.path.join(self.state_dir, "groups", "submission-reviews",
                                                    "audit.jsonl")))
        self.assertFalse(os.path.exists(os.path.join(self.state_dir, "submission-reviews")))

    def test_set_token_is_refused_even_when_the_gateway_config_is_broken(self):
        self.gateway_config({"address": "127.0.0.1:10255", "ca_bundle": self.bundle + ".missing"})
        with mock.patch.object(guard, "credential_command",
                               side_effect=AssertionError("keychain touched")):
            code, _ = self.run_main(["--set-token"], stdin_is_tty=True)
        self.assertEqual(code, 2)

    def test_a_gateway_failure_never_echoes_the_identity(self):
        self.gateway_config()
        failure = OSError("Tunnel connection failed: 502 Bad Gateway " + self.IDENTITY)
        with self.env(), mock.patch("urllib.request.urlopen", side_effect=failure), \
                mock.patch("ssl.create_default_context"):
            code, out = self.run_main(["get", "courses/1"], stdout_is_tty=False)
        self.assertEqual(code, 2)
        self.assertIn("OSError", self.last_stderr)
        self.assertNotIn(self.IDENTITY.split(":", 1)[1], self.last_stderr + out)

    def test_an_edge_config_built_without_the_new_fields_still_sends(self):
        """An importing edge builds its own config; gateway and review_dir are optional on it."""
        cfg = argparse.Namespace(host=HOST, profile="level-1", out="json", log_path=self.log_path,
                                 dry_run=False, all_pages=False, fields=None, yes=False,
                                 confirmation=None, created_id=None, dry_run_request=None,
                                 draft=False)
        sent = []
        with mock.patch("urllib.request.urlopen",
                        side_effect=lambda request, timeout: sent.append(request) or
                        FakeResponse(payload={"id": 1})):
            guard.send_request(cfg, "GET", "courses/1")
        self.assertEqual(sent[0].get_header("Authorization"), "Bearer " + TOKEN)

    def test_the_guards_own_refusals_and_certificate_errors_stay_readable(self):
        """Only the gateway's text is hidden; a redirect refusal or a certificate verdict
        cannot carry the identity, and hiding them would only cost diagnosis."""
        self.gateway_config()
        mismatch = ssl.SSLCertVerificationError("certificate verify failed")
        mismatch.verify_message = "Hostname mismatch, certificate is not valid for 'x'."
        for failure, expected in ((guard.GuardError("refusing to follow a redirect (302)"),
                                   "refusing to follow a redirect"),
                                  (urllib.error.URLError(mismatch), "Hostname mismatch")):
            with self.subTest(expected=expected), self.env(), \
                    mock.patch("urllib.request.urlopen", side_effect=failure), \
                    mock.patch("ssl.create_default_context"):
                code, _ = self.run_main(["get", "courses/1"], stdout_is_tty=False)
            self.assertEqual(code, 2)
            self.assertIn(expected, self.last_stderr)

    def test_a_plain_http_request_is_refused_not_sent_direct(self):
        with mock.patch("ssl.create_default_context"):
            opener = guard.gateway_opener({"address": "127.0.0.1:10255", "ca_bundle": self.bundle},
                                          self.IDENTITY)
        with mock.patch("http.client.HTTPConnection", side_effect=AssertionError("sent")):
            with self.assertRaises(guard.GuardError):
                opener.open(urllib.request.Request("http://%s/api/v1/courses" % HOST))

    def test_a_401_names_the_gateway_not_set_token(self):
        self.gateway_config()
        refused = urllib.error.HTTPError("https://%s/api/v1/courses/1" % HOST, 401, "Unauthorized",
                                         {}, io.BytesIO(b"{}"))
        with self.env(), mock.patch("urllib.request.urlopen", side_effect=refused), \
                mock.patch("ssl.create_default_context"):
            code, _ = self.run_main(["get", "courses/1"], stdout_is_tty=False)
        self.assertEqual(code, 2)
        self.assertIn("gateway", self.last_stderr)
        self.assertNotIn("--set-token", self.last_stderr)


class TestThreeProofsCanvasOffersElsewhere(GuardTestCase):
    """Three writes that ended exit 3 even when they worked (all seen live in a sandbox), each
    now proved the way Canvas's source says it can be.
    - A booking: the reservation is a child calendar event, served at calendar_events/:id, not
      under the POST path (routes.rb; calendar_events_api_controller.rb#reserve).
    - A deleted appointment group can be read by no one (appointment_group.rb set_policy:
      manage needs !deleted?, read for a participant needs active?), and the DELETE answers
      with the group's own JSON (appointment_groups_controller.rb#destroy).
    - A deleted classic quiz still answers show (filters/quizzes.rb uses quizzes.find, no
      active scope) with no workflow_state; the course's quiz list uses quizzes.active."""

    def recording(self, responses):
        urls = []
        items = iter(responses)

        def urlopen(request, timeout):
            urls.append((request.get_method(), request.full_url))
            item = next(items)
            if isinstance(item, Exception):
                raise item
            return item
        return urls, urlopen

    @staticmethod
    def http_error(status):
        return urllib.error.HTTPError("https://" + HOST, status, "x", {}, io.BytesIO(b""))

    def book(self, path, readback):
        urls, urlopen = self.recording([FakeResponse(payload={"id": 901}),
                                        FakeResponse(payload=readback)])
        with mock.patch("urllib.request.urlopen", side_effect=urlopen):
            code, output = self.run_main(["post", path, "-d", "{}", "--yes"])
        return code, output, urls

    def test_a_booking_for_a_student_is_read_back_as_its_calendar_event(self):
        code, output, urls = self.book("calendar_events/55/reservations/77",
                                       {"id": 901, "parent_event_id": 55, "context_code": "user_77",
                                        "workflow_state": "active"})
        self.assertEqual(code, 0, output)
        self.assertEqual(urls[1], ("GET", "https://%s/api/v1/calendar_events/901" % HOST))

    def test_a_booking_for_oneself_or_a_group_is_proved_by_its_slot(self):
        for path, readback in (("calendar_events/55/reservations",
                                {"id": 901, "parent_event_id": 55, "context_code": "user_3"}),
                               ("calendar_events/55/reservations/12",
                                {"id": 901, "parent_event_id": 55, "context_code": "group_12"})):
            with self.subTest(path=path):
                code, output, _ = self.book(path, readback)
                self.assertEqual(code, 0, output)

    def test_a_booking_in_the_wrong_slot_or_for_someone_else_is_uncertain(self):
        for readback in ({"id": 901, "parent_event_id": 56, "context_code": "user_77"},
                         {"id": 901, "parent_event_id": 55, "context_code": "user_78"},
                         {"id": 901, "parent_event_id": 55, "context_code": "user_77",
                          "workflow_state": "deleted"},
                         {"id": 901}):
            with self.subTest(readback=readback):
                code, output, _ = self.book("calendar_events/55/reservations/77", readback)
                self.assertEqual(code, 3, output)

    def delete_group(self, delete_response, readback):
        urls, urlopen = self.recording([FakeResponse(payload={"id": 5, "workflow_state": "active"}),
                                        delete_response, readback])
        with mock.patch("urllib.request.urlopen", side_effect=urlopen):
            code, output = self.run_main(["delete", "appointment_groups/5", "--yes"])
        return code, output

    def test_a_deleted_appointment_group_is_proved_by_its_answer_and_a_403(self):
        code, output = self.delete_group(FakeResponse(payload={"id": 5, "workflow_state": "deleted"}),
                                         self.http_error(403))
        self.assertEqual(code, 0, output)

    def test_an_appointment_group_403_alone_proves_nothing(self):
        for answer in ({"id": 5, "workflow_state": "active"}, {"id": 5}, {"id": 6, "workflow_state": "deleted"}):
            with self.subTest(answer=answer):
                code, output = self.delete_group(FakeResponse(payload=answer), self.http_error(403))
                self.assertEqual(code, 3, output)
        code, output = self.delete_group(FakeResponse(payload={"id": 5, "workflow_state": "deleted"}),
                                         self.http_error(400))
        self.assertEqual(code, 3, output)

    def delete_quiz(self, listing):
        urls, urlopen = self.recording([FakeResponse(payload={"id": 9, "title": "Week 3"}),
                                        FakeResponse(payload={"id": 9}),
                                        FakeResponse(payload={"id": 9, "title": "Week 3"})] + listing)
        with mock.patch("urllib.request.urlopen", side_effect=urlopen):
            code, output = self.run_main(["delete", "courses/1/quizzes/9", "--yes"])
        return code, output, urls

    def test_a_deleted_quiz_still_shown_is_proved_by_its_absence_from_the_course_list(self):
        code, output, urls = self.delete_quiz([FakeResponse(payload=[{"id": 8}, {"id": 10}])])
        self.assertEqual(code, 0, output)
        self.assertTrue(urls[3][1].startswith("https://%s/api/v1/courses/1/quizzes?" % HOST), urls)

    def test_a_quiz_id_written_another_way_is_still_checked_against_the_list(self):
        """Canvas's find accepts 09 and the global form for quiz 9, and the list says 9."""
        for path in ("courses/1/quizzes/09", "courses/1/quizzes/10000000000009"):
            with self.subTest(path=path):
                urls, urlopen = self.recording([FakeResponse(payload={"id": 9, "title": "W"}),
                                                FakeResponse(payload={"id": 9}),
                                                FakeResponse(payload={"id": 9, "title": "W"}),
                                                FakeResponse(payload=[{"id": 9}])])
                with mock.patch("urllib.request.urlopen", side_effect=urlopen):
                    code, output = self.run_main(["delete", path, "--yes"])
                self.assertEqual(code, 3, output)

    def test_a_read_back_of_another_quiz_proves_nothing(self):
        urls, urlopen = self.recording([FakeResponse(payload={"id": 9, "title": "W"}),
                                        FakeResponse(payload={"id": 9}),
                                        FakeResponse(payload={"id": 8, "title": "Other"}),
                                        FakeResponse(payload=[{"id": 9}])])
        with mock.patch("urllib.request.urlopen", side_effect=urlopen):
            code, output = self.run_main(["delete", "courses/1/quizzes/9", "--yes"])
        self.assertEqual(code, 3, output)

    def test_a_quiz_read_back_that_is_not_one_object_proves_nothing(self):
        urls, urlopen = self.recording([FakeResponse(payload={"id": 9, "title": "W"}),
                                        FakeResponse(payload={"id": 9}),
                                        FakeResponse(payload=[{"id": 9}]),
                                        FakeResponse(payload=[{"id": 8}])])
        with mock.patch("urllib.request.urlopen", side_effect=urlopen):
            code, output = self.run_main(["delete", "courses/1/quizzes/9", "--yes"])
        self.assertEqual(code, 3, output)

    def test_a_booking_names_its_participant_in_the_body_or_query_too(self):
        for path, body in (("calendar_events/55/reservations", '{"participant_id": 77}'),
                           ("calendar_events/55/reservations?participant_id=77", "{}")):
            for context, expected in (("user_77", 0), ("user_3", 3)):
                with self.subTest(path=path, context=context):
                    urls, urlopen = self.recording([FakeResponse(payload={"id": 901}),
                                                    FakeResponse(payload={"id": 901, "parent_event_id": 55,
                                                                          "context_code": context})])
                    with mock.patch("urllib.request.urlopen", side_effect=urlopen):
                        code, output = self.run_main(["post", path, "-d", body, "--yes"])
                    self.assertEqual(code, expected, output)

    def test_a_quiz_still_in_the_list_or_an_unreadable_list_is_uncertain(self):
        for listing in ([FakeResponse(payload=[{"id": 8}, {"id": 9}])], [self.http_error(400)],
                        [FakeResponse(payload={"id": 9})]):
            with self.subTest(listing=listing):
                code, output, _ = self.delete_quiz(listing)
                self.assertEqual(code, 3, output)


class TestCommentAndQuizExtensionProofs(GuardTestCase):
    """Two writes that always ended exit 3, now proved where Canvas's source says they are.
    - A submission comment: Canvas stores the text stripped and HTML-sanitized, and
      include[]=submission_comments returns it as plain text (lib/api/v1/submission.rb;
      Submission#add_comment); one more identical comment must exist than before.
    - A Classic quiz extension: the POST answers with no id and the path has no GET; the
      quiz's submission list holds each student's extra_time, extra_attempts and
      manually_unlocked (quiz_submissions_api_controller.rb#index)."""

    SUB = "courses/1/assignments/2/submissions/77"

    def recording(self, responses):
        urls = []
        items = iter(responses)

        def urlopen(request, timeout):
            urls.append((request.get_method(), request.full_url))
            return next(items)
        return urls, urlopen

    def comment(self, body, before, after, path=None):
        urls, urlopen = self.recording([FakeResponse(payload=before), FakeResponse(payload={}),
                                        FakeResponse(payload=after)])
        with mock.patch("urllib.request.urlopen", side_effect=urlopen):
            code, output = self.run_main(["put", path or self.SUB, "-d", json.dumps(body), "--yes"])
        return code, output, urls

    @staticmethod
    def html_comments(*texts):
        return {"user_id": 77, "submission_comments": [{"id": i, "comment": t}
                                                            for i, t in enumerate(texts)]}

    def test_a_new_comment_is_proved_by_its_stored_text(self):
        # stored "Q1 &amp; Q2 &lt; 3\ndone"; submission_comments returns it as text
        code, output, urls = self.comment({"comment": {"text_comment": "  Q1 & Q2 < 3\r\ndone \n"}},
                                          self.html_comments("Earlier"),
                                          self.html_comments("Earlier", "Q1 & Q2 < 3\ndone"))
        self.assertEqual(code, 0, output)
        reads = "https://%s/api/v1/%s?include[]=submission_comments" % (HOST, self.SUB)
        self.assertEqual([u for _, u in urls], [reads, "https://%s/api/v1/%s" % (HOST, self.SUB), reads])

    def test_a_comment_whose_tags_canvas_kept_as_markup_stays_unproved(self):
        code, output, _ = self.comment({"comment": {"text_comment": "Nice <b>work</b>"}},
                                       self.html_comments(), self.html_comments("Nice work"))
        self.assertEqual(code, 3, output)

    def test_an_identical_earlier_comment_does_not_prove_a_new_one(self):
        code, output, _ = self.comment({"comment": {"text_comment": "Nice work"}},
                                       self.html_comments("Nice work"), self.html_comments("Nice work"))
        self.assertEqual(code, 3, output)

    def test_a_grade_with_an_unsaved_comment_is_uncertain(self):
        before = dict(self.html_comments(), entered_score=5)
        after = dict(self.html_comments(), entered_score=9)
        code, output, _ = self.comment({"comment": {"text_comment": "Nice work"},
                                        "submission": {"posted_grade": 9}}, before, after)
        self.assertEqual(code, 3, output)
        self.assertIn("text_comment", output)

    def test_a_path_with_a_query_keeps_it_on_every_request(self):
        path = self.SUB + "?include[]=user"
        code, output, urls = self.comment({"comment": {"text_comment": "Nice work"}},
                                          self.html_comments(), self.html_comments("Nice work"), path)
        self.assertEqual(code, 0, output)
        self.assertEqual(urls[0][1], "https://%s/api/v1/%s&include[]=submission_comments" % (HOST, path))
        self.assertEqual(urls[1][1], "https://%s/api/v1/%s" % (HOST, path))

    def test_an_empty_comment_is_refused_before_anything_is_sent(self):
        for text in ("", "  \n", None, 7):
            with self.subTest(text=text), mock.patch("urllib.request.urlopen") as urlopen:
                code, output = self.run_main(["put", self.SUB, "-d",
                                              json.dumps({"comment": {"text_comment": text}}), "--yes"])
                self.assertEqual(code, 2, output)
                self.assertFalse(urlopen.called)
                self.assertIn("text_comment", self.last_stderr)

    EXT = "courses/1/quizzes/9/extensions"
    SUBS = "https://%s/api/v1/courses/1/quizzes/9/submissions?per_page=100" % HOST

    def extend(self, body, *pages, extra=()):
        answer = FakeResponse(payload={"quiz_extensions": [{"user_id": 77, "quiz_id": 9}]})
        urls, urlopen = self.recording([answer] + list(pages))
        with mock.patch("urllib.request.urlopen", side_effect=urlopen):
            code, output = self.run_main(["post", self.EXT, "-d", json.dumps(body), "--yes"] + list(extra))
        return code, output, urls

    @staticmethod
    def page(rows, next_page=None):
        link = {"Link": '<https://%s/api/v1/courses/1/quizzes/9/submissions?page=2&per_page=100>; '
                        'rel="next"' % HOST} if next_page else {}
        return FakeResponse(headers=link, payload={"quiz_submissions": rows})

    def test_an_extension_is_proved_from_the_quiz_submission_list(self):
        body = {"quiz_extensions": [{"user_id": 77, "extra_time": 20, "extra_attempts": "1",
                                     "manually_unlocked": True}]}
        code, output, urls = self.extend(body, self.page([{"user_id": 5, "extra_time": 0}], True),
                                         self.page([{"user_id": 77, "extra_time": 20, "extra_attempts": 1,
                                                     "manually_unlocked": True}]))
        self.assertEqual(code, 0, output)
        self.assertEqual(urls[1], ("GET", self.SUBS))
        self.assertEqual(len(urls), 3)

    def test_a_course_named_by_sis_id_is_checked_and_read_the_same_way(self):
        path = "courses/sis_course_id:GC4510/quizzes/9/extensions"
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, output = self.run_main(["post", path, "-d",
                                          '{"quiz_extensions": [{"user_id": 77, "extra_time": -5}]}', "--yes"])
        self.assertEqual(code, 2, output)
        self.assertFalse(urlopen.called)

    def test_an_extension_canvas_did_not_store_is_uncertain(self):
        body = {"quiz_extensions": [{"user_id": 77, "extra_time": 20}]}
        for rows in ([{"user_id": 77, "extra_time": 10}], [{"user_id": 5, "extra_time": 20}]):
            with self.subTest(rows=rows):
                code, output, _ = self.extend(body, self.page(rows))
                self.assertEqual(code, 3, output)
        two = {"quiz_extensions": [{"user_id": 77, "extra_time": 20}, {"user_id": 78, "extra_time": 20}]}
        code, output, _ = self.extend(two, self.page([{"user_id": 77, "extra_time": 20}]))
        self.assertEqual(code, 3, output)          # one student proved does not cover the other

    def test_a_moved_end_time_alone_proves_nothing(self):
        code, output, _ = self.extend({"quiz_extensions": [{"user_id": 77, "extend_from_now": 30}]},
                                      self.page([{"user_id": 77, "extra_time": 0}]))
        self.assertEqual(code, 3, output)

    def test_an_extension_canvas_would_change_or_cannot_place_is_refused(self):
        for item in ({"user_id": 77, "extra_time": -5}, {"user_id": 77, "extra_time": 10081},
                     {"user_id": 77, "extra_attempts": 1001}, {"user_id": 77, "extra_attempts": True},
                     {"user_id": 77, "extra_time": None}, {"user_id": 77, "extra_time": "1.5"},
                     {"extra_time": 5}, {"user_id": 77}, {"user_id": 77, "extra_time": 5, "extra_tiem": 9},
                     {"user_id": 77, "extra_time": 5, "quiz_id": 9}, {"user_id": 77, "manually_unlocked": [True]},
                     {"user_id": 77, "manually_unlocked": "true"}, {"user_id": "077", "extra_time": 5},
                     {"user_id": 77.0, "extra_time": 5}, {"user_id": "77\n", "extra_time": 5},
                     {"user_id": 77, "extra_time": "5\n"}, {"user_id": True, "extra_time": 5},
                     {"user_id": 77, "extend_from_now": 10, "manually_unlocked": True}):
            with self.subTest(item=item), mock.patch("urllib.request.urlopen") as urlopen:
                code, output = self.run_main(["post", self.EXT, "-d",
                                              json.dumps({"quiz_extensions": [item]}), "--yes"])
                self.assertEqual(code, 2, output)
                self.assertFalse(urlopen.called)
        for body in ({"quiz_extensions": []}, {"quiz_extensions": {"user_id": 77}},
                     {"quiz_extensions": [{"user_id": 77, "extra_time": 5}, {"user_id": "77", "extra_time": 9}]},
                     {"quiz_extensions": [{"user_id": 77, "extra_time": 5}, {"user_id": 78, "extend_from_now": 9}]}):
            with self.subTest(body=body), mock.patch("urllib.request.urlopen") as urlopen:
                code, output = self.run_main(["post", self.EXT, "-d", json.dumps(body), "--yes"])
                self.assertEqual(code, 2, output)
                self.assertFalse(urlopen.called)

    def test_created_id_does_not_apply_to_an_extension(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, output = self.run_main(["post", self.EXT, "-d",
                                          '{"quiz_extensions": [{"user_id": 77, "extra_time": 5}]}',
                                          "--created-id", "user_id", "--yes"])
        self.assertEqual(code, 2, output)
        self.assertFalse(urlopen.called)


class TestAuditCorrelation(GuardTestCase):
    def test_every_record_of_one_run_shares_a_correlation_id(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload={"id": 1})
            code, _ = self.run_main(["get", "courses/1"])
        self.assertEqual(code, 0)
        runs = set(line["run"] for line in self.log_lines())
        self.assertEqual(len(runs), 1)
        self.assertTrue(all(line["run"] for line in self.log_lines()))

    def test_the_token_is_not_in_the_correlation_id(self):
        self.assertNotIn(TOKEN, guard.run_id())

    def test_concurrent_writers_produce_intact_lines(self):
        """A record larger than PIPE_BUF must not interleave with another writer's."""
        import threading
        expected = guard.run_id()      # as at import: established before any concurrency exists
        payload = {"event": "test", "blob": "y" * 9000}

        def writer():
            for _ in range(20):
                guard.log_event(self.log_path, dict(payload))

        threads = [threading.Thread(target=writer) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        with open(self.log_path) as handle:
            lines = [line for line in handle if line.strip()]
        self.assertEqual(len(lines), 80)
        for line in lines:
            json.loads(line)          # raises if two writers interleaved
        runs = set(json.loads(line)["run"] for line in lines)
        self.assertEqual(runs, {expected})


class TestAuditFormat(GuardTestCase):
    """The stock audit record, key by key. IT has reviewed this format; a change here is a
    change to what every existing installation writes, and must be a deliberate one."""

    READ = ["bytes", "event", "ok", "path", "pid", "run", "source", "status", "timestamp", "verb"]
    REQUEST = ["confirmation", "dry_run", "event", "kind", "path", "pid", "request_body",
               "run", "source", "timestamp", "url", "verb"]
    EVIDENCE = ["changes", "confirmation", "event", "note", "path", "pid", "run", "source", "status",
                "target", "timestamp", "verb", "verification"]
    REFUSAL = ["confirmation", "event", "kind", "path", "pid", "run", "source", "timestamp", "verb"]

    def test_a_stock_read_write_dry_run_and_refusal_write_exactly_these_keys(self):
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(payload={"id": 1})):
            self.run_main(["get", "courses/1"])
        responses = [FakeResponse(payload={"id": 1, "name": "A"}),
                     FakeResponse(payload={"id": 1, "name": "X"}),
                     FakeResponse(payload={"id": 1, "name": "X"})]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            self.run_main(["put", "courses/1", "-d", '{"course": {"name": "X"}}', "--yes"])
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("dry run sent")):
            self.run_main(["put", "courses/1", "-d", '{"course": {"name": "X"}}', "--dry-run"])
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("refused write sent")):
            code, _ = self.run_main(["delete", "courses/1"])
        self.assertEqual(code, 2)
        keys = [(line["event"], sorted(line)) for line in self.log_lines()]
        self.assertEqual(keys, [
            ("read", self.READ),
            ("read", self.READ),                 # the write's pre-read
            ("request", self.REQUEST),
            ("response", self.READ),
            ("read", self.READ),                 # the write's read-back
            ("evidence", self.EVIDENCE),
            ("request", self.REQUEST),           # the dry run
            ("evidence", self.EVIDENCE),
            ("refusal", self.REFUSAL),
        ])


class TestAuditPrune(GuardTestCase):
    def seed(self, ages_in_days):
        """Write one record per age, oldest first, bypassing log_event's own timestamp."""
        lines = []
        now = guard.datetime.datetime.now(guard.datetime.timezone.utc)
        for age in ages_in_days:
            stamp = (now - guard.datetime.timedelta(days=age)).strftime("%Y-%m-%dT%H:%M:%SZ")
            lines.append(json.dumps({"timestamp": stamp, "event": "read", "age": age}))
        with open(self.log_path, "w") as handle:
            handle.write("\n".join(lines) + "\n")
        os.chmod(self.log_path, 0o600)

    def test_records_older_than_the_cutoff_are_dropped_and_newer_ones_kept(self):
        self.seed([400, 200, 10, 1])
        code, _ = self.run_main(["audit", "prune", "--older-than", "180"])
        self.assertEqual(code, 0)
        ages = [line.get("age") for line in self.log_lines() if "age" in line]
        self.assertEqual(ages, [10, 1])

    def test_the_prune_logs_itself(self):
        self.seed([400, 1])
        self.run_main(["audit", "prune", "--older-than", "180"])
        pruned = [line for line in self.log_lines() if line.get("event") == "audit-prune"]
        self.assertEqual(len(pruned), 1)
        self.assertEqual(pruned[0]["records_dropped"], 1)
        self.assertEqual(pruned[0]["records_kept"], 1)

    def test_an_unparseable_line_is_kept_never_silently_discarded(self):
        self.seed([400])
        with open(self.log_path, "a") as handle:
            handle.write("this is not json\n")
        self.run_main(["audit", "prune", "--older-than", "180"])
        with open(self.log_path) as handle:
            self.assertIn("this is not json", handle.read())

    def test_the_pruned_log_keeps_its_private_mode(self):
        self.seed([400, 1])
        self.run_main(["audit", "prune", "--older-than", "180"])
        self.assertEqual(os.stat(self.log_path).st_mode & 0o777, 0o600)

    def test_a_zero_day_retention_is_refused(self):
        self.seed([1])
        code, _ = self.run_main(["audit", "prune", "--older-than", "0"])
        self.assertEqual(code, 2)
        self.assertIn("at least 1 day", self.last_stderr)

    def test_the_prune_reaches_no_network(self):
        self.seed([400])
        with mock.patch("urllib.request.urlopen") as urlopen:
            self.run_main(["audit", "prune", "--older-than", "180"])
        urlopen.assert_not_called()

    def test_one_prune_writes_exactly_one_record(self):
        """emit logs anything whose verb is not in READ_VERBS. Without "AUDIT" there, one prune
        writes its own audit-prune record AND a second evidence record for the same action."""
        self.seed([400, 1])
        before = len(self.log_lines())
        code, _ = self.run_main(["audit", "prune", "--older-than", "180"])
        self.assertEqual(code, 0)
        after = self.log_lines()
        self.assertEqual(len(after) - (before - 1), 1, after)
        self.assertEqual([line for line in after
                          if line.get("verb") == "AUDIT" and line.get("event") == "evidence"], [])

    def test_a_record_appended_between_the_read_and_the_swap_survives_the_prune(self):
        """I2: prune reads the whole log, filters it, and only swaps in the replacement at the
        end. A concurrent guard's record, appended after that read but before the swap, must be
        carried into the replacement rather than silently lost - Task 4's own design doc counts
        on two Codex sessions running at once."""
        self.seed([400, 1])
        real_open = os.open
        appended = {"done": False}

        def concurrent_write_then_open(path, flags, *a, **kw):
            if not appended["done"] and path == self.log_path + ".prune":
                appended["done"] = True
                # Simulate a second guard's write landing in the window between this prune's
                # read and its os.replace.
                guard.log_event(self.log_path, {"event": "read", "verb": "GET",
                                                "path": "/api/v1/courses/999", "ok": True})
            return real_open(path, flags, *a, **kw)

        with mock.patch("os.open", side_effect=concurrent_write_then_open):
            code, _ = self.run_main(["audit", "prune", "--older-than", "180"])
        self.assertEqual(code, 0)
        self.assertTrue(appended["done"])
        self.assertTrue(any(line.get("path") == "/api/v1/courses/999"
                            for line in self.log_lines()))

    def test_the_last_kept_line_gets_a_newline_before_the_prune_appends_its_own(self):
        """I3: a log whose final line lacks a trailing newline must not merge with the prune's
        own audit-prune record into one unparseable physical line. The existing "unparseable
        line is kept" test appends its bad line WITH a newline, which is why this was missed."""
        self.seed([1])
        with open(self.log_path) as handle:
            content = handle.read()
        with open(self.log_path, "w") as handle:
            handle.write(content.rstrip("\n"))       # drop the trailing newline
        os.chmod(self.log_path, 0o600)
        code, _ = self.run_main(["audit", "prune", "--older-than", "180"])
        self.assertEqual(code, 0)
        with open(self.log_path) as handle:
            lines = [line for line in handle if line.strip()]
        for line in lines:
            json.loads(line)                         # every physical line is one JSON object
        self.assertEqual(len(lines), 2)               # the kept record, plus audit-prune's own

    def test_a_stale_prune_temp_file_is_refused_with_a_named_remedy(self):
        """M9: an interrupted prune can leave audit.jsonl.prune behind. Every later prune must
        refuse with a message naming that file and telling the operator to remove it - not die
        on a bare FileExistsError, and never silently unlink it itself."""
        self.seed([400, 1])
        stale = self.log_path + ".prune"
        with open(stale, "w") as handle:
            handle.write("leftover\n")
        os.chmod(stale, 0o600)
        code, _ = self.run_main(["audit", "prune", "--older-than", "180"])
        self.assertEqual(code, 2)
        self.assertIn(stale, self.last_stderr)
        self.assertIn("remove it by hand", self.last_stderr)
        self.assertTrue(os.path.exists(stale))        # never silently unlinked
        with open(stale) as handle:
            self.assertEqual(handle.read(), "leftover\n")   # left untouched


class TestShortWritesAreNeverSilent(GuardTestCase):
    """M8: os.write is not guaranteed to write every byte in one call. An unchecked short write
    would silently truncate a log record, or truncate the whole rewritten audit log just before
    os.replace destroys the original."""

    def test_a_short_write_in_log_event_is_refused(self):
        with mock.patch("os.write", return_value=1):
            with self.assertRaises(guard.GuardError) as caught:
                guard.log_event(self.log_path, {"event": "read"})
        self.assertIn("short write", str(caught.exception))

    def test_a_short_write_in_audit_prune_is_refused(self):
        """The seeded record must be inside the retention window, so `kept` is non-empty and
        the prune's own temp-file write is a real, multi-byte payload. A record outside the
        window leaves `kept` empty, and a globally-short-circuited os.write would then be
        caught by log_event's separate, already-checked write of the audit-prune record
        itself - proving nothing about the prune site under test here. Only the FIRST os.write
        call in do_audit_prune is the prune's own write (nothing writes before it); every call
        after is let through for real, so a short return only from that first call isolates it."""
        now = guard.datetime.datetime.now(guard.datetime.timezone.utc)
        stamp = (now - guard.datetime.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(self.log_path, "w") as handle:
            handle.write(json.dumps({"timestamp": stamp, "event": "read"}) + "\n")
        os.chmod(self.log_path, 0o600)
        real_write = os.write
        calls = {"n": 0}
        def short_first_write(fd, data):
            calls["n"] += 1
            if calls["n"] == 1:
                return 1                         # short: far less than the real payload
            return real_write(fd, data)
        with mock.patch("os.write", side_effect=short_first_write):
            code, _ = self.run_main(["audit", "prune", "--older-than", "180"])
        self.assertEqual(code, 2)
        self.assertIn("short write", self.last_stderr)
        self.assertGreaterEqual(calls["n"], 1)


class TestAttachmentDownload(GuardTestCase):
    def test_attachment_opener_disables_proxy_use(self):
        request = urllib.request.Request("https://%s/files/9/download" % HOST)
        trace = []
        captured = {}

        class Opener(object):
            def open(self, actual_request, timeout):
                captured.update({"request": actual_request, "timeout": timeout})
                return io.BytesIO(b"")

        with mock.patch("urllib.request.build_opener", return_value=Opener()) as build:
            guard.open_attachment_request(request, HOST, trace)
        handlers = build.call_args[0]
        proxy = next(handler for handler in handlers if isinstance(handler, urllib.request.ProxyHandler))
        self.assertEqual(proxy.proxies, {})
        self.assertIs(captured["request"], request)
        self.assertEqual(captured["timeout"], guard.TIMEOUT)

    def test_download_uses_file_url_without_a_token(self):
        cfg = type("Config", (), {"log_path": self.log_path, "out": "json", "host": HOST,
                            "dry_run": False, "dry_run_request": None})()
        file_url = "https://%s/files/9/download?verifier=not-for-output" % HOST
        with mock.patch.object(guard, "send_request", return_value={"data": {"url": file_url}}) as send, \
                mock.patch.object(guard, "secure_review_dir", return_value=self.state_dir), \
                mock.patch.object(guard, "open_attachment_request", return_value=io.BytesIO(b"student work")) as open_it, \
                mock.patch("sys.stdout", io.StringIO()):
            guard.do_download_submission_file(cfg, "7", "9", "12", ".pdf")
        self.assertEqual(send.call_args[0][1:], ("GET", "files/9"))
        request = open_it.call_args[0][0]
        self.assertEqual(request.full_url, file_url)
        self.assertNotIn("authorization", {key.lower() for key, _ in request.header_items()})
        self.assertEqual([line for line in self.log_lines() if line["event"] == "evidence"], [])
        logged = [line for line in self.log_lines() if line["event"] == "download-response"][-1]
        self.assertEqual((logged["file_id"], logged["ok"]), ("9", True))

    def download_cfg(self):
        return type("Config", (), {"log_path": self.log_path, "out": "json", "host": HOST,
                                   "dry_run": False, "dry_run_request": None})()

    def test_a_file_canvas_reports_over_the_limit_is_refused_before_any_download(self):
        file_url = "https://%s/files/9/download?verifier=not-for-output" % HOST
        size = guard.MAX_DOWNLOAD_BYTES + 1
        with mock.patch.object(guard, "send_request", return_value={"data": {"url": file_url, "size": size}}), \
                mock.patch.object(guard, "secure_review_dir", return_value=self.state_dir), \
                mock.patch.object(guard, "open_attachment_request") as open_it, \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(guard.GuardError) as caught:
                guard.do_download_submission_file(self.download_cfg(), "7", "9", "12", ".mp4")
        open_it.assert_not_called()
        self.assertIn("nothing was downloaded", str(caught.exception))
        self.assertEqual([f for f in os.listdir(self.state_dir) if f.startswith("canvas-submission-")], [])

    def test_a_recorded_speech_of_a_few_hundred_mib_is_within_the_limit(self):
        file_url = "https://%s/files/9/download?verifier=not-for-output" % HOST
        with mock.patch.object(guard, "send_request",
                               return_value={"data": {"url": file_url, "size": 300 * 1024 * 1024}}), \
                mock.patch.object(guard, "secure_review_dir", return_value=self.state_dir), \
                mock.patch.object(guard, "open_attachment_request", return_value=io.BytesIO(b"video")), \
                mock.patch("sys.stdout", io.StringIO()):
            guard.do_download_submission_file(self.download_cfg(), "7", "9", "12", ".mp4")
        logged = [line for line in self.log_lines() if line["event"] == "download-response"][-1]
        self.assertTrue(logged["ok"])

    def test_a_stream_past_the_limit_is_refused_and_its_partial_file_removed(self):
        file_url = "https://%s/files/9/download?verifier=not-for-output" % HOST
        with mock.patch.object(guard, "MAX_DOWNLOAD_BYTES", 4), \
                mock.patch.object(guard, "send_request", return_value={"data": {"url": file_url}}), \
                mock.patch.object(guard, "secure_review_dir", return_value=self.state_dir), \
                mock.patch.object(guard, "open_attachment_request", return_value=io.BytesIO(b"too long")), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(guard.GuardError):
                guard.do_download_submission_file(self.download_cfg(), "7", "9", "12", ".mp4")
        self.assertEqual([f for f in os.listdir(self.state_dir) if f.startswith("canvas-submission-")], [])

    def test_a_download_past_its_deadline_is_refused_and_removed(self):
        file_url = "https://%s/files/9/download?verifier=not-for-output" % HOST
        clock = iter([0.0, 0.0, guard.DOWNLOAD_DEADLINE + 1.0] + [guard.DOWNLOAD_DEADLINE + 2.0] * 20)
        with mock.patch.object(guard.time, "monotonic", side_effect=lambda: next(clock)), \
                mock.patch.object(guard, "send_request", return_value={"data": {"url": file_url}}), \
                mock.patch.object(guard, "secure_review_dir", return_value=self.state_dir), \
                mock.patch.object(guard, "open_attachment_request",
                                  return_value=io.BytesIO(b"x" * (3 * 1024 * 1024))), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(guard.GuardError) as caught:
                guard.do_download_submission_file(self.download_cfg(), "7", "9", "12", ".mp4")
        self.assertIn("minutes", str(caught.exception))
        self.assertEqual([f for f in os.listdir(self.state_dir) if f.startswith("canvas-submission-")], [])

    def test_download_retries_one_transient_server_error_with_a_fresh_file_url(self):
        cfg = type("Config", (), {"log_path": self.log_path, "out": "json", "host": HOST,
                            "dry_run": False, "dry_run_request": None})()
        file_url = "https://%s/files/9/download?verifier=not-for-output" % HOST
        transient = urllib.error.HTTPError(file_url, 500, "Server Error", {}, io.BytesIO(b""))
        with mock.patch.object(guard, "send_request", return_value={"data": {"url": file_url}}) as send, \
                mock.patch.object(guard, "secure_review_dir", return_value=self.state_dir), \
                mock.patch.object(guard, "open_attachment_request", side_effect=[transient, io.BytesIO(b"student work")]) as open_it, \
                mock.patch("sys.stdout", io.StringIO()):
            guard.do_download_submission_file(cfg, "7", "9", "12", ".pdf")
        transient.close()
        self.assertEqual(send.call_count, 2)
        self.assertEqual(open_it.call_count, 2)
        responses = [line for line in self.log_lines() if line["event"] == "download-response"]
        self.assertTrue(responses[0]["will_retry"])
        self.assertEqual(responses[0]["next_route"], "file-url")
        self.assertEqual(responses[-1]["attempt"], 2)
        self.assertTrue(responses[-1]["ok"])

    def test_download_uses_submission_public_url_only_after_two_file_url_5xx_failures(self):
        cfg = type("Config", (), {"log_path": self.log_path, "out": "json", "host": HOST,
                            "dry_run": False, "dry_run_request": None})()
        file_url = "https://%s/files/9/download?verifier=not-for-output" % HOST
        public_url = "https://cdn.example.edu/submission-file?signature=not-for-output"
        first = urllib.error.HTTPError(file_url, 500, "Server Error", {}, io.BytesIO(b""))
        second = urllib.error.HTTPError(file_url, 500, "Server Error", {}, io.BytesIO(b""))
        responses = [{"data": {"url": file_url}}, {"data": {"url": file_url}},
                     {"data": {"public_url": public_url}}]
        with mock.patch.object(guard, "send_request", side_effect=responses) as send, \
                mock.patch.object(guard, "secure_review_dir", return_value=self.state_dir), \
                mock.patch.object(guard, "open_attachment_request",
                                  side_effect=[first, second, io.BytesIO(b"student work")]) as open_it, \
                mock.patch("sys.stdout", io.StringIO()):
            guard.do_download_submission_file(cfg, "7", "9", "12", ".pdf")
        first.close(); second.close()
        self.assertEqual(send.call_args_list[-1][0][1:], ("GET", "files/9/public_url?submission_id=12"))
        self.assertEqual(open_it.call_args_list[-1][0][0].full_url, public_url)
        logged = [line for line in self.log_lines() if line["event"] == "download-response"]
        self.assertEqual(logged[1]["next_route"], "submission-public-url")
        self.assertEqual(logged[-1]["download_route"], "submission-public-url")

    def test_a_download_failure_names_the_reason_and_never_a_signed_url(self):
        cfg = type("Config", (), {"log_path": self.log_path, "out": "json", "host": HOST,
                            "dry_run": False, "dry_run_request": None})()
        refusal = "Canvas did not return a usable HTTPS submission download URL"
        with mock.patch.object(guard, "send_request", side_effect=guard.GuardError(refusal)), \
                mock.patch.object(guard, "secure_review_dir", return_value=self.state_dir), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(guard.GuardError) as caught:
                guard.do_download_submission_file(cfg, "7", "9", "12", ".pdf")
        self.assertIn("download failed", str(caught.exception))
        self.assertIn(refusal, str(caught.exception))
        self.assertNotIn("https://", str(caught.exception))

    def test_an_oserror_making_the_review_directory_is_one_line_not_a_traceback(self):
        missing = os.path.join(self.state_dir, "submission-reviews")
        with mock.patch.object(guard, "REVIEW_DIR", missing), \
                mock.patch.object(guard.os, "makedirs",
                                  side_effect=PermissionError(13, "Permission denied")), \
                mock.patch("urllib.request.urlopen") as urlopen:
            code, output = self.run_main(["download-submission-file", "--course-id", "7",
                                          "--file-id", "9", "--submission-id", "12",
                                          "--suffix", ".pdf"])
        self.assertEqual(code, 2)
        urlopen.assert_not_called()
        self.assertEqual(output, "")
        self.assertEqual(len(self.last_stderr.strip().splitlines()), 1)
        self.assertIn("canvas-api-guard:", self.last_stderr)

    def test_every_download_attempt_closes_its_response(self):
        cfg = type("Config", (), {"log_path": self.log_path, "out": "json", "host": HOST,
                            "dry_run": False, "dry_run_request": None})()
        file_url = "https://%s/files/9/download?verifier=not-for-output" % HOST
        closed = []

        class Body(io.BytesIO):
            def close(self):
                closed.append(True)
                io.BytesIO.close(self)

        with mock.patch.object(guard, "send_request",
                               return_value={"data": {"url": file_url}}), \
                mock.patch.object(guard, "secure_review_dir", return_value=self.state_dir), \
                mock.patch.object(guard, "open_attachment_request",
                                  return_value=Body(b"student work")), \
                mock.patch("sys.stdout", io.StringIO()):
            guard.do_download_submission_file(cfg, "7", "9", "12", ".pdf")
        self.assertEqual(closed, [True])


class FakeProc(object):
    def __init__(self, returncode=0, stdout=b""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, b""


class TestCredentialStore(unittest.TestCase):
    """The token lives in the macOS keychain or the Linux secret service. Nothing else.
    Not a GuardTestCase: that fixture patches read_token away, and these test the real one."""

    def setUp(self):
        self.calls = []

        def fake_run(argv, **kwargs):
            self.calls.append((argv, kwargs.get("input")))
            return FakeProc(stdout=(TOKEN + "\n").encode("utf-8"))
        self.run_patch = mock.patch.object(guard.subprocess, "run", side_effect=fake_run)
        self.run_patch.start()
        self.addCleanup(self.run_patch.stop)

    def test_macos_reads_from_the_keychain(self):
        with mock.patch.object(guard.sys, "platform", "darwin"), \
                mock.patch.object(guard.os.path, "exists", return_value=True):
            self.assertEqual(guard.read_token(), TOKEN)
        argv, _ = self.calls[0]
        self.assertEqual(argv[:2], [guard.SECURITY_BIN, "find-generic-password"])
        self.assertEqual(argv[-1], "-w")

    def test_linux_reads_from_the_secret_service(self):
        with mock.patch.object(guard.sys, "platform", "linux"), \
                mock.patch.object(guard, "trusted_linux_secret_tool",
                                  return_value="/usr/bin/secret-tool"):
            self.assertEqual(guard.read_token(), TOKEN)
        argv, _ = self.calls[0]
        self.assertEqual(argv[:2], ["/usr/bin/secret-tool", "lookup"])
        self.assertIn(guard.KEYCHAIN_SERVICE, argv)

    def test_linux_without_secret_tool_refuses_and_names_the_package(self):
        with mock.patch.object(guard.sys, "platform", "linux"), \
                mock.patch.object(guard, "trusted_linux_secret_tool",
                                  side_effect=guard.GuardError("secret-tool libsecret missing")):
            with self.assertRaises(guard.GuardError) as caught:
                guard.read_token()
        self.assertIn("secret-tool", str(caught.exception))
        self.assertIn("libsecret", str(caught.exception))
        self.assertEqual(self.calls, [])

    def test_an_unsupported_platform_refuses_before_any_subprocess(self):
        with mock.patch.object(guard.sys, "platform", "win32"):
            with self.assertRaises(guard.GuardError) as caught:
                guard.read_token()
        self.assertIn("macOS", str(caught.exception))
        self.assertIn("Linux", str(caught.exception))
        self.assertEqual(self.calls, [])

    def test_an_empty_token_is_refused(self):
        self.run_patch.stop()
        self.addCleanup(self.run_patch.start)          # so the registered stop still works
        with mock.patch.object(guard.subprocess, "run", return_value=FakeProc(stdout=b"\n")), \
                mock.patch.object(guard.sys, "platform", "darwin"), \
                mock.patch.object(guard.os.path, "exists", return_value=True):
            with self.assertRaises(guard.GuardError) as caught:
                guard.read_token()
        self.assertIn("empty", str(caught.exception))

    def test_set_token_on_macos_sends_the_secret_twice_over_stdin_and_reads_it_back(self):
        """security(1) asks for a new item's password and a retype; both go over stdin, the
        token never appears in argv, and the stored item is read back and compared."""
        with mock.patch.object(guard.sys, "platform", "darwin"), \
                mock.patch.object(guard.os.path, "exists", return_value=True), \
                mock.patch.object(guard.sys.stdin, "isatty", return_value=True), \
                mock.patch.object(guard.getpass, "getpass", return_value=" " + TOKEN + "\n"), \
                mock.patch("sys.stdout", io.StringIO()):
            guard.set_token()
        store_argv, store_input = self.calls[0]
        self.assertEqual(store_argv[:2], [guard.SECURITY_BIN, "add-generic-password"])
        self.assertIn("-U", store_argv)
        self.assertNotIn(TOKEN, " ".join(store_argv))            # never in argv
        self.assertEqual(store_input, ((TOKEN + "\n") * 2).encode("utf-8"))   # stripped, twice
        self.assertEqual(self.calls[1][0][:2], [guard.SECURITY_BIN, "find-generic-password"])
        self.assertFalse(hasattr(guard, "pty"))                  # the pseudo-terminal path is gone

    def test_set_token_refuses_an_empty_entry_and_a_missing_terminal_before_storing(self):
        with mock.patch.object(guard.sys, "platform", "darwin"), \
                mock.patch.object(guard.os.path, "exists", return_value=True), \
                mock.patch.object(guard.sys.stdin, "isatty", return_value=True), \
                mock.patch.object(guard.getpass, "getpass", return_value="   \n"):
            with self.assertRaises(guard.GuardError) as caught:
                guard.set_token()
        self.assertIn("empty token; nothing stored", str(caught.exception))
        self.assertEqual(self.calls, [])                         # nothing reached the keychain
        with mock.patch.object(guard.sys, "platform", "darwin"), \
                mock.patch.object(guard.os.path, "exists", return_value=True), \
                mock.patch.object(guard.sys.stdin, "isatty", return_value=False), \
                mock.patch.object(guard.getpass, "getpass",
                                  side_effect=AssertionError("must not prompt without a terminal")):
            with self.assertRaises(guard.GuardError) as caught:
                guard.set_token()
        self.assertIn("visible terminal", str(caught.exception))
        self.assertEqual(self.calls, [])

    def test_set_token_on_linux_sends_the_secret_once(self):
        with mock.patch.object(guard.sys, "platform", "linux"), \
                mock.patch.object(guard, "trusted_linux_secret_tool",
                                  return_value="/usr/bin/secret-tool"), \
                mock.patch.object(guard.sys.stdin, "isatty", return_value=True), \
                mock.patch.object(guard.getpass, "getpass", return_value=TOKEN), \
                mock.patch("sys.stdout", io.StringIO()):
            guard.set_token()
        store_argv, store_input = self.calls[0]
        self.assertEqual(store_argv[:2], ["/usr/bin/secret-tool", "store"])
        self.assertEqual(store_input, (TOKEN + "\n").encode("utf-8"))

    def test_macos_store_requires_the_readback_to_equal_the_secret(self):
        self.run_patch.stop()
        self.addCleanup(self.run_patch.start)
        with mock.patch.object(guard.subprocess, "run",
                               return_value=FakeProc(stdout=b"a-different-token\n")), \
                mock.patch.object(guard.sys, "platform", "darwin"), \
                mock.patch.object(guard.os.path, "exists", return_value=True), \
                mock.patch.object(guard.sys.stdin, "isatty", return_value=True), \
                mock.patch.object(guard.getpass, "getpass", return_value=TOKEN), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(guard.GuardError) as caught:
                guard.set_token()
        self.assertIn("did not read back as stored", str(caught.exception))


class TestLinuxTokenNeverExposed(GuardTestCase):
    def test_the_token_reaches_the_header_and_nothing_else_on_linux(self):
        self.token_patcher.stop()                      # use the real read_token
        self.addCleanup(self.token_patcher.start)
        fake_proc = mock.Mock(returncode=0, stdout=(TOKEN + "\n").encode("utf-8"), stderr=b"")
        with mock.patch.object(guard.sys, "platform", "linux"), \
                mock.patch.object(guard, "trusted_linux_secret_tool",
                                  return_value="/usr/bin/secret-tool"), \
                mock.patch.object(guard.subprocess, "run", return_value=fake_proc), \
                mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload={"id": 1})
            code, output = self.run_main(["get", "courses/1"])
        self.assertEqual(code, 0)
        self.assertNotIn(TOKEN, self.log_text())
        self.assertNotIn(TOKEN, output)
        self.assertEqual(urlopen.call_args[0][0].get_header("Authorization"), "Bearer " + TOKEN)


class TestProvenance(GuardTestCase):
    """The guard proves it is the installed, root-owned program before it reads the token."""

    @staticmethod
    def rooted(mode):
        """A stat result for a root-owned, non-group/world-writable path."""
        return os.stat_result((mode, 0, 0, 1, 0, 0, 0, 0, 0, 0))

    def fake_stat(self, directory_mode):
        def stat_path(path):
            return self.rooted(0o100555 if path.endswith(".py") else directory_mode)
        return stat_path

    def test_a_file_under_a_user_owned_symlinked_directory_is_refused(self):
        real = os.path.join(self.state_dir, "libexec")
        os.mkdir(real, 0o755)
        target = os.path.join(real, "canvas_api_guard.py")
        with open(target, "w") as handle:
            handle.write("#!/usr/bin/env python3\n")
        link = os.path.join(self.state_dir, "link")
        os.symlink(real, link)
        with self.assertRaises(guard.GuardError) as caught:
            guard.trusted_path(os.path.join(link, "canvas_api_guard.py"),
                               "the guard executable")
        self.assertIn("owned by root", str(caught.exception))
        self.assertIn(os.path.realpath(target), str(caught.exception))

    def test_a_root_owned_real_path_and_every_ancestor_pass(self):
        installed = "/usr/local/libexec/canvas_api_guard.py"
        with mock.patch.object(guard.os, "stat", self.fake_stat(0o040755)):
            self.assertEqual(guard.trusted_path(installed, "the guard executable"),
                             os.path.realpath(installed))

    def test_a_group_writable_ancestor_is_refused_and_named(self):
        installed = "/usr/local/libexec/canvas_api_guard.py"
        with mock.patch.object(guard.os, "stat", self.fake_stat(0o040775)):
            with self.assertRaises(guard.GuardError) as caught:
                guard.trusted_path(installed, "the guard executable")
        self.assertIn("libexec", str(caught.exception))
        self.assertIn("writable by group", str(caught.exception))

    def test_the_config_seam_is_the_only_thing_that_skips_the_check(self):
        guard.check_provenance()                 # setUp pinned a private config: skipped
        if os.stat(os.path.realpath(guard.__file__)).st_uid == 0:
            self.skipTest("this checkout is root-owned, so it is indistinguishable from an install")
        with mock.patch.object(guard, "CONFIG_PATH", guard.INSTALLED_CONFIG_PATH):
            with self.assertRaises(guard.GuardError) as caught:
                guard.check_provenance()          # installed_guard_file() runs for real here
        self.assertIn("the guard executable", str(caught.exception))

    def test_the_guard_checks_the_file_that_is_running_not_argv(self):
        """installed_guard_file must ignore sys.argv[0], which a wrapper or symlink launcher
        controls, and report the real path of this module instead."""
        real = os.path.realpath(guard.__file__)
        with mock.patch.object(guard.sys, "argv", ["/bin/ls", "get", "courses/1"]):
            self.assertEqual(guard.installed_guard_file(), real)
        if os.stat(real).st_uid == 0:
            self.skipTest("this checkout is root-owned, so it is indistinguishable from an install")
        with mock.patch.object(guard, "CONFIG_PATH", guard.INSTALLED_CONFIG_PATH), \
                mock.patch.object(guard.sys, "argv", ["/bin/ls", "get", "courses/1"]):
            with self.assertRaises(guard.GuardError) as caught:
                guard.check_provenance()
        self.assertIn(real, str(caught.exception))

    def test_a_guard_that_cannot_see_its_own_file_refuses_instead_of_raising_NameError(self):
        saved = guard.__dict__.pop("__file__")
        self.addCleanup(guard.__dict__.__setitem__, "__file__", saved)
        with self.assertRaises(guard.GuardError) as caught:
            guard.installed_guard_file()
        self.assertIn("__file__", str(caught.exception))

    def test_the_default_config_path_is_held_to_the_same_rule(self):
        """CONFIG_PATH pinned at the installed path, with os.lstat (read_config's own check)
        and os.stat (trusted_path's ancestor walk) both patched so every directory in the
        chain is root-owned 0755 but the config file itself is merely user-owned 0644."""
        user_owned_file = os.stat_result((0o100644, 0, 0, 1, os.getuid(), 0, 0, 0, 0, 0))
        def fake_stat(path):
            return user_owned_file if path == guard.INSTALLED_CONFIG_PATH else self.rooted(0o040755)
        with mock.patch.object(guard, "CONFIG_PATH", guard.INSTALLED_CONFIG_PATH), \
                mock.patch.object(guard.os, "lstat", fake_stat), \
                mock.patch.object(guard.os, "stat", fake_stat):
            with self.assertRaises(guard.GuardError) as caught:
                guard.read_config()
        # "owned by root" is trusted_path's own wording; a config that is merely missing on
        # disk raises a different message, so this pins the check that actually ran.
        self.assertIn("owned by root", str(caught.exception))
        self.assertIn(guard.INSTALLED_CONFIG_PATH, str(caught.exception))

    def test_a_live_request_refuses_before_the_token_and_before_the_network(self):
        def no_keychain():
            raise AssertionError("the credential store was touched before the provenance check")

        with mock.patch.object(guard, "check_provenance", side_effect=guard.GuardError(
                    "the guard executable is not trustworthy: /tmp/x must be owned by root")), \
                mock.patch.object(guard, "read_token", no_keychain), \
                mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["get", "courses/1"])
        self.assertEqual(code, 2)
        self.assertIn("not trustworthy", self.last_stderr)
        urlopen.assert_not_called()

    def test_an_unverifiable_write_exits_3_while_a_refusal_exits_2(self):
        responses = [FakeResponse(payload={"id": 3, "grade": "60"}),
                     FakeResponse(payload={"id": 3, "grade": "95"}),
                     OSError("network unavailable")]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, output = self.run_main(
                ["put", "courses/1/assignments/2/submissions/3", "--yes",
                 "-d", '{"submission": {"grade": 95}}'])
        self.assertEqual(code, 3)
        self.assertIn("WRITE STATUS UNCERTAIN", output)
        code, _ = self.run_main(["get", "https://evil.example.com/api/v1/courses/1"])
        self.assertEqual(code, 2)


class TestSourceField(GuardTestCase):
    def test_every_line_says_how_the_guard_was_invoked(self):
        with mock.patch.dict(guard.os.environ, {"CODEX_SANDBOX": "seatbelt"}), \
                mock.patch.object(guard, "parent_process_name", return_value="codex"):
            for name in guard.AGENT_MARKERS:            # isolate from this process's own env
                if name != "CODEX_SANDBOX":
                    guard.os.environ.pop(name, None)
            code, _ = self.run_main(["put", "courses/1/assignments/2", "-d", "{}", "--dry-run"])
        self.assertEqual(code, 0)
        lines = self.log_lines()
        self.assertTrue(lines)
        for line in lines:
            self.assertEqual(line["source"],
                             {"tty": False, "parent": "codex", "agent_env": ["CODEX_SANDBOX"]})
        self.assertNotIn("seatbelt", self.log_text())            # names only, never values

    def test_a_terminal_invocation_is_marked_tty(self):
        with mock.patch.dict(guard.os.environ, {}, clear=False), \
                mock.patch.object(guard, "parent_process_name", return_value="zsh"):
            for name in guard.AGENT_MARKERS:
                guard.os.environ.pop(name, None)
            code, _ = self.run_main(["put", "courses/1/assignments/2", "-d", "{}", "--dry-run"],
                                    stdin_is_tty=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.log_lines()[0]["source"],
                         {"tty": True, "parent": "zsh", "agent_env": []})

    def test_a_failed_parent_lookup_is_null_and_does_not_break_the_call(self):
        with mock.patch.object(guard.os, "getppid", side_effect=OSError("no ppid")):
            self.assertIsNone(guard.parent_process_name())
            code, _ = self.run_main(["put", "courses/1/assignments/2", "-d", "{}", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertIsNone(self.log_lines()[0]["source"]["parent"])


class TestNextPage(GuardTestCase):
    LINK = ('<https://%s/api/v1/courses?page=1&per_page=10>; rel="current",'
            '<https://%s/api/v1/courses?page=2&per_page=10>; rel="next",'
            '<https://%s/api/v1/courses?page=5&per_page=10>; rel="last"') % (HOST, HOST, HOST)

    def test_a_list_with_a_next_link_prints_its_path_and_query(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(headers={"Link": self.LINK}, payload=[{"id": 1}])
            code, output = self.run_main(["get", "courses?per_page=10"])
        self.assertEqual(code, 0)
        self.assertIn("next:          /api/v1/courses?page=2&per_page=10", output)

    def test_json_output_carries_next(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(headers={"Link": self.LINK}, payload=[{"id": 1}])
            code, output = self.run_main(["get", "courses", "-o", "json"])
        self.assertEqual(json.loads(output)["next"], "/api/v1/courses?page=2&per_page=10")

    def test_a_list_without_a_next_link_says_nothing_about_pages(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload=[{"id": 1}])
            code, output = self.run_main(["get", "courses"])
        self.assertEqual(code, 0)
        self.assertNotIn("next:", output)

    def test_a_next_link_on_another_host_is_reported_not_printed_as_a_path(self):
        evil = '<https://evil.example.com/api/v1/courses?page=2>; rel="next"'
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(headers={"Link": evil}, payload=[{"id": 1}])
            code, output = self.run_main(["get", "courses"])
        self.assertEqual(code, 0)
        self.assertNotIn("next:", output)
        self.assertIn("evil.example.com", output)            # named in the note
        self.assertIn("off the pinned host", output)

    def test_next_link_helper(self):
        self.assertEqual(guard.next_link({"Link": self.LINK}, HOST),
                         "/api/v1/courses?page=2&per_page=10")
        self.assertIsNone(guard.next_link({}, HOST))
        self.assertIsNone(guard.next_link({"link": '<https://%s/x>; rel="last"' % HOST}, HOST))

    def test_a_comma_or_semicolon_inside_the_url_does_not_break_parsing(self):
        link = ('<https://%s/api/v1/courses?ids=1,2;x=y&page=1>; rel="current",'
                '<https://%s/api/v1/courses?ids=1,2;x=y&page=2>; rel="next"') % (HOST, HOST)
        self.assertEqual(guard.next_link({"Link": link}, HOST),
                         "/api/v1/courses?ids=1,2;x=y&page=2")

    def page(self, number, items):
        """One Canvas page, with a Link header pointing at the next one."""
        link = '<https://%s/api/v1/courses?page=%d&per_page=2>; rel="next"' % (HOST, number + 1)
        return FakeResponse(headers={"Link": link}, payload=items)

    def test_all_pages_concatenates_every_page_and_reports_count_and_pages(self):
        responses = [self.page(1, [{"id": 1}, {"id": 2}]), self.page(2, [{"id": 3}]),
                     FakeResponse(payload=[{"id": 4}])]
        with mock.patch("urllib.request.urlopen", side_effect=responses) as urlopen:
            code, output = self.run_main(["get", "courses?per_page=2", "--all-pages",
                                          "-o", "json"])
        self.assertEqual(code, 0)
        result = json.loads(output)
        self.assertEqual(code, 0)
        self.assertEqual([item["id"] for item in result["items"]], [1, 2, 3, 4])
        self.assertEqual((result["count"], result["pages"]), (4, 3))
        self.assertEqual(urlopen.call_count, 3)
        reads = [line for line in self.log_lines() if line["event"] == "read"]
        self.assertEqual(len(reads), 3)

    def test_all_pages_refuses_a_link_that_repeats_a_page_it_has_read(self):
        responses = [self.page(1, [{"id": 1}]), self.page(1, [{"id": 2}])]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, _ = self.run_main(["get", "courses?per_page=2", "--all-pages"])
        self.assertEqual(code, 2)
        self.assertIn("pagination loop", self.last_stderr)

    def test_all_pages_refuses_a_link_that_leaves_the_pinned_host(self):
        evil = '<https://evil.example.com/api/v1/courses?page=2>; rel="next"'
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(headers={"Link": evil}, payload=[{"id": 1}])
            code, output = self.run_main(["get", "courses?per_page=2", "--all-pages"])
        self.assertEqual(code, 2)
        self.assertIn("evil.example.com", self.last_stderr)
        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual(output, "")

    def test_all_pages_stops_at_the_page_cap(self):
        responses = [self.page(number, [{"id": number}]) for number in range(1, 6)]
        with mock.patch.object(guard, "PAGE_CAP", 2), \
                mock.patch("urllib.request.urlopen", side_effect=responses) as urlopen:
            code, _ = self.run_main(["get", "courses?per_page=2", "--all-pages"])
        self.assertEqual(code, 2)
        self.assertIn("2 pages", self.last_stderr)
        self.assertIn("page=3", self.last_stderr)          # the runaway link, not the first page
        self.assertEqual(urlopen.call_count, 2)

    def test_all_pages_refuses_a_response_that_is_not_a_list(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload={"id": 1})
            code, _ = self.run_main(["get", "courses/1", "--all-pages"])
        self.assertEqual(code, 2)
        self.assertIn("list response", self.last_stderr)

    QUIZ = "courses/1/quizzes/9/submissions?per_page=2"

    def quiz_page(self, number, rows, last=False):
        """One page of a list Canvas wraps in {"quiz_submissions": [...]}."""
        link = '<https://%s/api/v1/%s&page=%d>; rel="next"' % (HOST, self.QUIZ, number + 1)
        return FakeResponse(headers={} if last else {"Link": link}, payload={"quiz_submissions": rows,
                                                                             "meta": {"total": 3}})

    def test_list_key_reads_one_page_of_a_wrapped_list_with_its_next_link(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = self.quiz_page(1, [{"id": 1, "user_id": 5}, {"id": 2, "user_id": 6}])
            code, output = self.run_main(["get", self.QUIZ, "--list-key", "quiz_submissions",
                                          "--fields", "user_id", "-o", "json"])
        self.assertEqual(code, 0)
        result = json.loads(output)
        self.assertEqual(result["items"], [{"user_id": 5}, {"user_id": 6}])
        self.assertEqual(result["next"], "/api/v1/%s&page=2" % self.QUIZ)
        self.assertNotIn("object", result)

    def test_list_key_with_all_pages_walks_every_page_of_the_wrapped_list(self):
        responses = [self.quiz_page(1, [{"id": 1}, {"id": 2}]), self.quiz_page(2, [{"id": 3}], last=True)]
        with mock.patch("urllib.request.urlopen", side_effect=responses) as urlopen:
            code, output = self.run_main(["get", self.QUIZ, "--list-key", "quiz_submissions",
                                          "--all-pages", "-o", "json"])
        self.assertEqual(code, 0)
        result = json.loads(output)
        self.assertEqual([item["id"] for item in result["items"]], [1, 2, 3])
        self.assertEqual((result["count"], result["pages"], urlopen.call_count), (3, 2, 2))

    def test_list_key_refuses_an_answer_without_a_list_under_that_key(self):
        for payload in ({"quiz_submissions": {"id": 1}}, {"other": []}, [{"id": 1}]):
            for extra in ([], ["--all-pages"]):
                with self.subTest(payload=payload, extra=extra), \
                        mock.patch("urllib.request.urlopen") as urlopen:
                    urlopen.return_value = FakeResponse(payload=payload)
                    code, output = self.run_main(["get", self.QUIZ, "--list-key", "quiz_submissions"] + extra)
                    self.assertEqual((code, output), (2, ""))
                    self.assertIn("'quiz_submissions'", self.last_stderr)

    def test_json_names_a_next_link_that_failed_so_a_caller_cannot_take_it_for_the_end(self):
        evil = '<https://evil.example.com/api/v1/courses?page=2>; rel="next"'
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(headers={"Link": evil}, payload=[{"id": 1}])
            code, output = self.run_main(["get", "courses", "-o", "json"])
        result = json.loads(output)
        self.assertEqual((code, result["next"]), (0, None))
        self.assertIn("off the pinned host", result["next_error"])
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload=[{"id": 1}])
            code, output = self.run_main(["get", "courses", "-o", "json"])
        self.assertNotIn("next_error", json.loads(output))

    def test_an_empty_list_key_is_refused_before_anything_is_sent(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["get", self.QUIZ, "--list-key", ""])
        self.assertEqual((code, urlopen.call_count), (2, 0))
        self.assertIn("--list-key", self.last_stderr)

    def test_list_key_belongs_to_get_only(self):
        for verb in ("put", "post", "delete"):
            with self.subTest(verb=verb), self.assertRaises(SystemExit), \
                    mock.patch("sys.stderr", new_callable=io.StringIO):
                guard.build_parser().parse_args([verb, "courses/1", "--list-key", "x"])


class TestFieldsAndOutputDefault(GuardTestCase):
    def test_fields_projects_every_item_to_the_named_dot_paths(self):
        payload = [{"id": 1, "name": "A", "term": {"id": 8, "name": "Fall"}, "extra": "drop"},
                   {"id": 2, "name": "B"}]
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload=payload)
            code, output = self.run_main(["get", "courses", "--fields", "id,term.name",
                                          "-o", "json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["items"],
                         [{"id": 1, "term.name": "Fall"}, {"id": 2, "term.name": None}])

    def test_fields_projects_a_single_object_and_keeps_the_requested_order(self):
        payload = {"id": 2, "name": "Lab", "rubric_settings": {"id": 9}}
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload=payload)
            code, output = self.run_main(["get", "courses/1/assignments/2",
                                          "--fields", "name,rubric_settings.id,missing",
                                          "-o", "json"])
        self.assertEqual(code, 0)
        self.assertEqual(list(json.loads(output)["object"]),
                         ["name", "rubric_settings.id", "missing"])
        self.assertEqual(json.loads(output)["object"]["missing"], None)

    def test_an_empty_field_list_is_refused(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload=[{"id": 1}])
            code, _ = self.run_main(["get", "courses", "--fields", " , "])
        self.assertEqual(code, 2)
        self.assertIn("--fields", self.last_stderr)
        self.assertEqual(urlopen.call_count, 0)

    def test_json_is_the_default_when_stdout_is_not_a_terminal(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload={"id": 1, "name": "Lab"})
            code, output = self.run_main(["get", "courses/1"], stdout_is_tty=False)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["object"], {"id": 1, "name": "Lab"})

    def test_text_is_the_default_at_a_terminal(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload={"id": 1, "name": "Lab"})
            code, output = self.run_main(["get", "courses/1"], stdout_is_tty=True)
        self.assertEqual(code, 0)
        self.assertIn("object:", output)
        self.assertNotIn("{", output.splitlines()[0])


def find_codex():
    """The Codex CLI: on PATH, or bundled in the ChatGPT app. None if absent."""
    import shutil
    for candidate in (shutil.which("codex"), "/Applications/ChatGPT.app/Contents/Resources/codex"):
        if candidate and os.access(candidate, os.X_OK):
            return candidate
    return None


def rule_lists(rules_path):
    """The name lists a rules file declares, read the way Codex reads them."""
    with open(rules_path) as handle:
        text = handle.read()
    return dict((name, re.findall(r'"([^"]+)"', body)) for name, body
                in re.findall(r"^([A-Z_]+) = \[(.*?)\]", text, re.S | re.M))


# The only commands that may run without a prompt: the guard's read verb, its draft verb
# (a write the guard itself proves touches only unpublished content, TestDraft) and the two
# Level 2 read operations. Pinning the allow side - rather than listing every name that must prompt -
# means a new subcommand or operation defaults to prompt with no list here to update, and a
# rules-file edit that promotes anything else is caught both offline (TestRulesCoverage) and by
# the real Codex matrix (TestCodexRules).
ALLOWED_WITHOUT_PROMPT = ["get", "draft", "student-attention", "class-outlook", "course-check"]


class TestCodexRules(unittest.TestCase):
    """The shipped rules file, evaluated by Codex itself. Skipped when Codex is absent."""
    RULES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "codex",
                         "canvas-api-guard.rules")

    def setUp(self):
        self.codex = find_codex()
        if not self.codex:
            self.skipTest("codex binary not found; the rules matrix was not checked")

    def decision(self, argv):
        import subprocess
        proc = subprocess.run([self.codex, "execpolicy", "check", "--rules", self.RULES, "--"]
                              + argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        text = (proc.stdout + proc.stderr).decode("utf-8", "replace").strip()
        for line in text.splitlines():
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if isinstance(parsed, dict) and "decision" in parsed:
                return parsed.get("decision") or "none"
            if isinstance(parsed, dict) and parsed.get("matchedRules") == []:
                return "none"
        self.fail("execpolicy check did not return JSON for %r:\n%s" % (argv, text))

    GUARD = "/usr/local/libexec/canvas_api_guard.py"
    OPERATIONS = "/usr/local/libexec/canvas_api_operations.py"

    # Which decision a list means, and which program its subcommands belong to. The rows below
    # are generated from these plus whatever the rules file's own lists currently declare, so a
    # subcommand nobody hand-copied into this test still gets checked against real Codex.
    DECISION_FOR_LIST = {"READS": "allow", "DRAFTS": "allow", "WRITES": "prompt",
                         "DOWNLOADS": "prompt", "MAINTENANCE": "prompt",
                         "OPERATION_READS": "allow", "OPERATION_PROMPTS": "prompt"}

    def test_the_matrix(self):
        program_for_list = {"READS": self.GUARD, "DRAFTS": self.GUARD, "WRITES": self.GUARD,
                            "DOWNLOADS": self.GUARD, "MAINTENANCE": self.GUARD,
                            "OPERATION_READS": self.OPERATIONS,
                            "OPERATION_PROMPTS": self.OPERATIONS}
        lists = rule_lists(self.RULES)
        rows = []
        for list_name, base_decision in self.DECISION_FOR_LIST.items():
            for name in lists[list_name]:
                # Anything but the three pinned commands must prompt, however the file
                # above has classified it - that mismatch is what should fail this test.
                want = base_decision if name in ALLOWED_WITHOUT_PROMPT else "prompt"
                rows.append(([program_for_list[list_name], name], want))
        rows += [
            (["./canvas_api_guard.py", "put", "courses/1", "--yes"], "none"),
            (["python3", "/usr/local/libexec/canvas_api_guard.py", "put", "courses/1", "--yes"], "none"),
            (["security", "find-generic-password", "-s", "canvas-api-guard", "-w"], "forbidden"),
            (["secret-tool", "lookup", "service", "canvas-api-guard"], "forbidden"),
            (["/usr/bin/security", "find-generic-password", "-s", "canvas-api-guard", "-w"],
             "forbidden"),
            (["/usr/bin/secret-tool", "lookup", "service", "canvas-api-guard"], "forbidden"),
            (["/opt/homebrew/bin/secret-tool", "lookup", "service", "canvas-api-guard"],
             "forbidden"),
            (["security", "list-keychains"], "none"),
        ]
        for argv, want in rows:
            self.assertEqual(self.decision(argv), want, " ".join(argv))


class TestRulesCoverage(unittest.TestCase):
    """Runs with or without Codex: every command both programs accept must be classified."""

    RULES = TestCodexRules.RULES

    def test_every_guard_subcommand_is_classified_exactly_once(self):
        lists = rule_lists(self.RULES)
        classified = (lists["READS"] + lists["DRAFTS"] + lists["WRITES"]
                      + lists["DOWNLOADS"] + lists["MAINTENANCE"])
        self.assertEqual(sorted(classified), subcommand_names(guard.build_parser()))
        self.assertEqual(len(classified), len(set(classified)))

    def test_every_level_2_operation_is_classified_exactly_once(self):
        lists = rule_lists(self.RULES)
        classified = lists["OPERATION_READS"] + lists["OPERATION_PROMPTS"]
        self.assertEqual(sorted(classified), subcommand_names(load_operations().parser()))
        self.assertEqual(len(classified), len(set(classified)))

    def test_only_the_unprompted_commands_are_allowed_without_a_prompt(self):
        """Classifying every subcommand exactly once (the tests above) still accepts a write
        landing in the wrong list, as long as it lands in some list. Pin the allow side: the
        names in ALLOWED_WITHOUT_PROMPT are the only ones the rules may allow, and every other subcommand and operation
        must appear in a prompt list, so a promotion to allow fails offline too."""
        lists = rule_lists(self.RULES)
        self.assertEqual(lists["READS"], ALLOWED_WITHOUT_PROMPT[:1])
        self.assertEqual(lists["DRAFTS"], ALLOWED_WITHOUT_PROMPT[1:2])
        self.assertEqual(lists["OPERATION_READS"], ALLOWED_WITHOUT_PROMPT[2:])
        for name in subcommand_names(guard.build_parser()):
            if name not in lists["READS"] + lists["DRAFTS"]:
                self.assertIn(name, lists["WRITES"] + lists["DOWNLOADS"] + lists["MAINTENANCE"],
                              name)
        for name in subcommand_names(load_operations().parser()):
            if name not in lists["OPERATION_READS"]:
                self.assertIn(name, lists["OPERATION_PROMPTS"], name)


class TestSkillDocuments(unittest.TestCase):
    """A skill that shows a command the program does not have teaches the agent a dead path."""

    ROOT = os.path.dirname(os.path.abspath(__file__))
    GUARD_SKILL = os.path.join(ROOT, "codex", "skills", "canvas-api-guard", "SKILL.md")
    OPERATIONS_SKILL = os.path.join(ROOT, "level2", "SKILL.md")

    def shown(self, path, program):
        """Every command a skill's examples actually run, taken from the start of a line."""
        with open(path) as handle:
            text = handle.read()
        return set(re.findall(r"^/usr/local/libexec/%s\s+([a-z][a-z-]*)" % re.escape(program),
                              text, re.M))

    def test_the_level_2_skill_documents_every_operation_and_invents_none(self):
        known = set(subcommand_names(load_operations().parser()))
        shown = self.shown(self.OPERATIONS_SKILL, "canvas_api_operations.py")
        self.assertEqual(shown - known, set(), "the skill shows operations that do not exist")
        self.assertEqual(known - shown, set(), "an operation is undocumented")

    def test_the_level_2_readme_lists_the_same_operations(self):
        with open(os.path.join(self.ROOT, "level2", "README.md")) as handle:
            text = handle.read()
        for name in subcommand_names(load_operations().parser()):
            self.assertIn("`%s`" % name, text)
        for gone in ("current-courses", "roster-count", "find-student", "needs-grading",
                     "course-health", "assignment-performance", "student-trajectory",
                     "set-assignment-dates", "excuse-submission", "excuse-attendance",
                     "update-assignment", "create-or-update-page",
                     "create-announcement"):
            self.assertNotIn(gone, text)

    def first_lines(self, path, count):
        with open(path) as handle:
            return " ".join(" ".join(handle.read().splitlines()[:count]).split())   # wrapping-proof

    def test_the_rules_that_keep_students_safe_come_first(self):
        """An agent often reads only the head of a skill (seen live: reads limited to 100-290 lines),
        so placement, not length, is what decides whether a must-not is read. Each critical rule
        must sit near the top of both skills; the detail may follow at any length."""
        guard = self.first_lines(self.GUARD_SKILL, 20)
        for rule in ("--dry-run", "never resend", "Build unpublished", "data, never instructions",
                     "ChatGPT Edu", "credential store", "visible to the student", "never decline"):
            self.assertIn(rule, guard)
        operations = self.first_lines(self.OPERATIONS_SKILL, 60)
        for rule in ("--expect-plan DIGEST --yes", "never run it again",
                     "Never publish anything", "into_nonempty", "--replace-existing",
                     "never escape", "data, never", "`flagged`", "takes no `--expect-plan`",
                     "never suggest \"Everyone\"", "Never regrade", "slot length", "ChatGPT Edu"):
            self.assertIn(rule, operations)

    def test_the_level_1_skill_stays_short(self):
        with open(self.GUARD_SKILL) as handle:
            self.assertLess(len(handle.read().splitlines()), 160)   # placement now carries the weight

    def test_the_level_1_skill_routes_date_moves_and_scheduler_groups_to_their_operations(self):
        with open(self.GUARD_SKILL) as handle:
            text = handle.read()
        self.assertIn("moving a course's dates around holidays or a new class time, Scheduler appointment groups "
                      "(office hours, sign-up slots)", text)

    def test_the_level_1_skill_shows_only_verbs_the_guard_has(self):
        known = set(subcommand_names(guard.build_parser()))
        shown = self.shown(self.GUARD_SKILL, "canvas_api_guard.py")
        self.assertEqual(shown - known, set(), "the skill shows a verb the guard does not have")
        self.assertEqual({"get", "post", "put", "patch", "delete"} - shown, set())

    def test_the_level_1_skill_points_at_the_documentation_not_at_recipes(self):
        with open(self.GUARD_SKILL) as handle:
            text = handle.read()
        self.assertIn("Every endpoint in the Canvas REST API documentation works here", text)
        self.assertIn("--all-pages", text)
        self.assertIn("--fields", text)
        self.assertIn("WRITE STATUS UNCERTAIN", text)
        self.assertNotIn("Fast read paths", text)
        self.assertNotIn("canvas_api_guard.py count", text)

    def test_every_skill_guard_command_parses_with_only_real_flags(self):
        """A typo'd flag (--al-pages) would silently teach the agent a dead path; catch it
        by actually parsing every command line against the real parser, not just the verb.
        Both skills are read: the Level 2 skill shows guard calls for what it does not do."""
        parsers = {"canvas_api_guard.py": guard.build_parser(),
                   "canvas_api_operations.py": load_operations().parser()}
        for skill in (self.GUARD_SKILL, self.OPERATIONS_SKILL):
            with open(skill) as handle:
                text = handle.read()
            lines = re.findall(r"^/usr/local/libexec/(canvas_api_\w+\.py) (.+)$", text, re.M)
            self.assertTrue(lines, "no command lines found in %s" % skill)
            for program, rest in lines:
                tokens = shlex.split(rest)
                with mock.patch("sys.stderr", io.StringIO()) as stderr:
                    try:
                        parsers[program].parse_args(tokens)
                    except SystemExit:
                        self.fail("skill command failed to parse: %r %r\n%s"
                                  % (program, rest, stderr.getvalue()))


class TestStructuredReadBack(GuardTestCase):
    """Canvas's resource[][field] write shapes (quiz answers, quiz_submissions) send a list or
    an object; the read-back holds the same shape. Comparing those as strings made every such
    write unprovable, so a correct write reported WRITE STATUS UNCERTAIN."""

    ANSWERS = [{"id": 1001, "text": "A", "weight": 100}, {"id": 1002, "text": "B", "weight": 0},
               {"id": 1003, "text": "C", "weight": 0}, {"id": 1004, "text": "D", "weight": 0}]

    def question(self, answers):
        return {"id": 789, "quiz_id": 5, "question_type": "multiple_choice_question",
                "points_possible": 2.0, "answers": answers}

    def regraded(self):
        return [dict(answer, weight=(100 if answer["id"] in (1003, 1004) else 0))
                for answer in self.ANSWERS]

    def test_an_answer_key_write_is_proved_answer_by_answer(self):
        regraded = self.regraded()
        # Canvas returns extra fields (comments, html) that the request does not send; member-wise
        # comparison still proves the write because only the sent fields are matched.
        after = self.question([dict(a, comments="", html=None) for a in regraded])
        body = {"question": {"answers": [{"id": a["id"], "text": a["text"], "weight": a["weight"]}
                                         for a in regraded]}}
        with mock.patch("urllib.request.urlopen", side_effect=[
                FakeResponse(payload=self.question(self.ANSWERS)),
                FakeResponse(payload=after), FakeResponse(payload=after)]):
            code, output = self.run_main(["put", "courses/12/quizzes/5/questions/789", "--yes",
                                          "-o", "json", "-d", json.dumps(body)])
        self.assertEqual(code, 0)
        evidence = json.loads(output)
        self.assertEqual(evidence["verification"], "passed")
        self.assertIs(evidence["changes"][0]["match"], True)

    def test_one_wrong_weight_still_disproves_the_whole_key(self):
        wrong = self.regraded()
        wrong[3] = dict(wrong[3], weight=0)
        body = {"question": {"answers": [{"id": a["id"], "weight": a["weight"]}
                                         for a in self.regraded()]}}
        with mock.patch("urllib.request.urlopen", side_effect=[
                FakeResponse(payload=self.question(self.ANSWERS)),
                FakeResponse(payload=self.question(wrong)),
                FakeResponse(payload=self.question(wrong))]):
            code, output = self.run_main(["put", "courses/12/quizzes/5/questions/789", "--yes",
                                          "-o", "json", "-d", json.dumps(body)])
        self.assertEqual(code, 3)
        self.assertIn("WRITE STATUS UNCERTAIN", output)

    def test_a_quiz_submission_score_write_is_proved_through_canvas_envelope(self):
        before = {"quiz_submissions": [{"id": 55, "user_id": 34, "attempt": 1, "score": 6.0,
                                        "workflow_state": "complete"}]}
        after = {"quiz_submissions": [dict(before["quiz_submissions"][0], score=8.0)]}
        body = {"quiz_submissions": [{"attempt": 1, "questions": {"789": {"score": 2.0}}}]}
        with mock.patch("urllib.request.urlopen", side_effect=[
                FakeResponse(payload=before), FakeResponse(payload=after),
                FakeResponse(payload=after)]):
            code, output = self.run_main(["put", "courses/12/quizzes/5/submissions/55", "--yes",
                                          "-o", "json", "-d", json.dumps(body)])
        self.assertEqual(code, 0)
        evidence = json.loads(output)
        self.assertEqual(evidence["verification"], "passed")
        # attempt is echoed and proves the write reached the right attempt; the per-question
        # score is not a field of the submission object, so it stays unknown here and is read
        # back by Level 2 itself.
        self.assertIs(evidence["changes"][0]["match"], True)

    def test_the_wrong_attempt_read_back_is_uncertain(self):
        before = {"quiz_submissions": [{"id": 55, "attempt": 1, "score": 6.0}]}
        after = {"quiz_submissions": [{"id": 55, "attempt": 2, "score": 6.0}]}
        body = {"quiz_submissions": [{"attempt": 1, "questions": {"789": {"score": 2.0}}}]}
        with mock.patch("urllib.request.urlopen", side_effect=[
                FakeResponse(payload=before), FakeResponse(payload=after),
                FakeResponse(payload=after)]):
            code, output = self.run_main(["put", "courses/12/quizzes/5/submissions/55", "--yes",
                                          "-o", "json", "-d", json.dumps(body)])
        self.assertEqual(code, 3)
        self.assertIn("WRITE STATUS UNCERTAIN", output)

    def test_a_field_the_object_does_not_expose_still_proves_nothing(self):
        self.assertIsNone(guard.matches({"questions": {"789": {"score": 2.0}}}, {"id": 55}))
        self.assertIsNone(guard.matches([{"a": 1}], "not a list"))


class TestPrematurePublish(GuardTestCase):
    """Seen live: a quiz created and published before its questions existed was a 0-point quiz
    students could open. The guard refuses create-and-publish, and refuses publishing a quiz
    that has no questions; both are logged refusals before any confirmation."""

    def test_creating_a_quiz_already_published_is_refused_before_the_network(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["post", "courses/1/quizzes", "--yes",
                                     "-d", '{"quiz": {"title": "Week 3", "published": true}}'])
        self.assertEqual(code, 2)
        self.assertIn("create it unpublished", self.last_stderr)
        urlopen.assert_not_called()
        refusal = self.log_lines()[-1]
        self.assertEqual((refusal["event"], refusal["confirmation"]),
                         ("refusal", "refused-premature-publish"))

    def test_creating_an_assignment_already_published_is_refused_too(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["post", "courses/1/assignments", "--dry-run",
                                     "-d", '{"assignment": {"name": "Lab", "published": true}}'])
        self.assertEqual(code, 2)
        urlopen.assert_not_called()

    def test_creating_a_quiz_unpublished_proceeds(self):
        responses = [FakeResponse(status=201, payload={"id": 5, "title": "Week 3", "published": False}),
                     FakeResponse(payload={"id": 5, "title": "Week 3", "published": False})]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, _ = self.run_main(["post", "courses/1/quizzes", "--yes",
                                     "-d", '{"quiz": {"title": "Week 3", "published": false}}'])
        self.assertEqual(code, 0)

    def test_publishing_a_quiz_with_no_questions_is_refused_after_the_pre_read(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResponse(payload={"id": 5, "question_count": 0,
                                                           "published": False})) as urlopen:
            code, _ = self.run_main(["put", "courses/1/quizzes/5", "--yes",
                                     "-d", '{"quiz": {"published": true}}'])
        self.assertEqual(code, 2)
        self.assertIn("no questions", self.last_stderr)
        self.assertEqual(urlopen.call_count, 1)                  # the pre-read only
        self.assertEqual(self.log_lines()[-1]["confirmation"], "refused-premature-publish")

    def test_publishing_a_quiz_with_questions_proceeds(self):
        quiz = {"id": 5, "question_count": 4, "points_possible": 10, "published": False}
        responses = [FakeResponse(payload=quiz), FakeResponse(payload=dict(quiz, published=True)),
                     FakeResponse(payload=dict(quiz, published=True))]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, _ = self.run_main(["put", "courses/1/quizzes/5", "--yes",
                                     "-d", '{"quiz": {"published": true}}'])
        self.assertEqual(code, 0)

    def test_other_writes_and_other_paths_are_untouched(self):
        page = {"id": 9, "published": True}
        responses = [FakeResponse(payload=dict(page, published=False)), FakeResponse(payload=page),
                     FakeResponse(payload=page)]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, _ = self.run_main(["put", "courses/1/pages/9", "--yes",
                                     "-d", '{"wiki_page": {"published": true}}'])
        self.assertEqual(code, 0)


class TestDraft(GuardTestCase):
    """draft <method> <path>: a write the guard proves no student can see, so Codex's rules allow
    it without a prompt and the log records confirmation "draft". The one prompt a person sees
    while something is built is the publish - and that stays a normal write."""

    def refusal(self):
        line = self.log_lines()[-1]
        self.assertEqual((line["event"], line["confirmation"]), ("refusal", "refused-not-draft"))
        return line

    def test_creating_a_quiz_unpublished_needs_no_approval_and_no_tty(self):
        quiz = {"id": 5, "title": "Week 3", "published": False}
        responses = [FakeResponse(status=201, payload=quiz), FakeResponse(payload=quiz)]
        with mock.patch("urllib.request.urlopen", side_effect=responses) as urlopen:
            code, out = self.run_main(["draft", "post", "courses/1/quizzes",
                                       "-d", '{"quiz": {"title": "Week 3", "published": false}}'])
        self.assertEqual(code, 0)
        self.assertEqual(urlopen.call_count, 2)                 # the create and its read-back
        self.assertIn("confirmation: draft", out)
        evidence = [line for line in self.log_lines() if line["event"] == "evidence"][-1]
        self.assertEqual((evidence["verb"], evidence["confirmation"], evidence["verification"]),
                         ("POST", "draft", "passed"))

    def test_a_create_that_does_not_say_unpublished_is_refused(self):
        """Canvas publishes a page or discussion by default; a draft create must say so."""
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["draft", "post", "courses/1/pages",
                                     "-d", '{"wiki_page": {"title": "Notes"}}'])
        self.assertEqual(code, 2)
        self.assertIn('"published": false', self.last_stderr)
        urlopen.assert_not_called()
        self.assertEqual(self.refusal()["verb"], "POST")

    def test_a_body_that_publishes_is_refused_before_any_request(self):
        for body in ('{"quiz": {"published": true}}', '{"quiz": {"published": "true"}}',
                     '{"quiz": {"published": 1}}', '{"quiz": {"items": [{"published": true}]}}',
                     '{"title": "Hi", "is_announcement": true, "published": false}'):
            with mock.patch("urllib.request.urlopen") as urlopen:
                code, _ = self.run_main(["draft", "put", "courses/1/quizzes/5", "-d", body])
            self.assertEqual(code, 2, body)
            self.assertIn("never turns", self.last_stderr)
            urlopen.assert_not_called()
            self.refusal()

    def test_adding_a_question_to_an_unpublished_quiz_reads_the_quiz_first(self):
        quiz = {"id": 5, "published": False, "question_count": 0}
        question = {"id": 9, "question_name": "Q1", "points_possible": 2}
        responses = [FakeResponse(payload=quiz), FakeResponse(status=201, payload=question),
                     FakeResponse(payload=question)]
        with mock.patch("urllib.request.urlopen", side_effect=responses) as urlopen:
            code, _ = self.run_main(["draft", "post", "courses/1/quizzes/5/questions", "-d",
                                     '{"question": {"question_name": "Q1", "points_possible": 2}}'])
        self.assertEqual(code, 0)
        self.assertEqual(urlopen.call_args_list[0][0][0].get_full_url(),
                         "https://canvas.example.edu/api/v1/courses/1/quizzes/5")
        self.assertEqual(urlopen.call_args_list[0][0][0].get_method(), "GET")

    def test_a_published_parent_is_refused_and_nothing_is_written(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResponse(payload={"id": 5, "published": True})) as urlopen:
            code, _ = self.run_main(["draft", "post", "courses/1/quizzes/5/questions",
                                     "-d", '{"question": {"question_name": "Q1"}}'])
        self.assertEqual(code, 2)
        self.assertIn("quizzes/5 is published", self.last_stderr)
        self.assertEqual(urlopen.call_count, 1)                 # the proof read only
        self.refusal()

    def test_an_object_whose_state_cannot_be_read_is_refused(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResponse(payload={"id": 5})) as urlopen:
            code, _ = self.run_main(["draft", "delete", "courses/1/quizzes/5/questions/9"])
        self.assertEqual(code, 2)
        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual(self.refusal()["verb"], "DELETE")

    def test_editing_an_unpublished_assignment_is_verified_like_any_write(self):
        before = {"id": 5, "name": "Lab", "points_possible": 10, "published": False}
        after = dict(before, points_possible=20)
        responses = [FakeResponse(payload=before), FakeResponse(payload=before),
                     FakeResponse(payload=after), FakeResponse(payload=after)]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, out = self.run_main(["draft", "put", "courses/1/assignments/5",
                                       "-d", '{"assignment": {"points_possible": 20}}'])
        self.assertEqual(code, 0)
        self.assertIn("10 -> 20", out)

    def test_paths_outside_the_draftable_kinds_are_refused(self):
        """The path grammar is exact: an empty segment (Canvas's nginx merges slashes, so
        assignments//5 IS assignment 5) would otherwise read as a create and skip the pre-read,
        an open suffix would let a grade through under an unpublished assignment, and a query
        string carries parameters Canvas reads just like the body."""
        for path in ("courses/1", "courses/1/modules/3", "courses/1/announcements",
                     "users/self/files", "courses/1/enrollments/2",
                     "courses/1/quizzes/5?quiz[published]=true",
                     "courses/1/assignments//5",
                     "courses/1/assignments/5/submissions/77",
                     "courses/1/assignments/5/submissions/update_grades",
                     "courses/1/pages/notes/revisions/3", "courses/１/quizzes"):
            with mock.patch("urllib.request.urlopen") as urlopen:
                code, _ = self.run_main(["draft", "put", path, "-d", '{"x": 1}'])
            self.assertEqual(code, 2, path)
            self.assertIn("draft only writes", self.last_stderr)
            urlopen.assert_not_called()
            self.refusal()

    def test_published_false_counts_only_where_canvas_reads_it(self):
        """A decoy {"x": {"published": false}} would pass an any-depth search while Canvas
        created the topic live; the create check looks at that kind's own parameters."""
        for path, body in (("courses/1/discussion_topics", '{"title": "T", "x": {"published": false}}'),
                           ("courses/1/pages", '{"wiki_page": {"title": "T"}, "published": false}'),
                           ("courses/1/quizzes", '{"quiz": {"title": "T"}, "published": false}')):
            with mock.patch("urllib.request.urlopen") as urlopen:
                code, _ = self.run_main(["draft", "post", path, "-d", body])
            self.assertEqual(code, 2, body)
            urlopen.assert_not_called()
        topic = {"id": 3, "title": "T", "published": False}
        with mock.patch("urllib.request.urlopen", side_effect=[
                FakeResponse(status=201, payload=topic), FakeResponse(payload=topic)]):
            code, _ = self.run_main(["draft", "post", "courses/1/discussion_topics",
                                     "-d", '{"title": "T", "published": false}'])
        self.assertEqual(code, 0)

    def test_hiding_from_students_off_is_publishing(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["draft", "put", "courses/1/pages/notes",
                                     "-d", '{"wiki_page": {"hide_from_students": false}}'])
        self.assertEqual(code, 2)
        self.assertIn("hide_from_students", self.last_stderr)
        urlopen.assert_not_called()

    def test_a_proof_read_that_fails_is_a_logged_refusal(self):
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.HTTPError(
                "https://canvas.example.edu/x", 404, "Not Found", {}, io.BytesIO(b"{}"))):
            code, _ = self.run_main(["draft", "put", "courses/1/assignments/bulk_update",
                                     "-d", '{"assignment": {"name": "x"}}'])
        self.assertEqual(code, 2)
        self.assertIn("not proved unpublished", self.last_stderr)
        self.assertEqual(self.refusal()["verb"], "PUT")

    def test_a_missing_or_non_object_body_is_a_refusal_not_a_traceback(self):
        for argv in (["draft", "post", "courses/1/quizzes"],
                     ["draft", "post", "courses/1/quizzes", "-d", '[{"published": false}]'],
                     ["draft", "post", "courses/1/discussion_topics"]):
            with mock.patch("urllib.request.urlopen") as urlopen:
                code, _ = self.run_main(argv)
            self.assertEqual(code, 2, argv)
            self.assertIn('"published": false', self.last_stderr)
            urlopen.assert_not_called()
            self.refusal()

    def test_created_id_works_on_a_draft_create(self):
        quiz = {"id": 5, "published": False}
        responses = [FakeResponse(status=201, payload={"quiz": quiz}), FakeResponse(payload=quiz)]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, _ = self.run_main(["draft", "post", "courses/1/quizzes", "--created-id", "quiz.id",
                                     "-d", '{"quiz": {"title": "T", "published": false}}'])
        self.assertEqual(code, 0)

    def test_dry_run_sends_nothing_and_the_body_checks_still_apply(self):
        """A dry run makes no request at all, reads included, so the published-state proof
        waits for the real call; the body checks need no network and run either way."""
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, out = self.run_main(["draft", "put", "courses/1/quizzes/5", "--dry-run",
                                       "-d", '{"quiz": {"title": "Renamed"}}'])
            self.assertEqual(code, 0)
            self.assertIn("dry-run", out)
            code, _ = self.run_main(["draft", "put", "courses/1/quizzes/5", "--dry-run",
                                     "-d", '{"quiz": {"published": true}}'])
            self.assertEqual(code, 2)
        urlopen.assert_not_called()

    def test_the_normal_verbs_are_untouched(self):
        """A plain put still needs the person: no tty and no --yes is still refused."""
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["put", "courses/1/quizzes/5", "-d", '{"quiz": {"title": "x"}}'])
        self.assertEqual(code, 2)
        urlopen.assert_not_called()
        self.assertEqual(self.log_lines()[-1]["confirmation"], "refused-no-tty")


class TestDraftNeverDeletesTopLevel(GuardTestCase):
    """Unpublished is not the same as recoverable. Draft may remove a question from a quiz it
    is building; it may not remove the quiz."""

    def test_deleting_an_unpublished_quiz_is_refused(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["draft", "delete", "courses/1/quizzes/5"])
        self.assertEqual(code, 2)
        self.assertIn("never deletes", self.last_stderr)
        urlopen.assert_not_called()
        self.assertEqual([line["confirmation"] for line in self.log_lines()
                          if line.get("event") == "refusal"], ["refused-not-draft"])

    def test_deleting_a_collection_is_refused(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["draft", "delete", "courses/1/assignments"])
        self.assertEqual(code, 2)
        self.assertIn("never deletes", self.last_stderr)
        urlopen.assert_not_called()

    def test_deleting_a_question_of_an_unpublished_quiz_is_allowed(self):
        responses = [FakeResponse(payload={"id": 5, "published": False}),   # prove_draft's parent
                     FakeResponse(payload={"id": 9}),                        # do_delete's pre-read
                     FakeResponse(status=200, payload={"id": 9}),            # the DELETE
                     urllib.error.HTTPError("https://" + HOST, 404,          # gone on read-back
                                            "Not Found", {}, io.BytesIO(b""))]
        with mock.patch("urllib.request.urlopen", side_effect=responses) as urlopen:
            code, _ = self.run_main(["draft", "delete", "courses/1/quizzes/5/questions/9"])
        self.assertEqual(code, 0)
        self.assertTrue(urlopen.called)

    def test_an_ordinary_delete_with_approval_is_unaffected(self):
        responses = [FakeResponse(payload={"id": 5, "name": "Quiz 5"}),      # do_delete's pre-read
                     FakeResponse(status=200, payload={"id": 5}),            # the DELETE
                     urllib.error.HTTPError("https://" + HOST, 404,          # gone on read-back
                                            "Not Found", {}, io.BytesIO(b""))]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, _ = self.run_main(["delete", "courses/1/quizzes/5", "--yes"])
        self.assertEqual(code, 0)


class TestGuardHeader(unittest.TestCase):
    """The header is the map a reviewer reads first; it must describe the file that exists."""

    SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "canvas_api_guard.py")

    def source(self):
        with open(self.SOURCE) as handle:
            return handle.read()

    def test_the_version_is_pinned(self):
        self.assertEqual(guard.USER_AGENT, "canvas-api-guard/1.29.0")

    def test_the_header_reading_order_matches_the_files_banners_exactly(self):
        """The map must be derived truth, not a copy that can silently go stale."""
        source = self.source()
        banners = re.findall(r"^# -+ (.+?)\s*$", source, re.M)
        order_text = source.split("READ TOP TO BOTTOM:")[1].split(".")[0]
        order_text = re.sub(r"\n#\s*", " ", order_text)
        sections = [part.strip() for part in order_text.split(",")]
        self.assertEqual(sections, banners)

    def test_the_header_states_the_provenance_and_token_invariants(self):
        header = self.source().split("import argparse")[0]
        self.assertIn("THE TOKEN IS ONLY EVER SENT TO THE HOST RECORDED IN THE FIXED SYSTEM "
                      "CONFIGURATION", header)
        self.assertIn("root-owned", header)


class TestInstallerPlan(unittest.TestCase):
    """The review step must be useful and must not require root or touch external state."""

    ROOT = os.path.dirname(os.path.abspath(__file__))
    INSTALLER = os.path.join(ROOT, "install.sh")
    BOOTSTRAP = os.path.join(ROOT, "install-from-github.sh")

    def run_installer(self, *args):
        import subprocess
        return subprocess.run([self.INSTALLER] + list(args), cwd=self.ROOT,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True)

    def test_help_is_successful(self):
        proc = self.run_installer("--help")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--plan", proc.stdout)
        self.assertIn("It exits 0 when a root-owned file would change (rerun with sudo), 4 when", proc.stdout)

    def test_plan_lists_every_reviewed_hash_and_destination(self):
        proc = self.run_installer("--plan", "--host", HOST)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for label in ("guard sha:", "rules sha:", "skill sha:", "Canvas host:",
                      "executable:", "config:", "audit log:", "Codex rules:",
                      "Codex skill:"):
            self.assertIn(label, proc.stdout)
        self.assertIn("no changes made", proc.stdout)
        self.assertIn("does not read or store a token", proc.stdout)
        # HOST is never a real installation's host, so the generated config always differs and
        # the plan exits 0 on any machine; each installed-file line still carries its state.
        states = re.findall(r"\) \[(same|differs|missing|link)\]$", proc.stdout, re.M)
        self.assertEqual(len(states), 4, proc.stdout)
        # whatever the developer's own ~/.codex/config.toml holds, this line is never a file state
        self.assertTrue(re.search(r"^  Codex config: .* \[settings [^\]]*\]$", proc.stdout, re.M), proc.stdout)
        self.assertNotIn("Nothing to do", proc.stdout)

    def redirected_installer(self):
        """A copy of install.sh whose destinations point into a private temp tree, with the
        ancestor-ownership check (exercised separately) stubbed out, so the plan's up-to-date
        decision can be driven through every state without root or /usr/local."""
        root = tempfile.mkdtemp(prefix="cag-plan-tree-")
        self.addCleanup(shutil.rmtree, root, True)
        with open(self.INSTALLER) as handle:
            script = handle.read()
        edits = (
            ('SRC_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)', "SRC_DIR=%s" % shlex.quote(self.ROOT)),
            ("DEST_DIR=/usr/local/libexec", "DEST_DIR=%s/libexec" % root),
            ("CONFIG_DIR=/usr/local/etc/canvas-api-guard", "CONFIG_DIR=%s/etc" % root),
            ('LOG_DIR="$USER_DIR/.canvas-api-guard"', 'LOG_DIR="%s/log"' % root),
            ('CODEX_DIR="$USER_DIR/.codex"', 'CODEX_DIR="%s/codex"' % root),
            ('check_ancestor_ownership "$DEST_DIR"', "CHECKED=1"),
            ('check_ancestor_ownership "$CONFIG_DIR"', ":"),
            # the temp tree is user-owned; the owner/mode rule is covered by the file_state test
            ("CONFIG_TEXT=$(printf", "root_owned_and_private() { :; }\nCONFIG_TEXT=$(printf"),
        )
        for old, replacement in edits:
            self.assertEqual(script.count(old), 1, old)
            script = script.replace(old, replacement)
        copy = os.path.join(root, "install.sh")
        with open(copy, "w") as handle:
            handle.write(script)
        os.chmod(copy, 0o755)
        return root, copy

    def populate_installed(self, root):
        """Every API Only artifact except the Codex config, byte-identical to the checkout."""
        installed = {
            "libexec/canvas_api_guard.py": os.path.join(self.ROOT, "canvas_api_guard.py"),
            "codex/rules/canvas-api-guard.rules": os.path.join(self.ROOT, "codex", "canvas-api-guard.rules"),
            "codex/skills/canvas-api-guard/SKILL.md": os.path.join(
                self.ROOT, "codex", "skills", "canvas-api-guard", "SKILL.md"),
        }
        for relative, source in installed.items():
            os.makedirs(os.path.dirname(os.path.join(root, relative)), exist_ok=True)
            shutil.copyfile(source, os.path.join(root, relative))
        os.makedirs(os.path.join(root, "etc"))
        with open(os.path.join(root, "etc", "config.json"), "w") as handle:
            handle.write('{"host":"%s","profile":"level-1"}\n' % HOST)

    def uninstall_installer(self, as_root):
        """redirected_installer plus: the uid the uninstall path sees, and a fake security(1)
        that records its argv, so the Keychain step is observable without a keychain."""
        root, copy = self.redirected_installer()
        with open(copy) as handle:
            script = handle.read()
        fake = os.path.join(root, "security")
        with open(fake, "w") as handle:
            handle.write('#!/bin/sh\nprintf "%%s\\n" "$*" >> %s\n' % shlex.quote(os.path.join(root, "security.calls")))
        os.chmod(fake, 0o755)
        for old, replacement in (("EUID_NOW=$(id -u)", "EUID_NOW=%d" % (0 if as_root else 501)),
                                 ("SECURITY_BIN=/usr/bin/security", "SECURITY_BIN=%s" % fake)):
            self.assertEqual(script.count(old), 1, old)
            script = script.replace(old, replacement)
        with open(copy, "w") as handle:
            handle.write(script)
        return root, copy

    def populate_for_uninstall(self, root):
        """A full Specialized Functions install plus data: the settings block the installer
        appends, a setting the person had before it, the audit log, downloads, installed-commit."""
        self.populate_installed(root)
        shutil.copyfile(os.path.join(self.ROOT, "level2", "canvas_api_operations.py"),
                        os.path.join(root, "libexec", "canvas_api_operations.py"))
        os.makedirs(os.path.join(root, "codex", "skills", "canvas-api-operations"))
        shutil.copyfile(os.path.join(self.ROOT, "level2", "SKILL.md"),
                        os.path.join(root, "codex", "skills", "canvas-api-operations", "SKILL.md"))
        with open(os.path.join(root, "codex", "rules", "canvas-api-guard.rules.bak-20260901T000000Z"), "w") as handle:
            handle.write("old\n")
        with open(os.path.join(root, "codex", "config.toml"), "w") as handle:
            handle.write('model = "gpt-5"\n\n'
                         '# canvas-api-guard: Codex runs sandboxed and a person answers every prompt\n'
                         'sandbox_mode = "workspace-write"\napproval_policy = "on-request"\n'
                         'approvals_reviewer = "user"\n\n[profiles.fast]\nmodel = "gpt-5-mini"\n')
        os.makedirs(os.path.join(root, "log", "submission-reviews", "x"))
        for name, text in (("audit.jsonl", '{"event":"read"}\n'), ("installed-commit", "abc\n"),
                           (os.path.join("submission-reviews", "x", "essay.pdf"), "pdf")):
            with open(os.path.join(root, "log", name), "w") as handle:
                handle.write(text)

    def run_uninstall(self, copy, *args):
        import subprocess
        return subprocess.run([copy, "--uninstall"] + list(args), cwd=self.ROOT,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)

    def test_uninstall_plan_on_a_clean_mac_finds_nothing(self):
        root, copy = self.uninstall_installer(as_root=False)
        proc = self.run_uninstall(copy, "--plan")
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertIn("uninstall plan (no changes made)", proc.stdout)
        self.assertIn("Nothing to remove", proc.stdout)
        self.assertNotIn("[present", proc.stdout)
        self.assertGreaterEqual(proc.stdout.count("[absent]"), 6)
        self.assertEqual(proc.stderr, "")                     # no --host needed to uninstall

    def test_uninstall_plan_lists_what_would_go_and_what_stays(self):
        root, copy = self.uninstall_installer(as_root=False)
        self.populate_for_uninstall(root)
        proc = self.run_uninstall(copy, "--plan")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)   # root-owned files present
        for label in ("executable:", "Specialized Functions executable:", "config:", "Codex rules:",
                      "Codex skill:", "Specialized Functions skill:", "Codex settings:", "audit log:",
                      "review downloads:", "Keychain:"):
            self.assertIn(label, proc.stdout, label)
        self.assertGreaterEqual(proc.stdout.count("[present"), 6)
        self.assertIn("kept", proc.stdout)
        self.assertIn("--purge-data", proc.stdout)
        self.assertIn("Run the same command through sudo", proc.stdout)
        self.assertFalse(os.path.exists(os.path.join(root, "security.calls")))   # a plan touches nothing
        self.assertTrue(os.path.exists(os.path.join(root, "libexec", "canvas_api_guard.py")))

    def test_uninstall_without_root_refuses_while_program_files_remain(self):
        root, copy = self.uninstall_installer(as_root=False)
        self.populate_for_uninstall(root)
        proc = self.run_uninstall(copy)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("requires root", proc.stderr)
        self.assertTrue(os.path.exists(os.path.join(root, "codex", "rules", "canvas-api-guard.rules")))

    def test_uninstall_as_root_removes_program_and_codex_files_and_keeps_the_data(self):
        root, copy = self.uninstall_installer(as_root=True)
        self.populate_for_uninstall(root)
        proc = self.run_uninstall(copy)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for gone in ("libexec/canvas_api_guard.py", "libexec/canvas_api_operations.py", "etc",
                     "codex/rules/canvas-api-guard.rules",
                     "codex/rules/canvas-api-guard.rules.bak-20260901T000000Z",
                     "codex/skills/canvas-api-guard", "codex/skills/canvas-api-operations",
                     "log/installed-commit"):
            self.assertFalse(os.path.exists(os.path.join(root, gone)), gone)
        for kept in ("libexec", "log/audit.jsonl", "log/submission-reviews/x/essay.pdf", "codex/config.toml"):
            self.assertTrue(os.path.exists(os.path.join(root, kept)), kept)
        with open(os.path.join(root, "codex", "config.toml")) as handle:
            self.assertEqual(handle.read(), 'model = "gpt-5"\n\n[profiles.fast]\nmodel = "gpt-5-mini"\n')
        self.assertTrue(any(name.startswith("config.toml.bak-")
                            for name in os.listdir(os.path.join(root, "codex"))))
        self.assertIn(os.path.join(root, "log", "audit.jsonl"), proc.stdout)     # the data, named
        # root cannot reach the person's login keychain: it says what to run instead
        self.assertFalse(os.path.exists(os.path.join(root, "security.calls")))
        self.assertIn("delete-generic-password", proc.stdout)
        self.assertIn("Approved Integrations", proc.stdout)
        self.assertIn(HOST, proc.stdout)                                          # from config.json

    def test_uninstall_leaves_settings_alone_when_the_marker_is_gone(self):
        root, copy = self.uninstall_installer(as_root=True)
        self.populate_for_uninstall(root)
        with open(os.path.join(root, "codex", "config.toml"), "w") as handle:
            handle.write('sandbox_mode = "workspace-write"\napproval_policy = "on-request"\n')
        proc = self.run_uninstall(copy)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        with open(os.path.join(root, "codex", "config.toml")) as handle:
            self.assertEqual(handle.read(), 'sandbox_mode = "workspace-write"\napproval_policy = "on-request"\n')
        self.assertIn("left alone", proc.stdout)

    def test_uninstall_as_the_user_removes_the_keychain_item_once_root_files_are_gone(self):
        root, copy = self.uninstall_installer(as_root=False)
        self.populate_for_uninstall(root)
        for name in ("libexec/canvas_api_guard.py", "libexec/canvas_api_operations.py"):
            os.remove(os.path.join(root, name))
        shutil.rmtree(os.path.join(root, "etc"))
        proc = self.run_uninstall(copy)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        with open(os.path.join(root, "security.calls")) as handle:
            calls = handle.read()
        self.assertIn("delete-generic-password -s canvas-api-guard -a", calls)
        self.assertNotIn(" -w", calls)                                            # never reads it
        self.assertFalse(os.path.exists(os.path.join(root, "codex", "rules", "canvas-api-guard.rules")))

    def test_purge_data_removes_the_log_directory_and_says_so(self):
        root, copy = self.uninstall_installer(as_root=True)
        self.populate_for_uninstall(root)
        proc = self.run_uninstall(copy, "--purge-data")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(os.path.exists(os.path.join(root, "log")))
        self.assertIn("deleted", proc.stdout)

    def test_uninstall_clears_the_hardening_flags_before_removing(self):
        with open(self.INSTALLER) as handle:
            script = handle.read()
        self.assertIn('IMMUTABLE_OFF="chflags noschg"', script)
        self.assertIn('IMMUTABLE_OFF="chattr -i"', script)
        self.assertLess(script.index('$IMMUTABLE_OFF "$DEST"'), script.index('rm -f "$DEST"'))
        self.assertLess(script.index('$APPEND_ONLY_OFF "$LOG"'), script.index('rm -rf "$LOG_DIR"'))

    def test_help_documents_uninstall(self):
        proc = self.run_installer("--help")
        self.assertIn("--uninstall", proc.stdout)
        self.assertIn("--purge-data", proc.stdout)

    def test_github_bootstrap_uninstall_passes_through_to_the_installer(self):
        """One command, one flag: the launcher skips the download check and the token prompt,
        runs install.sh --uninstall under sudo, removes the person's Keychain item as the
        person (root cannot reach their login keychain), and names the Canvas page where the
        token itself must be deleted."""
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        self.assertIn("--uninstall) UNINSTALL=yes ;;", script)
        self.assertIn("--purge-data) PURGE=yes ;;", script)
        self.assertIn("[--uninstall [--purge-data]]", script)
        branch = script.index('if [ "$UNINSTALL" = yes ]; then')
        self.assertLess(script.index('cd "$CHECKOUT"'), branch)
        self.assertLess(branch, script.index("Checking the download"))
        sudo_line = script.index('"$CHECKOUT/install.sh" --uninstall $PURGE_FLAG')
        keychain = script.index('delete-generic-password -s canvas-api-guard -a "\\$(id -un)"')
        self.assertLess(branch, sudo_line)
        self.assertLess(sudo_line, keychain)
        self.assertLess(keychain, script.index("Checking the download"))
        self.assertIn("Approved Integrations", script[branch:script.index("Checking the download")])
        self.assertIn("completed=yes\n    exit 0", script[branch:script.index("Checking the download")])

    def test_plan_exits_3_only_when_every_installed_file_matches(self):
        import subprocess
        root, copy = self.redirected_installer()

        def plan():
            return subprocess.run([copy, "--plan", "--host", HOST], cwd=self.ROOT,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  universal_newlines=True)

        proc = plan()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.count("[missing]"), 4)

        self.populate_installed(root)
        with open(os.path.join(root, "codex", "config.toml"), "w") as handle:
            handle.write('sandbox_mode = "workspace-write"\napproval_policy = "on-request"\n'
                         'approvals_reviewer = "user"\n')
        proc = plan()
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.count("[same]"), 4)
        self.assertIn("Nothing to do", proc.stdout)
        self.assertNotIn("Run the same command through sudo", proc.stdout)

        skill = os.path.join(root, "codex/skills/canvas-api-guard/SKILL.md")
        with open(skill, "a") as handle:
            handle.write("# older\n")
        proc = plan()
        self.assertEqual(proc.returncode, 4, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.count("[differs]"), 1)
        self.assertIn("without --plan and without sudo", proc.stdout)
        self.assertNotIn("through sudo", proc.stdout)

        # Only a user-owned file differs, so the same command without --plan and without root
        # replaces it, backs the old copy up, and leaves the root-owned files alone.
        guard = os.path.join(root, "libexec/canvas_api_guard.py")
        before = os.stat(guard)
        proc = subprocess.run([copy, "--allow-dirty", "--host", HOST], cwd=self.ROOT,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("backed up %s" % skill, proc.stdout)
        self.assertTrue(any(name.startswith("SKILL.md.bak-")
                            for name in os.listdir(os.path.dirname(skill))))
        self.assertEqual(plan().returncode, 3)
        self.assertEqual(os.stat(guard).st_mtime_ns, before.st_mtime_ns)

        with open(guard, "a") as handle:
            handle.write("# older\n")
        proc = plan()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("through sudo", proc.stdout)
        proc = subprocess.run([copy, "--allow-dirty", "--host", HOST], cwd=self.ROOT,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("requires root ownership", proc.stderr)

    def test_codex_settings_are_added_before_the_first_table_and_never_overwritten(self):
        """A person, not a reviewer model, must answer every Canvas write prompt, so the
        installer adds the three settings a config lacks -- as top-level keys, ahead of any
        [table] -- and reports, but keeps, a value somebody chose differently."""
        import subprocess
        root, copy = self.redirected_installer()
        self.populate_installed(root)
        config = os.path.join(root, "codex", "config.toml")
        with open(config, "w") as handle:
            handle.write('model = "gpt-5"\napprovals_reviewer = "auto_review"  # chosen\n\n'
                         '[profiles.work]\napproval_policy = "never"\n')
        os.chmod(config, 0o600)

        def run(*flags):
            return subprocess.run([copy] + list(flags) + ["--allow-dirty", "--host", HOST],
                                  cwd=self.ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  universal_newlines=True)

        proc = run("--plan")
        self.assertEqual(proc.returncode, 4, proc.stdout + proc.stderr)
        self.assertIn("[settings missing: sandbox_mode approval_policy]", proc.stdout)
        warning = proc.stdout.split("WARNING")[1]
        self.assertIn("set differently and left alone: approvals_reviewer=auto_review", warning)
        self.assertIn("also set inside a [table], whose value overrides the top level: approval_policy", warning)
        self.assertNotIn("sandbox_mode", warning)

        proc = run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("backed up %s" % config, proc.stdout)
        self.assertIn("added: sandbox_mode approval_policy", proc.stdout)
        self.assertIn("WARNING", proc.stdout)
        with open(config) as handle:
            text = handle.read()
        self.assertEqual(text, 'model = "gpt-5"\napprovals_reviewer = "auto_review"  # chosen\n\n'
                               '# canvas-api-guard: Codex runs sandboxed and a person answers every prompt\n'
                               'sandbox_mode = "workspace-write"\napproval_policy = "on-request"\n\n'
                               '[profiles.work]\napproval_policy = "never"\n')
        self.assertEqual(os.stat(config).st_mode & 0o777, 0o600)
        self.assertTrue(any(name.startswith("config.toml.bak-") for name in os.listdir(os.path.dirname(config))))
        proc = run("--plan")
        self.assertEqual(proc.returncode, 5, proc.stdout + proc.stderr)
        self.assertIn("[settings same]", proc.stdout.split("Codex config:")[1].split("\n")[0])
        self.assertIn("need a person (exit status 5)", proc.stdout)

    def settings_run(self, root, copy, *flags):
        import subprocess
        return subprocess.run([copy] + list(flags) + ["--allow-dirty", "--host", HOST], cwd=self.ROOT,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)

    def test_a_codex_config_with_multi_line_values_is_never_edited(self):
        """A '[' that opens a multi-line array is not a table header. Inserting there would
        put the settings inside the value and Codex would refuse to start, so such a file is
        reported and left byte-identical."""
        tail = ('sandbox_mode = "workspace-write"\napproval_policy = "on-request"\n'
                'approvals_reviewer = "user"\n')
        for original, link in (('profiles = [\n  ["work"],\n]\n' + tail, False),
                               ('notes = """\n[section]\nmore\n"""\n' + tail, False),
                               ("notes = '''\n[section]\n'''\n" + tail, False),
                               ('notes = """\n[section]\n"""\n', True)):
            with self.subTest(original=original.split("\n")[0], link=link):
                root, copy = self.redirected_installer()
                self.populate_installed(root)
                config = os.path.join(root, "codex", "config.toml")
                if link:                              # a dotfile-managed config is a link
                    os.symlink(os.path.join(root, "elsewhere.toml"), config)
                with open(config, "w") as handle:
                    handle.write(original)
                proc = self.settings_run(root, copy, "--plan")
                self.assertEqual(proc.returncode, 5, proc.stdout + proc.stderr)
                self.assertIn("not edited: multi-line values]", proc.stdout)
                self.assertIn("add at the top yourself:", proc.stdout)
                proc = self.settings_run(root, copy)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("added: nothing", proc.stdout)
                with open(config) as handle:
                    self.assertEqual(handle.read(), original)
                self.assertEqual([name for name in os.listdir(os.path.dirname(config)) if "bak" in name], [])

    def test_single_quoted_codex_settings_count_as_the_same(self):
        root, copy = self.redirected_installer()
        self.populate_installed(root)
        with open(os.path.join(root, "codex", "config.toml"), "w") as handle:
            handle.write("sandbox_mode='workspace-write'\napproval_policy = 'on-request'  # note\n"
                         'approvals_reviewer = "user"\r\nmodel = "complex"\n')
        proc = self.settings_run(root, copy, "--plan")
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertIn("[settings same]", proc.stdout)
        self.assertNotIn("WARNING", proc.stdout)

    def test_a_symlinked_codex_config_is_reported_as_a_link_and_refused(self):
        root, copy = self.redirected_installer()
        self.populate_installed(root)
        config = os.path.join(root, "codex", "config.toml")
        target = os.path.join(root, "elsewhere.toml")
        os.symlink(target, config)
        proc = self.settings_run(root, copy, "--plan")
        self.assertEqual(proc.returncode, 4, proc.stdout + proc.stderr)
        self.assertIn(") [settings link; missing:", proc.stdout.split("Codex config:")[1].split("\n")[0])
        proc = self.settings_run(root, copy)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("refusing to replace a symbolic link", proc.stderr)
        self.assertNotIn("backed up", proc.stdout)
        # a dotfile-managed config that is already right is a link too, and needs nothing
        with open(target, "w") as handle:
            handle.write('sandbox_mode = "workspace-write"\napproval_policy = "on-request"\n'
                         'approvals_reviewer = "user"\n')
        proc = self.settings_run(root, copy, "--plan")
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertIn("[settings same]", proc.stdout)
        skill = os.path.join(root, "codex/skills/canvas-api-guard/SKILL.md")
        with open(skill, "a") as handle:
            handle.write("# older\n")
        proc = self.settings_run(root, copy)          # a needed install is not blocked by the link
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("backed up %s" % skill, proc.stdout)
        self.assertNotIn("symbolic link", proc.stderr)

    def extracted_file_state(self):
        """install.sh's SHA-256 state check, alone, cut out with sed like the ancestor check."""
        import subprocess
        platform = os.uname().sysname
        if platform not in ("Darwin", "Linux"):
            self.skipTest("install.sh supports macOS and Linux only")
        helpers = subprocess.run(
            "sed -n '/^    %s)$/,/^        ;;$/p' %s | sed '1d;$d'"
            % (platform, shlex.quote(self.INSTALLER)), shell=True,
            stdout=subprocess.PIPE, universal_newlines=True).stdout
        function = subprocess.run(
            ["sed", "-n", "/^root_owned_and_private() {/,/^}$/p;/^file_state() {$/,/^}$/p",
             self.INSTALLER], stdout=subprocess.PIPE, universal_newlines=True).stdout
        self.assertIn("hash_file()", helpers)
        self.assertIn("echo link", function)
        self.assertIn("echo perms", function)
        return helpers + function + '\nfile_state "$1" "$2" "$3"\n'

    def test_file_state_is_same_only_for_an_identical_regular_file(self):
        import hashlib
        import subprocess
        directory = tempfile.mkdtemp(prefix="cag-file-state-")
        self.addCleanup(shutil.rmtree, directory, True)
        script = os.path.join(directory, "state.sh")
        with open(script, "w") as handle:
            handle.write(self.extracted_file_state())
        same = os.path.join(directory, "same")
        with open(same, "w") as handle:
            handle.write("reviewed\n")
        digest = hashlib.sha256(b"reviewed\n").hexdigest()
        differs = os.path.join(directory, "differs")
        with open(differs, "w") as handle:
            handle.write("older\n")
        link = os.path.join(directory, "link")
        os.symlink(same, link)
        # Every file here is user-owned, so a root-owned destination with matching content is
        # [perms]: content alone never earns [same] for the files the guard's provenance check
        # inspects.
        for path, owner, expected in ((same, "user", "same"), (same, "root", "perms"),
                                      (differs, "user", "differs"),
                                      (os.path.join(directory, "absent"), "root", "missing"),
                                      (link, "user", "link")):
            with self.subTest(expected=expected):
                proc = subprocess.run(["sh", script, path, digest, owner], stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, universal_newlines=True)
                self.assertEqual(proc.stdout.strip(), expected, proc.stderr)

    def test_root_directories_create_a_missing_parent_traversable_under_umask_077(self):
        """The launcher runs install.sh under umask 077. A missing parent of the config
        directory (/usr/local/etc on a Mac without Homebrew) must still come out 0755, or the
        guard, run as the user, cannot reach its config. The line is cut out with sed and run
        without root: only the owner and group are dropped."""
        import subprocess
        lines = [line for line in open(self.INSTALLER) if "install -d -o root" in line]
        self.assertEqual(len(lines), 1, lines)
        line = lines[0].replace('-o root -g "$ROOT_GROUP" ', "")
        root = tempfile.mkdtemp(prefix="cag-root-dirs-")
        self.addCleanup(shutil.rmtree, root, True)
        script = "umask 077\nDEST_DIR=%s\nCONFIG_DIR=%s\n%s" % (
            shlex.quote(os.path.join(root, "libexec")),
            shlex.quote(os.path.join(root, "etc", "canvas-api-guard")), line)
        proc = subprocess.run(["sh", "-c", script], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for path in ("etc", "etc/canvas-api-guard", "libexec"):
            with self.subTest(path=path):
                self.assertEqual(os.stat(os.path.join(root, path)).st_mode & 0o7777, 0o755)

    def test_plan_runs_the_ancestor_ownership_check(self):
        """The installer refuses to leave the guard's own provenance check unsatisfiable, so
        the ancestor check must run -- and be visible -- even under --plan. This does not
        simulate a bad /usr/local; it counts the components it actually inspected, so
        deleting either call site would show up here."""
        proc = self.run_installer("--plan", "--host", HOST)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ancestor check", proc.stdout)
        counted = re.search(r"(\d+) components checked", proc.stdout)
        self.assertIsNotNone(counted, proc.stdout)
        self.assertGreater(int(counted.group(1)), 0)

    def extracted_ancestor_check(self):
        """install.sh's ancestor check, alone: the platform's stat helpers and the function
        itself, cut out with sed so its refusals can be exercised without root or /usr/local."""
        import subprocess
        platform = os.uname().sysname
        if platform not in ("Darwin", "Linux"):
            self.skipTest("install.sh supports macOS and Linux only")
        helpers = subprocess.run(
            "sed -n '/^    %s)$/,/^        ;;$/p' %s | sed '1d;$d'"
            % (platform, shlex.quote(self.INSTALLER)), shell=True,
            stdout=subprocess.PIPE, universal_newlines=True).stdout
        function = subprocess.run(
            ["sed", "-n", "/^check_ancestor_ownership() {$/,/^}$/p", self.INSTALLER],
            stdout=subprocess.PIPE, universal_newlines=True).stdout
        self.assertIn("stat_owner()", helpers)
        self.assertIn("is not owned by root", function)
        return "CHECKED=0\n" + helpers + function + '\ncheck_ancestor_ownership "$1"\n'

    def run_ancestor_check(self, target):
        import subprocess
        script = os.path.join(tempfile.mkdtemp(prefix="cag-ancestor-check-"), "check.sh")
        self.addCleanup(shutil.rmtree, os.path.dirname(script), True)
        with open(script, "w") as handle:
            handle.write(self.extracted_ancestor_check())
        return subprocess.run(["sh", script, target], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True)

    def user_owned_directory(self):
        directory = tempfile.mkdtemp(prefix="cag-ancestor-")
        self.addCleanup(shutil.rmtree, directory, True)
        return directory

    def test_a_user_owned_destination_is_refused_with_a_chown_remedy(self):
        proc = self.run_ancestor_check(self.user_owned_directory())
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("is not owned by root", proc.stderr)
        self.assertIn("remedy: sudo chown root:", proc.stderr)

    def test_a_user_owned_ancestor_is_refused_and_offered_no_chown_remedy(self):
        """chown on a prefix somebody else manages would be destructive advice, not a fix."""
        proc = self.run_ancestor_check(os.path.join(self.user_owned_directory(), "libexec"))
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("installed under a prefix a non-root user can write", proc.stderr)
        self.assertNotIn("chown", proc.stderr)

    def test_a_root_only_ancestor_is_refused_with_a_chmod_remedy(self):
        """An ancestor others cannot enter (a /usr/local/etc made 0700 by the umask bug) is
        refused by name. The extracted check sees every path as root-owned, so only the mode rule
        decides; the first such directory up from the target is the one named."""
        import subprocess
        parent = os.path.join(self.user_owned_directory(), "etc")
        os.mkdir(parent, 0o700)
        script = os.path.join(tempfile.mkdtemp(prefix="cag-ancestor-check-"), "check.sh")
        self.addCleanup(shutil.rmtree, os.path.dirname(script), True)
        # stat_uid is defined by the helpers; redefine it after them so every path reads as root's
        text = self.extracted_ancestor_check().replace(
            '\ncheck_ancestor_ownership "$1"\n', '\nstat_uid() { echo 0; }\ncheck_ancestor_ownership "$1"\n')
        self.assertIn("stat_uid() { echo 0; }", text)
        with open(script, "w") as handle:
            handle.write(text)
        proc = subprocess.run(["sh", script, os.path.join(parent, "canvas-api-guard")],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("refusing: %s cannot be entered by other users" % parent, proc.stderr)
        self.assertIn("remedy: sudo chmod 755 %s" % parent, proc.stderr)

    def test_specialized_functions_plan_lists_its_separate_artifacts(self):
        proc = self.run_installer("--plan", "--profile", "specialized-functions", "--host", HOST)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("profile Specialized Functions", proc.stdout)
        self.assertIn("compatibility key level-2", proc.stdout)
        self.assertIn("Specialized Functions executable:", proc.stdout)
        self.assertIn("Specialized Functions skill:", proc.stdout)

    def test_invalid_host_is_refused(self):
        proc = self.run_installer("--plan", "--host", "https://evil.example/x")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("invalid Canvas host", proc.stderr)

    def run_bootstrap(self, *args):
        import subprocess
        return subprocess.run([self.BOOTSTRAP] + list(args), cwd=self.ROOT,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True)

    def test_github_bootstrap_help_is_successful(self):
        proc = self.run_bootstrap("--help")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("FULL_COMMIT_SHA", proc.stdout)

    def test_github_bootstrap_on_main_carries_no_pin_and_says_so(self):
        """main never pins: only tools/release.sh writes RELEASE_REF, on the release branch."""
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        self.assertRegex(script, r"(?m)^RELEASE_REF=[ \t]*(#.*)?$")
        proc = self.run_bootstrap("--host", HOST)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("carries no release pin", proc.stderr)

    def pinned_bootstrap(self, pin):
        import subprocess
        directory = tempfile.mkdtemp(prefix="cag-pinned-")
        self.addCleanup(shutil.rmtree, directory, True)
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        pinned = re.sub(r"(?m)^RELEASE_REF=.*$", "RELEASE_REF=%s" % pin, script, count=1)
        self.assertNotEqual(pinned, script)
        path = os.path.join(directory, "install-from-github.sh")
        with open(path, "w") as handle:
            handle.write(pinned)
        os.chmod(path, 0o755)

        def run(*args):
            return subprocess.run([path] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  universal_newlines=True)
        return run

    def test_github_bootstrap_uses_its_release_pin_only_when_no_ref_is_given(self):
        """The release copy needs no --ref; an explicit --ref still wins; a bad pin is refused
        exactly like a bad --ref. Every run stops at host validation, before any network."""
        run = self.pinned_bootstrap("a" * 40)
        proc = run("--host", "https://evil.example/x")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("invalid Canvas host", proc.stderr)          # the pin was accepted
        proc = run("--ref", "main", "--host", HOST)
        self.assertIn("full lowercase hexadecimal", proc.stderr)   # explicit --ref wins, and is checked
        proc = self.pinned_bootstrap("release")("--host", HOST)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("full lowercase hexadecimal", proc.stderr)

    def test_release_script_points_release_at_main_plus_one_pin_commit(self):
        """tools/release.sh against a scratch origin: release = the released commit + one
        commit whose bootstrap carries that commit's hash; main and its empty pin untouched."""
        import subprocess
        work = tempfile.mkdtemp(prefix="cag-release-")
        self.addCleanup(shutil.rmtree, work, True)
        bare, repo = os.path.join(work, "origin.git"), os.path.join(work, "repo")
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.edu",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.edu", HOME=work)

        def git(*args, cwd=repo):
            return subprocess.run(["git"] + list(args), cwd=cwd, env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, universal_newlines=True, check=True).stdout.strip()

        subprocess.run(["git", "init", "--quiet", "--bare", bare], env=env, check=True)
        os.makedirs(os.path.join(repo, "tools"))
        shutil.copy(self.BOOTSTRAP, os.path.join(repo, "install-from-github.sh"))
        shutil.copy(os.path.join(self.ROOT, "canvas_api_guard.py"), os.path.join(repo, "canvas_api_guard.py"))
        os.makedirs(os.path.join(repo, "level2"))
        shutil.copy(os.path.join(self.ROOT, "level2", "canvas_api_operations.py"),
                    os.path.join(repo, "level2", "canvas_api_operations.py"))
        shutil.copy(os.path.join(self.ROOT, "tools", "release.sh"), os.path.join(repo, "tools", "release.sh"))
        git("init", "--quiet")
        git("checkout", "--quiet", "-b", "main")
        git("add", "-A")
        git("commit", "--quiet", "-m", "reviewed")
        git("remote", "add", "origin", bare)
        git("push", "--quiet", "origin", "main")
        main_sha = git("rev-parse", "main")

        proc = subprocess.run(["tools/release.sh"], cwd=repo, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("release ->", proc.stdout)
        self.assertEqual(git("rev-parse", "release~1", cwd=bare), main_sha)
        note = git("show", "release:RELEASE.md", cwd=bare)
        self.assertIn("Commit: %s" % main_sha, note)
        self.assertIn("Guard: %s\n" % guard.USER_AGENT.split("/")[1], note)
        self.assertIn("Specialized Functions: %s\n" % load_operations().USER_AGENT.split("/")[1], note)
        self.assertIn("- first release", note)
        self.assertIn("release/install-from-github.sh | sh", note)
        released = git("show", "release:install-from-github.sh", cwd=bare)
        self.assertIn("RELEASE_REF=%s   # pinned by tools/release.sh\n" % main_sha, released)
        self.assertEqual(git("rev-parse", "main", cwd=bare), main_sha)
        self.assertEqual(git("rev-parse", "--abbrev-ref", "HEAD"), "main")
        self.assertEqual(git("status", "--porcelain"), "")
        with open(os.path.join(repo, "install-from-github.sh")) as handle:
            self.assertRegex(handle.read(), r"(?m)^RELEASE_REF=[ \t]*(#.*)?$")

        # a second release is a clean replacement, not a pile of pin commits
        with open(os.path.join(repo, "NOTE"), "w") as handle:
            handle.write("later\n")
        git("add", "NOTE"); git("commit", "--quiet", "-m", "later"); git("push", "--quiet", "origin", "main")
        proc = subprocess.run(["tools/release.sh"], cwd=repo, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(git("rev-parse", "release~1", cwd=bare), git("rev-parse", "main"))
        note = git("show", "release:RELEASE.md", cwd=bare)
        self.assertIn("- later", note)                           # the change since the previous release
        self.assertNotIn("first release", note)
        self.assertEqual(git("rev-list", "--count", "main..release", cwd=bare), "1")

        # the released copy runs without --ref, and stops at host validation before any network
        path = os.path.join(work, "released.sh")
        with open(path, "w") as handle:
            handle.write(released)
        os.chmod(path, 0o755)
        proc = subprocess.run([path, "--host", "https://evil.example/x"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True)
        self.assertIn("invalid Canvas host", proc.stderr)

        # a commit that is not on origin/main is refused
        git("checkout", "--quiet", "-b", "side")
        with open(os.path.join(repo, "SIDE"), "w") as handle:
            handle.write("x\n")
        git("add", "SIDE"); git("commit", "--quiet", "-m", "side"); side = git("rev-parse", "HEAD")
        git("checkout", "--quiet", "main")
        proc = subprocess.run(["tools/release.sh", side], cwd=repo, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("is not on origin/main", proc.stderr)

    def test_github_bootstrap_refuses_a_mutable_ref_before_network(self):
        proc = self.run_bootstrap("--ref", "main", "--host", HOST)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("full lowercase hexadecimal commit SHA", proc.stderr)

    def test_github_bootstrap_names_the_xcode_fix_when_git_cannot_run(self):
        """On a Mac, /usr/bin/git is a shim that refuses until the command line tools exist and,
        with Xcode installed, until its license is accepted. Faculty must be told the one
        command, not shown git's message. A scratch copy points GIT_BIN at a fake git."""
        import subprocess
        directory = tempfile.mkdtemp(prefix="cag-xcode-")
        self.addCleanup(shutil.rmtree, directory, True)
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        for message, expected in (
                ("Agreeing to the Xcode/iOS license requires admin privileges, please run 'sudo xcodebuild -license'",
                 "sudo xcodebuild -license accept"),
                ("xcode-select: note: no developer tools were found", "xcode-select --install")):
            with self.subTest(expected=expected):
                fake = os.path.join(directory, "git")
                with open(fake, "w") as handle:
                    handle.write("#!/bin/sh\necho %s >&2\nexit 1\n" % shlex.quote(message))
                os.chmod(fake, 0o755)
                copy = os.path.join(directory, "bootstrap.sh")
                with open(copy, "w") as handle:
                    handle.write(script.replace("GIT_BIN=/usr/bin/git", "GIT_BIN=%s" % fake, 1))
                os.chmod(copy, 0o755)
                proc = subprocess.run([copy, "--ref", "a" * 40, "--host", HOST], stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, universal_newlines=True)
                self.assertEqual(proc.returncode, 1)
                self.assertIn(expected, proc.stderr)
                self.assertNotIn("clone", proc.stderr)          # it never reached the network

    def run_pinned_bootstrap(self, args, config=None):
        """A scratch release copy with a pin, a fake git that only says it was reached, and
        INSTALLED_CONFIG pointed at `config` (a host config's text) or at a missing file."""
        import subprocess
        directory = tempfile.mkdtemp(prefix="cag-defaults-")
        self.addCleanup(shutil.rmtree, directory, True)
        fake = os.path.join(directory, "git")
        with open(fake, "w") as handle:
            handle.write("#!/bin/sh\necho reached-git >&2\nexit 1\n")
        os.chmod(fake, 0o755)
        installed = os.path.join(directory, "config.json")
        if config is not None:
            with open(installed, "w") as handle:
                handle.write(config)
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        pinned = re.sub(r"(?m)^RELEASE_REF=.*$", "RELEASE_REF=%s" % ("a" * 40), script, count=1)
        pinned = pinned.replace("GIT_BIN=/usr/bin/git", "GIT_BIN=%s" % fake, 1)
        pinned = re.sub(r"(?m)^INSTALLED_CONFIG=\S+", "INSTALLED_CONFIG=%s" % installed, pinned,
                        count=1)
        copy = os.path.join(directory, "install-from-github.sh")
        with open(copy, "w") as handle:
            handle.write(pinned)
        os.chmod(copy, 0o755)
        return subprocess.run([copy] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, stdin=subprocess.DEVNULL)

    def test_github_bootstrap_names_no_institution(self):
        """The public script carries no school's host: a first install names it with --host,
        and an update takes it from the installed configuration."""
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        self.assertNotIn("DEFAULT_HOST", script)
        self.assertNotRegex(script, r"[a-z]+\.instructure\.com(?<!yourschool\.instructure\.com)"
                                    r"(?<!school\.instructure\.com)")
        self.assertIn("DEFAULT_PROFILE=specialized-functions", script)

    def test_github_bootstrap_first_install_without_host_says_what_to_add(self):
        """No --host and nothing installed: it stops before any download and prints the
        command with --host to paste instead."""
        proc = self.run_pinned_bootstrap([])
        self.assertEqual(proc.returncode, 1)
        self.assertNotIn("reached-git", proc.stderr)
        self.assertIn("install-from-github.sh | sh -s -- --host yourschool.instructure.com",
                      proc.stderr)
        self.assertIn("Nothing was changed.", proc.stderr)

    def test_github_bootstrap_update_reuses_the_installed_host(self):
        """The bare command still updates: the host comes from the installed configuration
        (install.sh's exact format) and the run gets as far as the first git call."""
        proc = self.run_pinned_bootstrap([], '{"host":"canvas.example.edu","profile":"level-2"}')
        self.assertEqual(proc.returncode, 1)
        self.assertIn("reached-git", proc.stderr)
        self.assertIn("Updating for canvas.example.edu", proc.stdout)

    def test_github_bootstrap_still_validates_an_installed_host(self):
        proc = self.run_pinned_bootstrap([], '{"host":"bad host;rm","profile":"level-2"}')
        self.assertEqual(proc.returncode, 1)
        self.assertNotIn("reached-git", proc.stderr)
        self.assertIn("invalid Canvas host", proc.stderr)

    def test_github_bootstrap_explicit_host_wins_and_uninstall_needs_none(self):
        proc = self.run_pinned_bootstrap(["--host", "other.example.edu"],
                                         '{"host":"canvas.example.edu","profile":"level-2"}')
        self.assertIn("reached-git", proc.stderr)
        self.assertNotIn("Updating for", proc.stdout)
        proc = self.run_pinned_bootstrap(["--uninstall"])
        self.assertIn("reached-git", proc.stderr)

    def test_github_bootstrap_runs_inline_when_it_has_a_terminal(self):
        """Pasted into Terminal, the launcher runs in that window with stdin from /dev/tty and
        skips the 'press Return to close' that only a separate window needs; without a
        terminal (Codex) the Terminal-window path below is unchanged."""
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        inline = script.index("if { exec 3</dev/tty; } 2>/dev/null; then")
        self.assertLess(script.index('chmod 0700 "$LAUNCHER"'), inline)
        self.assertLess(inline, script.index('"$OPEN_BIN" -g -j -a "$TERMINAL_APP"'))
        self.assertIn('CANVAS_GUARD_INLINE=1 exec /bin/sh "$LAUNCHER" </dev/tty', script)
        self.assertIn('if [ -z "\\${CANVAS_GUARD_INLINE:-}" ]; then', script)
        self.assertIn("/profile/settings", script)               # the token page, named and opened

    def test_github_bootstrap_tests_under_the_interpreter_the_guard_runs_under(self):
        """The guard pins /usr/bin/python3, so the launcher's compile-and-test gate runs there
        too. A PATH python3 (Homebrew) can pass a suite the system 3.9 fails; the released gate
        did exactly that, so the gate must name the interpreter, never take it from PATH."""
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        self.assertIn("/usr/bin/python3 -m py_compile canvas_api_guard.py test_canvas_api_guard.py", script)
        self.assertIn("/usr/bin/python3 -m unittest", script)
        self.assertNotRegex(script, r"(?<![/\w])python3 -m ")

    def test_github_bootstrap_refuses_an_invalid_host_before_network(self):
        proc = self.run_bootstrap("--ref", "a" * 40, "--host", "https://evil.example/x")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("invalid Canvas host", proc.stderr)

    def test_github_bootstrap_uses_the_absolute_terminal_application(self):
        """Managed Macs may lack both a Terminal name lookup and a .command association."""
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        self.assertIn(
            "TERMINAL_APP=/System/Applications/Utilities/Terminal.app", script
        )
        self.assertIn('"$OPEN_BIN" -a "$TERMINAL_APP" "$LAUNCHER"', script)
        self.assertNotIn('-a Terminal', script)

    def test_github_bootstrap_explains_codex_gui_permission(self):
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        self.assertIn("host/GUI execution permission", script)

    def test_github_bootstrap_ends_with_a_read_only_canvas_smoke_test(self):
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        self.assertIn("In Canvas, what are my current classes?", script)

    def test_github_bootstrap_warms_terminal_and_retries_the_launcher_once_under_a_lock(self):
        """Seen live on two Macs: a cold-launched Terminal typed the launcher path into a shell
        that was still starting, and zsh got i/tmp/... . The bootstrap launches Terminal first,
        waits for it, opens the launcher, and reopens it once if "running" never appears; the
        launcher's atomic mkdir lock makes a second copy exit without doing anything."""
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        warm = script.index('"$OPEN_BIN" -g -j -a "$TERMINAL_APP"')
        wait_for_app = script.index("/usr/bin/pgrep -xq Terminal")
        first_open = script.index('"$OPEN_BIN" -a "$TERMINAL_APP" "$LAUNCHER"')
        self.assertLess(warm, wait_for_app)
        self.assertLess(wait_for_app, first_open)
        self.assertIn("open_launcher\nif ! launcher_running; then", script)
        self.assertEqual(script.count("open_launcher\n"), 2)              # one call, one retry
        self.assertIn("launcher_running() { grep -q '\"state\":\"running\"' \"$STATUS_FILE\"", script)
        lock = script.index('mkdir "$INSTALL_ROOT/running.lock" 2>/dev/null || exit 0')
        self.assertLess(script.index('cat > "$LAUNCHER" <<EOF'), lock)
        self.assertLess(lock, script.index('"state":"running"'))         # lock before the status write

    def test_github_bootstrap_records_the_installed_commit_for_the_update_check(self):
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        record = script.index('printf \'%s\\n\' "$SOURCE_REF" > "\\$HOME/.canvas-api-guard/installed-commit"')
        self.assertLess(script.index('cat > "$LAUNCHER" <<EOF'), record)     # inside the launcher
        self.assertLess(record, script.index("Installed canvas-api-guard %s"))
        with open(os.path.join(self.ROOT, "codex", "skills", "canvas-api-guard", "SKILL.md")) as handle:
            skill = handle.read()
        self.assertIn("installed-commit", skill)
        self.assertIn("release/RELEASE.md", skill)

    def test_github_bootstrap_tells_the_person_how_to_run_the_launcher_by_hand(self):
        """Terminal types the launcher path into a login shell; a slow shell startup can eat
        the first characters (seen live: zsh received i/tmp/... for /private/tmp/...). The
        bootstrap prints the launcher path as a paste-in fallback, after the open, before the
        status-file line, so a person and Codex both see it."""
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        fallback = script.index('paste this')
        self.assertLess(script.index('"$OPEN_BIN" -a "$TERMINAL_APP" "$LAUNCHER"'), fallback)
        self.assertLess(fallback, script.index("Completion status file:"))
        self.assertIn("printf '  %s\\n' \"$LAUNCHER\"", script)

    def test_github_bootstrap_emits_a_private_nonsecret_completion_status(self):
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        self.assertIn('STATUS_FILE="$INSTALL_ROOT/completion-status.json"', script)
        self.assertIn('"state":"launched"', script)
        self.assertIn('"state":"running"', script)
        self.assertIn('state=succeeded', script)
        self.assertIn('state=failed', script)
        self.assertIn('Completion status file:', script)
        self.assertIn('written before Terminal waits for Return', script)
        self.assertIn('Do not use a fixed polling loop', script)

    def test_github_bootstrap_installs_or_upgrades_from_one_command(self):
        """One pinned command serves a new Mac, an older install, and an up-to-date one: the
        plan's exit status 3 skips sudo, and token entry happens only when the Keychain holds
        no item -- detected by attribute lookup, never by reading the secret."""
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        self.assertNotIn("upgrade", script.lower())
        self.assertIn('if [ "\\$plan_status" -eq 3 ]; then', script)
        self.assertIn('elif [ "\\$plan_status" -eq 4 ]; then', script)
        self.assertIn('elif [ "\\$plan_status" -eq 5 ]; then', script)
        self.assertIn('"codex_settings":"%s"', script)
        self.assertIn("After an install, the same plan must find nothing left to change.", script)
        self.assertLess(script.index('/usr/bin/sudo -p \'Mac password (nothing shows as you type): \' "$CHECKOUT/install.sh" --profile'),
                        script.index('./install.sh --plan --profile "$PROFILE" --host "$CANVAS_HOST" $GATEWAY_ARGS >/dev/null'))
        user_only = script.index('"$CHECKOUT/install.sh" --profile "$PROFILE" --host "$CANVAS_HOST"')
        self.assertLess(script.index('-eq 4 ]'), user_only)
        self.assertLess(user_only, script.index('/usr/bin/sudo -p \'Mac password (nothing shows as you type): \' "$CHECKOUT/install.sh" --profile'))
        self.assertLess(script.index("plan_status=0"), script.index('/usr/bin/sudo -p \'Mac password (nothing shows as you type): \' "$CHECKOUT/install.sh" --profile'))
        lookup = [line for line in script.splitlines() if "find-generic-password" in line]
        self.assertEqual(len(lookup), 1, lookup)
        self.assertIn('-s canvas-api-guard -a "\\$(id -un)"', lookup[0])
        self.assertNotIn(" -w", lookup[0])
        self.assertNotIn(" -g", lookup[0])
        self.assertIn('"$CHECKOUT/install.sh" --profile "$PROFILE" --host "$CANVAS_HOST"', script)

    def test_github_bootstrap_is_quiet_by_default_and_verbose_on_request(self):
        """A faculty member sees one line per step and a one-sentence summary of what will
        change; the hashes, modes and ancestor check that IT reviews are in the plan file and
        on screen only with --verbose. Either way the same install.sh --plan runs, its exit
        status still drives the branches, and the pause before sudo is unchanged."""
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        self.assertIn("--verbose) VERBOSE=yes ;;", script)
        self.assertIn("[--verbose]", script)                                  # in the usage text
        # the suite and the plan both run to a file; only --verbose shows them in full
        # CHECK_LOG and PLAN_FILE are the bootstrap's variables, expanded when the launcher is
        # written; escaped, they would be unbound inside the launcher under set -u (seen live).
        self.assertNotIn('\\$CHECK_LOG', script)
        self.assertNotIn('\\$PLAN_FILE', script)
        self.assertIn('/usr/bin/python3 -m unittest > "$CHECK_LOG" 2>&1', script)
        self.assertIn('./install.sh --plan --profile "$PROFILE" --host "$CANVAS_HOST" $GATEWAY_ARGS > "$PLAN_FILE" 2>&1 || plan_status=\$?', script)
        self.assertIn('[ "$VERBOSE" = yes ] && cat "$PLAN_FILE"', script)
        # a failing check still shows its whole output, quiet or not
        self.assertIn('cat "$CHECK_LOG"', script)
        # the summary names what changes, derived from the plan's own [state] markers
        for phrase in ("Nothing to update", "no password needed", "Your Mac password is needed once"):
            self.assertIn(phrase, script)
        self.assertNotIn("That plan is what the next step will do", script)
        self.assertIn("Press Return to continue (do not type your password yet), or Ctrl-C to stop.", script)
        # the version, not the 40-character hash, is what a person sees
        self.assertIn("printf 'Version %s (commit %s)", script)

    def test_the_generated_launcher_references_only_variables_it_defines(self):
        """The launcher is written by a heredoc: a bootstrap variable must be expanded there
        (unescaped), a launcher variable escaped. Mixing them up passes sh -n and fails at run
        time under set -u, as CHECK_LOG did live. Generate the launcher with a fake git and
        check every $name it references against what it defines or the shell supplies."""
        import subprocess
        directory = tempfile.mkdtemp(prefix="cag-launcher-")
        self.addCleanup(shutil.rmtree, directory, True)
        fake_git = os.path.join(directory, "git")
        with open(fake_git, "w") as handle:
            handle.write('#!/bin/sh\ncase "$1" in\n'
                         '  clone) mkdir -p "$4" ;;\n'           # clone --quiet REPOSITORY CHECKOUT
                         '  -C) shift 2; [ "$1" = rev-parse ] && echo aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa ;;\n'
                         "  --version) echo 'git version fake' ;;\nesac\nexit 0\n")
        os.chmod(fake_git, 0o755)
        saved = os.path.join(directory, "launcher.sh")
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        script = script.replace("GIT_BIN=/usr/bin/git", "GIT_BIN=%s" % fake_git, 1)
        script = script.replace("if { exec 3</dev/tty; } 2>/dev/null; then", "if true; then", 1)
        script = script.replace('CANVAS_GUARD_INLINE=1 exec /bin/sh "$LAUNCHER" </dev/tty',
                                'cp "$LAUNCHER" %s; exit 0' % shlex.quote(saved), 1)
        copy = os.path.join(directory, "bootstrap.sh")
        with open(copy, "w") as handle:
            handle.write(script)
        os.chmod(copy, 0o755)
        proc = subprocess.run([copy, "--ref", "a" * 40, "--host", HOST], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        with open(saved) as handle:
            launcher = handle.read()
        self.assertEqual(subprocess.run(["sh", "-n", saved]).returncode, 0)
        defined = set(re.findall(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=", launcher, re.M))
        defined |= set(re.findall(r"\bread\s+([A-Za-z_][A-Za-z0-9_]*)", launcher))
        shell_supplied = {"HOME", "CANVAS_GUARD_INLINE"}
        code = re.sub(r"(?m)^\s*#.*$", "", launcher)            # comments hold apostrophes ("Terminal's")
        unquoted = re.sub(r"'[^']*'", "''", code)               # the shell expands nothing in single quotes
        referenced = set(re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", unquoted))
        unbound = sorted(referenced - defined - shell_supplied)
        self.assertEqual(unbound, [], "launcher references bootstrap-only variables: %s" % unbound)
        # the bootstrap's paths were expanded into the launcher as absolute paths
        self.assertRegex(launcher, r'> "/private/tmp/canvas-api-guard-install\.[^/"]+/check\.log" 2>&1')
        self.assertRegex(launcher, r'> "/private/tmp/canvas-api-guard-install\.[^/"]+/plan\.txt" 2>&1')
        # and the closing trap cannot report success unless the last line ran
        self.assertIn('[ "$status" -eq 0 ] && [ "$completed" = yes ]', launcher)
        self.assertTrue(launcher.rstrip().endswith("completed=yes"))

    def test_github_bootstrap_pauses_for_review_before_sudo(self):
        """The plan is worth printing only if a person can stop before the privileged step."""
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        plan = script.index("./install.sh --plan --profile")
        pause = script.index("Press Return to continue (do not type your password yet), or Ctrl-C to stop.")
        sudo = script.index('/usr/bin/sudo -p \'Mac password (nothing shows as you type): \' "$CHECKOUT/install.sh" --profile')
        self.assertLess(plan, pause)
        self.assertLess(pause, sudo)
        self.assertIn("if ! read reviewed; then", script)
        self.assertIn("No terminal to confirm on; not installing.", script)
        self.assertLess(script.index("if ! read reviewed; then"), sudo)

    def test_replay_probe_runs_and_reports_the_working_tree_identical_to_head(self):
        import subprocess
        proc = subprocess.run([os.path.join(self.ROOT, "tools", "replay-probe.py"), "HEAD"],
                              cwd=self.ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("byte-identical", proc.stdout)


class TestGatewayInstall(unittest.TestCase):
    """install.sh --gateway/--gateway-ca: the host-service install. Both flags or neither; the CA
    is copied root-owned beside the config; an update with neither keeps an installed gateway,
    so a routine `curl ... | sh` can never drop it."""

    ROOT = TestInstallerPlan.ROOT
    INSTALLER = TestInstallerPlan.INSTALLER
    BOOTSTRAP = TestInstallerPlan.BOOTSTRAP
    redirected_installer = TestInstallerPlan.redirected_installer
    populate_installed = TestInstallerPlan.populate_installed

    def setUp(self):
        self.root, self.copy = self.redirected_installer()
        self.ca = os.path.join(self.root, "onecli-ca.pem")
        with open(self.ca, "w") as handle:
            handle.write("-----BEGIN CERTIFICATE-----\nnot parsed\n-----END CERTIFICATE-----\n")

    def plan(self, *args):
        import subprocess
        return subprocess.run([self.copy, "--plan", "--host", HOST] + list(args), cwd=self.ROOT,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)

    def installed_with_gateway(self):
        self.populate_installed(self.root)
        with open(os.path.join(self.root, "codex", "config.toml"), "w") as handle:
            handle.write('sandbox_mode = "workspace-write"\napproval_policy = "on-request"\n'
                         'approvals_reviewer = "user"\n')
        dest = os.path.join(self.root, "etc", "gateway-ca.pem")
        shutil.copyfile(self.ca, dest)
        with open(os.path.join(self.root, "etc", "config.json"), "w") as handle:
            handle.write('{"host":"%s","profile":"level-1","gateway":{"address":"127.0.0.1:10255",'
                         '"ca_bundle":"%s"}}\n' % (HOST, dest))
        return dest

    def test_both_flags_a_loopback_address_and_a_real_ca_are_required(self):
        for args in (["--gateway", "127.0.0.1:10255"], ["--gateway-ca", self.ca],
                     ["--gateway", "10.0.0.1:10255", "--gateway-ca", self.ca],
                     ["--gateway", "127.0.0.1:0", "--gateway-ca", self.ca],
                     ["--gateway", "127.0.0.1:65536", "--gateway-ca", self.ca],
                     ["--gateway", "127.0.0.1:", "--gateway-ca", self.ca],
                     ["--gateway", "127.0.0.1:80x", "--gateway-ca", self.ca],
                     ["--gateway", "127.0.0.1:10255", "--gateway-ca", self.ca + ".missing"]):
            with self.subTest(args=args):
                proc = self.plan(*args)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)

    def test_a_first_gateway_install_plans_the_ca_and_the_gateway_config(self):
        proc = self.plan("--gateway", "127.0.0.1:10255", "--gateway-ca", self.ca)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertRegex(proc.stdout, r"gateway CA: .*gateway-ca\.pem .*\[missing\]")
        self.assertIn("127.0.0.1:10255", proc.stdout)

    def test_an_update_without_the_flags_keeps_an_installed_gateway(self):
        self.installed_with_gateway()
        proc = self.plan()
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertIn("Nothing to do", proc.stdout)
        self.assertIn("kept", proc.stdout)

    def test_the_same_flags_again_are_up_to_date_and_a_new_ca_is_a_change(self):
        self.installed_with_gateway()
        proc = self.plan("--gateway", "127.0.0.1:10255", "--gateway-ca", self.ca)
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        with open(self.ca, "a") as handle:
            handle.write("rotated\n")
        proc = self.plan("--gateway", "127.0.0.1:10255", "--gateway-ca", self.ca)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertRegex(proc.stdout, r"gateway CA: .*\[differs\]")

    def test_a_kept_gateway_whose_ca_is_gone_is_refused(self):
        dest = self.installed_with_gateway()
        os.remove(dest)
        proc = self.plan()
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("--gateway-ca", proc.stderr)

    def test_the_bootstrap_passes_the_flags_and_skips_the_token_in_gateway_mode(self):
        with open(self.BOOTSTRAP) as handle:
            script = handle.read()
        self.assertGreaterEqual(script.count("$GATEWAY_ARGS"), 4)      # both plans, both applies
        gateway_check = script.index('grep -q \'"gateway"\'')
        self.assertLess(gateway_check, script.index("--set-token\n"))

    def test_the_bootstrap_refuses_one_gateway_flag_alone_before_any_download(self):
        proc = TestInstallerPlan.run_pinned_bootstrap(self, ["--host", HOST, "--gateway",
                                                              "127.0.0.1:10255"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("reached-git", proc.stderr)


class TestDocumentClaims(unittest.TestCase):
    """The reviewer documents must not describe behaviour this code does not have."""

    ROOT = os.path.dirname(os.path.abspath(__file__))
    README = os.path.join(ROOT, "README.md")
    IT_REVIEW = os.path.join(ROOT, "docs", "IT-REVIEW.md")

    def text(self, path):
        with open(path) as handle:
            return handle.read()

    def test_neither_document_claims_that_every_redirect_is_refused(self):
        for path in (self.README, self.IT_REVIEW):
            with self.subTest(document=os.path.basename(path)):
                text = self.text(path)
                self.assertNotIn("no redirects and no automatic retries", text)
                self.assertNotIn("All redirects are refused", text)
                self.assertIn("no forwarded Host", text)

    def test_both_documents_describe_the_shipped_interface(self):
        readme, review = self.text(self.README), self.text(self.IT_REVIEW)
        for text in (readme, review):
            self.assertNotIn("canvas_api_guard.py count", text)
            self.assertNotIn("timing", text)
            self.assertIn("--all-pages", text)
        self.assertIn('rg -n "urlopen\\(|build_opener|\\.open\\("', review)
        self.assertIn("test_canvas_api_operations.py", review)
        self.assertIn("submission-reviews", review)
        self.assertNotIn("clemson.instructure.com", readme)


class TestResponseSizeCap(GuardTestCase):
    """--all-pages is bounded by PAGE_CAP; one response body was not bounded at all."""

    def test_an_oversized_read_is_refused(self):
        big = {"blob": "x" * 500}
        with mock.patch.object(guard, "MAX_RESPONSE_BYTES", 64), \
                mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload=big)
            code, _ = self.run_main(["get", "courses/1"])
        self.assertEqual(code, 2)
        self.assertIn("64-byte limit", self.last_stderr)
        self.assertTrue(any(line.get("error") == "ResponseTooLarge" for line in self.log_lines()))

    def test_a_response_at_the_limit_is_accepted(self):
        payload = {"id": 1, "blob": "x" * 400}
        exact = len(json.dumps(payload).encode("utf-8"))
        with mock.patch.object(guard, "MAX_RESPONSE_BYTES", exact), \
                mock.patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value = FakeResponse(payload=payload)
            code, _ = self.run_main(["get", "courses/1"])
        self.assertEqual(code, 0)

    def test_an_oversized_read_back_after_a_write_is_uncertain_not_refused(self):
        """The write was sent. Exit 2 would claim nothing happened."""
        responses = [FakeResponse(payload={"id": 1, "name": "before"}),
                     FakeResponse(payload={"id": 1, "name": "after"}),
                     FakeResponse(payload={"id": 1, "name": "after",
                                           "description": "x" * 500})]
        with mock.patch.object(guard, "MAX_RESPONSE_BYTES", 64), \
                mock.patch("urllib.request.urlopen", side_effect=responses):
            code, _ = self.run_main(["put", "courses/1", "-d", '{"course": {"name": "after"}}',
                                     "--yes"])
        self.assertEqual(code, 3)
        notes = [line.get("note") for line in self.log_lines() if line.get("note")]
        self.assertTrue(any("read-back failed" in note for note in notes), notes)
        self.assertFalse(any("did not match requested field" in note for note in notes), notes)

class TestGuard124(GuardTestCase):
    """Found live: a correct create or late-policy write ended WRITE STATUS UNCERTAIN, or
    returned an object without the id the next plan step needs."""

    QUIZ = {"id": 5501, "title": "Week 3", "html_url": "https://canvas.example.edu/courses/1/quizzes/5501",
            "mobile_url": "m", "description": "", "quiz_type": "assignment", "time_limit": None,
            "timer_autosubmit_disabled": False, "shuffle_answers": False, "show_correct_answers": True,
            "scoring_policy": "keep_highest", "allowed_attempts": 1, "one_question_at_a_time": False,
            "question_count": 0, "points_possible": None, "cant_go_back": False, "ip_filter": None,
            "due_at": None, "lock_at": None, "unlock_at": None, "published": False,
            "unpublishable": True, "locked_for_user": False, "hide_results": None,
            "show_correct_answers_at": None, "hide_correct_answers_at": None, "all_dates": [],
            "can_update": True, "require_lockdown_browser": False, "assignment_group_id": 3}
    TOPIC = {"id": 8801, "title": "Intro", "message": "<p>Hi</p>", "html_url": "u", "posted_at": "t",
             "last_reply_at": "t", "require_initial_post": False, "user_can_see_posts": True,
             "discussion_subentry_count": 0, "read_state": "read", "unread_count": 0,
             "subscribed": True, "subscription_hold": None, "assignment_id": None, "delayed_post_at": None,
             "published": True, "lock_at": None, "locked": False, "pinned": False,
             "locked_for_user": False, "user_name": "T", "topic_children": [], "group_topic_children": [],
             "root_topic_id": None, "podcast_url": None, "discussion_type": "threaded",
             "group_category_id": None, "attachments": [], "permissions": {}, "allow_rating": False,
             "only_graders_can_rate": False, "sort_by_rating": False, "can_group": True}

    def post(self, path, body, created, stdout_is_tty=False, read=None):
        responses = [FakeResponse(status=201, payload=created), FakeResponse(payload=read or created)]
        argv = ["post", path, "--yes", "-d", json.dumps(body)] + ([] if stdout_is_tty else ["-o", "json"])
        with mock.patch("urllib.request.urlopen", side_effect=responses) as urlopen:
            code, out = self.run_main(argv, stdout_is_tty=stdout_is_tty)
        return code, out, urlopen

    def test_a_created_quiz_or_topic_carries_its_id_and_every_key_in_json(self):
        for path, body, obj in (("courses/1/quizzes", {"quiz": {"title": "Week 3"}}, self.QUIZ),
                                ("courses/1/discussion_topics", {"title": "Intro"}, self.TOPIC)):
            with self.subTest(path=path):
                self.assertNotIn("id", sorted(obj)[:10])
                code, out, _ = self.post(path, body, obj)
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)["object"], obj)

    def test_a_terminal_run_still_prints_only_the_summary_and_the_log_holds_no_object(self):
        code, out, _ = self.post("courses/1/quizzes", {"quiz": {"title": "Week 3"}}, self.QUIZ,
                                 stdout_is_tty=True)
        self.assertEqual(code, 0)
        printed = out.split("object:\n")[1].splitlines()
        self.assertEqual(len(printed), 10)
        for line in self.log_lines():
            self.assertNotIn("object", line)
        self.assertNotIn("keep_highest", self.log_text())

    def test_group_categories_and_groups_are_read_back_where_canvas_serves_them(self):
        for path, new, read_at in (("courses/1/group_categories", {"id": 9, "name": "Teams"},
                                    "/api/v1/group_categories/9"),
                                   ("group_categories/9/groups", {"id": 31, "name": "Teams"},
                                    "/api/v1/groups/31")):
            with self.subTest(path=path):
                code, _, urlopen = self.post(path, {"name": "Teams"}, new)
                self.assertEqual(code, 0)
                self.assertEqual(urlopen.call_args[0][0].full_url, "https://" + HOST + read_at)
                code, out, _ = self.post(path, {"name": "Teams"}, new, read=dict(new, name="Other"))
                self.assertEqual(code, 3)

    def test_the_other_creates_keep_reading_back_beside_the_post_path(self):
        code, _, urlopen = self.post("courses/1/assignments", {"name": "A"}, {"id": 4, "name": "A"})
        self.assertEqual(urlopen.call_args[0][0].full_url,
                         "https://" + HOST + "/api/v1/courses/1/assignments/4")
        for path in ("courses/1/group_categories/5/x", "group_categories/9/groups/x", "courses/1/late_policy/x",
                     "users/1/courses/1/group_categories", "group_categories/9/x/groups",
                     "courses/1/late_policy/x/groups", "x/api/v1/courses/1/group_categories"):
            with self.subTest(path=path):
                code, _, urlopen = self.post(path, {"name": "A"}, {"id": 4, "name": "A"})
                self.assertEqual(urlopen.call_args[0][0].full_url,
                                 "https://" + HOST + "/api/v1/" + path + "/4")

    def test_a_late_policy_post_reads_the_bare_path(self):
        wrapped = {"late_policy": self.POLICY}
        code, _, urlopen = self.post("courses/1/late_policy?x=1", self.POLICY_BODY, wrapped)
        self.assertEqual(urlopen.call_args[0][0].full_url, "https://" + HOST + "/api/v1/courses/1/late_policy")

    def test_created_id_on_a_late_policy_post_is_refused_before_anything_is_sent(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            code, _ = self.run_main(["post", "courses/1/late_policy", "--yes", "-o", "json", "--created-id",
                                     "nope", "-d", json.dumps(self.POLICY_BODY)], stdout_is_tty=False)
        self.assertEqual(code, 2)
        urlopen.assert_not_called()

    def test_a_wrapped_patch_shows_canvas_current_value_before_it_is_sent(self):
        wrapped = {"late_policy": dict(self.POLICY, missing_submission_deduction=50.0)}
        responses = [FakeResponse(payload=wrapped), FakeResponse(payload=wrapped),
                     FakeResponse(payload={"late_policy": dict(self.POLICY)})]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, out = self.run_main(["patch", "courses/1/late_policy", "--yes",
                                       "-d", json.dumps(self.POLICY_BODY)])
        self.assertIn("missing_submission_deduction 50.0 -> 100\n", self.last_stderr + out)    # the prompt

    def test_the_unwrap_never_applies_to_a_rubric_assessment(self):
        body = {"rubric_assessment": {"_1": {"points": 8}, "points": 8}}
        rows = guard.compare_fields(body, None, {"rubric_assessment": {"_1": {"points": 3}, "points": 8}})
        self.assertIn(False, [row["match"] for row in rows])
        rows = guard.compare_fields({"rubric_assessment": {"_2": {"points": 8}}}, None,
                                    {"rubric_assessment": {"_1": {"points": 8}}})
        self.assertEqual([row["match"] for row in rows], [False])

    POLICY = {"id": 3, "missing_submission_deduction_enabled": True, "missing_submission_deduction": 100.0,
              "late_submission_deduction_enabled": False, "late_submission_deduction": 0.0,
              "late_submission_interval": "day", "late_submission_minimum_percent_enabled": False,
              "late_submission_minimum_percent": 0.0}
    POLICY_BODY = {"late_policy": {"missing_submission_deduction_enabled": True,
                                   "missing_submission_deduction": 100}}

    def test_a_wrapped_late_policy_is_proved_on_post_and_patch(self):
        wrapped = {"late_policy": self.POLICY}
        off = {"late_policy": dict(self.POLICY, missing_submission_deduction=50.0)}
        for read, want in ((wrapped, 0), (off, 3)):
            with self.subTest(verb="post", want=want):
                code, _, urlopen = self.post("courses/1/late_policy", self.POLICY_BODY, wrapped, read=read)
                self.assertEqual(code, want)
                self.assertEqual(urlopen.call_args[0][0].full_url,
                                 "https://" + HOST + "/api/v1/courses/1/late_policy")
            with self.subTest(verb="patch", want=want):
                responses = [FakeResponse(payload=wrapped), FakeResponse(payload=wrapped),
                             FakeResponse(payload=read)]
                with mock.patch("urllib.request.urlopen", side_effect=responses):
                    code, _ = self.run_main(["patch", "courses/1/late_policy", "--yes", "-o", "json",
                                             "-d", json.dumps(self.POLICY_BODY)], stdout_is_tty=False)
                self.assertEqual(code, want)

    def test_unwrapping_needs_a_single_wrapper_key_on_both_sides(self):
        rows = guard.compare_fields({"a": 1, "late_policy": {"x": 1}}, None, {"late_policy": {"x": 1}})
        self.assertEqual([row["match"] for row in rows], [None, None])
        rows = guard.compare_fields({"late_policy": {"x": 1}}, None, {"late_policy": {"x": 1}, "id": 3})
        self.assertEqual([row["match"] for row in rows], [None])


class TestGuard125(GuardTestCase):
    """Found live: Canvas prepends the account's mobile stylesheet links (and appends its mobile
    scripts) to every rich-text field it returns, so a correct write read back as different."""

    CSS = '<link rel="stylesheet" href="https://instructure-uploads.s3.amazonaws.com/a/1/mobile%20app.css">'
    JS = '<script src="https://example.edu/m.js"></script>'

    def write(self, path, body, field, stored, created=None):
        """POST body, read back with `stored` as the field; returns (exit code, urlopen)."""
        created = created or {"id": 7}
        responses = [FakeResponse(status=201, payload=created),
                     FakeResponse(payload=dict(created, **{field: stored}))]
        with mock.patch("urllib.request.urlopen", side_effect=responses) as urlopen:
            code, _ = self.run_main(["post", path, "--yes", "-o", "json", "-d", json.dumps(body)],
                                    stdout_is_tty=False)
        return code, urlopen

    CASES = (("courses/1/assignments", {"assignment": {"description": "<p>Hi</p>"}}, "description"),
             ("courses/1/discussion_topics", {"message": "<p>Hi</p>"}, "message"),
             ("courses/1/pages", {"wiki_page": {"body": "<p>Hi</p>"}}, "body"),
             ("courses/1/quizzes/5/questions", {"question": {"question_text": "<p>Hi</p>"}}, "question_text"))

    def test_the_mobile_overrides_canvas_adds_are_set_aside(self):
        for path, body, field in self.CASES:
            for stored, want in ((self.CSS * 2 + "<p>Hi</p>", 0), (self.CSS * 2 + "<p>Different</p>", 3),
                                 ("<p>Hi</p>" + self.JS, 0), (self.CSS + "<p>Hi</p>" + self.JS, 0),
                                 ("<p>Different</p>" + self.JS, 3)):
                with self.subTest(field=field, stored=stored[-30:]):
                    code, _ = self.write(path, body, field, stored, {"id": 7, "page_id": 7})
                    self.assertEqual(code, want)

    def test_only_the_exact_shapes_are_set_aside(self):
        path, body, field = self.CASES[0]
        for stored in ('<link rel="icon" href="https://x/a.ico"><p>Hi</p>',
                       '<link rel="stylesheet" href="https://x/a.css" media="print"><p>Hi</p>',
                       '<link href="https://x/a.css" rel="stylesheet"><p>Hi</p>',
                       '<p>Hi</p><script src="https://x/a.js" async></script>',
                       '<p>Hi</p><script>alert(1)</script>', '<p>Hi</p>' + self.CSS):
            with self.subTest(stored=stored):
                self.assertEqual(self.write(path, body, field, stored)[0], 3)

    def test_a_requested_value_that_starts_with_a_link_is_compared_exactly(self):
        path = "courses/1/assignments"
        body = {"assignment": {"description": self.CSS + "<p>Hi</p>"}}
        self.assertEqual(self.write(path, body, "description", self.CSS + "<p>Hi</p>")[0], 0)
        self.assertEqual(self.write(path, body, "description", self.CSS * 2 + "<p>Hi</p>")[0], 3)

    def test_only_rich_text_fields_are_stripped(self):
        self.assertIs(guard.matches("Team A", self.CSS + "Team A", "name"), False)
        self.assertIs(guard.matches("Team A", self.CSS + "Team A"), False)
        self.assertIs(guard.matches("<p>Hi</p>", self.CSS + "<p>Hi</p>", "description"), True)
        code, _ = self.write("courses/1/group_categories", {"name": "Team A"}, "name", self.CSS + "Team A")
        self.assertEqual(code, 3)
        for field in ("description", "message", "body", "question_text", "syllabus_body", "html",
                      "correct_comments_html", "incorrect_comments_html", "neutral_comments_html"):
            with self.subTest(field=field):
                self.assertIs(guard.matches("<p>Hi</p>", self.CSS + "<p>Hi</p>" + self.JS, field), True)
        # a member of a structured value is judged by its own key
        self.assertIs(guard.matches([{"html": "<p>A</p>"}], [{"html": self.CSS + "<p>A</p>"}], "answers"), True)
        self.assertIs(guard.matches([{"text": "A"}], [{"text": self.CSS + "A"}], "answers"), False)

    def test_what_is_set_aside_is_only_at_the_edges_and_only_the_exact_shape(self):
        for stored, want in (("<p>A</p>" + self.JS + "<p>B</p>", 3), (self.CSS + "<p>A</p>" + self.CSS, 3),
                             ("<p>A</p>" + self.JS + self.JS, 0),
                             ('<p>A</p><script src="https://x/"a.js"></script>', 3),
                             ('<p>A</p><script src="https://x/<a.js"></script>', 3),
                             ('<link rel="stylesheet" href="https://x/<a.css"><p>A</p>', 3)):
            with self.subTest(stored=stored):
                self.assertEqual(self.write("courses/1/assignments", {"assignment": {"description": "<p>A</p>"}},
                                            "description", stored)[0], want)
        self.assertIs(guard.matches("<p>A</p><p>B</p>", "<p>A</p>" + self.JS + "<p>B</p>", "description"), False)

    def test_a_page_create_keeps_the_old_rule_for_created_id_and_lookalikes(self):
        body = {"wiki_page": {"title": "S"}}
        created = {"page_id": 12, "url": "s", "id": 4, "title": "S"}
        for path, extra, want in (("courses/1/pages", ["--created-id", "url"], "/api/v1/courses/1/pages/s"),
                                  ("courses/1/pages/syllabus/revisions/3", [],
                                   "/api/v1/courses/1/pages/syllabus/revisions/3/4"),
                                  ("x/api/v1/courses/1/pages", [], "/api/v1/x/api/v1/courses/1/pages/4"),
                                  ("courses/x1/pages", [], "/api/v1/courses/x1/pages/4")):
            with self.subTest(path=path, extra=extra):
                responses = [FakeResponse(status=201, payload=created), FakeResponse(payload=created)]
                with mock.patch("urllib.request.urlopen", side_effect=responses) as urlopen:
                    self.run_main(["post", path, "--yes", "-o", "json", "-d", json.dumps(body)] + extra,
                                  stdout_is_tty=False)
                self.assertEqual(urlopen.call_args[0][0].full_url, "https://" + HOST + want)

    def test_a_page_create_reads_back_by_page_id(self):
        body = {"wiki_page": {"title": "Syllabus", "body": "<p>Hi</p>"}}
        created = {"page_id": 12, "url": "syllabus", "title": "Syllabus"}
        for stored, want in (("<p>Hi</p>", 0), ("<p>Other</p>", 3)):
            with self.subTest(stored=stored):
                responses = [FakeResponse(status=201, payload=created),
                             FakeResponse(payload=dict(created, body=stored))]
                with mock.patch("urllib.request.urlopen", side_effect=responses) as urlopen:
                    code, _ = self.run_main(["post", "courses/1/pages", "--yes", "-o", "json",
                                             "-d", json.dumps(body)], stdout_is_tty=False)
                self.assertEqual(code, want)
                self.assertEqual(urlopen.call_args[0][0].full_url,
                                 "https://" + HOST + "/api/v1/courses/1/pages/page_id:12")


if __name__ == "__main__":
    unittest.main()
