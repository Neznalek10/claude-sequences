import contextlib
import io
import json
import os
import re
import signal
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ["SEQUENCES_HOME"] = ""
os.environ["SEQUENCE_RESOURCES"] = "off"

import yaml  # noqa: E402

from sequence import plan, runner  # noqa: E402
from test_runner import RunnerCase  # noqa: E402
from test_variants import fails, seq_of  # noqa: E402

ASK = {"id": "ask", "prompt": "Interview the person about {{brief}}. Write requirements.md in RUN_DIR.", "interactive": True,
       "gate": [{"files": ["requirements.md"]}]}


class TestValidation(unittest.TestCase):
    def test_interactive_must_be_a_boolean_and_only_for_claude_steps(self):
        fails("`interactive` must be true or false", seq_of({**ASK, "interactive": "yes"}))
        fails("only for Claude steps", seq_of({"id": "a", "run": "true", "interactive": True}))
        fails("only for Claude steps", seq_of({"id": "a", "wait": "approval", "interactive": True}))
        runner.validate(seq_of(ASK))
        runner.validate(seq_of({**ASK, "interactive": False}))

    def test_an_interactive_step_is_not_parallel_and_has_no_turn_budget_or_timeout(self):
        fails("cannot be `parallel`", seq_of({**ASK, "parallel": True}))
        for key, value in (("max_turns", 5), ("max_budget_usd", 1), ("timeout_min", 5)):
            with self.subTest(key=key):
                fails(f"no `{key}`", seq_of({**ASK, key: value}))

    def test_kind(self):
        self.assertEqual(runner.kind_of(ASK), "interactive")
        self.assertEqual(runner.kind_of({"id": "a", "prompt": "x"}), "claude")


class TestCommand(unittest.TestCase):
    def test_it_is_the_normal_claude_screen_with_the_prompt_first(self):
        cmd = runner.build_interactive_cmd("claude", seq_of(ASK), {**ASK, "model": "opus", "allowed_tools": ["Read", "Write"]}, "PROMPT TEXT",
                                           {"opus": "sonnet"})
        self.assertEqual(cmd[:2], ["claude", "PROMPT TEXT"])
        self.assertNotIn("-p", cmd)
        self.assertNotIn("--output-format", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "sonnet")
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "acceptEdits")
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1:cmd.index("--disallowedTools")], ["Read", "Write"])
        for denied in runner.DEFAULT_DENY:
            self.assertIn(denied, cmd)

    def test_ctrl_c_goes_to_claude_and_does_not_stop_the_runner(self):
        code = "import os, signal; os.kill(os.getppid(), signal.SIGINT)"
        result = runner.call_interactive([sys.executable, "-c", code], Path("."))
        self.assertEqual(result["subtype"], "success")
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    def test_a_failing_session_is_a_failed_call_and_a_missing_binary_is_reported(self):
        self.assertEqual(runner.call_interactive([sys.executable, "-c", "raise SystemExit(3)"], Path("."))["subtype"], "error_exit")
        self.assertEqual(runner.call_interactive(["/nonexistent/claude"], Path("."))["subtype"], "error_start")


class TestRun(RunnerCase):
    def go(self, steps, argv_extra=(), terminal=True, sessions=None, **top):
        path = self.base / "i.yaml"
        path.write_text(yaml.safe_dump({"name": "i", "steps": steps, **top}))
        calls = []
        sessions = list(sessions or [])

        def fake(cmd, cwd):
            calls.append(cmd)
            action = sessions.pop(0) if sessions else "write"
            run_dir = Path(re.search(r"^RUN_DIR: (.*)$", cmd[1], re.M).group(1))
            if action == "write":
                (run_dir / "requirements.md").write_text("# requirements\n")
            code = 1 if action == "crash" else 0
            return {"subtype": "success" if code == 0 else "error_exit", "is_error": code != 0, "total_cost_usd": 0.0, "result": "x"}

        self.calls_made = calls
        with mock.patch.object(runner, "call_interactive", side_effect=fake), mock.patch.object(runner, "is_terminal", return_value=terminal), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = runner.main(["run", str(path), "a notes app", "--target", str(self.target), *argv_extra])
        self.run_dir = next((self.target / ".sequence" / "runs").iterdir())
        self.state = json.loads((self.run_dir / "run.json").read_text())
        return code

    def test_the_person_is_asked_and_the_gates_still_decide(self):
        self.assertEqual(self.go([ASK, {"id": "after", "run": "cat \"$SEQ_RUN_DIR/requirements.md\""}]), 0)
        self.assertEqual(len(self.calls_made), 1)
        self.assertIn("a notes app", self.calls_made[0][1])
        self.assertEqual(self.state["steps"]["ask"]["status"], "done")
        self.assertEqual(self.state["total_cost"], 0.0)

    def test_without_a_terminal_the_run_waits_for_a_person_and_resume_continues(self):
        self.assertEqual(self.go([ASK], terminal=False), 3)
        self.assertEqual(self.state["status"], "awaiting_approval")
        self.assertIn("needs you at a terminal", self.state["reason"])
        self.assertEqual(self.calls_made, [])
        with mock.patch.object(runner, "is_terminal", return_value=True), \
                mock.patch.object(runner, "call_interactive", return_value={"subtype": "success", "is_error": False, "total_cost_usd": 0.0, "result": "x"}) as call, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            (self.run_dir / "requirements.md").write_text("# done by hand\n")
            self.assertEqual(runner.main(["resume", str(self.run_dir)]), 0)
        self.assertEqual(call.call_count, 1)

    def test_a_session_that_leaves_the_file_unwritten_is_asked_again_with_the_failure(self):
        self.assertEqual(self.go([ASK], sessions=["nothing", "write"]), 0)
        self.assertEqual(len(self.calls_made), 2)
        self.assertIn("requirements.md", self.calls_made[1][1])
        self.assertEqual(self.state["steps"]["ask"]["attempts"], 2)

    def test_an_exhausted_budget_does_not_stop_a_conversation(self):
        self.assertEqual(self.go([ASK], argv_extra=["--budget", "0.01"]), 0)

    def test_the_plan_says_you_are_needed_and_history_does_not_learn_from_it(self):
        seq = seq_of(ASK)
        data = plan.estimate(seq, seq["steps"], [], kind_of=runner.kind_of, model_of=lambda s: "sonnet", params={}, budget=6, worst={})
        self.assertEqual(data["steps"][0]["kind"], "interactive")
        self.assertEqual(data["steps"][0]["seconds"], 600)
        self.assertTrue(any("needs you at a terminal" in n for n in data["notes"]))
        self.assertIn("interactive", plan.render(data))
        self.assertEqual(self.go([ASK]), 0)
        line = (Path(os.environ.get("SEQUENCES_HOME") or "/nonexistent") / "history.jsonl")
        self.assertFalse(line.exists())


if __name__ == "__main__":
    unittest.main()
