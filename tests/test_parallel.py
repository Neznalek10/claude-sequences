import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

os.environ["SEQUENCES_HOME"] = ""
os.environ["SEQUENCE_RESOURCES"] = "off"

import yaml  # noqa: E402

from sequence import plan, runner  # noqa: E402
from test_commands import CommandCase  # noqa: E402
from test_runner import RunnerCase  # noqa: E402
from test_variants import fails, seq_of  # noqa: E402

REPO = runner.REPO

OVERLAP = (
    'd="$SEQ_RUN_DIR/live"; mkdir -p "$d"; touch "$d/$SEQ_STEP"; ls "$d" | wc -l >> "$SEQ_RUN_DIR/seen.txt"; '
    'sleep 0.6; unlink "$d/$SEQ_STEP"'
)


def cmd(step_id, script=OVERLAP, **extra):
    return {"id": step_id, "run": script, "parallel": True, **extra}


class TestValidation(unittest.TestCase):
    def test_max_parallel_is_a_whole_number_from_1_to_16(self):
        step = {"id": "a", "run": "true"}
        for bad in (0, 17, 2.5, "3", True, None):
            with self.subTest(bad=bad):
                fails("`max_parallel` must be a whole number from 1 to 16", seq_of(step, max_parallel=bad))
        for good in (1, 3, 16):
            runner.validate(seq_of(step, max_parallel=good))

    def test_parallel_must_be_a_boolean(self):
        fails("`parallel` must be true or false", seq_of({"id": "a", "run": "true", "parallel": "yes"}))
        runner.validate(seq_of({"id": "a", "run": "true", "parallel": False}))

    def test_a_parallel_step_cannot_wait_jump_back_or_freeze(self):
        fails("cannot use `wait`", seq_of({"id": "a", "wait": "approval", "parallel": True}))
        fails("cannot use `on_fail`", seq_of({"id": "a", "run": "true"}, {"id": "b", "run": "true", "parallel": True, "on_fail": "a"}))
        fails("cannot use `freeze`", seq_of({"id": "a", "run": "true", "parallel": True, "freeze": ["x"]}))

    def test_a_parallel_step_cannot_use_gates_that_belong_to_one_step_at_a_time(self):
        for gate in ("checklist", "features_only", "target_unchanged"):
            with self.subTest(gate=gate):
                fails(f"cannot use the `{gate}` gate", seq_of({"id": "a", "run": "true", "parallel": True, "gate": [{gate: "x"}]}))
        runner.validate(seq_of({"id": "a", "run": "true", "parallel": True, "gate": [{"bash": "true"}]}))

    def test_batch_mates_cannot_depend_on_each_other_but_a_dependency_before_the_batch_is_fine(self):
        a, b = {"id": "a", "run": "true", "parallel": True}, {"id": "b", "run": "true", "parallel": True, "depends_on": ["a"]}
        fails("depends on a, which runs at the same time", seq_of(a, b))
        runner.validate(seq_of({"id": "a", "run": "true"}, {"id": "b", "run": "true", "parallel": True, "depends_on": ["a"]}))
        runner.validate(seq_of(a, {"id": "mid", "run": "true"}, {"id": "b", "run": "true", "parallel": True, "depends_on": ["a"]}))

    def test_batches_are_the_unbroken_runs_of_parallel_steps(self):
        steps = [{"id": "s"}, {"id": "a", "parallel": True}, {"id": "b", "parallel": True}, {"id": "t"}, {"id": "c", "parallel": True}]
        ids = lambda i: [x["id"] for x in runner.batch_of(steps, i)]  # noqa: E731
        self.assertEqual((ids(0), ids(1), ids(2), ids(3), ids(4)), (["s"], ["a", "b"], ["a", "b"], ["t"], ["c"]))

    def test_the_command_line_can_set_both_keys(self):
        from sequence import variants
        seq = variants.apply_overrides(seq_of({"id": "a", "run": "true"}), ["max_parallel=2", "a/parallel=true"])
        self.assertEqual((seq["max_parallel"], seq["steps"][0]["parallel"]), (2, True))


