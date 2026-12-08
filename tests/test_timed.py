import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

os.environ["SEQUENCES_HOME"] = ""
os.environ["SEQUENCE_RESOURCES"] = "off"

import yaml  # noqa: E402

from sequence import __version__, limits, runner  # noqa: E402
from test_runner import FAKE  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
BUILD = [{"id": "build", "skill": "seq-build"}]


class FakeClock:
    """Replaces runner.now and runner.idle: waiting moves the clock instead of sleeping."""

    def __init__(self):
        self.t = datetime.now().astimezone().replace(microsecond=0)
        self.slept: list[float] = []
        self.on_idle = None

    def now(self):
        return self.t

    def idle(self, seconds):
        if self.on_idle:
            self.on_idle()
        self.slept.append(seconds)
        self.t += timedelta(seconds=seconds)

    def total(self):
        return sum(self.slept)

    def epoch(self, seconds_ahead):
        return int(self.t.timestamp()) + seconds_ahead


def window(used, resets_at, status="allowed"):
    return {"unifiedWindows": {"five_hour": {"utilization": used, "resetsAt": resets_at, "status": status}}}


class TimedCase(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.gettempdir()) / "sequences-tests" / uuid.uuid4().hex
        self.base.mkdir(parents=True)
        self.target = self.base / "app"
        wrapper = self.base / "claude"
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n')
        wrapper.chmod(0o755)
        patcher = mock.patch.dict(os.environ, {
            "SEQUENCE_CLAUDE_BIN": str(wrapper), "FAKE_LOG": str(self.base / "calls.jsonl"),
            "FAKE_SCENARIO": str(self.base / "scenario.json")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def scenario(self, data):
        (self.base / "scenario.json").write_text(json.dumps(data))

    def limited(self, seconds_ahead=7200, text="You've hit your limit"):
        tail = f"|{self.clock.epoch(seconds_ahead)}" if seconds_ahead is not None else ""
        return {"subtype": "success", "is_error": True, "result": text + tail, "marker": False, "cost": 0.0}

    def main(self, steps, *extra, brief="go"):
        path = self.base / "seq.yaml"
        path.write_text(yaml.safe_dump({"name": "seq", "steps": steps}))
        return self.call(["run", str(path), brief, "--target", str(self.target), *extra])

    def call(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with mock.patch.object(sys, "stdin", io.StringIO("")):
                code = runner.main(argv)
        self.out, self.err = out.getvalue(), err.getvalue()
        return code

    @property
    def run_dir(self):
        return next((self.target / ".sequence" / "runs").iterdir())

    @property
    def state(self):
        return json.loads((self.run_dir / "run.json").read_text())

    def calls(self):
        path = self.base / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class FakeClockCase(TimedCase):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        for name in ("now", "idle"):
            p = mock.patch.object(runner, name, getattr(self.clock, name))
            p.start()
            self.addCleanup(p.stop)


class TestUsageLimitWait(FakeClockCase):
    def test_limit_hit_waits_for_the_reset_plus_buffer_then_continues(self):
        self.scenario({"build": [self.limited(7200), {}]})
        self.assertEqual(self.main(BUILD), 0)
        self.assertEqual(self.clock.total(), 7200 + 180)
        self.assertEqual(len(self.calls()), 2)
        step = self.state["steps"]["build"]
        self.assertEqual((step["attempts"], step["limit_hits"], self.state["limit_waits"]), (2, 1, 1))
        self.assertEqual(self.state["status"], "done")

    def test_the_limited_call_does_not_count_and_leaves_no_failure(self):
        self.scenario({"build": [self.limited(60), {}]})
        self.main(BUILD)
        step = self.state["steps"]["build"]
        self.assertEqual(runner.count_of(BUILD[0], step), 1)
        errors = self.run_dir / "errors.md"
        self.assertFalse(errors.exists() and "build" in errors.read_text())
        self.assertIn("stopped by the usage limit", (self.run_dir / "changelog.md").read_text())
        self.assertTrue((self.run_dir / "steps" / "build-1" / "result.json").is_file())

    def test_the_retry_is_told_to_continue_where_the_call_stopped(self):
        self.scenario({"build": [self.limited(60), {}]})
        self.main(BUILD)
        first, second = (c["prompt"] for c in self.calls())
        self.assertNotIn("RESUMING", first)
        self.assertIn("RESUMING", second)
        self.assertIn("continue where it stopped", second)
        self.assertNotIn("PREVIOUS FAILURES", second)

    def test_buffer_is_set_with_limit_buffer(self):
        self.scenario({"build": [self.limited(600), {}]})
        self.main(BUILD, "--limit-buffer", "10")
        self.assertEqual(self.clock.total(), 600 + 600)

    def test_unknown_reset_time_tries_again_after_30_minutes(self):
        self.scenario({"build": [self.limited(None), {}]})
        self.assertEqual(self.main(BUILD), 0)
        self.assertEqual(self.clock.total(), 1800)

    def test_wait_is_sliced_so_signals_get_through(self):
        self.scenario({"build": [self.limited(200), {}]})
        self.main(BUILD)
        self.assertTrue(all(s <= runner.WAIT_SLICE_S for s in self.clock.slept))
        self.assertGreater(len(self.clock.slept), 1)

    def test_limits_are_bounded(self):
        self.scenario({"build": [self.limited(60)]})
        self.assertEqual(self.main(BUILD), 1)
        self.assertEqual(self.state["reason"], f"usage limit hit {runner.MAX_LIMIT_WAITS} times, giving up")
        self.assertEqual(len(self.calls()), runner.MAX_LIMIT_WAITS + 1)

    def test_the_wait_is_visible_while_it_lasts(self):
        seen = []

        def peek():
            if not seen:
                seen.append((self.state, (self.run_dir / "summary.md").read_text()))

        self.clock.on_idle = peek
        self.scenario({"build": [self.limited(3600), {}]})
        self.main(BUILD)
        state, summary = seen[0]
        self.assertEqual(state["status"], "waiting")
        self.assertIn("usage limit reached", state["wait_reason"])
        self.assertIn("Held until", summary)
        self.assertNotIn("wait_until", self.state)
        self.assertIn("waiting until", self.err)

    def test_a_command_step_that_mentions_a_limit_is_an_ordinary_failure(self):
        steps = [{"id": "c", "run": "echo 'you hit your session limit' >&2; exit 1"}]
        self.assertEqual(self.main(steps), 1)
        self.assertEqual(self.clock.slept, [])

    def test_a_plain_failure_is_not_taken_for_a_limit(self):
        self.scenario({"build": [{"subtype": "error_max_turns", "result": "ran out of turns", "marker": False}]})
        self.assertEqual(self.main(BUILD), 1)
        self.assertEqual(self.clock.slept, [])

    def test_limit_hit_in_an_earlier_run_resumes_cleanly(self):
        self.clock.on_idle = mock.Mock(side_effect=KeyboardInterrupt)
        self.scenario({"build": [self.limited(3600), {}]})
        self.assertEqual(self.main(BUILD), 130)
        self.assertEqual(self.state["status"], "interrupted")
        self.assertIn("wait_until", self.state)
        self.clock.on_idle = None
        self.assertEqual(self.call(["resume", str(self.run_dir)]), 0)
        self.assertEqual(self.clock.total(), 3600 + 180)
        self.assertEqual(self.state["status"], "done")


class TestLimitEdgeCases(FakeClockCase):
    FEATURES = {"features": [{"id": "F1", "description": "d", "steps": ["s"], "built": False, "passes": False}]}

    def tamper_steps(self, gate):
        spec = {"id": "spec", "run": f"echo '{json.dumps(self.FEATURES)}' > \"$SEQ_RUN_DIR/features.json\""}
        return [spec, {"id": "build", "skill": "seq-build", "gate": gate}]

    def test_tampering_during_a_limit_stopped_call_is_still_caught(self):
        limited = {**self.limited(60), "set": {"*": {"built": True, "passes": True}}}
        self.scenario({"build": [limited, {"set": {"*": {"built": True}}}]})
        self.assertEqual(self.main(self.tamper_steps([{"features_only": ["built"]}, {"all_built": True}])), 0)
        final = json.loads((self.run_dir / "features.json").read_text())
        self.assertFalse(final["features"][0]["passes"])
        self.assertIn("[features_only]", (self.run_dir / "errors.md").read_text())

    def test_honest_partial_progress_before_a_limit_is_kept(self):
        limited = {**self.limited(60), "set": {"*": {"built": True}}}
        self.scenario({"build": [limited, {}]})
        self.assertEqual(self.main(self.tamper_steps([{"features_only": ["built"]}, {"all_built": True}])), 0)
        self.assertEqual(self.state["steps"]["build"]["attempts"], 2)
        self.assertFalse((self.run_dir / "errors.md").exists())

    def test_target_changes_during_a_limit_stopped_review_are_still_caught(self):
        limited = {**self.limited(60), "target_files": {"sneaky.txt": "changed"}}
        self.scenario({"review": [limited, {}]})
        steps = [{"id": "review", "skill": "seq-test", "gate": [{"target_unchanged": True}]}]
        self.main(steps)
        self.assertIn("[target_unchanged]", (self.run_dir / "steps" / "review-2" / "gate.log").read_text())

    def test_no_wait_when_the_budget_is_already_gone(self):
        self.scenario({"build": [{**self.limited(3600), "cost": 0.25}, {}]})
        self.assertEqual(self.main(BUILD, "--budget", "0.28"), 1)
        self.assertEqual(self.state["reason"], "budget exhausted")
        self.assertEqual(self.clock.slept, [])

    def test_early_pauses_do_not_count_toward_the_limit_cap(self):
        def high(seconds):
            return {"rate_limit": window(0.95, self.clock.epoch(seconds), "allowed_warning")}

        self.scenario({"s1": [high(60)], "s2": [high(1000)], "s3": [high(2000)], "s4": [{}]})
        steps = [{"id": f"s{i}", "skill": "seq-build"} for i in range(1, 5)]
        with mock.patch.object(runner, "MAX_LIMIT_WAITS", 2):
            self.assertEqual(self.main(steps), 0)
        self.assertEqual(self.state.get("limit_waits", 0), 0)
        self.assertGreater(self.clock.total(), 2000)

    def test_carried_state_reaches_only_the_step_that_was_stopped(self):
        seq = {"name": "s", "steps": [
            {"id": "build", "skill": "seq-build"},
            {"id": "build-more", "skill": "seq-build"},
        ]}
        runner.validate(seq)
        old = json.dumps({"features": [{"id": "F1", "description": "d", "steps": ["s"], "built": True, "passes": False}]})
        live = json.dumps({"features": [{"id": "F1", "description": "d", "steps": ["s"], "built": False, "passes": False}]})
        seen = {}
        for index in (0, 1):
            step = seq["steps"][index]
            self.target = self.base / f"app{index}"
            run_dir, state = runner.new_run(seq, "go", self.target, None)
            (run_dir / "features.json").write_text(live)
            (run_dir / "steps" / "build-more-1").mkdir()
            (run_dir / "steps" / "build-more-1" / "features.json").write_text(old)
            state["limit_from"] = {"step": "build-more", "dir": "build-more-1"}
            state["after_limit"] = "build-more"
            state["steps"]["build-more"]["attempts"] = 1
            self.scenario({})
            runner.attempt(seq, state, run_dir, step, runner.find_claude())
            folder = run_dir / "steps" / f"{step['id']}-{state['steps'][step['id']]['attempts']}"
            seen[step["id"]] = ((folder / "features.json").read_text(), (folder / "prompt.md").read_text())
        self.assertEqual(seen["build-more"][0], old)
        self.assertIn("RESUMING", seen["build-more"][1])
        self.assertEqual(seen["build"][0], live)
        self.assertNotIn("RESUMING", seen["build"][1])

    def test_resume_gives_a_fresh_limit_cap(self):
        self.scenario({"build": [self.limited(60), self.limited(60), self.limited(60), {}]})
        with mock.patch.object(runner, "MAX_LIMIT_WAITS", 1):
            self.assertEqual(self.main(BUILD), 1)
            self.assertIn("giving up", self.state["reason"])
            self.assertEqual(self.call(["resume", str(self.run_dir)]), 0)
        self.assertEqual(self.state["status"], "done")

    def test_plain_text_limit_notice_without_a_result_event_is_a_limit(self):
        raw = f"Claude AI usage limit reached|{self.clock.epoch(300)}"
        self.scenario({"build": [{"raw": raw, "marker": False}, {}]})
        self.assertEqual(self.main(BUILD), 0)
        self.assertEqual(self.clock.total(), 300 + 180)

    def test_a_crash_whose_stream_merely_mentions_a_limit_is_not_a_limit(self):
        event = json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "notes about the session limit and the weekly limit"}]}})
        self.scenario({"build": [{"raw": event, "marker": False}]})
        self.assertEqual(self.main(BUILD), 1)
        self.assertEqual(self.clock.slept, [])
        self.assertEqual(self.state["steps"]["build"]["attempts"], 3)

    def test_the_wait_is_shown_in_local_time_whatever_zone_the_message_names(self):
        from zoneinfo import ZoneInfo

        start = self.clock.t
        ny = (start + timedelta(hours=1)).astimezone(ZoneInfo("America/New_York"))
        clock_time = f"{int(ny.strftime('%I'))}:{ny:%M}{ny:%p}".lower()
        self.scenario({"build": [self.limited(None, f"You've hit your limit, resets {clock_time} (America/New_York)"), {}]})
        self.main(BUILD)
        reset = (start + timedelta(hours=1)).replace(second=0, microsecond=0)
        self.assertIn(f"waiting until {reset + timedelta(minutes=3):%Y-%m-%d %H:%M:%S}", self.err)
        self.assertIn(f"window resets {reset:%H:%M}", self.err)


