# Live checks before releasing the 2026-11-29 branch

Run on a Canvas sandbox (not a real course) before tools/release.sh. Source: the final whole-branch review (scratchpad review-final.md).

Each item below was confirmed only from Canvas source or docs, or modelled in a fake.

**Grading (bind and protect).**
1. A person's grade followed by a student resubmission reads back `workflow_state: "submitted"`, `grade_matches_current_submission: false`, and a positive `grader_id`.
2. An automatic missing-work zero has `grader_id` null or ≤ 0.
3. A group assignment exposes `group_category_id` and `grade_group_students_individually` on the assignment object.
4. A rubric-assessment PUT that omits a criterion deletes it (Canvas replaces the whole assessment).

**Quiz regrade.**
5. After a regrade, the assignment submission's `submission_history[].submission_data[].points` for that question changes, which would make a rerun's digest change (F8).

**class-outlook.**
6. `courses?enrollment_type=teacher` returns `enrollments[].type == "teacher"` and `enrollment_state "active"`.
7. `students/submissions?grouped=1` honours `exclude_response_fields[]` (body, attachments, preview_url, discussion_entries). Check that response sizes stay under the guard's 8 MiB on the largest real course.
8. `submitted_since` is strict and accepts `YYYY-MM-DDTHH:MM:SSZ`.
9. `assignments?include[]=all_dates` drops `all_dates` and sets `all_dates_count` past 25 overrides.
10. `conversations/unread_count` returns a string count.
11. Run `--all-current` across about 10 real courses inside a real Codex session; check its duration and that Codex does not cut it off.

**course-check.**
12. `assignments?include[]=all_dates&override_assignment_dates=false` returns base dates at the top level, plus a `base: true` entry.
13. A student override's `all_dates[].title` is a count, not names (F6).
14. Graded quizzes in `quizzes` carry `assignment_id`.
15. Module `unlock_at`, page `publish_at` and `todo_date`, and `calendar_events?all_events=true` return the fields that are read.

**course-copy.**
16. A teacher of a concluded source course gets `all_dates` (and no `has_overrides`) on the source assignments.
17. Canvas does not copy section or student overrides. The dry run's `not_copied_overrides` should match what is missing after the copy.
18. The shifted due dates after the copy equal the dry run's `samples`, in the instructor's zone, with and without `day_substitutions`.
19. `content_migrations/N?include[]=audit_info` shows `migration_settings.date_shift_options`. The guard's POST read-back at `content_migrations/N` proves `migration_type`.
20. `progress_url` has the form `/api/v1/progress/N`, and the progress and migration states end `completed`.
21. Leaving out one date gives the warning "Couldn't adjust the due dates.", which is then detected as exit 3. On an English-language instance only.
22. A content-migration list shows unfinished imports (`pre_processing`, `waiting_for_select`, `running`). A stuck one blocks the copy with the Settings > Import Course Content message.
23. `course-copy --yes` on a course large enough to take several minutes survives a real Codex session's command handling (unified exec), and its final `course_check` reaches the instructor.

**course-reschedule.**
24. A date PUT on an unpublished ungraded discussion that also sends `"published": false` leaves it unpublished, and the delayed-post job Canvas schedules does not publish it later.
25. A date write on a discussion closed for comments by hand (`locked: true`) reopens it. That confirms the skip is needed.
26. An assignment PUT with only base dates reads back base dates. A due or lock time never lands on local 00:00; one that would is flagged, and a graded classic quiz's dates follow its assignment after the write.
27. In a published course, students get a "due date changed" notice for each moved published assignment, matching the dry run's `notifications`.
28. A 200-step run completes within a Codex command's time, and a stop at an uncertain step reports which steps ran.

**appointment-group.**
29. A create limited to two sections: the guard's POST evidence carries the new group's `id`, and `sub_context_codes` come back in the order sent.
30. Publishing as the last step makes the group `active` and notifies eligible students. A pending group notifies nobody.
31. An edit that removes a booked slot (with `cancel_reason` in the DELETE body) and adds a new one: the booked student gets the reason, and the slot reads back `deleted`.
32. A duplicate with `shift_days` across a daylight-saving date keeps local slot times.
33. A group-set create: groups sign up (`participant_type: Group`).

**class-outlook prep.**
34. On a course using modules by week, `covering` names the right module today and this week. A course without modules falls back to calendar events, then `syllabus_has_text`, and a New Quiz is recognised by `is_quiz_lti_assignment`.
35. `get "courses/N?include[]=syllabus_body" --fields syllabus_body` returns the syllabus.
36. Section-specific calendar events appear once, Scheduler slots do not appear, and a hidden Quizzes tab gives `not_available`, not a dropped course.