class TestParallelCommands(CommandCase):
    def seen(self):
        return [int(x) for x in (self.run_dir / "seen.txt").read_text().split()]

    def test_steps_run_at_the_same_time_and_the_default_limit_is_3(self):
        started = time.time()
        code = self.run_seq([cmd(c) for c in "abcd"])
        self.assertEqual(code, 0)
        self.assertEqual(max(self.seen()), 3)
        self.assertLess(time.time() - started, 4.5)
        self.assertTrue(all(self.state["steps"][c]["status"] == "done" for c in "abcd"))

    def test_max_parallel_caps_how_many_run_at_once(self):
        self.assertEqual(self.run_seq([cmd(c) for c in "abcde"], max_parallel=2), 0)
        self.assertEqual(max(self.seen()), 2)

    def test_max_parallel_1_makes_them_run_one_after_another(self):
        self.assertEqual(self.run_seq([cmd(c) for c in "abc"], max_parallel=1), 0)
        self.assertEqual(max(self.seen()), 1)

    def test_set_on_the_command_line_wins(self):
        self.assertEqual(self.run_seq([cmd(c) for c in "abc"], max_parallel=3, extra=["--set", "max_parallel=1"]), 0)
        self.assertEqual(max(self.seen()), 1)

    def test_steps_without_parallel_stay_in_order_even_with_a_high_limit(self):
        steps = [{"id": c, "run": OVERLAP} for c in "abc"]
        self.assertEqual(self.run_seq(steps, max_parallel=16), 0)
        self.assertEqual(max(self.seen()), 1)

    def test_the_step_after_a_batch_starts_only_when_the_whole_batch_is_done(self):
        steps = [cmd("a", "sleep 0.5; echo a > $SEQ_RUN_DIR/a.txt"), cmd("b", "sleep 0.1; echo b > $SEQ_RUN_DIR/b.txt"),
                 {"id": "after", "run": 'cat "$SEQ_RUN_DIR/a.txt" "$SEQ_RUN_DIR/b.txt"'}]
        self.assertEqual(self.run_seq(steps), 0)
        self.assertEqual(self.output("after"), "a\nb\n")

    def test_a_failing_step_is_retried_while_the_others_stay_done(self):
        flaky = 'n=$(cat "$SEQ_RUN_DIR/flaky.n" 2>/dev/null || echo 0); echo $((n+1)) > "$SEQ_RUN_DIR/flaky.n"; [ "$n" -ge 1 ]'
        steps = [cmd("ok", 'echo x >> "$SEQ_RUN_DIR/ok.log"'), cmd("flaky", flaky, retries=3)]
        self.assertEqual(self.run_seq(steps), 0)
        self.assertEqual(self.state["steps"]["flaky"]["attempts"], 2)
        self.assertEqual(self.state["steps"]["ok"]["attempts"], 1)
        self.assertEqual((self.run_dir / "ok.log").read_text(), "x\n")

    def test_a_step_that_uses_up_its_attempts_blocks_the_run_but_its_mates_finish(self):
        steps = [cmd("good", "echo fine"), cmd("bad", "exit 3", retries=2), {"id": "never", "run": "echo no"}]
        self.assertEqual(self.run_seq(steps), 1)
        self.assertEqual(self.state["status"], "blocked")
        self.assertIn("step bad used all", self.state["reason"])
        self.assertEqual(self.state["steps"]["good"]["status"], "done")
        self.assertEqual(self.state["steps"]["never"]["status"], "pending")
        self.assertEqual(self.state["steps"]["bad"]["attempts"], 3)

    def test_an_optional_step_that_fails_is_skipped_and_the_run_goes_on(self):
        steps = [cmd("good", "echo fine"), cmd("bad", "exit 3", retries=1, optional=True), {"id": "after", "run": "echo after"}]
        self.assertEqual(self.run_seq(steps), 0)
        self.assertEqual(self.state["steps"]["bad"]["status"], "skipped")
        self.assertEqual(self.output("after"), "after\n")

    def test_a_condition_that_is_false_skips_only_that_step(self):
        steps = [cmd("a", "echo a"), cmd("b", "echo b", when={"bash": "false"}), cmd("c", "echo c")]
        self.assertEqual(self.run_seq(steps), 0)
        self.assertEqual([self.state["steps"][s]["status"] for s in "abc"], ["done", "skipped", "done"])

    def test_resume_runs_only_what_is_not_done(self):
        steps = [cmd("good", 'echo x >> "$SEQ_RUN_DIR/good.log"'),
                 cmd("bad", '[ -f "$SEQ_TARGET/ok" ]', retries=1)]
        self.assertEqual(self.run_seq(steps), 1)
        (self.target / "ok").write_text("")
        path = self.base / "cmds.yaml"
        with mock.patch.object(sys, "stdin", io.StringIO("")), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(runner.main(["resume", str(self.run_dir)]), 0)
        self.assertEqual((self.run_dir / "good.log").read_text(), "x\n")
        self.assertEqual(json.loads((self.run_dir / "run.json").read_text())["status"], "done")
        self.assertTrue(path.exists())

    def test_the_plan_counts_the_longest_path_for_time_and_all_steps_for_cost(self):
        seq = seq_of(*[{"id": c, "run": "true", "parallel": True, "estimate": {"minutes": 2}} for c in "abcd"])
        runner.validate(seq)
        data = plan.estimate(seq, seq["steps"], [], kind_of=runner.kind_of, model_of=lambda s: "", params={}, budget=6, worst={})
        self.assertEqual(data["total"]["seconds"], 240)  # four 2-minute steps, three at a time: 2 + 2
        self.assertTrue(any("run at the same time, up to 3" in n for n in data["notes"]))
        serial = plan.estimate(seq_of(*[{"id": c, "run": "true", "estimate": {"minutes": 2}} for c in "abcd"]),
                               [{"id": c, "run": "true", "estimate": {"minutes": 2}} for c in "abcd"], [],
                               kind_of=runner.kind_of, model_of=lambda s: "", params={}, budget=6, worst={})
        self.assertEqual(serial["total"]["seconds"], 480)
        self.assertIn("parallel", plan.render(data))

    def test_the_plan_does_not_say_one_step_runs_at_the_same_time_when_the_limit_is_1(self):
        seq = seq_of(*[{"id": c, "run": "true", "parallel": True} for c in "ab"], max_parallel=1)
        data = plan.estimate(seq, seq["steps"], [], kind_of=runner.kind_of, model_of=lambda s: "", params={}, budget=6, worst={})
        self.assertTrue(any("one at a time" in n for n in data["notes"]))
        self.assertEqual(data["total"]["seconds"], 20)

    def test_run_json_is_never_half_written_while_steps_run(self):
        import threading
        steps = [cmd(c, "sleep 0.3") for c in "abcdefgh"]
        path = self.base / "j.yaml"
        path.write_text(yaml.safe_dump({"name": "j", "steps": steps, "max_parallel": 8}))
        bad, stop = [], threading.Event()

        def watch():
            while not stop.is_set():
                for f in self.target.glob(".sequence/runs/*/run.json"):
                    try:
                        json.loads(f.read_text())
                    except ValueError as e:
                        bad.append(str(e))

        reader = threading.Thread(target=watch)
        reader.start()
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(runner.main(["run", str(path), "go", "--target", str(self.target)]), 0)
        finally:
            stop.set()
            reader.join()
        self.assertEqual(bad, [])

    def test_makespan(self):
        self.assertEqual(plan.makespan([4, 3, 3, 2], 2), 6)
        self.assertEqual(plan.makespan([5], 3), 5)
        self.assertEqual(plan.makespan([], 3), 0)