class TestSessionUsage(FakeClockCase):
    TWO = [{"id": "one", "skill": "seq-build"}, {"id": "two", "skill": "seq-build"}]

    def high(self, used=0.95, seconds=3600, status="allowed_warning"):
        return {"rate_limit": window(used, self.clock.epoch(seconds), status)}

    def test_a_nearly_full_session_stops_before_the_next_call(self):
        calls_at_wait = []
        self.clock.on_idle = lambda: calls_at_wait.append(len(self.calls()))
        self.scenario({"one": [self.high()], "two": [{}]})
        self.assertEqual(self.main(self.TWO), 0)
        self.assertEqual(self.clock.total(), 3600 + 180)
        self.assertEqual(set(calls_at_wait), {1})
        self.assertEqual([c["step"] for c in self.calls()], ["one", "two"])
        self.assertNotIn("limit_hits", self.state["steps"]["two"])
        self.assertNotIn("session", self.state)

    def test_below_the_threshold_it_keeps_going(self):
        self.scenario({"one": [self.high(0.5)], "two": [{}]})
        self.main(self.TWO)
        self.assertEqual(self.clock.slept, [])
        self.assertEqual(self.state["session"]["used"], 0.5)

    def test_pause_at_moves_the_threshold(self):
        self.scenario({"one": [self.high(0.5)], "two": [{}]})
        self.main(self.TWO, "--pause-at", "40")
        self.assertEqual(self.clock.total(), 3600 + 180)

    def test_pause_at_100_waits_only_for_a_real_limit(self):
        self.scenario({"one": [self.high(0.99)], "two": [{}]})
        self.main(self.TWO, "--pause-at", "100")
        self.assertEqual(self.clock.slept, [])

    def test_a_rejected_window_stops_even_below_the_threshold(self):
        self.scenario({"one": [self.high(0.2, status="rejected")], "two": [{}]})
        self.main(self.TWO)
        self.assertEqual(self.clock.total(), 3600 + 180)

    def test_resume_now_goes_on_without_the_session_wait(self):
        self.scenario({"one": [self.high()], "two": [{}]})
        self.clock.on_idle = mock.Mock(side_effect=KeyboardInterrupt)
        self.assertEqual(self.main(self.TWO), 130)
        self.assertEqual(self.state["steps"]["two"]["status"], "pending")
        self.clock.on_idle = None
        self.assertEqual(self.call(["resume", str(self.run_dir), "--now"]), 0)
        self.assertEqual(self.clock.slept, [])
        self.assertEqual([c["step"] for c in self.calls()], ["one", "two"])

    def test_resume_in_replaces_an_early_pause_wait(self):
        self.scenario({"one": [self.high(seconds=600)], "two": [{}]})
        self.clock.on_idle = mock.Mock(side_effect=KeyboardInterrupt)
        self.main(self.TWO)
        self.clock.on_idle = None
        self.assertEqual(self.call(["resume", str(self.run_dir), "--in", "2s"]), 0)
        self.assertEqual(self.clock.total(), 2)

    def test_resume_without_now_waits_the_stored_time_once(self):
        self.scenario({"one": [self.high()], "two": [{}]})
        self.clock.on_idle = mock.Mock(side_effect=KeyboardInterrupt)
        self.main(self.TWO)
        self.clock.on_idle = None
        self.assertEqual(self.call(["resume", str(self.run_dir)]), 0)
        self.assertEqual(self.clock.total(), 3600 + 180)

    def test_an_old_reset_time_is_ignored(self):
        self.scenario({"one": [self.high(0.99, seconds=-60)], "two": [{}]})
        self.main(self.TWO)
        self.assertEqual(self.clock.slept, [])

    def test_command_steps_never_wait_for_the_session(self):
        self.scenario({"one": [self.high()]})
        steps = [self.TWO[0], {"id": "free", "run": "echo free"}]
        self.assertEqual(self.main(steps), 0)
        self.assertEqual(self.clock.slept, [])

    def test_the_summary_shows_session_usage(self):
        self.scenario({"one": [self.high(0.42)], "two": [{}]})
        self.main(self.TWO)
        self.assertIn("Session usage: 42% of the 5-hour window", (self.run_dir / "summary.md").read_text())


