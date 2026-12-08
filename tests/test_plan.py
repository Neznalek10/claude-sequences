import contextlib
import io
import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

os.environ["SEQUENCES_HOME"] = ""
os.environ["SEQUENCE_RESOURCES"] = "off"

import yaml  # noqa: E402

from sequence import plan, runner  # noqa: E402
from test_commands import CommandCase  # noqa: E402
from test_runner import RunnerCase  # noqa: E402

BUILD = {"name": "demo", "steps": [
    {"id": "spec", "skill": "seq-spec", "model": "opus"},
    {"id": "build", "skill": "seq-build", "model": "sonnet"},
    {"id": "check", "run": "true"},
    {"id": "ok", "wait": "approval"},
]}


def estimate(seq=None, steps=None, history=(), params=None, budget=6.0, worst=None, pause_at=None, overrides=None):
    seq = seq or BUILD
    return plan.estimate(
        seq, steps or seq["steps"], list(history), kind_of=runner.kind_of,
        model_of=lambda s: runner.model_name(seq, s, overrides), params=params or {}, budget=budget,
        worst=worst or {}, pause_at=pause_at)


def run_line(run, steps, name="demo", status="done"):
    return {"v": 1, "sequence": name, "run": run, "at": "2026-11-24T10:00:00+00:00", "status": status, "steps": steps}


def done(cost, tin, tout, secs, attempts=1, kind="claude", model="opus"):
    return {"kind": kind, "model": model, "attempts": attempts, "cost": cost, "tokens_in": tin, "tokens_out": tout, "seconds": secs}


class TestFormats(unittest.TestCase):
    def test_duration(self):
        for seconds, text in ((0, "0 s"), (45, "45 s"), (89, "89 s"), (90, "2 min"), (600, "10 min"), (5300, "88 min"),
                              (5400, "1 h 30 min"), (7500, "2 h 05 min")):
            self.assertEqual(plan.fmt_duration(seconds), text, seconds)

    def test_tokens(self):
        for n, text in ((0, "0"), (999, "999"), (1000, "1k"), (230_400, "230k"), (999_999, "1.0M"), (1_500_000, "1.5M")):
            self.assertEqual(plan.fmt_tokens(n), text, n)


class TestDefaults(unittest.TestCase):
    def test_a_step_with_no_history_uses_the_default_for_its_model(self):
        rows = {r["id"]: r for r in estimate()["steps"]}
        self.assertEqual((rows["spec"]["cost"], rows["spec"]["seconds"]), (0.30, 50))
        self.assertEqual((rows["build"]["cost"], rows["build"]["tokens_out"]), (0.10, 3_000))
        self.assertEqual((rows["check"]["cost"], rows["check"]["seconds"], rows["check"]["tokens_in"]), (0.0, 10, 0))
        self.assertEqual(rows["spec"]["basis"], "rough default")
        self.assertEqual(rows["ok"]["note"], "waits for you")

    def test_a_full_model_id_and_an_unknown_model_map_to_a_default(self):
        seq = {"name": "m", "steps": [{"id": "a", "skill": "x", "model": "claude-opus-4-1"}, {"id": "b", "skill": "x", "model": "mystery"},
                                      {"id": "c", "skill": "x", "model": "Haiku-5"}]}
        rows = estimate(seq)["steps"]
        self.assertEqual([r["cost"] for r in rows], [0.30, 0.10, 0.01])

    def test_totals_and_ranges(self):
        data = estimate()
        self.assertAlmostEqual(data["total"]["cost"], 0.40)
        self.assertAlmostEqual(data["low"]["cost"], 0.20)
        self.assertAlmostEqual(data["high"]["cost"], 1.20)
        self.assertEqual(data["total"]["seconds"], 90)
        self.assertEqual(data["basis"], "built-in defaults")

    def test_the_model_override_changes_the_default_used(self):
        rows = estimate(overrides={"opus": "sonnet"})["steps"]
        self.assertEqual(rows[0]["model"], "sonnet")
        self.assertEqual(rows[0]["cost"], 0.10)

    def test_the_authors_estimate_replaces_the_default_metric_by_metric(self):
        seq = {"name": "e", "steps": [{"id": "a", "skill": "x", "model": "opus",
                                       "estimate": {"minutes": 4, "cost_usd": 1.5}}]}
        data = estimate(seq)
        row = data["steps"][0]
        self.assertEqual((row["seconds"], row["cost"], row["tokens_in"]), (240, 1.5, 250_000))
        self.assertEqual(row["basis"], "from the sequence file")
        self.assertEqual(data["low"]["cost"], 0.75)
        self.assertEqual(data["high"]["cost"], 3.0)
        self.assertEqual(data["basis"], "the sequence file's estimates")

    def test_a_command_step_estimate_can_say_it_is_slow(self):
        seq = {"name": "e", "steps": [{"id": "a", "run": "true", "estimate": {"minutes": 12}}]}
        self.assertEqual(estimate(seq)["steps"][0]["seconds"], 720)