class TestParallelInterrupt(CommandCase):
    def test_sigterm_stops_every_running_step(self):
        steps = [cmd(c, 'echo $$ > "$SEQ_RUN_DIR/pid-$SEQ_STEP"; sleep 60') for c in "ab"]
        path = self.base / "p.yaml"
        path.write_text(yaml.safe_dump({"name": "p", "steps": steps}))
        env = {**os.environ, "SEQUENCES_HOME": ""}
        proc = subprocess.Popen([sys.executable, "-m", "sequence", "run", str(path), "go", "--target", str(self.target)], cwd=REPO,
                                env=env, text=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            pids = []
            deadline = time.time() + 20
            while time.time() < deadline and len(pids) < 2:
                time.sleep(0.2)
                pids = [int(p.read_text()) for p in self.target.glob(".sequence/runs/*/pid-*") if p.read_text().strip()]
            self.assertEqual(len(pids), 2, "both steps should be running")
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=20), 130)
            time.sleep(0.3)
            for pid in pids:
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate()


class TestParallelClaude(RunnerCase):
    def go(self, steps, *extra, scenario=None, **top):
        path = self.base / "v.yaml"
        path.write_text(yaml.safe_dump({"name": "v", "steps": steps, **top}))
        (self.base / "scenario.json").write_text(json.dumps(scenario or {}))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = runner.main(["run", str(path), "write about cats", "--target", str(self.target), *extra])
        self.run_dir = next((self.target / ".sequence" / "runs").iterdir())
        return code

    def steps(self, *ids, **extra):
        return [{"id": i, "prompt": f"Do {i}", "parallel": True, **extra} for i in ids]

    def test_claude_steps_run_together_and_their_costs_are_added(self):
        started = time.time()
        scenario = {i: [{"marker": False, "sleep": 1.0, "cost": 0.2}] for i in "abc"}
        self.assertEqual(self.go(self.steps(*"abc"), scenario=scenario), 0)
        self.assertLess(time.time() - started, 2.9)
        state = json.loads((self.run_dir / "run.json").read_text())
        self.assertAlmostEqual(state["total_cost"], 0.6)
        self.assertEqual({s: state["steps"][s]["status"] for s in "abc"}, {s: "done" for s in "abc"})
        self.assertEqual(sorted(c["step"] for c in self.calls()), ["a", "b", "c"])
        for s in "abc":
            self.assertGreater(state["steps"][s]["tokens_in"], 0)

    def test_max_parallel_1_runs_claude_steps_one_after_another(self):
        started = time.time()
        scenario = {i: [{"marker": False, "sleep": 0.7}] for i in "abc"}
        self.assertEqual(self.go(self.steps(*"abc"), scenario=scenario, max_parallel=1), 0)
        self.assertGreaterEqual(time.time() - started, 2.0)

    def test_a_failed_call_is_retried_with_its_own_failure_text(self):
        scenario = {"a": [{"marker": False, "subtype": "error_during_execution", "result": "boom-a"}, {"marker": False}],
                    "b": [{"marker": False}]}
        self.assertEqual(self.go(self.steps(*"ab"), scenario=scenario), 0)
        again = [c for c in self.calls() if c["step"] == "a" and c["attempt"] == 2][0]["prompt"]
        self.assertIn("boom-a", again)
        self.assertEqual([c["step"] for c in self.calls() if c["attempt"] == 2], ["a"])

    def test_the_run_budget_is_shared_between_steps_that_run_together(self):
        scenario = {i: [{"marker": False, "cost": 0.3}] for i in "abc"}
        self.go(self.steps(*"abc"), "--budget", "0.6", scenario=scenario)
        state = json.loads((self.run_dir / "run.json").read_text())
        budgets = sorted(float(c["argv"][c["argv"].index("--max-budget-usd") + 1]) for c in self.calls())
        self.assertTrue(all(b <= 0.2001 for b in budgets), budgets)
        self.assertLessEqual(state["total_cost"], 0.9001)

    def test_a_usage_limit_in_one_step_waits_and_then_retries_only_that_step(self):
        reset = int(time.time()) + 2
        limited = {"subtype": "success", "is_error": True, "marker": False, "cost": 0.0, "result": f"You've hit your limit|{reset}"}
        scenario = {"a": [limited, {"marker": False}], "b": [{"marker": False}]}
        started = time.time()
        self.assertEqual(self.go(self.steps(*"ab"), "--limit-buffer", "0", scenario=scenario), 0)
        self.assertGreaterEqual(time.time() - started, 1.0)
        self.assertEqual(sorted((c["step"], c["attempt"]) for c in self.calls()), [("a", 1), ("a", 2), ("b", 1)])


if __name__ == "__main__":
    unittest.main()