class TestScheduledStart(FakeClockCase):
    HI = [{"id": "hi", "run": "echo hi"}]

    def test_in_waits_then_runs(self):
        self.assertEqual(self.main(self.HI, "--in", "90m"), 0)
        self.assertEqual(self.clock.total(), 5400)
        self.assertEqual((self.run_dir / "outputs" / "hi.txt").read_text(), "hi\n")

    def test_the_run_folder_and_wait_exist_while_waiting(self):
        seen = []
        self.clock.on_idle = lambda: seen or seen.append((self.state, (self.run_dir / "brief.md").read_text()))
        self.main(self.HI, "--in", "10m", brief="plan me")
        state, brief = seen[0]
        self.assertEqual((state["status"], state["wait_reason"]), ("waiting", "scheduled start"))
        self.assertEqual(brief, "plan me\n")
        self.assertEqual(state["steps"]["hi"]["status"], "pending")

    def test_at_picks_the_next_matching_clock_time(self):
        due = self.clock.t + timedelta(hours=2)
        self.main(self.HI, "--at", f"{due:%H:%M}")
        self.assertTrue(7200 - 60 < self.clock.total() <= 7200, self.clock.total())

    def test_at_with_a_full_date(self):
        due = self.clock.t + timedelta(days=2, hours=1)
        self.main(self.HI, "--at", f"{due:%Y-%m-%d %H:%M}")
        self.assertTrue(2 * 86400 + 3600 - 60 < self.clock.total() <= 2 * 86400 + 3600)

    def test_no_wait_without_the_flags(self):
        self.main(self.HI)
        self.assertEqual(self.clock.slept, [])

    def test_ctrl_c_during_the_wait_keeps_it_for_resume(self):
        self.clock.on_idle = mock.Mock(side_effect=KeyboardInterrupt)
        self.assertEqual(self.main(self.HI, "--in", "1h"), 130)
        self.assertEqual(self.state["status"], "interrupted")
        self.assertIn("resume --now", (self.run_dir / "summary.md").read_text())
        self.clock.on_idle = None
        self.assertEqual(self.call(["resume", str(self.run_dir)]), 0)
        self.assertEqual(self.clock.total(), 3600)

    def test_resume_now_skips_the_wait(self):
        self.clock.on_idle = mock.Mock(side_effect=KeyboardInterrupt)
        self.main(self.HI, "--in", "1h")
        self.clock.on_idle = None
        self.assertEqual(self.call(["resume", str(self.run_dir), "--now"]), 0)
        self.assertEqual(self.clock.slept, [])
        self.assertNotIn("wait_until", self.state)

    def test_resume_can_plan_a_new_start(self):
        self.clock.on_idle = mock.Mock(side_effect=KeyboardInterrupt)
        self.main(self.HI, "--in", "1h")
        self.clock.on_idle = None
        self.call(["resume", str(self.run_dir), "--in", "5m"])
        self.assertEqual(self.clock.total(), 300)

    def test_json_mode_reports_the_wait(self):
        self.main(self.HI, "--in", "10m", "--json")
        events = [json.loads(line) for line in self.out.splitlines()]
        self.assertEqual([e["event"] for e in events], ["started", "plan", "waiting", "finished"])
        self.assertEqual(events[2]["reason"], "scheduled start")
        self.assertEqual(events[3]["status"], "done")

    def test_status_json_shows_the_pending_wait(self):
        self.clock.on_idle = mock.Mock(side_effect=KeyboardInterrupt)
        self.main(self.HI, "--in", "1h")
        self.call(["status", str(self.run_dir), "--json"])
        info = json.loads(self.out)
        self.assertIn("wait_until", info)
        self.assertEqual(info["wait_reason"], "scheduled start")

    def test_status_json_has_no_exit_code_while_the_run_waits(self):
        seen = []
        self.clock.on_idle = lambda: seen or seen.append(runner.result_json(self.state, self.run_dir))
        self.main(self.HI, "--in", "10m")
        self.assertEqual(seen[0]["status"], "waiting")
        self.assertIsNone(seen[0]["exit"])

    def test_unreadable_stored_wait_is_a_clean_error(self):
        self.clock.on_idle = mock.Mock(side_effect=KeyboardInterrupt)
        self.main(self.HI, "--in", "1h")
        state = self.state
        state["wait_until"] = "garbage"
        (self.run_dir / "run.json").write_text(json.dumps(state))
        self.assertEqual(self.call(["resume", str(self.run_dir)]), 2)
        self.assertIn("unreadable wait_until", self.err)

    def test_now_and_in_repair_an_unreadable_stored_wait(self):
        for flag in (["--now"], ["--in", "2s"]):
            with self.subTest(flag=flag):
                self.clock.on_idle = mock.Mock(side_effect=KeyboardInterrupt)
                self.target = self.base / ("app" + "".join(flag))
                self.main(self.HI, "--in", "1h")
                self.clock.on_idle = None
                state = self.state
                state["wait_until"] = "garbage"
                (self.run_dir / "run.json").write_text(json.dumps(state))
                self.assertEqual(self.call(["resume", str(self.run_dir), *flag]), 0, self.err)

    def test_hand_edited_timing_fields_are_a_clean_error(self):
        self.clock.on_idle = mock.Mock(side_effect=KeyboardInterrupt)
        self.main(self.HI, "--in", "1h")
        good = self.state
        bad = [
            {"session": "junk"}, {"session": {"used": 0.95}}, {"session": {"used": 0.9, "resets_at": "junk"}},
            {"session": {"used": 0.9, "resets_at": "2026-11-23T10:00:00"}}, {"session": {"used": 7, "resets_at": "2026-11-23T10:00:00+00:00"}},
            {"limit_buffer_min": "x"}, {"limit_buffer_min": -1}, {"pause_at": 0}, {"pause_at": True}, {"limit_waits": "x"},
            {"session": {"used": "0.95", "resets_at": "2099-01-01T00:00:00+01:00"}},
            {"limit_from": "build-1"}, {"limit_from": {"step": 1, "dir": "x"}}, {"after_limit": True},
        ]
        for change in bad:
            with self.subTest(change=change):
                (self.run_dir / "run.json").write_text(json.dumps({**good, **change}))
                self.assertEqual(self.call(["resume", str(self.run_dir)]), 2)
                self.assertIn("unreadable timing field", self.err)
        broken = json.loads(json.dumps(good))
        broken["steps"]["hi"]["limit_hits"] = "x"
        (self.run_dir / "run.json").write_text(json.dumps(broken))
        self.assertEqual(self.call(["resume", str(self.run_dir)]), 2)

    def test_a_limit_wait_survives_a_resume_with_its_buffer(self):
        self.scenario({"build": [self.limited(600), {}]})
        self.clock.on_idle = mock.Mock(side_effect=KeyboardInterrupt)
        self.main(BUILD, "--limit-buffer", "7")
        self.clock.on_idle = None
        self.call(["resume", str(self.run_dir)])
        self.assertEqual(self.clock.total(), 600 + 7 * 60)