class TestHistory(unittest.TestCase):
    def test_one_or_two_runs_scale_the_range(self):
        history = [run_line("r1", {"spec": done(0.40, 300_000, 6000, 60)})]
        data = estimate(history=history)
        row = data["steps"][0]
        self.assertEqual((row["cost"], row["seconds"], row["basis"]), (0.40, 60, "1 earlier run"))
        self.assertAlmostEqual(data["low"]["cost"], 0.40 * 0.5 + 0.10 * 0.5)
        self.assertAlmostEqual(data["high"]["cost"], 0.40 * 2.0 + 0.10 * 3.0)

    def test_three_or_more_runs_use_the_median_and_the_real_extremes(self):
        history = [run_line(f"r{i}", {"spec": done(c, 100, 10, s)}) for i, (c, s) in enumerate([(0.2, 30), (0.5, 90), (0.3, 60)])]
        data = estimate(history=history)
        row = data["steps"][0]
        self.assertEqual((row["cost"], row["seconds"], row["basis"]), (0.3, 60, "3 earlier runs"))
        spec_low = 0.2 + 0.10 * 0.5 + 0.0
        self.assertAlmostEqual(data["low"]["cost"], spec_low)
        self.assertAlmostEqual(data["high"]["cost"], 0.5 + 0.10 * 3.0)

    def test_history_beats_the_authors_estimate(self):
        seq = {"name": "demo", "steps": [{"id": "a", "skill": "x", "estimate": {"cost_usd": 9}}]}
        data = estimate(seq, history=[run_line("r", {"a": done(0.2, 1, 1, 5)})])
        self.assertEqual(data["steps"][0]["cost"], 0.2)

    def test_history_basis_is_named_and_mixed_with_defaults(self):
        data = estimate(history=[run_line("r", {"spec": done(0.4, 1, 1, 5)})])
        self.assertEqual(data["basis"], "earlier runs of this sequence and built-in defaults")
        self.assertTrue(any("rough defaults" in n for n in data["notes"]))

    def test_no_default_note_when_everything_comes_from_history(self):
        steps = {s: done(0.1, 1, 1, 1) for s in ("spec", "build", "check")}
        data = estimate(history=[run_line("r", steps)])
        self.assertEqual(data["basis"], "earlier runs of this sequence")
        self.assertFalse(any("rough defaults" in n for n in data["notes"]))


class TestNotes(unittest.TestCase):
    def test_over_budget_is_a_note_not_a_stop(self):
        data = estimate(budget=0.2)
        self.assertTrue(any("above the run budget of $0.20" in n for n in data["notes"]))
        self.assertEqual(data["worst_case_usd"], 0.0)

    def test_worst_case_is_the_sum_of_the_caps_held_to_the_budget(self):
        self.assertEqual(estimate(worst={"spec": 2.0, "build": 3.0}, budget=10)["worst_case_usd"], 5.0)
        self.assertEqual(estimate(worst={"spec": 2.0, "build": 3.0}, budget=4)["worst_case_usd"], 4.0)

    def test_the_approval_step_is_mentioned(self):
        self.assertTrue(any(n.startswith("ok: the run stops for your approval") for n in estimate()["notes"]))

    def test_the_session_note_follows_pause_at(self):
        self.assertTrue(any("5-hour session is 90 percent" in n for n in estimate(pause_at=90)["notes"]))
        self.assertFalse(any("5-hour" in n for n in estimate(pause_at=100)["notes"]))
        self.assertFalse(any("5-hour" in n for n in estimate(pause_at=None)["notes"]))
        command_only = {"name": "c", "steps": [{"id": "a", "run": "true"}]}
        self.assertFalse(any("5-hour" in n for n in estimate(command_only, pause_at=90)["notes"]))


