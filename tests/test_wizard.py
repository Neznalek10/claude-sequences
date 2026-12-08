import contextlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

os.environ["SEQUENCES_HOME"] = ""
os.environ["SEQUENCE_RESOURCES"] = "off"

from sequence import config, content, runner, wizard  # noqa: E402
from test_commands import CommandCase  # noqa: E402

REPO = content.REPO
RULE = wizard.RULE


def tree(root: Path) -> dict:
    """Every file under root with its content, so a test can prove nothing changed."""
    return {str(p.relative_to(root)): p.read_text() for p in sorted(root.rglob("*")) if p.is_file()}


class WizardCase(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.gettempdir()) / "sequences-tests" / uuid.uuid4().hex
        self.home = self.base / "home"
        self.work = self.base / "work"
        self.project = self.base / "project"
        for p in (self.home / ".claude", self.work, self.project):
            p.mkdir(parents=True)
        for patcher in (
            mock.patch.dict(os.environ, {"HOME": str(self.home), "PATH": f"{self.home}/.local/bin:/usr/bin:/bin"}),
            mock.patch.object(wizard, "has_yaml", return_value=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.content_home = self.home / ".claude" / "sequences"

    def apply(self, raw=None, yes=True, dry_run=False, read=None, tty=False):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(wizard, "interactive", return_value=tty):
            code = wizard.apply_answers(
                {"install_deps": False, "project": str(self.project), **(raw or {})}, self.work,
                read or (lambda _: ""), yes=yes, dry_run=dry_run)
        self.out, self.err = out.getvalue(), err.getvalue()
        return code

    def cli(self, argv, read=None, tty=False):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(wizard, "interactive", return_value=tty):
            code = wizard.main(argv, read=read or (lambda _: ""), cwd=self.work)
        self.out, self.err = out.getvalue(), err.getvalue()
        return code


class TestProfile(unittest.TestCase):
    def test_numbers_follow_plan_and_usage(self):
        self.assertEqual(wizard.profile("pro", "light"), {
            "pause_at": 75, "limit_buffer_min": 3, "budget_cap_usd": 1.5, "model_overrides": {"opus": "sonnet"}})
        self.assertEqual(wizard.profile("max5", "regular")["budget_cap_usd"], 6.0)
        self.assertEqual(wizard.profile("max20", "heavy")["pause_at"], 85)
        self.assertEqual(wizard.profile("max20", "heavy")["budget_cap_usd"], 15.0)
        self.assertEqual(wizard.profile("max20", "regular")["model_overrides"], {})

    def test_an_api_key_never_pauses_early_whatever_the_usage(self):
        for usage in wizard.USAGES:
            self.assertEqual(wizard.profile("api", usage)["pause_at"], 100)

    def test_every_profile_is_a_valid_config(self):
        for plan in wizard.PLANS:
            for usage in wizard.USAGES:
                settings = wizard.profile(plan, usage)
                self.assertEqual(config.check(settings), settings)

    def test_describe_names_each_setting(self):
        text = wizard.describe(wizard.profile("pro", "regular"))
        for part in ("75 percent", "3 minutes", "$3.00", "opus runs as sonnet"):
            self.assertIn(part, text)
        self.assertIn("never pauses early", wizard.describe(wizard.profile("api", "light")))
        self.assertIn("models as the sequence names them", wizard.describe(wizard.profile("max5", "light")))


class TestNormalize(unittest.TestCase):
    def setUp(self):
        self.cwd = Path(tempfile.mkdtemp())

    def norm(self, raw=None, cwd=None):
        return wizard.normalize(raw or {}, cwd or self.cwd)

    def test_defaults(self):
        a = self.norm()
        self.assertEqual((a["plan"], a["usage"]), ("unsure", "regular"))
        self.assertEqual(a["project"], self.cwd.resolve())
        self.assertEqual(a["home"], Path.home() / ".claude" / "sequences")
        self.assertEqual((a["samples"], a["launcher"], a["claude_md"]), (["build-app"], "user", "project"))
        self.assertEqual((a["command"], a["install_deps"], a["copy_skills"]), (True, True, False))

    def test_run_from_the_repository_has_no_project_and_no_claude_md_rule(self):
        a = self.norm(cwd=REPO)
        self.assertIsNone(a["project"])
        self.assertEqual(a["claude_md"], "skip")

    def test_relative_project_and_skip_home(self):
        (self.cwd / "app").mkdir()
        a = self.norm({"project": "app", "home": "skip"})
        self.assertEqual(a["project"], (self.cwd / "app").resolve())
        self.assertIsNone(a["home"])

    def test_explicit_numbers_win_over_the_profile(self):
        a = self.norm({"plan": "pro", "pause_at": 60, "budget_cap_usd": 9, "models": "as-written"})
        self.assertEqual(a["settings"]["pause_at"], 60)
        self.assertEqual(a["settings"]["budget_cap_usd"], 9)
        self.assertEqual(a["settings"]["model_overrides"], {})
        self.assertEqual(a["settings"]["limit_buffer_min"], 3)

    def test_models_mapping(self):
        self.assertEqual(self.norm({"models": {"opus": "haiku"}})["settings"]["model_overrides"], {"opus": "haiku"})
        self.assertEqual(self.norm({"models": "cheap"})["settings"]["model_overrides"], wizard.MODELS["cheap"])

    def test_samples(self):
        self.assertEqual(self.norm({"samples": "all"})["samples"], wizard.bundled_sequences())
        self.assertEqual(self.norm({"samples": "none"})["samples"], [])

    def test_bad_answers_are_refused_with_a_clear_message(self):
        for raw, text in (
            ({"colour": "red"}, "unknown answer colour"),
            ({"plan": "gold"}, "`plan` must be one of"),
            ({"usage": 3}, "`usage` must be one of"),
            ({"project": "nowhere"}, "does not exist"),
            ({"project": 5}, "`project` must be"),
            ({"home": 5}, "`home` must be"),
            ({"samples": ["nope"]}, "`samples` must be"),
            ({"command": "yes"}, "`command` must be true or false"),
            ({"launcher": "project", "project": ""}, "no `project` folder"),
            ({"claude_md": "project", "project": ""}, "no `project` folder"),
            ({"models": "free"}, "`models` must be one of"),
            ({"models": 5}, "`models` must be one of"),
            ({"models": {"opus": ""}}, "model_overrides"),
            ({"pause_at": 0}, "`pause_at`"),
            ({"pause_at": 101}, "`pause_at`"),
            ({"pause_at": True}, "`pause_at`"),
            ({"limit_buffer_min": -1}, "`limit_buffer_min`"),
            ({"budget_cap_usd": 0}, "`budget_cap_usd`"),
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(wizard.SetupError) as ctx:
                    self.norm(raw)
                self.assertIn(text, str(ctx.exception))

    def test_answers_must_be_an_object(self):
        with self.assertRaises(wizard.SetupError):
            wizard.normalize([], self.cwd)


class TestApply(WizardCase):
    def test_fresh_install_makes_every_piece(self):
        code = self.apply({"plan": "max5", "usage": "regular", "claude_md": "project"})
        self.assertEqual(code, 0, self.err)
        cfg = json.loads((self.content_home / "config.json").read_text())
        self.assertEqual(cfg["profile"], {"plan": "max5", "usage": "regular"})
        self.assertEqual(config.check(cfg), wizard.profile("max5", "regular"))
        self.assertTrue((self.content_home / "sequences" / "build-app.yaml").is_file())
        self.assertTrue((self.content_home / "checklists" / "app-basics.yaml").is_file())
        self.assertFalse((self.content_home / "blocks").exists())
        launcher = (self.home / ".claude" / "skills" / "sequence" / "SKILL.md").read_text()
        self.assertTrue(launcher.startswith("---\nname: sequence\n"))
        self.assertIn(wizard.MARKER, launcher)
        self.assertIn(f"cd {REPO} && {sys.executable} -m sequence", launcher)
        self.assertNotIn("~/Projects/sequences", launcher)
        self.assertEqual((self.project / "CLAUDE.md").read_text(), RULE + "\n")
        script = self.home / ".local" / "bin" / "sequence"
        self.assertTrue(script.stat().st_mode & stat.S_IXUSR)
        self.assertIn(f"export PYTHONPATH={REPO}", script.read_text())
        self.assertIn("Next steps", self.out)
        self.assertIn("sequence list", self.out)

    def test_the_launcher_keeps_every_other_line_of_the_template(self):
        self.apply({"launcher": "user"})
        launcher = (self.home / ".claude" / "skills" / "sequence" / "SKILL.md").read_text()
        template = wizard.LAUNCHER_SRC.read_text()
        for line in template.splitlines():
            if wizard.LAUNCHER_PREFIX not in line:
                self.assertIn(line, launcher)

    def test_second_run_changes_nothing(self):
        self.apply()
        before = tree(self.base)
        self.assertEqual(self.apply(), 0)
        self.assertIn("Nothing to do", self.out)
        self.assertEqual(tree(self.base), before)

    def test_dry_run_changes_nothing(self):
        before = tree(self.base)
        self.assertEqual(self.apply(dry_run=True, yes=False), 0)
        self.assertIn("dry run", self.out)
        self.assertIn("will create", self.out)
        self.assertEqual(tree(self.base), before)
        self.assertFalse(self.content_home.exists())

    def test_without_a_terminal_it_refuses_to_apply_without_yes(self):
        before = tree(self.base)
        self.assertEqual(self.apply(yes=False, tty=False), 3)
        self.assertIn("--yes", self.out)
        self.assertEqual(tree(self.base), before)

    def test_a_terminal_user_can_decline_or_accept(self):
        before = tree(self.base)
        self.assertEqual(self.apply(yes=False, tty=True, read=lambda _: "n"), 0)
        self.assertIn("Nothing was changed", self.out)
        self.assertEqual(tree(self.base), before)
        self.assertEqual(self.apply(yes=False, tty=True, read=lambda _: "y"), 0)
        self.assertTrue((self.content_home / "config.json").is_file())

    def test_a_file_setup_did_not_write_is_never_overwritten(self):
        self.content_home.mkdir(parents=True)
        (self.content_home / "sequences").mkdir()
        (self.content_home / "config.json").write_text('{"pause_at": 50}\n')
        (self.content_home / "sequences" / "build-app.yaml").write_text("name: mine\n")
        skill = self.home / ".claude" / "skills" / "sequence"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("my own launcher\n")
        script = self.home / ".local" / "bin" / "sequence"
        script.parent.mkdir(parents=True)
        script.write_text("#!/bin/sh\necho mine\n")
        self.assertEqual(self.apply(), 0)
        self.assertEqual((self.content_home / "config.json").read_text(), '{"pause_at": 50}\n')
        self.assertEqual((self.content_home / "sequences" / "build-app.yaml").read_text(), "name: mine\n")
        self.assertEqual((skill / "SKILL.md").read_text(), "my own launcher\n")
        self.assertEqual(script.read_text(), "#!/bin/sh\necho mine\n")
        self.assertIn("left alone", self.out)
        self.assertIn("was not written by setup, so it was not changed", self.out)

    def test_a_file_an_earlier_setup_wrote_is_updated(self):
        self.apply({"plan": "pro"})
        self.assertEqual(self.apply({"plan": "max20"}), 0)
        cfg = json.loads((self.content_home / "config.json").read_text())
        self.assertEqual(cfg["pause_at"], 90)
        self.assertIn("updated", self.out)

    def test_launcher_and_command_follow_a_custom_home(self):
        custom = self.base / "my home"
        self.apply({"home": str(custom)})
        launcher = (self.home / ".claude" / "skills" / "sequence" / "SKILL.md").read_text()
        self.assertIn(f"SEQUENCES_HOME='{custom}'", launcher)
        script = (self.home / ".local" / "bin" / "sequence").read_text()
        self.assertIn(f"export SEQUENCES_HOME='{custom}'", script)
        self.assertTrue((custom / "config.json").is_file())
        self.assertFalse(self.content_home.exists())

    def test_default_home_sets_no_environment_variable(self):
        self.apply()
        self.assertNotIn("SEQUENCES_HOME", (self.home / ".local" / "bin" / "sequence").read_text())

    def test_skipping_things_leaves_them_out(self):
        code = self.apply({"home": "skip", "launcher": "skip", "claude_md": "skip", "command": False})
        self.assertEqual(code, 0)
        self.assertEqual(tree(self.base), {})

    def test_project_scoped_launcher_and_rule(self):
        self.apply({"launcher": "project", "claude_md": "project", "home": "skip", "command": False})
        self.assertTrue((self.project / ".claude" / "skills" / "sequence" / "SKILL.md").is_file())
        self.assertFalse((self.home / ".claude" / "skills").exists())

    def test_user_scoped_rule_goes_into_the_global_claude_md(self):
        self.apply({"claude_md": "user", "home": "skip", "launcher": "skip", "command": False})
        self.assertEqual((self.home / ".claude" / "CLAUDE.md").read_text(), RULE + "\n")
        self.assertFalse((self.project / "CLAUDE.md").exists())

    def test_rule_is_appended_on_its_own_line_and_never_twice(self):
        path = self.project / "CLAUDE.md"
        path.write_text("# mine\nkeep this")
        self.apply({"home": "skip", "launcher": "skip", "command": False})
        self.assertEqual(path.read_text(), "# mine\nkeep this\n" + RULE + "\n")
        self.apply({"home": "skip", "launcher": "skip", "command": False})
        self.assertEqual(path.read_text().count(RULE), 1)

    def test_an_existing_sequence_rule_in_any_wording_counts(self):
        path = self.project / "CLAUDE.md"
        path.write_text("- go through `/sequence run <name>` for long jobs\n")
        self.apply({"home": "skip", "launcher": "skip", "command": False})
        self.assertEqual(path.read_text(), "- go through `/sequence run <name>` for long jobs\n")

    def test_a_link_to_this_repository_counts_as_the_launcher(self):
        skills = self.home / ".claude" / "skills"
        skills.mkdir()
        (skills / "sequence").symlink_to(REPO / "entry" / "sequence")
        self.apply({"home": "skip", "claude_md": "skip", "command": False})
        self.assertIn("a link to this repository", self.out)
        self.assertTrue((skills / "sequence").is_symlink())

    def test_a_home_that_is_a_link_is_written_through(self):
        target = self.base / "hub" / "sequences-folder"
        target.mkdir(parents=True)
        self.content_home.symlink_to(target)
        self.assertEqual(self.apply(), 0)
        self.assertTrue((target / "config.json").is_file())
        self.assertTrue(self.content_home.is_symlink())

    def test_samples_none_copies_nothing_but_keeps_the_config(self):
        self.apply({"samples": "none"})
        self.assertEqual(sorted(p.name for p in self.content_home.iterdir()), ["config.json", "sequences"])

    def test_copy_skills_copies_the_plugin_once(self):
        self.apply({"copy_skills": True})
        self.assertTrue((self.content_home / "blocks" / ".claude-plugin" / "plugin.json").is_file())
        self.assertTrue((self.content_home / "blocks" / "skills" / "seq-build" / "SKILL.md").is_file())
        (self.content_home / "blocks" / "skills" / "seq-build" / "SKILL.md").write_text("edited\n")
        self.apply({"copy_skills": True})
        self.assertEqual((self.content_home / "blocks" / "skills" / "seq-build" / "SKILL.md").read_text(), "edited\n")

    def test_installed_home_is_a_working_content_home(self):
        self.apply()
        with mock.patch.dict(os.environ, {"SEQUENCES_HOME": str(self.content_home)}):
            self.assertEqual(content.home(), self.content_home)
            self.assertEqual(runner.load_sequence("build-app")["name"], "build-app")
            self.assertEqual(config.load()["pause_at"], 75)

    def test_a_bad_answer_exits_2_and_changes_nothing(self):
        self.assertEqual(self.apply({"plan": "gold"}), 2)
        self.assertIn("error:", self.err)
        self.assertEqual(tree(self.base), {})

    def test_a_template_that_drifted_is_reported_not_guessed(self):
        broken = self.base / "SKILL.md"
        broken.write_text("---\nname: sequence\n---\nno runner line\n")
        with mock.patch.object(wizard, "LAUNCHER_SRC", broken):
            self.assertEqual(self.apply(), 2)
        self.assertIn("no longer contains", self.err)

    def test_the_real_launcher_template_still_has_the_line_setup_rewrites(self):
        self.assertIn(wizard.LAUNCHER_PREFIX, wizard.LAUNCHER_SRC.read_text())

    def test_a_failed_dependency_step_stops_everything_after_it(self):
        with mock.patch.object(wizard, "install_deps", side_effect=subprocess.CalledProcessError(1, "pip")), \
                mock.patch.object(wizard, "has_yaml", return_value=False), \
                mock.patch.object(wizard, "venv_python", return_value=self.base / "no-venv" / "python"):
            code = self.apply({"install_deps": True})
        self.assertEqual(code, 1)
        self.assertIn("FAILED dependencies", self.err)
        self.assertIn("Stopped here", self.err)
        self.assertIn("1 FAILED", self.out)
        self.assertIn("not tried", self.out)
        self.assertNotIn("Next steps", self.out)
        self.assertEqual(tree(self.base), {})

    def test_another_failed_step_does_not_stop_the_rest(self):
        script = self.home / ".local" / "bin" / "sequence"

        def sneak(_prompt):
            script.parent.mkdir(parents=True, exist_ok=True)
            script.write_text("#!/bin/sh\necho theirs\n")
            return "y"
        self.assertEqual(self.apply(yes=False, tty=True, read=sneak), 1)
        self.assertIn("FAILED `sequence` command", self.err)
        self.assertEqual(script.read_text(), "#!/bin/sh\necho theirs\n")
        self.assertTrue((self.content_home / "config.json").is_file())
        self.assertNotIn("Next steps", self.out)

    def test_a_claude_md_edited_while_the_prompt_was_open_keeps_the_edit(self):
        path = self.project / "CLAUDE.md"
        path.write_text("# mine\n")

        def edit(_prompt):
            path.write_text("# mine\nadded meanwhile\n")
            return "y"
        self.apply({"home": "skip", "launcher": "skip", "command": False}, yes=False, tty=True, read=edit)
        self.assertEqual(path.read_text(), "# mine\nadded meanwhile\n" + RULE + "\n")

    def test_a_file_edited_by_hand_after_setup_wrote_it_is_left_alone(self):
        self.apply({"plan": "pro"})
        config_path = self.content_home / "config.json"
        launcher = self.home / ".claude" / "skills" / "sequence" / "SKILL.md"
        script = self.home / ".local" / "bin" / "sequence"
        config_path.write_text(config_path.read_text().replace('"pause_at": 75', '"pause_at": 60'))
        launcher.write_text(launcher.read_text() + "\nmy extra line\n")
        script.write_text(script.read_text() + "echo hi\n")
        before = tree(self.base)
        self.assertEqual(self.apply({"plan": "max20"}), 0)
        self.assertEqual(tree(self.base), before)
        self.assertEqual(self.out.count("edited since setup wrote it"), 3)
        self.assertIn('"pause_at": 60', config_path.read_text())

    def test_the_stamp_tells_edited_from_untouched(self):
        text = wizard.stamped(f"# {wizard.MARKER} {wizard.PLACEHOLDER}\nbody\n")
        self.assertNotIn(wizard.PLACEHOLDER, text)
        self.assertTrue(wizard.unedited(text))
        self.assertFalse(wizard.unedited(text.replace("body", "bodies")))
        self.assertFalse(wizard.unedited("no stamp here\n"))
        self.assertFalse(wizard.unedited(f"# {wizard.MARKER} 0123456789ab\nbody\n"))

    def test_an_unreadable_claude_md_is_an_error_not_a_traceback(self):
        path = self.project / "CLAUDE.md"
        path.write_bytes(b"\xff\xfe\x00")
        for dry in (True, False):
            self.assertEqual(self.apply({"claude_md": "project", "home": "skip", "launcher": "skip", "command": False},
                                        dry_run=dry), 2)
            self.assertIn("error: cannot use a path setup needs", self.err)
        path.unlink()
        path.mkdir()
        self.assertEqual(self.apply({"claude_md": "project", "home": "skip", "launcher": "skip", "command": False}), 2)

    def test_next_steps_do_not_promise_pieces_that_were_left_alone(self):
        script = self.home / ".local" / "bin" / "sequence"
        script.parent.mkdir(parents=True)
        script.write_text("#!/bin/sh\n")
        skill = self.home / ".claude" / "skills" / "sequence"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("mine\n")
        self.assertEqual(self.apply(), 0)
        after = self.out.split("Next steps:")[1]
        self.assertNotIn("\n  sequence list", after)
        self.assertNotIn("/sequence list", after)
        self.assertIn(f"cd {REPO} &&", after)

    def test_next_steps_use_the_full_command_when_local_bin_is_not_on_the_path(self):
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
            self.apply()
        self.assertIn("is not on your PATH", self.out)
        self.assertIn(f"cd {REPO} &&", self.out.split("Next steps:")[1])

    def test_dependencies_step_is_planned_only_when_pyyaml_is_missing(self):
        python = self.base / "venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("")
        with mock.patch.object(wizard, "venv_python", return_value=python):
            a = wizard.normalize({"install_deps": True, "project": ""}, self.work)
            with mock.patch.object(wizard, "has_yaml", return_value=True):
                self.assertEqual(wizard.plan_steps(a)[0].state, "same")
            with mock.patch.object(wizard, "has_yaml", return_value=False):
                self.assertEqual(wizard.plan_steps(a)[0].state, "run")

    def test_without_dependencies_a_missing_pyyaml_is_warned_about(self):
        with mock.patch.object(wizard, "has_yaml", return_value=False):
            self.apply({"home": "skip", "launcher": "skip", "claude_md": "skip", "command": False}, dry_run=True)
        self.assertIn("pyyaml is not installed", self.err)

    def test_next_steps_differ_by_plan(self):
        self.apply({"plan": "api"})
        self.assertIn("real money", self.out)
        self.apply({"plan": "pro", "usage": "heavy"})
        self.assertIn("usage limit", self.out)
        self.assertIn("--at 03:00", self.out)


class TestCommandLine(WizardCase):
    def test_flags_apply_without_an_interview(self):
        code = self.cli(["--plan", "pro", "--usage", "light", "--project", str(self.project), "--yes"])
        self.assertEqual(code, 0, self.err)
        self.assertEqual(json.loads((self.content_home / "config.json").read_text())["budget_cap_usd"], 1.5)

    def test_answers_file_with_flag_override_and_dry_run(self):
        answers = self.base / "answers.json"
        answers.write_text(json.dumps({"plan": "pro", "install_deps": False, "project": str(self.project)}))
        self.assertEqual(self.cli(["--answers", str(answers), "--plan", "max20", "--dry-run"]), 0)
        self.assertIn("Claude Max 20x", self.out)
        self.assertFalse(self.content_home.exists())

    def test_bad_answers_files_exit_2(self):
        missing = self.base / "missing.json"
        self.assertEqual(self.cli(["--answers", str(missing), "--dry-run"]), 2)
        self.assertIn("cannot read answers file", self.err)
        bad = self.base / "bad.json"
        bad.write_text("{nope")
        self.assertEqual(self.cli(["--answers", str(bad)]), 2)
        listy = self.base / "list.json"
        listy.write_text("[1]")
        self.assertEqual(self.cli(["--answers", str(listy)]), 2)
        self.assertIn("must be a JSON object", self.err)

    def test_prompt_prints_the_interview_and_the_facts(self):
        self.assertEqual(self.cli(["--prompt"]), 0)
        self.assertTrue(self.out.startswith("# Setup interview"))
        facts = json.loads(self.out.split("```json\n")[-1].split("\n```")[0])
        self.assertEqual(facts["repo"], str(REPO))
        self.assertEqual(facts["setup_command"], str(REPO / "setup"))
        self.assertEqual(facts["run_from"], str(self.work.resolve()))
        self.assertEqual(facts["known_answer_keys"], list(wizard.ANSWER_KEYS))
        self.assertIn("python", [c["name"] for c in facts["checks"]])

    def test_check_json_and_exit_code(self):
        fail = [wizard.Check("git", "fail", "not found", "install git")]
        with mock.patch.object(wizard, "run_checks", return_value=fail):
            self.assertEqual(self.cli(["--check", "--json"]), 1)
            self.assertEqual(json.loads(self.out)[0]["name"], "git")
            self.assertEqual(self.cli(["--check"]), 1)
            self.assertIn("FAIL  git: not found", self.out)
            self.assertIn("install git", self.out)
        ok = [wizard.Check("git", "ok", "/usr/bin/git")]
        with mock.patch.object(wizard, "run_checks", return_value=ok):
            self.assertEqual(self.cli(["--check"]), 0)

    def test_no_terminal_and_no_options_explains_instead_of_hanging(self):
        self.assertEqual(self.cli([], tty=False), 2)
        self.assertIn("needs a terminal", self.err)

    def test_the_menu_stops_on_a_failed_check_and_can_quit(self):
        fail = [wizard.Check("git", "fail", "not found")]
        with mock.patch.object(wizard, "run_checks", return_value=fail):
            self.assertEqual(self.cli([], tty=True), 1)
        self.assertIn("Fix the FAIL lines first", self.out)
        ok = [wizard.Check("claude", "ok", "x")]
        with mock.patch.object(wizard, "run_checks", return_value=ok):
            self.assertEqual(self.cli([], tty=True, read=lambda _: "4"), 0)

    def test_the_menu_defaults_to_the_terminal_interview_without_claude(self):
        with mock.patch.object(wizard, "run_checks", return_value=[wizard.Check("claude", "fail", "not found")]), \
                mock.patch.object(wizard, "run_interview", return_value=0) as run:
            self.assertEqual(self.cli([], tty=True), 0)
        self.assertEqual(run.call_args.args[0], "terminal")

    def test_the_menu_defaults_to_claude_when_it_is_there(self):
        with mock.patch.object(wizard, "run_checks", return_value=[wizard.Check("claude", "ok", "x")]), \
                mock.patch.object(wizard, "run_interview", return_value=0) as run:
            self.assertEqual(self.cli([], tty=True), 0)
        self.assertEqual(run.call_args.args[0], "claude")

    def test_interview_claude_starts_claude_in_the_repo_with_the_prompt(self):
        with mock.patch.dict(os.environ, {"SEQUENCE_CLAUDE_BIN": "/fake/claude"}), \
                mock.patch.object(wizard, "exec_claude", return_value=0) as ex:
            self.assertEqual(self.cli(["--interview", "claude"]), 0)
        claude, prompt = ex.call_args.args
        self.assertEqual(claude, "/fake/claude")
        self.assertIn("setup guide for **sequences**", prompt)
        self.assertIn(str(self.work.resolve()), prompt)

    def test_interview_claude_without_claude_exits_2(self):
        with mock.patch.object(wizard, "find_claude", side_effect=ValueError("claude binary not found")):
            self.assertEqual(self.cli(["--interview", "claude"]), 2)
        self.assertIn("claude binary not found", self.err)

    def test_exec_claude_runs_from_the_repo_with_the_prompt_as_argument(self):
        with mock.patch.object(os, "chdir") as cd, mock.patch.object(os, "execvp") as ex:
            wizard.exec_claude("claude", "hello")
        cd.assert_called_once_with(REPO)
        ex.assert_called_once_with("claude", ["claude", "hello"])

    def test_interview_prompt_tells_any_ai_how_to_start(self):
        self.assertEqual(self.cli(["--interview", "prompt"]), 0)
        self.assertIn(str(REPO / "docs" / "setup-interview.md"), self.out)
        self.assertIn("--prompt", self.out)
        self.assertIn("--dry-run", self.out)


class Script:
    def __init__(self, lines):
        self.lines = list(lines)
        self.asked = []

    def __call__(self, prompt):
        self.asked.append(prompt)
        if not self.lines:
            raise EOFError
        return self.lines.pop(0)


class TestTerminalInterview(WizardCase):
    def interview(self, lines, cwd=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            return wizard.interview_terminal(Script(lines), cwd or self.work), out.getvalue()

    def test_enter_takes_every_default(self):
        answers, out = self.interview([""] * 12)
        self.assertEqual(answers["plan"], "unsure")
        self.assertEqual(answers["usage"], "regular")
        self.assertEqual(answers["project"], str(self.work.resolve()))
        self.assertEqual(answers["samples"], "all")
        self.assertEqual((answers["launcher"], answers["claude_md"]), ("user", "project"))
        self.assertTrue(answers["command"] and answers["install_deps"])
        self.assertNotIn("pause_at", answers)
        self.assertIn("From your plan and use", out)
        self.assertIsInstance(wizard.normalize({**answers, "install_deps": False}, self.work), dict)

    def test_numbers_and_names_both_work_and_a_bad_one_asks_again(self):
        answers, out = self.interview(["3", "heavy", "", "", "", "", "", "", "", "", ""])
        self.assertEqual((answers["plan"], answers["usage"]), ("max20", "heavy"))
        answers, out = self.interview(["9", "nonsense", "2"] + [""] * 12)
        self.assertEqual(answers["plan"], "max5")
        self.assertEqual(out.count("Type a number from 1 to 6"), 2)

    def test_project_options_are_offered_only_with_a_project(self):
        answers, out = self.interview(["", "", "", "", "", "", "", "", "", "", ""], cwd=REPO)
        self.assertEqual(answers["project"], "")
        self.assertNotIn("Only for the project folder", out)
        self.assertNotIn("The project's CLAUDE.md", out)
        self.assertEqual(answers["claude_md"], "skip")

    def test_custom_numbers_are_asked_and_checked(self):
        lines = ["pro", "light"] + [""] * 7 + ["2", "50", "7", "9", "3"]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            answers = wizard.interview_terminal(Script(lines), self.work)
        self.assertEqual((answers["pause_at"], answers["limit_buffer_min"], answers["budget_cap_usd"]), (50.0, 7.0, 9.0))
        self.assertEqual(answers["models"], "cheap")

    def test_a_bad_number_is_asked_again(self):
        lines = ["pro", "light"] + [""] * 7 + ["2", "500", "abc", "80", "", "", ""]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            answers = wizard.interview_terminal(Script(lines), self.work)
        self.assertEqual(answers["pause_at"], 80.0)
        self.assertEqual(out.getvalue().count("Type a number between 0 and 100"), 2)

    def test_closing_the_input_cancels_without_changes(self):
        before = tree(self.base)
        code = self.cli(["--interview", "terminal"], read=Script(["pro"]))
        self.assertEqual(code, 2)
        self.assertIn("cancelled", self.err)
        self.assertEqual(tree(self.base), before)

    def test_the_terminal_interview_ends_in_the_same_plan_and_apply(self):
        lines = ["pro", "light", str(self.project), "", "", "", "", "", "no", "", "y"]
        with mock.patch.object(wizard, "interactive", return_value=True):
            code = self.cli(["--interview", "terminal"], read=Script(lines), tty=True)
        self.assertEqual(code, 0, self.err)
        self.assertIn("Setup plan", self.out)
        cfg = json.loads((self.content_home / "config.json").read_text())
        self.assertEqual(cfg["budget_cap_usd"], 1.5)


class TestInterviewFlags(WizardCase):
    INTERVIEW = ["pro", "light", "", "", "", "", "", "", "no", ""]

    def test_dry_run_on_the_interview_path_changes_nothing_and_never_asks(self):
        script = Script(self.INTERVIEW)
        code = self.cli(["--interview", "terminal", "--dry-run"], read=script, tty=True)
        self.assertEqual(code, 0, self.err)
        self.assertIn("dry run", self.out)
        self.assertEqual(tree(self.base), {})
        self.assertFalse(any("Apply these changes" in q for q in script.asked))

    def test_yes_on_the_interview_path_applies_without_the_prompt(self):
        script = Script(self.INTERVIEW)
        code = self.cli(["--interview", "terminal", "--yes"], read=script, tty=True)
        self.assertEqual(code, 0, self.err)
        self.assertTrue((self.content_home / "config.json").is_file())
        self.assertFalse(any("Apply these changes" in q for q in script.asked))

    def test_dry_run_and_yes_reach_the_menu_path_too(self):
        with mock.patch.object(wizard, "run_checks", return_value=[wizard.Check("claude", "fail", "x")]):
            code = self.cli(["--dry-run"], read=Script(["3"] + self.INTERVIEW), tty=True)
        self.assertEqual(code, 0, self.err)
        self.assertEqual(tree(self.base), {})

    def test_closing_the_input_at_the_apply_prompt_cancels_cleanly(self):
        code = self.cli(["--interview", "terminal"], read=Script(self.INTERVIEW), tty=True)
        self.assertEqual(code, 2)
        self.assertIn("cancelled, nothing was changed", self.err)
        self.assertNotIn("Traceback", self.err)
        self.assertEqual(tree(self.base), {})

    def test_ctrl_c_exits_130_with_a_short_message(self):
        def interrupt(_prompt):
            raise KeyboardInterrupt
        self.assertEqual(self.cli(["--interview", "terminal"], read=interrupt, tty=True), 130)
        self.assertIn("interrupted", self.err)
        self.assertNotIn("Traceback", self.err)

    def test_a_missing_project_folder_is_asked_again_at_once(self):
        script = Script(["pro", "light", "/nonexistent/zzz", str(self.project)] + [""] * 7)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            answers = wizard.interview_terminal(script, self.work)
        self.assertIn("folder does not exist", out.getvalue())
        self.assertEqual(answers["project"], str(self.project))


class TestHardening(WizardCase):
    def refuse(self, raw, part=""):
        self.assertEqual(self.apply(raw, dry_run=True), 2, raw)
        self.assertIn("error:", self.err)
        self.assertIn(part, self.err)
        self.assertNotIn("Traceback", self.err)

    def test_odd_values_are_clean_errors(self):
        long_name = "x" * 10000
        for raw, part in (
            ({"plan": ["x"]}, "`plan` must be one of"),
            ({"usage": {}}, "`usage` must be one of"),
            ({"project": "~nosuchuser_zz"}, "`project`"),
            ({"home": "~nosuchuser_zz"}, "`home`"),
            ({"project": "a\x00b"}, "`project`"),
            ({"project": long_name}, "`project`"),
            ({"home": long_name + "\x00"}, "`home`"),
            ({"pause_at": 10 ** 400}, "`pause_at`"),
            ({"limit_buffer_min": 10 ** 400}, "`limit_buffer_min`"),
            ({"budget_cap_usd": 10 ** 400}, "`budget_cap_usd`"),
            ({"project": __file__}, "is not a folder"),
        ):
            with self.subTest(raw=list(raw)):
                self.refuse({"install_deps": False, **raw}, part)

    def test_odd_answers_files_are_clean_errors(self):
        deep = self.base / "deep.json"
        deep.write_text("[" * 100000)
        self.assertEqual(self.cli(["--answers", str(deep), "--dry-run"]), 2)
        self.assertIn("nested too deeply", self.err)
        self.assertEqual(self.cli(["--answers", "~nosuchuser_zz/a.json", "--dry-run"]), 2)
        self.assertEqual(self.cli(["--answers", str(self.base), "--dry-run"]), 2)
        self.assertNotIn("Traceback", self.err)

    def test_the_setup_script_refuses_an_old_python_with_a_plain_message(self):
        import runpy
        with mock.patch.object(sys, "version_info", (3, 8, 0)), self.assertRaises(SystemExit) as ctx:
            runpy.run_path(str(REPO / "setup"), run_name="__main__")
        self.assertIn("3.10 or newer", str(ctx.exception))

    def test_paths_with_quotes_and_spaces_stay_one_word_in_the_wrapper_and_launcher(self):
        for name in ("with space", "it's", "$(touch pwned)", "back`tick`", "semi;colon"):
            with self.subTest(name=name):
                custom = self.base / name
                self.apply({"home": str(custom), "launcher": "skip", "claude_md": "skip"})
                script = self.home / ".local" / "bin" / "sequence"
                self.assertEqual(subprocess.run(["bash", "-n", str(script)]).returncode, 0)
                done = subprocess.run([str(script), "--version"], capture_output=True, text=True,
                                      env={**os.environ, "SEQUENCE_CLAUDE_BIN": "/bin/true"})
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertFalse((self.base / "pwned").exists())
                script.unlink()


class TestRound2Fixes(WizardCase):
    def test_a_lone_surrogate_in_a_path_does_not_crash_the_stamp(self):
        self.assertNotIn(wizard.PLACEHOLDER, wizard.stamped(f"# {wizard.MARKER} {wizard.PLACEHOLDER}\n\udcff\n"))
        odd = self.base / "bad\udcffname"
        self.assertEqual(self.apply({"home": str(odd)}, dry_run=True), 0)
        self.assertEqual(self.apply({"home": str(odd)}), 1)
        self.assertIn("FAILED", self.err)
        self.assertNotIn("Traceback", self.err)

    def test_the_real_script_survives_a_path_that_is_not_valid_text(self):
        answers = self.base / "odd.json"
        answers.write_text(json.dumps({"install_deps": False, "project": "", "home": str(self.base / "bad\udcffname")}))
        done = subprocess.run([str(REPO / "setup"), "--answers", str(answers), "--dry-run"], capture_output=True, text=True,
                              env={**os.environ, "HOME": str(self.home), "PYTHONIOENCODING": "utf-8"}, cwd="/")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        self.assertIn("bad", done.stdout)

    def test_an_update_refuses_a_file_edited_while_the_prompt_was_open(self):
        self.apply({"home": "skip", "launcher": "skip", "claude_md": "skip"})
        script = self.home / ".local" / "bin" / "sequence"
        custom = self.base / "other home"

        def edit(_prompt):
            script.write_text(script.read_text() + "echo mine\n")
            return "y"
        self.apply({"home": str(custom), "launcher": "skip", "claude_md": "skip"}, yes=False, tty=True, read=edit)
        self.assertIn("FAILED `sequence` command", self.err)
        self.assertIn("echo mine", script.read_text())
        self.assertNotIn("other home", script.read_text())

    def test_a_trailing_newline_removed_while_the_prompt_was_open_is_handled(self):
        path = self.project / "CLAUDE.md"
        path.write_text("line one\n")

        def strip(_prompt):
            path.write_text("line one")
            return "y"
        self.apply({"home": "skip", "launcher": "skip", "command": False}, yes=False, tty=True, read=strip)
        self.assertEqual(path.read_text(), "line one\n" + RULE + "\n")

    def test_a_lost_executable_bit_is_repaired(self):
        self.apply({"home": "skip", "launcher": "skip", "claude_md": "skip"})
        script = self.home / ".local" / "bin" / "sequence"
        script.chmod(0o644)
        self.assertEqual(self.apply({"home": "skip", "launcher": "skip", "claude_md": "skip"}), 0)
        self.assertIn("updated", self.out)
        self.assertTrue(os.access(script, os.X_OK))

    def test_an_interview_cannot_be_combined_with_direct_answers(self):
        for flags in (["--plan", "max5"], ["--usage", "light"], ["--project", str(self.project)], ["--answers", "x.json"]):
            self.assertEqual(self.cli(["--interview", "terminal", *flags]), 2)
            self.assertIn("cannot be combined", self.err)

    def test_an_empty_model_name_in_run_json_is_refused(self):
        state = {"steps": {}, "model_overrides": {"opus": ""}}
        with self.assertRaises(ValueError) as ctx:
            runner.check_timing_state(state)
        self.assertIn("model_overrides", str(ctx.exception))


class TestDocsStayInSync(unittest.TestCase):
    def test_the_interview_covers_every_answer_key_and_choice(self):
        text = (REPO / "docs" / "setup-interview.md").read_text()
        for key in wizard.ANSWER_KEYS:
            self.assertIn(f"| `{key}` |", text)
        for name in (*wizard.PLANS, *wizard.USAGES, *wizard.MODELS):
            self.assertRegex(text, rf'`"?{re.escape(name)}"?`')

    def test_the_interview_table_matches_the_profile_numbers(self):
        text = (REPO / "docs" / "setup-interview.md").read_text()
        rows = re.findall(r"^\| `(\w+)` \| (\d+)(?: \(never\))? \| \$(\d+) \| ([\w-]+) \|$", text, re.M)
        self.assertEqual(sorted(r[0] for r in rows), sorted(wizard.PLANS))
        for plan, pause, cap, models in rows:
            expect = wizard.profile(plan, "regular")
            self.assertEqual((int(pause), float(cap), wizard.MODELS[models]),
                             (expect["pause_at"], expect["budget_cap_usd"], expect["model_overrides"]), plan)

    def test_the_interview_defaults_match_the_code(self):
        a = wizard.normalize({"project": ""}, REPO)
        text = (REPO / "docs" / "setup-interview.md").read_text()
        self.assertEqual((a["launcher"], a["command"], a["install_deps"], a["copy_skills"]), ("user", True, True, False))
        self.assertIn('Default `"user"`', text)
        self.assertIn("Default `[\"build-app\"]`", text)
        self.assertIn(str(Path("~/.claude/sequences")), text)

    def test_every_new_document_has_no_long_dashes(self):
        for name in ("README.md", "AGENTS.md", "docs/setup-interview.md", "docs/REFERENCE.md",
                     ".claude/skills/sequences-setup/SKILL.md", "setup", "sequence/wizard.py", "sequence/config.py"):
            text = (REPO / name).read_text()
            self.assertNotIn("—", text, name)
            self.assertNotIn("–", text, name)

    def test_the_readme_leads_with_setup_and_links_the_reference(self):
        text = (REPO / "README.md").read_text()
        self.assertIn("./setup", text)
        self.assertIn("docs/REFERENCE.md", text)
        self.assertIn("docs/setup-interview.md", text)

    def test_the_project_skill_points_at_the_interview(self):
        text = (REPO / ".claude" / "skills" / "sequences-setup" / "SKILL.md").read_text()
        self.assertIn("disable-model-invocation: true", text)
        self.assertIn("docs/setup-interview.md", text)


class TestStandalone(unittest.TestCase):
    def test_the_wizard_imports_without_pyyaml(self):
        code = f"import sys; sys.modules['yaml'] = None; sys.path.insert(0, {str(REPO)!r}); import sequence.wizard"
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_setup_script_runs_and_is_executable(self):
        script = REPO / "setup"
        self.assertTrue(os.access(script, os.X_OK))
        self.assertTrue(script.read_text().startswith("#!/usr/bin/env python3\n"))
        env = {**os.environ, "SEQUENCE_CLAUDE_BIN": "/bin/true", "HOME": tempfile.mkdtemp()}
        done = subprocess.run([str(script), "--check", "--json"], capture_output=True, text=True, env=env, cwd="/")
        self.assertIn(done.returncode, (0, 1), done.stderr)
        self.assertIn("python", [c["name"] for c in json.loads(done.stdout)])

    def test_the_setup_script_applies_into_a_throwaway_home(self):
        home = Path(tempfile.mkdtemp())
        env = {**os.environ, "SEQUENCE_CLAUDE_BIN": "/bin/true", "HOME": str(home)}
        done = subprocess.run([str(REPO / "setup"), "--plan", "pro", "--usage", "light", "--project", str(home), "--yes"],
                              capture_output=True, text=True, env=env, cwd="/")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue((home / ".claude" / "sequences" / "config.json").is_file())
        self.assertTrue((home / ".claude" / "skills" / "sequence" / "SKILL.md").is_file())
        script = home / ".local" / "bin" / "sequence"
        listed = subprocess.run([str(script), "list"], capture_output=True, text=True, env=env, cwd="/")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("build-app", listed.stdout)


class TestConfigFile(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.gettempdir()) / "sequences-tests" / uuid.uuid4().hex
        self.base.mkdir(parents=True)
        patcher = mock.patch.dict(os.environ, {"SEQUENCES_HOME": str(self.base)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, text):
        (self.base / "config.json").write_text(text if isinstance(text, str) else json.dumps(text))

    def test_no_file_means_no_settings(self):
        self.assertEqual(config.load(), {})

    def test_no_home_means_no_settings(self):
        with mock.patch.dict(os.environ, {"SEQUENCES_HOME": ""}):
            self.assertEqual(config.load(), {})

    def test_valid_settings_load_and_unknown_keys_are_ignored(self):
        self.write({"pause_at": 80, "limit_buffer_min": 0, "budget_cap_usd": 2.5, "model_overrides": {"opus": "sonnet"},
                    "profile": {"plan": "pro"}, "written_by": "x", "future": 1})
        self.assertEqual(config.load(), {"pause_at": 80, "limit_buffer_min": 0, "budget_cap_usd": 2.5,
                                         "model_overrides": {"opus": "sonnet"}})

    def test_bad_files_name_the_file_and_the_problem(self):
        for text, part in (
            ("{nope", "Expecting"),
            ("[1]", "must be a JSON object"),
            ({"pause_at": 0}, "`pause_at`"),
            ({"pause_at": "high"}, "`pause_at`"),
            ({"limit_buffer_min": 241}, "`limit_buffer_min`"),
            ({"budget_cap_usd": -1}, "`budget_cap_usd`"),
            ({"budget_cap_usd": float("inf")}, "`budget_cap_usd`"),
            ({"model_overrides": ["opus"]}, "`model_overrides`"),
            ({"model_overrides": {"opus": 1}}, "`model_overrides`"),
        ):
            with self.subTest(text=text):
                self.write(text)
                with self.assertRaises(ValueError) as ctx:
                    config.load()
                self.assertIn(str(self.base / "config.json"), str(ctx.exception))
                self.assertIn(part, str(ctx.exception))

    def test_a_model_is_replaced_once_and_never_chained(self):
        step = {"id": "s", "skill": "x"}
        seq = {"name": "x", "steps": [step]}
        chain = {"opus": "sonnet", "sonnet": "haiku"}
        models = []
        for name in ("opus", "sonnet", "haiku"):
            cmd = runner.build_cmd("claude", seq, dict(step, model=name), "p", 1.0, chain)
            models.append(cmd[cmd.index("--model") + 1])
        self.assertEqual(models, ["sonnet", "haiku", "haiku"])

    def test_the_claude_command_uses_the_replacement_model(self):
        step = {"id": "spec", "skill": "seq-spec", "model": "opus"}
        seq = {"name": "x", "steps": [step]}
        cmd = runner.build_cmd("claude", seq, step, "p", 1.0)
        self.assertEqual(cmd[cmd.index("--model") + 1], "opus")
        cmd = runner.build_cmd("claude", seq, step, "p", 1.0, {"opus": "sonnet"})
        self.assertEqual(cmd[cmd.index("--model") + 1], "sonnet")
        other = {"id": "b", "skill": "seq-build"}
        cmd = runner.build_cmd("claude", {"name": "x", "steps": [other]}, other, "p", 1.0, {"opus": "sonnet"})
        self.assertEqual(cmd[cmd.index("--model") + 1], "sonnet")

    def test_huge_and_deeply_nested_values_are_plain_errors(self):
        for text, part in (('{"pause_at": 1' + "0" * 400 + "}", "`pause_at`"), ("[" * 100000, "nested too deeply")):
            self.write(text)
            with self.assertRaises(ValueError) as ctx:
                config.load()
            self.assertIn(part, str(ctx.exception))


class TestRunnerUsesConfig(CommandCase):
    def with_config(self, data, **kw):
        home = self.base / "home"
        home.mkdir(exist_ok=True)
        (home / "config.json").write_text(json.dumps(data) if isinstance(data, dict) else data)
        with mock.patch.dict(os.environ, {"SEQUENCES_HOME": str(home)}):
            return self.run_seq([{"id": "hi", "run": "echo hi"}], **kw)

    def test_pause_and_buffer_defaults_are_stored_in_the_run(self):
        self.assertEqual(self.with_config({"pause_at": 60, "limit_buffer_min": 7}), 0)
        self.assertEqual((self.state["pause_at"], self.state["limit_buffer_min"]), (60, 7))

    def test_command_line_options_beat_the_file(self):
        self.assertEqual(self.with_config({"pause_at": 60, "limit_buffer_min": 7}, extra=["--pause-at", "95"]), 0)
        self.assertEqual((self.state["pause_at"], self.state["limit_buffer_min"]), (95, 7))

    def test_model_overrides_are_stored_in_the_run_and_survive_a_later_edit(self):
        self.with_config({"model_overrides": {"opus": "sonnet"}})
        self.assertEqual(self.state["model_overrides"], {"opus": "sonnet"})
        (self.base / "home" / "config.json").write_text('{"model_overrides": {"opus": "haiku"}}')
        with mock.patch.dict(os.environ, {"SEQUENCES_HOME": str(self.base / "home")}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.main(["resume", str(self.run_dir)]), 0)
        saved = json.loads((self.run_dir / "run.json").read_text())
        self.assertEqual(saved["model_overrides"], {"opus": "sonnet"})

    def test_a_hand_edited_model_overrides_in_run_json_is_a_clean_error(self):
        self.run_seq([{"id": "hi", "run": "echo hi"}])
        path = self.run_dir / "run.json"
        state = json.loads(path.read_text())
        state["model_overrides"] = {"opus": 5}
        path.write_text(json.dumps(state))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(runner.main(["resume", str(self.run_dir)]), 2)
        self.assertIn("model_overrides", err.getvalue())

    def test_no_config_leaves_the_run_state_as_before(self):
        self.run_seq([{"id": "hi", "run": "echo hi"}])
        self.assertNotIn("pause_at", self.state)
        self.assertNotIn("model_overrides", self.state)
        self.assertEqual(self.state["budget_usd"], 6.0)

    def test_the_cap_holds_a_sequence_budget_down_but_never_lifts_it(self):
        self.with_config({"budget_cap_usd": 2}, budget_usd=10)
        self.assertEqual(self.state["budget_usd"], 2)

    def test_a_sequence_budget_under_the_cap_is_kept(self):
        self.with_config({"budget_cap_usd": 5}, budget_usd=1.5)
        self.assertEqual(self.state["budget_usd"], 1.5)

    def test_the_cap_applies_to_the_default_budget_too(self):
        self.with_config({"budget_cap_usd": 3})
        self.assertEqual(self.state["budget_usd"], 3)

    def test_an_explicit_budget_beats_the_cap(self):
        self.with_config({"budget_cap_usd": 2}, budget=8)
        self.assertEqual(self.state["budget_usd"], 8)

    def test_a_bad_config_stops_the_run_before_anything_is_created(self):
        home = self.base / "home"
        home.mkdir()
        (home / "config.json").write_text('{"pause_at": 500}')
        path = self.base / "cmds.yaml"
        path.write_text("name: cmds\nsteps:\n  - {id: hi, run: echo hi}\n")
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"SEQUENCES_HOME": str(home)}), contextlib.redirect_stderr(err):
            code = runner.main(["run", str(path), "brief", "--target", str(self.target)])
        self.assertEqual(code, 2)
        self.assertIn("config.json", err.getvalue())
        self.assertIn("`pause_at`", err.getvalue())
        self.assertFalse(self.target.exists())

    def test_a_bad_config_also_stops_resume(self):
        self.run_seq([{"id": "hi", "run": "echo hi"}])
        home = self.base / "home"
        home.mkdir()
        (home / "config.json").write_text("{nope")
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"SEQUENCES_HOME": str(home)}), contextlib.redirect_stderr(err):
            code = runner.main(["resume", str(self.run_dir)])
        self.assertEqual(code, 2)
        self.assertIn("config.json", err.getvalue())


if __name__ == "__main__":
    unittest.main()