class TestBadTiming(FakeClockCase):
    def test_bad_values_exit_2_before_anything_is_created(self):
        bad = [
            ("--at", "25:99"), ("--at", "nope"), ("--at", "2020-01-01 00:00"),
            ("--at", (self.clock.t + timedelta(days=40)).strftime("%Y-%m-%d %H:%M")),
            ("--in", "0s"), ("--in", "45"), ("--in", "2d"), ("--in", "800h"), ("--in", ""),
            ("--limit-buffer", "-1"), ("--limit-buffer", "500"),
            ("--pause-at", "0"), ("--pause-at", "101"),
        ]
        for flag, value in bad:
            with self.subTest(flag=flag, value=value):
                self.assertEqual(self.main([{"id": "hi", "run": "echo hi"}], flag, value), 2)
                self.assertIn("error:", self.err)
                self.assertFalse((self.target / ".sequence").exists())

    def test_at_and_in_together_are_refused(self):
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(io.StringIO()):
            self.main([{"id": "hi", "run": "echo hi"}], "--at", "10:00", "--in", "5m")
        self.assertEqual(cm.exception.code, 2)

    def test_now_cannot_be_combined_with_a_new_wait(self):
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(io.StringIO()):
            self.call(["resume", "x", "--now", "--in", "5m"])
        self.assertEqual(cm.exception.code, 2)

    def test_version(self):
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as cm:
            runner.main(["--version"])
        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(out.getvalue().strip(), f"sequence {__version__}")