class TestConditionsInThePlan(unittest.TestCase):
    SEQ = {"name": "c", "params": {"mode": "x"}, "steps": [
        {"id": "a", "skill": "x", "model": "sonnet"},
        {"id": "b", "skill": "x", "model": "sonnet", "when": {"param": "mode", "equals": "full"}},
        {"id": "c", "run": "true", "when": {"bash": "test -f x"}, "optional": True}]}

    def test_a_step_whose_param_condition_is_false_is_left_out_of_the_totals(self):
        data = estimate(self.SEQ, params={"mode": "quick"})
        rows = {r["id"]: r for r in data["steps"]}
        self.assertIn("skipped: mode equals full is false", rows["b"]["skipped"])
        self.assertAlmostEqual(data["total"]["cost"], 0.10)

    def test_a_true_condition_counts_and_is_noted_on_the_row(self):
        data = estimate(self.SEQ, params={"mode": "full"})
        self.assertAlmostEqual(data["total"]["cost"], 0.20)
        self.assertEqual({r["id"]: r for r in data["steps"]}["b"]["note"], "only if mode equals full")

    def test_a_bash_condition_is_counted_as_if_it_runs_and_says_so(self):
        data = estimate(self.SEQ, params={"mode": "quick"})
        row = {r["id"]: r for r in data["steps"]}["c"]
        self.assertEqual(row["note"], "only if `test -f x` succeeds; optional")
        self.assertTrue(any("bash condition is counted as if it runs" in n for n in data["notes"]))
        self.assertEqual(row["seconds"], 10)


class TestRender(unittest.TestCase):
    def test_the_overview_reads_in_one_screen(self):
        text = plan.render(estimate(pause_at=90, worst={"spec": 2.0}))
        for part in ("Plan for demo: 4 steps (spec, build, check, ok)", "Numbers from built-in defaults.",
                     "| spec | claude | opus | 50 s | 250k | 5k | $0.30 | rough default |",
                     "| check | command | - | 10 s | 0 | 0 | $0.00 | rough default |",
                     "| ok | approval | | you |", "Expected: 2 min", "Likely range:", "Worst case within the step caps: $2.00 (run budget $6.00).",
                     "Notes:", "This is an estimate. It does not stop or change the run."):
            self.assertIn(part, text)

    def test_titles_skipped_rows_and_the_heading_are_shown(self):
        seq = {"name": "t", "params": {"m": "x"}, "steps": [
            {"id": "a", "skill": "x", "title": "Write the draft"},
            {"id": "b", "run": "true", "when": {"param": "m", "equals": "y"}}]}
        text = plan.render(estimate(seq, params={"m": "x"}), heading="Remaining plan")
        self.assertIn("Remaining plan for t: 2 steps (a, b)", text)
        self.assertIn("| a (Write the draft) | claude |", text)
        self.assertIn("| b | command | | | | | | skipped: m equals y is false |", text)

    def test_a_plan_without_claude_steps_says_no_tokens(self):
        seq = {"name": "s", "steps": [{"id": "a", "run": "true"}]}
        self.assertIn("Expected: 10 s, no tokens, $0.00.", plan.render(estimate(seq)))

    def test_a_title_cannot_break_the_table_and_other_formats_hold(self):
        seq = {"name": "t", "steps": [{"id": "a", "run": "true", "title": "a | b\nc"}]}
        self.assertIn("| a (a / b c) | command |", plan.render(estimate(seq)))
        self.assertEqual(plan.fmt_tokens(999_499), "999k")
        self.assertEqual(plan.fmt_tokens(999_500), "1.0M")
        self.assertEqual(plan.fmt_duration(150), "3 min")
        self.assertEqual(plan.fmt_duration(105), "2 min")

    def test_the_remaining_plan_says_budget_left_and_an_approval_only_plan_says_so(self):
        text = plan.render(estimate(), heading="Remaining plan")
        self.assertIn("(budget left $6.00)", text)
        self.assertNotIn("run budget $", text)
        only = {"name": "w", "steps": [{"id": "ok", "wait": "approval"}]}
        self.assertIn("Nothing to estimate: no step here uses time or tokens.", plan.render(estimate(only)))

    def test_a_single_step_says_step_not_steps(self):
        seq = {"name": "s", "steps": [{"id": "a", "run": "true"}]}
        self.assertIn("1 step (a)", plan.render(estimate(seq)))

    def test_no_notes_section_when_there_is_nothing_to_note(self):
        steps = {s: done(0.1, 1, 1, 1) for s in ("spec", "build", "check")}
        seq = {"name": "demo", "steps": BUILD["steps"][:3]}
        self.assertNotIn("Notes:", plan.render(estimate(seq, history=[run_line("r", steps)])))

    def test_a_plan_is_plain_json_for_the_json_event(self):
        json.dumps(estimate(pause_at=90, worst={"spec": 1.0}))


