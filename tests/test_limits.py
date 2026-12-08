import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

os.environ["SEQUENCES_HOME"] = ""
os.environ["SEQUENCE_RESOURCES"] = "off"

import yaml  # noqa: E402

from sequence import config, doctor, gates, resources, runner  # noqa: E402
from test_commands import CommandCase  # noqa: E402
from test_parallel import cmd  # noqa: E402
from test_variants import fails, seq_of  # noqa: E402

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]


def git(cwd, *args):
    return subprocess.run([*GIT, *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


class TestResourceSettings(unittest.TestCase):
    def test_defaults_then_config_then_the_sequence(self):
        self.assertEqual(resources.merged(None, None), resources.DEFAULTS)
        got = resources.merged({"min_free_gb": 4, "step_memory_gb": 2}, {"min_free_gb": 9})
        self.assertEqual((got["min_free_gb"], got["step_memory_gb"], got["max_load"]), (9, 2, 0.75))

    def test_bad_settings_are_named(self):
        for raw, text in (("x", "must be a mapping"), ({"nope": 1}, "unknown key nope"), ({"min_free_gb": -1}, "min_free_gb"),
                          ({"max_load": 0}, "max_load"), ({"step_memory_gb": True}, "step_memory_gb"),
                          ({"worktrees": "yes"}, "worktrees"), ({"wait_min": float("nan")}, "wait_min")):
            with self.subTest(raw=raw), self.assertRaises(ValueError) as ctx:
                resources.check(raw)
            self.assertIn(text, str(ctx.exception))

    def test_config_json_and_sequence_validate_them(self):
        self.assertEqual(config.check({"resources": {"min_free_gb": 3}}), {"resources": {"min_free_gb": 3}})
        with self.assertRaises(ValueError):
            config.check({"resources": {"min_free_gb": "lots"}})
        fails("`resources.step_tasks` must be a whole number", seq_of({"id": "a", "run": "true"}, resources={"step_tasks": 1.5}))
        fails("`resources.min_free_gb` must be a number", seq_of({"id": "a", "run": "true"}, resources={"min_free_gb": "x"}))
        runner.validate(seq_of({"id": "a", "run": "true"}, resources={"min_free_gb": 2, "worktrees": False}))

    def test_a_step_can_switch_its_worktree_off_but_only_with_a_boolean(self):
        fails("`worktree` must be true or false", seq_of({"id": "a", "run": "true", "worktree": "no"}))
        runner.validate(seq_of({"id": "a", "run": "true", "worktree": False}))

    def test_same_failure_limit_is_a_whole_number_from_2_to_50(self):
        for bad in (1, 51, 2.5, True, "3"):
            with self.subTest(bad=bad):
                fails("`same_failure_limit` must be a whole number from 2 to 50", seq_of({"id": "a", "run": "true"}, same_failure_limit=bad))


class TestLimitChecks(unittest.TestCase):
    limits = dict(resources.DEFAULTS)

    def test_off_means_always_room(self):
        self.assertEqual(resources.room(self.limits), "")

    def test_little_free_memory_or_a_high_load_says_why(self):
        with mock.patch.dict(os.environ, {"SEQUENCE_RESOURCES": ""}):
            with mock.patch.object(resources, "free_gb", return_value=2.0), mock.patch.object(resources, "load_per_core", return_value=0.1):
                self.assertIn("only 2.0 GB of memory is free, the limit is 6 GB", resources.room(self.limits))
            with mock.patch.object(resources, "free_gb", return_value=20.0), mock.patch.object(resources, "load_per_core", return_value=1.5):
                self.assertIn("load is 1.50 per core", resources.room(self.limits))
            with mock.patch.object(resources, "free_gb", return_value=20.0), mock.patch.object(resources, "load_per_core", return_value=0.1):
                self.assertEqual(resources.room(self.limits), "")
            with mock.patch.object(resources, "free_gb", return_value=None), mock.patch.object(resources, "load_per_core", return_value=None):
                self.assertEqual(resources.room(self.limits), "")

    def test_hard_caps_wrap_the_command_in_a_systemd_scope_when_it_works(self):
        with mock.patch.object(resources, "scope_works", return_value=True):
            argv = resources.wrap(["claude", "-p", "x"], self.limits)
        self.assertEqual(argv[:4], ["systemd-run", "--user", "--scope", "--quiet"])
        self.assertIn("MemoryMax=8G", argv)
        self.assertIn("MemorySwapMax=0", argv)
        self.assertIn("CPUQuota=400%", argv)
        self.assertIn("TasksMax=4000", argv)
        self.assertEqual(argv[argv.index("--") + 1:], ["nice", "-n", "5", "claude", "-p", "x"])

    def test_a_zero_cap_is_left_out_and_without_systemd_nothing_is_wrapped(self):
        with mock.patch.object(resources, "scope_works", return_value=True):
            argv = resources.wrap(["x"], {**self.limits, "step_memory_gb": 0, "step_cpu_percent": 0, "step_tasks": 0})
        self.assertFalse(any(a.startswith(("MemoryMax", "CPUQuota", "TasksMax")) for a in argv))
        with mock.patch.object(resources, "scope_works", return_value=False):
            self.assertEqual(resources.wrap(["x"], self.limits), ["x"])
        self.assertEqual(resources.wrap(["x"], None), ["x"])

    def test_describe_is_plain_text(self):
        with mock.patch.object(resources, "scope_works", return_value=False):
            text = "\n".join(resources.describe(self.limits))
        self.assertIn("a step starts at 6 GB or more", text)
        self.assertIn("not available here", text)

    def test_the_wait_ends_when_room_appears_and_gives_up_after_wait_min(self):
        limits = {**self.limits, "wait_min": 0.001}
        with mock.patch.object(runner.resources, "room", side_effect=["busy now", "busy now", ""]), \
                mock.patch.object(runner, "idle"), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(runner.wait_for_room(limits), "")
        with mock.patch.object(runner.resources, "room", return_value="busy now"), mock.patch.object(runner, "idle"), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertIn("stayed too busy for 0.001 minutes: busy now", runner.wait_for_room(limits))
        self.assertEqual(runner.wait_for_room(None), "")

    def test_a_busy_machine_blocks_the_run_with_the_reason(self):
        with mock.patch.dict(os.environ, {"SEQUENCE_RESOURCES": "", "SEQUENCE_SCOPE": "off"}), \
                mock.patch.object(resources, "free_gb", return_value=0.5), mock.patch.object(runner, "idle"), \
                contextlib.redirect_stderr(io.StringIO()):
            seq = seq_of({"id": "a", "run": "true"}, resources={"wait_min": 0.001})
            state = {"resources": resources.merged(None, seq["resources"]), "target": ".", "steps": {"a": {"status": "pending", "attempts": 0, "cost": 0.0}}}
            self.assertEqual(runner.attempt(seq, state, runner.Path("."), seq["steps"][0], "x"), runner.BUSY)
        self.assertIn("only 0.5 GB of memory is free", state["busy_reason"])
        self.assertEqual(state["steps"]["a"]["attempts"], 0)


class TestRunsStopWhenStuck(CommandCase):
    def test_a_step_failing_the_same_way_stops_early_instead_of_using_all_its_retries(self):
        self.assertEqual(self.run_seq([{"id": "a", "run": "echo same; exit 3", "retries": 10}]), 1)
        self.assertEqual(self.state["steps"]["a"]["attempts"], 3)
        self.assertIn("failed the same way 3 times in a row", self.state["reason"])

    def test_the_limit_is_set_per_sequence(self):
        self.assertEqual(self.run_seq([{"id": "a", "run": "exit 3", "retries": 10}], same_failure_limit=5), 1)
        self.assertEqual(self.state["steps"]["a"]["attempts"], 5)

    def test_failures_that_change_keep_their_retries(self):
        script = 'n=$(cat "$SEQ_RUN_DIR/n" 2>/dev/null || echo 0); echo $((n+1)) > "$SEQ_RUN_DIR/n"; echo "different words $n" | tr 0-9 a-j; exit 3'
        self.assertEqual(self.run_seq([{"id": "a", "run": script, "retries": 4}]), 1)
        self.assertEqual(self.state["steps"]["a"]["attempts"], 5)

    def test_resume_gives_a_stuck_step_the_full_limit_again(self):
        self.assertEqual(self.run_seq([{"id": "a", "run": "echo same; exit 3", "retries": 20}]), 1)
        self.assertEqual(self.state["steps"]["a"]["attempts"], 3)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(runner.main(["resume", str(self.run_dir)]), 1)
        self.assertEqual(json.loads((self.run_dir / "run.json").read_text())["steps"]["a"]["attempts"], 6)

    def test_resume_gives_a_stuck_step_fresh_tries(self):
        self.assertEqual(self.run_seq([{"id": "a", "run": '[ -f "$SEQ_TARGET/go" ]', "retries": 10}]), 1)
        (self.target / "go").write_text("")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(runner.main(["resume", str(self.run_dir)]), 0)


class TestSkillMarkerFile(unittest.TestCase):
    def test_the_marker_line_in_a_marks_file_counts(self):
        import tempfile
        from pathlib import Path
        run = Path(tempfile.mkdtemp())
        ctx = gates.Ctx(run, run, "research", 2, "seq-build", run)
        token = gates.skill_marker("seq-build")
        ok, why = gates.g_skill_used(ctx)
        self.assertFalse(ok)
        self.assertIn("marks/research-2.txt", why)
        (run / "marks").mkdir()
        (run / "marks" / "research-2.txt").write_text(f"{token} step=research attempt=2\n")
        self.assertTrue(gates.g_skill_used(ctx)[0])
        (run / "marks" / "research-2.txt").write_text(f"{token} step=research attempt=1\n")
        self.assertFalse(gates.g_skill_used(ctx)[0])


class TestWorktrees(CommandCase):
    def repo(self):
        self.target.mkdir(parents=True)
        git(self.target, "init", "-q", "-b", "main")
        (self.target / "shared.txt").write_text("base\n")
        git(self.target, "add", "-A")
        git(self.target, "commit", "-q", "-m", "base")

    def test_parallel_steps_work_in_their_own_checkout_and_their_work_is_merged(self):
        self.repo()
        steps = [cmd("a", 'pwd > "$SEQ_RUN_DIR/pwd-a"; echo A > a.txt'), cmd("b", 'pwd > "$SEQ_RUN_DIR/pwd-b"; echo B > b.txt')]
        self.assertEqual(self.run_seq(steps), 0)
        self.assertEqual((self.target / "a.txt").read_text(), "A\n")
        self.assertEqual((self.target / "b.txt").read_text(), "B\n")
        for s in "ab":
            self.assertIn("worktrees", (self.run_dir / f"pwd-{s}").read_text())
        self.assertEqual(git(self.target, "status", "--porcelain"), "")
        self.assertEqual(git(self.target, "log", "--merges", "--format=%s").count("Merge parallel step"), 2)

    def test_nothing_is_deleted_and_the_summary_lists_the_worktrees(self):
        self.repo()
        self.assertEqual(self.run_seq([cmd("a", "echo A > a.txt"), cmd("b", "echo B > b.txt")]), 0)
        self.assertTrue((self.run_dir / "worktrees" / "a-1" / "a.txt").is_file())
        summary = (self.run_dir / "summary.md").read_text()
        self.assertIn("worktree remove --force", summary)
        self.assertIn("a-1", summary)

    def test_two_steps_editing_the_same_lines_conflict_and_the_second_reruns_on_the_merged_work(self):
        self.repo()
        steps = [cmd("a", "echo A >> shared.txt"), cmd("b", "echo B >> shared.txt", retries=3)]
        self.assertEqual(self.run_seq(steps), 0)
        self.assertEqual(self.state["steps"]["b"]["attempts"], 2)
        self.assertEqual((self.target / "shared.txt").read_text(), "base\nA\nB\n")
        self.assertIn("conflicts with the work of the steps that ran at the same time in: shared.txt", self.errors())
        self.assertEqual(git(self.target, "status", "--porcelain"), "")

    def test_a_step_can_opt_out_and_resources_can_switch_worktrees_off(self):
        self.repo()
        steps = [cmd("a", 'pwd > "$SEQ_RUN_DIR/pwd-a"', worktree=False), cmd("b", 'pwd > "$SEQ_RUN_DIR/pwd-b"')]
        self.assertEqual(self.run_seq(steps), 0)
        self.assertNotIn("worktrees", (self.run_dir / "pwd-a").read_text())
        self.assertIn("worktrees", (self.run_dir / "pwd-b").read_text())

    def test_without_worktrees_steps_share_the_folder_as_before(self):
        self.repo()
        steps = [cmd("a", 'pwd > "$SEQ_RUN_DIR/pwd-a"'), cmd("b", 'pwd > "$SEQ_RUN_DIR/pwd-b"')]
        self.assertEqual(self.run_seq(steps, resources={"worktrees": False}), 0)
        self.assertNotIn("worktrees", (self.run_dir / "pwd-a").read_text())

    def test_a_target_without_a_commit_falls_back_to_the_shared_folder(self):
        steps = [cmd("a", 'pwd > "$SEQ_RUN_DIR/pwd-a"'), cmd("b", "true")]
        self.assertEqual(self.run_seq(steps), 0)
        self.assertNotIn("worktrees", (self.run_dir / "pwd-a").read_text())

    def test_a_failing_step_is_not_merged_and_its_mate_is(self):
        self.repo()
        steps = [cmd("good", "echo G > good.txt"), cmd("bad", "echo X > bad.txt; exit 3", retries=1)]
        self.assertEqual(self.run_seq(steps), 1)
        self.assertTrue((self.target / "good.txt").is_file())
        self.assertFalse((self.target / "bad.txt").exists())

    def test_uncommitted_changes_in_the_target_stop_the_merge_with_a_clear_message(self):
        self.repo()
        steps = [cmd("a", f"echo A > a.txt; echo dirty > {self.target}/shared.txt", retries=1), cmd("b", "echo B > b.txt")]
        self.assertEqual(self.run_seq(steps), 1)
        self.assertIn("uncommitted changes", self.errors())

    def test_edits_left_uncommitted_by_an_earlier_step_are_saved_first_and_seen_by_the_parallel_steps(self):
        self.repo()
        steps = [{"id": "pre", "run": "echo edited >> shared.txt; echo fresh > fresh.txt"},
                 cmd("a", 'cat fresh.txt > "$SEQ_RUN_DIR/seen-a"; echo A > fa.txt'), cmd("b", "echo B > fb.txt")]
        self.assertEqual(self.run_seq(steps), 0)
        self.assertEqual((self.run_dir / "seen-a").read_text(), "fresh\n")
        self.assertEqual(git(self.target, "status", "--porcelain"), "")
        self.assertIn("Work done before the parallel steps", git(self.target, "log", "--format=%s"))

    def test_a_commit_hook_that_rejects_everything_does_not_stop_the_batch(self):
        self.repo()
        hook = self.target / ".git" / "hooks" / "pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        steps = [{"id": "pre", "run": "echo edited >> shared.txt"}, cmd("a", "echo A > fa.txt"), cmd("b", "echo B > fb.txt")]
        self.assertEqual(self.run_seq(steps), 0)
        self.assertEqual(git(self.target, "status", "--porcelain"), "")
        self.assertTrue((self.target / "fa.txt").is_file() and (self.target / "fb.txt").is_file())

    def test_a_half_done_git_operation_stops_the_batch_before_anything_is_committed(self):
        self.repo()
        head = git(self.target, "rev-parse", "HEAD")
        (self.target / ".git" / "MERGE_HEAD").write_text(head + "\n")
        before = git(self.target, "rev-list", "--count", "HEAD")
        self.assertEqual(self.run_seq([cmd("a", "echo A > fa.txt"), cmd("b", "echo B > fb.txt")]), 1)
        self.assertIn("middle of a git operation (MERGE_HEAD)", self.state["reason"])
        self.assertEqual(git(self.target, "rev-list", "--count", "HEAD"), before)
        self.assertFalse((self.target / "fa.txt").exists())

    def test_unresolved_conflicts_in_the_index_stop_the_batch(self):
        self.repo()
        git(self.target, "checkout", "-q", "-b", "other")
        (self.target / "shared.txt").write_text("other\n")
        git(self.target, "commit", "-qam", "other")
        git(self.target, "checkout", "-q", "main")
        (self.target / "shared.txt").write_text("main\n")
        git(self.target, "commit", "-qam", "main")
        subprocess.run([*GIT, "merge", "other"], cwd=self.target, capture_output=True)
        (self.target / ".git" / "MERGE_HEAD").unlink()
        self.assertEqual(self.run_seq([cmd("a", "echo A > fa.txt"), cmd("b", "echo B > fb.txt")]), 1)
        self.assertIn("unresolved merge conflicts", self.state["reason"])

    def test_a_new_worktree_never_clashes_with_an_old_one(self):
        self.repo()
        run_dir = self.base / "rd"
        run_dir.mkdir()
        first = runner.make_worktree(self.target, run_dir, "a", 1)
        second = runner.make_worktree(self.target, run_dir, "a", 1)
        self.assertNotEqual(first.path, second.path)
        self.assertNotEqual(first.branch, second.branch)
        self.assertTrue(second.path.name.startswith("a-"))

    def test_a_run_blocked_before_any_attempt_resumes_without_a_worktree_clash(self):
        self.repo()
        steps = [cmd("a", "echo A > fa.txt"), cmd("b", "echo B > fb.txt")]
        path = self.base / "cmds.yaml"
        path.write_text(yaml.safe_dump({"name": "cmds", "steps": steps}))
        with mock.patch.object(runner, "wait_for_room", return_value="the machine is busy"), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(sys, "stdin", io.StringIO("")):
            self.assertEqual(runner.main(["run", str(path), "go", "--target", str(self.target)]), 1)
        run_dir = next((self.target / ".sequence" / "runs").iterdir())
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(sys, "stdin", io.StringIO("")):
            self.assertEqual(runner.main(["resume", str(run_dir)]), 0)
        self.assertTrue((self.target / "fa.txt").is_file() and (self.target / "fb.txt").is_file())

    def test_a_single_step_batch_runs_without_a_worktree(self):
        self.repo()
        self.assertEqual(self.run_seq([cmd("a", 'pwd > "$SEQ_RUN_DIR/pwd-a"')]), 0)
        self.assertNotIn("worktrees", (self.run_dir / "pwd-a").read_text())


class TestDoctor(CommandCase):
    NEEDS = [{"name": "has bash", "run": "true"}, {"name": "has a unicorn", "run": "echo no unicorn; exit 1", "fix": "buy one"},
             {"name": "nice to have", "run": "exit 1", "optional": True},
             {"name": "only for fast", "run": "exit 1", "when": {"param": "speed", "equals": "fast"}}]

    def write(self, **top):
        path = self.base / "needs.yaml"
        path.write_text(yaml.safe_dump({"name": "needs", "params": {"speed": "slow"}, "steps": [{"id": "a", "run": "echo ran"}],
                                        "needs": self.NEEDS, **top}))
        return str(path)

    def test_shape_errors_are_named(self):
        for needs, text in (("x", "must be a list"), ([{"name": "a"}], "needs item 1"), ([{"name": "a", "run": "true", "x": 1}], "use only"),
                            ([{"name": "a", "run": "true"}, {"name": "a", "run": "true"}], "duplicate name"),
                            ([{"name": "a", "run": "true", "when": {"bash": "true"}}], "parameters only"),
                            ([{"name": "a", "run": "true", "optional": "no"}], "`optional` must be true or false")):
            with self.subTest(needs=needs):
                fails(text, seq_of({"id": "a", "run": "true"}, needs=needs))

    def test_doctor_reports_each_check_and_fails_when_a_required_one_fails(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = runner.main(["doctor", self.write(), "--target", str(self.base)])
        text = out.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("[ok  ] has bash", text)
        self.assertIn("[FAIL] has a unicorn", text)
        self.assertIn("fix: buy one", text)
        self.assertIn("no unicorn", text)
        self.assertIn("[warn] nice to have", text)
        self.assertNotIn("only for fast", text)
        self.assertIn("1 required check failing", text)

    def test_a_param_switches_a_check_on(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            runner.main(["doctor", self.write(), "--target", str(self.base), "--param", "speed=fast"])
        self.assertIn("only for fast", out.getvalue())

    def test_doctor_is_ready_when_every_required_check_passes(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = runner.main(["doctor", self.write(needs=[{"name": "ok", "run": "true"}]), "--target", str(self.base)])
        self.assertEqual(code, 0)
        self.assertIn("Ready to run.", out.getvalue())

    def test_run_stops_before_starting_when_a_check_fails_and_skip_checks_goes_on(self):
        path = self.write()
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = runner.main(["run", path, "go", "--target", str(self.target)])
        self.assertEqual(code, 2)
        self.assertIn("Nothing was started", err.getvalue())
        self.assertFalse((self.target / ".sequence").exists())
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(sys, "stdin", io.StringIO("")):
            self.assertEqual(runner.main(["run", path, "go", "--target", str(self.target), "--skip-checks"]), 0)

    def test_checks_see_the_params_and_target(self):
        needs = [{"name": "env", "run": '[ "$SEQ_PARAM_SPEED" = slow ] && [ -n "$SEQ_TARGET" ]'}]
        results = doctor.run_needs(seq_of({"id": "a", "run": "true"}, needs=needs), {"speed": "slow"}, self.base)
        self.assertTrue(results[0]["ok"])

    def test_a_check_that_leaves_a_background_process_does_not_hold_the_report_up(self):
        import time
        started = time.time()
        results = doctor.run_needs(seq_of({"id": "a", "run": "true"}, needs=[{"name": "bg", "run": "sleep 100 & echo started; exit 1"}]), {}, self.base)
        self.assertLess(time.time() - started, 5)
        self.assertFalse(results[0]["ok"])
        self.assertIn("started", results[0]["output"])

    def test_doctor_says_when_the_machine_is_busy_right_now(self):
        with mock.patch.object(doctor.resources, "room", return_value="only 1.0 GB of memory is free, the limit is 6 GB"):
            text = doctor.render("x", resources.DEFAULTS, [])
        self.assertIn("Right now a step would have to wait: only 1.0 GB", text)
        self.assertIn("Ready to run. The machine is busy at this moment", text)

    def test_a_slow_check_times_out(self):
        with mock.patch.object(doctor, "TIMEOUT_S", 0.2):
            results = doctor.run_needs(seq_of({"id": "a", "run": "true"}, needs=[{"name": "slow", "run": "sleep 5"}]), {}, self.base)
        self.assertFalse(results[0]["ok"])
        self.assertIn("timed out", results[0]["output"])


if __name__ == "__main__":
    unittest.main()