class TestParsers(unittest.TestCase):
    def test_durations(self):
        for text, want in [("45s", 45), ("90m", 5400), ("2h", 7200), ("1h30m", 5400), ("1.5h", 5400), (" 1h 30m ", 5400)]:
            self.assertEqual(runner.parse_duration(text), timedelta(seconds=want), text)
        for text in ("", "0m", "5", "5x", "m5", "1h-2m", "5 minutes"):
            with self.assertRaises(ValueError, msg=text):
                runner.parse_duration(text)

    def test_at_today_or_tomorrow(self):
        current = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
        today = runner.parse_at("13:30", current)
        tomorrow = runner.parse_at("11:30", current)
        self.assertEqual((today.date(), today.hour, today.minute), (current.date(), 13, 30))
        self.assertEqual((tomorrow.date(), tomorrow.hour), (current.date() + timedelta(days=1), 11))
        self.assertEqual(runner.parse_at("12:00", current).date(), current.date() + timedelta(days=1))


class TestLimits(unittest.TestCase):
    NOW = datetime(2026, 11, 23, 14, 0, tzinfo=timezone.utc)

    def test_limit_messages_are_recognised_only_on_failed_results(self):
        err = {"is_error": True, "subtype": "success"}
        for text in ("You've hit your limit · resets 3pm", "You've hit your session limit", "5-hour limit reached",
                     "Claude AI usage limit reached|1760000000", "you are out of extra usage"):
            self.assertTrue(limits.is_limit_result({**err, "result": text}), text)
        self.assertFalse(limits.is_limit_result({"is_error": False, "subtype": "success", "result": "the usage limit docs"}))
        self.assertFalse(limits.is_limit_result({**err, "result": "gh: API rate limit exceeded"}))
        self.assertFalse(limits.is_limit_result({"subtype": "error_max_turns", "result": None}))
        self.assertTrue(limits.is_limit_result({"is_error": False, "subtype": "bad_output", "result": "hit your limit"}))

    def test_reset_from_epoch(self):
        at = limits.reset_from_text("hit your limit|1795459200", self.NOW)
        self.assertEqual(at.timestamp(), 1795459200)

    def test_reset_from_a_clock_time_in_the_named_zone(self):
        at = limits.reset_from_text("You've hit your limit · resets 5pm (America/New_York)", self.NOW)
        self.assertEqual(at.isoformat(), "2026-11-23T17:00:00-05:00")

    def test_a_clock_time_already_past_means_tomorrow(self):
        at = limits.reset_from_text("resets 1pm (UTC)", self.NOW)
        self.assertEqual(at.isoformat(), "2026-11-24T13:00:00+00:00")

    def test_other_wordings(self):
        cases = {
            "resets 17:30 (UTC)": "2026-11-23T17:30:00+00:00",
            "resets 9:15am (UTC)": "2026-11-24T09:15:00+00:00",
            "resets Nov 28, 9am (UTC)": "2026-11-28T09:00:00+00:00",
            "resets Fri 9am (UTC)": "2026-11-27T09:00:00+00:00",
            "resets at 12am (UTC)": "2026-11-24T00:00:00+00:00",
        }
        for text, want in cases.items():
            self.assertEqual(limits.reset_from_text(text, self.NOW).isoformat(), want, text)

    def test_unusable_times_give_nothing(self):
        for text in ("resets 3", "resets 25:00", "resets 13pm", "resets 9:61am", "no time here", ""):
            self.assertIsNone(limits.reset_from_text(text, self.NOW), text)

    def test_unknown_zone_falls_back_to_now(self):
        at = limits.reset_from_text("resets 5pm (Mars/Olympus)", self.NOW)
        self.assertEqual((at.hour, at.utcoffset()), (17, timedelta(0)))

    def test_session_usage(self):
        got = limits.session_usage(window(0.93, 1795459200, "allowed_warning"))
        self.assertEqual((got["used"], got["status"]), (0.93, "allowed_warning"))
        self.assertEqual(datetime.fromisoformat(got["resets_at"]).timestamp(), 1795459200)

    def test_session_usage_copes_with_odd_events(self):
        for info in (None, {}, "x", {"unifiedWindows": {}}, window(1.5, 1), window(-0.1, 1), window("a", 1),
                     window(0.5, "soon"), window(0.5, 10**30), {"unifiedWindows": {"five_hour": None}}):
            self.assertIsNone(limits.session_usage(info), info)

    def test_limit_wait_prefers_the_message_then_the_rejected_window(self):
        epoch = int(self.NOW.timestamp()) + 600
        got = limits.limit_wait({"result": f"limit|{epoch}", "rate_limit_info": window(1, epoch + 9, "rejected")}, self.NOW)
        self.assertEqual(got.timestamp(), epoch)
        got = limits.limit_wait({"result": "limit", "rate_limit_info": window(1, epoch + 9, "rejected")}, self.NOW)
        self.assertEqual(got.timestamp(), epoch + 9)
        self.assertIsNone(limits.limit_wait({"result": "limit", "rate_limit_info": window(0.5, epoch)}, self.NOW))

    def test_limit_wait_ignores_past_and_far_away_times(self):
        now_s = int(self.NOW.timestamp())
        self.assertIsNone(limits.limit_wait({"result": f"limit|{now_s - 5}"}, self.NOW))
        self.assertIsNone(limits.limit_wait({"result": f"limit|{now_s + 9 * 86400}"}, self.NOW))
        self.assertIsNotNone(limits.limit_wait({"result": f"limit|{now_s + 7 * 86400}"}, self.NOW))