class TestHistoryFile(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.gettempdir()) / "sequences-tests" / uuid.uuid4().hex
        self.home = self.base / "home"
        self.home.mkdir(parents=True)
        patcher = mock.patch.dict(os.environ, {"SEQUENCES_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.run_dir = self.base / "20261124T100000-demo"
        self.run_dir.mkdir()

    def state(self, **kw):
        steps = {"spec": {"status": "done", "attempts": 2, "cost": 0.5, "tokens_in": 100, "tokens_out": 9, "seconds": 61.234},
                 "build": {"status": "failed", "attempts": 3, "cost": 0.2},
                 "check": {"status": "pending", "attempts": 0, "cost": 0},
                 "ok": {"status": "done", "attempts": 0, "cost": 0}}
        return {"status": "blocked", "steps": steps, "brief": "SECRET BRIEF", **kw}

    def record(self, state=None, run_dir=None):
        plan.record_run(BUILD, state or self.state(), run_dir or self.run_dir, runner.kind_of,
                        lambda s: runner.model_name(BUILD, s, None))

    def test_a_line_holds_numbers_only_for_steps_that_finished(self):
        self.record()
        line = json.loads((self.home / "history.jsonl").read_text())
        self.assertEqual(line["sequence"], "demo")
        self.assertTrue(line["run"].startswith(self.run_dir.name + "-"))
        self.assertEqual(set(line["steps"]), {"spec"})
        self.assertEqual(line["steps"]["spec"], {"kind": "claude", "model": "opus", "attempts": 2, "cost": 0.5,
                                                "tokens_in": 100, "tokens_out": 9, "seconds": 61.2})
        self.assertNotIn("SECRET", (self.home / "history.jsonl").read_text())

    def test_only_finished_states_are_recorded(self):
        for status in ("interrupted", "waiting", "running"):
            self.record(self.state(status=status))
        self.assertFalse((self.home / "history.jsonl").exists())
        for status in ("done", "blocked", "awaiting_approval"):
            self.record(self.state(status=status))
        self.assertEqual(len((self.home / "history.jsonl").read_text().splitlines()), 3)

    def test_without_a_home_nothing_is_written_and_nothing_is_read(self):
        with mock.patch.dict(os.environ, {"SEQUENCES_HOME": ""}):
            self.record()
            self.assertEqual(plan.load_history("demo"), [])
            self.assertIsNone(plan.history_path())

    def test_a_resumed_run_replaces_its_earlier_line_and_other_sequences_are_ignored(self):
        with (self.home / "history.jsonl").open("a") as f:
            f.write(json.dumps(run_line("r1", {"spec": done(0.1, 1, 1, 1)})) + "\n")
            f.write("not json\n[1]\n" + json.dumps({"sequence": "demo", "run": 5, "steps": {}}) + "\n")
            f.write(json.dumps(run_line("r2", {"spec": done(0.2, 1, 1, 1)}, name="other")) + "\n")
            f.write(json.dumps(run_line("r1", {"spec": done(0.9, 1, 1, 1)})) + "\n")
        got = plan.load_history("demo")
        self.assertEqual([(g["run"], g["steps"]["spec"]["cost"]) for g in got], [("r1", 0.9)])

    def test_only_the_latest_runs_count(self):
        with (self.home / "history.jsonl").open("a") as f:
            for i in range(30):
                f.write(json.dumps(run_line(f"r{i:02d}", {"spec": done(i, 1, 1, 1)})) + "\n")
        got = plan.load_history("demo")
        self.assertEqual((len(got), got[0]["run"], got[-1]["run"]), (plan.KEEP_RUNS, "r10", "r29"))

    def test_an_unreadable_history_file_is_ignored(self):
        (self.home / "history.jsonl").write_bytes(b"\xff\xfe\x00bad")
        self.assertEqual(plan.load_history("demo"), [])
        (self.home / "history.jsonl").unlink()
        (self.home / "history.jsonl").mkdir()
        self.assertEqual(plan.load_history("demo"), [])

    def test_a_line_that_lost_its_newline_does_not_swallow_the_next(self):
        (self.home / "history.jsonl").write_text(json.dumps(run_line("old", {"spec": done(0.1, 1, 1, 1)})))
        self.record()
        self.assertEqual(len((self.home / "history.jsonl").read_text().splitlines()), 2)
        self.assertEqual(len(plan.load_history("demo")), 2)

    def test_a_history_ending_in_a_non_ascii_byte_without_a_newline_still_gets_the_new_line(self):
        (self.home / "history.jsonl").write_bytes(b"garbage \xc3\xa9")
        self.record()
        raw = (self.home / "history.jsonl").read_bytes()
        self.assertEqual(raw.count(b"\n"), 2)
        self.assertEqual(len(plan.load_history("demo")), 1)

    def test_one_damaged_byte_in_the_history_costs_only_its_own_line(self):
        good = json.dumps(run_line("good", {"spec": done(0.4, 1, 1, 5)}))
        (self.home / "history.jsonl").write_bytes(good.encode() + b"\n\xff broken \xc3\n" + good.replace("good", "good2").encode() + b"\n")
        self.assertEqual([h["run"] for h in plan.load_history("demo")], ["good", "good2"])

    def test_two_runs_started_in_the_same_second_in_different_folders_are_two_runs(self):
        other = self.base / "elsewhere" / "20261124T100000-demo"
        other.mkdir(parents=True)
        self.record()
        self.record(run_dir=other)
        self.assertEqual(len(plan.load_history("demo")), 2)

    def test_only_claude_steps_record_a_model(self):
        state = self.state()
        state["steps"]["check"] = {"status": "done", "attempts": 1, "cost": 0}
        self.record(state)
        steps = json.loads((self.home / "history.jsonl").read_text())["steps"]
        self.assertEqual((steps["spec"]["model"], steps["check"]["model"]), ("opus", ""))

    def test_the_history_holds_no_path(self):
        self.record()
        self.assertNotIn(str(self.base), (self.home / "history.jsonl").read_text())

    def test_huge_or_nested_values_in_history_never_crash_a_plan(self):
        with (self.home / "history.jsonl").open("a") as f:
            f.write('{"sequence": "demo", "run": "r1", "steps": {"spec": {"cost": 1e999, "seconds": 1e308, "tokens_in": ' + "9" * 400 + "}}}\n")
            f.write("[" * 100000 + "]" * 100000 + "\n")
        data = estimate(history=plan.load_history("demo"))
        self.assertEqual(data["steps"][0]["cost"], 0)
        plan.render(data)

    def test_odd_numbers_in_a_line_count_as_zero(self):
        history = [run_line("r", {"spec": {"cost": "x", "seconds": -5, "tokens_in": True, "tokens_out": None}})]
        row = estimate(history=history)["steps"][0]
        self.assertEqual((row["cost"], row["seconds"], row["tokens_in"], row["tokens_out"]), (0, 0, 0, 0))


class TestPlanInRuns(CommandCase):
    def go(self, steps, *extra, **top):
        err = io.StringIO()
        path = self.base / "p.yaml"
        path.write_text(yaml.safe_dump({"name": "p", "steps": steps, **top}))
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            with mock.patch.object(runner.sys, "stdin", io.StringIO("")):
                code = runner.main(["run", str(path), "brief", "--target", str(self.target), *extra])
        self.err = err.getvalue()
        self.run_dir = next((self.target / ".sequence" / "runs").iterdir())
        return code

    def test_a_run_prints_the_plan_to_stderr_and_saves_it(self):
        self.assertEqual(self.go([{"id": "a", "run": "true"}, {"id": "b", "run": "true", "title": "Second"}]), 0)
        self.assertIn("Plan for p: 2 steps (a, b)", self.err)
        self.assertEqual((self.run_dir / "plan.md").read_text().strip(), self.err.strip())

    def test_json_mode_emits_a_plan_event_instead_of_text(self):
        out = io.StringIO()
        path = self.base / "p.yaml"
        path.write_text(yaml.safe_dump({"name": "p", "steps": [{"id": "a", "run": "true"}]}))
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            runner.main(["run", str(path), "brief", "--target", str(self.target), "--json"])
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        found = next(e for e in events if e["event"] == "plan")
        self.assertEqual(found["sequence"], "p")
        self.assertEqual(found["steps"][0]["id"], "a")
        self.assertIn("total", found)
        self.assertNotIn("Plan for", err.getvalue())

    def test_a_problem_in_the_plan_never_stops_the_run(self):
        with mock.patch.object(plan, "estimate", side_effect=RuntimeError("boom")):
            self.assertEqual(self.go([{"id": "a", "run": "echo ok"}]), 0)
        self.assertIn("plan unavailable: boom", self.err)
        self.assertEqual(self.state_status(), "done")
        self.assertFalse((self.run_dir / "plan.md").exists())

    def state_status(self):
        return json.loads((self.run_dir / "run.json").read_text())["status"]

    def test_an_estimate_above_the_budget_only_informs(self):
        steps = [{"id": "a", "run": "echo ok", "estimate": {"cost_usd": 5}}]
        self.assertEqual(self.go(steps, budget_usd=0.01), 0)
        self.assertIn("above the run budget of $0.01", self.err)
        self.assertEqual(self.state_status(), "done")

    def test_resume_prints_only_what_is_left(self):
        steps = [{"id": "a", "run": "true"}, {"id": "ok", "wait": "approval"}, {"id": "z", "run": "true"}]
        self.assertEqual(self.go(steps), 3)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.main(["resume", str(self.run_dir), "--approve"]), 0)
        self.assertIn("Remaining plan for p: 2 steps (ok, z)", err.getvalue())

    def test_the_plan_subcommand_survives_a_hostile_history_and_estimate(self):
        home = self.base / "home"
        home.mkdir()
        (home / "history.jsonl").write_text('{"sequence": "p", "run": "r", "steps": {"a": {"cost": 1e999, "seconds": 1e308}}}\n'
                                           + "[" * 200000 + "\n")
        path = self.base / "p.yaml"
        path.write_text(yaml.safe_dump({"name": "p", "steps": [{"id": "a", "run": "true", "estimate": {"minutes": 1e308}}]}))
        err, out = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"SEQUENCES_HOME": str(home)}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = runner.main(["plan", str(path)])
        self.assertEqual(code, 2, err.getvalue())
        self.assertIn("`estimate`", err.getvalue())
        (home / "history.jsonl").write_text('{"sequence": "p", "run": "r", "steps": {"a": {"cost": 1e999, "seconds": 1e308}}}\n')
        path.write_text(yaml.safe_dump({"name": "p", "steps": [{"id": "a", "run": "true"}]}))
        with mock.patch.dict(os.environ, {"SEQUENCES_HOME": str(home)}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(runner.main(["plan", str(path)]), 0)

    def test_a_failure_while_making_the_plan_is_an_error_line_for_the_plan_command(self):
        path = self.base / "p.yaml"
        path.write_text(yaml.safe_dump({"name": "p", "steps": [{"id": "a", "run": "true"}]}))
        err = io.StringIO()
        with mock.patch.object(plan, "estimate", side_effect=RuntimeError("boom")), contextlib.redirect_stderr(err):
            self.assertEqual(runner.main(["plan", str(path)]), 2)
        self.assertIn("error: cannot make the plan: boom", err.getvalue())

    def test_the_plan_subcommand_prints_without_creating_a_run(self):
        path = self.base / "p.yaml"
        path.write_text(yaml.safe_dump({"name": "p", "params": {"m": "x"}, "budget_usd": 3,
                                        "steps": [{"id": "a", "run": "true"}, {"id": "b", "run": "true", "when": {"param": "m", "equals": "y"}}]}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(runner.main(["plan", str(path)]), 0)
        self.assertIn("Plan for p: 2 steps", out.getvalue())
        self.assertIn("skipped: m equals y is false", out.getvalue())
        self.assertFalse(self.target.exists())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(runner.main(["plan", str(path), "some brief", "--param", "m=y"]), 0)
        self.assertNotIn("skipped", out.getvalue())
        self.assertIn("run budget $3.00", out.getvalue())

    def test_the_plan_subcommand_reports_bad_input_with_exit_2(self):
        path = self.base / "p.yaml"
        path.write_text(yaml.safe_dump({"name": "p", "params": {"m": None}, "steps": [{"id": "a", "run": "true"}]}))
        for argv, text in ((["plan", str(path)], "parameter m is required"),
                           (["plan", str(path), "--param", "m=1", "--set", "a/skill=x"], "cannot be set"),
                           (["plan", "no-such-sequence"], "not found")):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(runner.main(argv), 2)
            self.assertIn(text, err.getvalue())

    def test_the_plan_subcommand_honours_the_config_budget_cap_and_models(self):
        home = self.base / "home"
        home.mkdir()
        (home / "config.json").write_text(json.dumps({"budget_cap_usd": 1.5, "model_overrides": {"opus": "haiku"}}))
        path = self.base / "p.yaml"
        path.write_text(yaml.safe_dump({"name": "p", "budget_usd": 9, "steps": [{"id": "a", "skill": "seq-spec", "model": "opus"}]}))
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"SEQUENCES_HOME": str(home)}), contextlib.redirect_stdout(out):
            self.assertEqual(runner.main(["plan", str(path)]), 0)
        self.assertIn("run budget $1.50", out.getvalue())
        self.assertIn("| a | claude | haiku |", out.getvalue())


class TestHistoryFeedsThePlan(RunnerCase):
    def run_once(self, home):
        path = self.base / "h.yaml"
        path.write_text(yaml.safe_dump({"name": "h", "steps": [{"id": "ask", "prompt": "x"}]}))
        (self.base / "scenario.json").write_text(json.dumps({"ask": [{"usage": {
            "input_tokens": 1, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 499, "output_tokens": 70}, "cost": 0.25}]}))
        err = io.StringIO()
        target = self.base / f"app{len(list(self.base.glob('app*')))}"
        with mock.patch.dict(os.environ, {"SEQUENCES_HOME": str(home)}), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(err):
            code = runner.main(["run", str(path), "brief", "--target", str(target)])
        return code, err.getvalue()

    def test_a_finished_run_teaches_the_next_plan(self):
        home = self.base / "home"
        home.mkdir()
        code, first = self.run_once(home)
        self.assertEqual(code, 0)
        self.assertIn("rough default", first)
        lines = (home / "history.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        step = json.loads(lines[0])["steps"]["ask"]
        self.assertEqual((step["cost"], step["tokens_in"], step["tokens_out"]), (0.25, 500, 70))
        code, second = self.run_once(home)
        self.assertIn("1 earlier run", second)
        self.assertIn("$0.25", second)
        self.assertNotIn("rough default", second)

    def test_a_run_without_a_home_still_gets_a_plan(self):
        code, err = self.run_once("")
        self.assertEqual(code, 0)
        self.assertIn("Plan for h", err)


if __name__ == "__main__":
    unittest.main()