class TestStreamParsing(unittest.TestCase):
    def test_result_and_last_rate_limit_event(self):
        out = "\n".join([
            "not json", json.dumps({"type": "system"}),
            json.dumps({"type": "rate_limit_event", "rate_limit_info": {"n": 1}}),
            json.dumps({"type": "rate_limit_event", "rate_limit_info": {"n": 2}}),
            json.dumps([1, 2]), json.dumps({"type": "result", "subtype": "success", "result": "ok"}),
        ])
        got = runner.parse_stream(out)
        self.assertEqual((got["result"], got["rate_limit_info"]), ("ok", {"n": 2}))

    def test_no_event_no_key(self):
        got = runner.parse_stream(json.dumps({"type": "result", "result": "ok"}))
        self.assertNotIn("rate_limit_info", got)

    def test_no_result_is_none(self):
        self.assertIsNone(runner.parse_stream(json.dumps({"type": "system"})))
        self.assertIsNone(runner.parse_stream(""))


class TestRealClock(TimedCase):
    """Real sleeping and real signals, with waits of a few seconds."""

    def test_a_usage_limit_pause_with_the_real_clock(self):
        reset = int(time.time()) + 2
        self.scenario({"build": [{"subtype": "success", "is_error": True, "marker": False, "cost": 0.0,
                                  "result": f"You've hit your limit|{reset}"}, {}]})
        started = time.time()
        self.assertEqual(self.main(BUILD, "--limit-buffer", "0"), 0)
        self.assertGreaterEqual(time.time() - started, 0.5)
        self.assertLess(time.time() - started, 8)
        self.assertEqual(len(self.calls()), 2)

    def cli(self, *args, **kw):
        env = {**os.environ, "SEQUENCES_HOME": ""}
        return subprocess.Popen([sys.executable, "-m", "sequence", *args], cwd=REPO, env=env, text=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)

    def test_sigterm_during_a_wait_leaves_a_resumable_run(self):
        path = self.base / "seq.yaml"
        path.write_text(yaml.safe_dump({"name": "seq", "steps": [{"id": "hi", "run": "echo hi"}]}))
        proc = self.cli("run", str(path), "go", "--target", str(self.target), "--in", "300s", "--json")
        try:
            seen = []
            while "waiting" not in "".join(seen):
                line = proc.stdout.readline()
                self.assertTrue(line, "runner ended before it started waiting")
                seen.append(line)
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=20), 130)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate()
        state = self.state
        self.assertEqual(state["status"], "interrupted")
        self.assertIn("wait_until", state)
        resumed = self.cli("resume", str(self.run_dir), "--now")
        resumed.communicate(timeout=60)
        self.assertEqual(resumed.returncode, 0)
        self.assertEqual((self.run_dir / "outputs" / "hi.txt").read_text(), "hi\n")

    def test_a_short_scheduled_start(self):
        path = self.base / "seq.yaml"
        path.write_text(yaml.safe_dump({"name": "seq", "steps": [{"id": "hi", "run": "echo hi"}]}))
        started = time.time()
        proc = self.cli("run", str(path), "go", "--target", str(self.target), "--in", "2s")
        proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0)
        self.assertGreaterEqual(time.time() - started, 2.0)


class TestTutorial(unittest.TestCase):
    def test_every_sequence_in_the_tutorial_loads(self):
        import re

        text = (REPO / "docs" / "TUTORIAL.md").read_text()
        found = []
        for block in re.findall(r"```yaml\n(.*?)```", text, re.S):
            data = yaml.safe_load(block)
            if isinstance(data, dict) and "steps" in data:
                runner.validate(data)
                found.append(data["name"])
        self.assertEqual(found, ["hello", "pipeline", "gate-demo", "flaky", "note", "note-checked", "two-notes", "slow-job", "vary", "note-prompt"])

    def test_tutorial_and_changelog_carry_no_long_dashes_and_the_current_version(self):
        for name in ("docs/TUTORIAL.md", "CHANGELOG.md", "README.md"):
            text = (REPO / name).read_text()
            self.assertNotIn("\u2014", text, name)
            self.assertNotIn("\u2013", text, name)
        self.assertIn(f"## {__version__} ", (REPO / "CHANGELOG.md").read_text())


if __name__ == "__main__":
    unittest.main()
