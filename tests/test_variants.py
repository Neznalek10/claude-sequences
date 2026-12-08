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

from sequence import content, runner, variants  # noqa: E402
from test_commands import CommandCase  # noqa: E402
from test_runner import RunnerCase  # noqa: E402


def seq_of(*steps, **top):
    return {"name": "t", "steps": list(steps), **top}


def fails(text, seq):
    with unittest.TestCase().assertRaises(ValueError) as ctx:
        runner.validate(seq)
    unittest.TestCase().assertIn(text, str(ctx.exception))


class TestParams(unittest.TestCase):
    def test_declared_forms(self):
        specs = variants.param_specs(seq_of({"id": "a", "run": "true"}, params={
            "plain": "x", "num": 3, "flag": True, "needed": None,
            "full": {"default": "b", "choices": ["a", "b"], "description": "pick", "required": False}}))
        self.assertEqual(specs["plain"], {"default": "x"})
        self.assertEqual(specs["needed"], {"required": True})
        self.assertEqual(specs["full"]["choices"], ["a", "b"])

    def test_bad_declarations(self):
        for params, text in (
            ({"1x": "a"}, "must use letters"),
            ({"brief": "a"}, "built-in"),
            ({"a-b": "a"}, "must use letters"),
            ({"p": {"default": "x", "oops": 1}}, "unknown key oops"),
            ({"p": {"default": [1]}}, "default must be"),
            ({"p": [1]}, "default must be"),
            ({"p": {"choices": []}}, "non-empty list"),
            ({"p": {"default": "z", "choices": ["a"]}}, "not one of its choices"),
            ({"p": {"required": "yes"}}, "`required` must be"),
            ("text", "`params` must map"),
        ):
            with self.subTest(params=params), self.assertRaises(ValueError) as ctx:
                variants.param_specs({"params": params})
            self.assertIn(text, str(ctx.exception))

    def test_resolve_uses_defaults_as_text_and_lets_the_command_line_win(self):
        seq = {"params": {"mode": "fast", "n": 3, "flag": False, "pick": {"default": "a", "choices": ["a", "b"]}}}
        self.assertEqual(variants.resolve_params(seq, None), {"mode": "fast", "n": "3", "flag": "false", "pick": "a"})
        self.assertEqual(variants.resolve_params(seq, ["mode=slow", "pick=b"])["mode"], "slow")
        self.assertEqual(variants.resolve_params(seq, ["mode=a=b"])["mode"], "a=b")

    def test_required_false_without_a_default_is_empty_and_names_cannot_clash_as_variables(self):
        self.assertEqual(variants.resolve_params({"params": {"opt": {"required": False}}}, None), {"opt": ""})
        with self.assertRaises(ValueError) as ctx:
            variants.param_specs({"params": {"x": 1, "X": 2}})
        self.assertIn("both become SEQ_PARAM_X", str(ctx.exception))

    def test_required_false_with_choices_needs_a_default(self):
        with self.assertRaises(ValueError) as ctx:
            variants.param_specs({"params": {"p": {"required": False, "choices": ["a", "b"]}}})
        self.assertIn("needs a `default`", str(ctx.exception))
        self.assertEqual(variants.resolve_params({"params": {"p": {"required": False, "choices": ["a"], "default": "a"}}}, None), {"p": "a"})

    def test_resolve_errors(self):
        seq = {"params": {"mode": "fast", "need": None, "pick": {"default": "a", "choices": ["a", "b"]}}}
        for given, text in (
            (["nope=1", "need=x"], "unknown parameter nope; this sequence has: mode, need, pick"),
            ([], "parameter need is required: add --param need=VALUE"),
            (["need=x", "pick=z"], "not one of a, b"),
            (["need"], "must look like NAME=VALUE"),
            (["=x"], "must look like NAME=VALUE"),
        ):
            with self.subTest(given=given), self.assertRaises(ValueError) as ctx:
                variants.resolve_params(seq, given)
            self.assertIn(text, str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            variants.resolve_params({}, ["a=1"])
        self.assertIn("has: none", str(ctx.exception))


class TestTemplates(unittest.TestCase):
    def test_render(self):
        ctx = {"name": "Ann", "n": "3"}
        self.assertEqual(variants.render("hi {{name}} and {{ n }}", ctx), "hi Ann and 3")
        self.assertEqual(variants.render("{{missing}} {{ 1 }} {name}", ctx), "{{missing}} {{ 1 }} {name}")
        self.assertEqual(variants.render("{{name}}", {"name": "{{n}}", "n": "x"}), "{{n}}")

    def test_unknown_names_are_refused_at_load(self):
        step = {"id": "a", "prompt": "do {{nope}}"}
        fails("step a prompt: {{nope}} is not a built-in value or a parameter", seq_of(step))
        fails("instructions: {{nope}}", seq_of({"id": "a", "run": "true"}, instructions="x {{nope}}"))
        fails("step a system: {{nope}}", seq_of({"id": "a", "prompt": "p", "system": "{{nope}}"}))
        fails("step a env K: {{nope}}", seq_of({"id": "a", "run": "true", "env": {"K": "{{nope}}"}}))

    def test_built_ins_and_params_are_known(self):
        runner.validate(seq_of({"id": "a", "prompt": "{{brief}} {{target}} {{run_dir}} {{step}} {{attempt}} {{mode}}"},
                               params={"mode": "x"}, instructions="{{mode}} {{brief}}"))


class TestWhen(unittest.TestCase):
    NAMES = {"mode", "n"}

    def ok(self, cond):
        variants.check_when(cond, self.NAMES, "s")

    def bad(self, cond, text):
        with self.assertRaises(ValueError) as ctx:
            variants.check_when(cond, self.NAMES, "s")
        self.assertIn(text, str(ctx.exception))

    def test_valid_forms(self):
        for cond in ({"param": "mode", "equals": "x"}, {"param": "mode", "not_equals": 3}, {"param": "mode", "in": ["a", 2]},
                     {"param": "n", "not_in": ["a"]}, {"bash": "test -f x"},
                     [{"param": "mode", "equals": "x"}, {"bash": "true"}]):
            self.ok(cond)

    def test_invalid_forms(self):
        self.bad({"param": "other", "equals": "x"}, "unknown parameter 'other'")
        self.bad({"param": "mode", "equals": "x", "in": ["a"]}, "one of equals")
        self.bad({"param": "mode"}, "one of equals")
        self.bad({"param": "mode", "equals": "x", "extra": 1}, "one of equals")
        self.bad({"bash": "x", "param": "mode"}, "just `bash: <command>`")
        self.bad({"bash": " "}, "just `bash: <command>`")
        self.bad({"param": "mode", "in": []}, "non-empty list")
        self.bad({"param": "mode", "in": "a"}, "non-empty list")
        self.bad({"param": "mode", "equals": [1]}, "plain value")
        self.bad([], "must not be empty")
        self.bad("mode", "condition mapping")

    def test_holds(self):
        params = {"mode": "full", "n": "3", "flag": "true"}
        never = mock.Mock(return_value=False)
        self.assertTrue(variants.holds({"param": "mode", "equals": "full"}, params, never))
        self.assertFalse(variants.holds({"param": "mode", "equals": "quick"}, params, never))
        self.assertTrue(variants.holds({"param": "mode", "not_equals": "quick"}, params, never))
        self.assertTrue(variants.holds({"param": "n", "equals": 3}, params, never))
        self.assertTrue(variants.holds({"param": "flag", "equals": True}, params, never))
        self.assertTrue(variants.holds({"param": "mode", "in": ["a", "full"]}, params, never))
        self.assertFalse(variants.holds({"param": "mode", "not_in": ["full"]}, params, never))
        never.assert_not_called()
        self.assertTrue(variants.holds(None, params, never))
        self.assertTrue(variants.holds({"bash": "x"}, params, lambda cmd: cmd == "x"))
        self.assertFalse(variants.holds([{"param": "mode", "equals": "full"}, {"bash": "x"}], params, never))
        self.assertTrue(variants.uses_shell([{"param": "mode", "equals": "a"}, {"bash": "x"}]))
        self.assertFalse(variants.uses_shell({"param": "mode", "equals": "a"}))

    def test_description_reads_like_a_sentence(self):
        self.assertEqual(variants.describe_when({"param": "mode", "not_in": ["a", "b"]}), "mode not in a, b")
        self.assertEqual(variants.describe_when({"param": "mode", "equals": True}), "mode equals true")
        self.assertEqual(variants.describe_when({"bash": "test -f x\nmore"}), "`test -f x` succeeds")
        self.assertIn(" and ", variants.describe_when([{"bash": "a"}, {"bash": "b"}]))


class TestOverrides(unittest.TestCase):
    BASE = {"name": "t", "budget_usd": 6, "steps": [{"id": "a", "skill": "seq-build", "model": "sonnet"},
                                                     {"id": "b.c", "run": "true", "retries": 1}]}

    def test_top_level_and_step_keys_keep_their_yaml_type(self):
        out = variants.apply_overrides(self.BASE, [
            "budget_usd=3", "model=opus", "instructions=be brief", "a/model=haiku", "b.c/retries=2",
            "a/allowed_tools=[Read, Bash]", "a/optional=true", "a/loop={max_iterations: 2}"])
        self.assertEqual((out["budget_usd"], out["model"], out["instructions"]), (3, "opus", "be brief"))
        self.assertEqual(out["steps"][0]["model"], "haiku")
        self.assertEqual(out["steps"][1]["retries"], 2)
        self.assertEqual(out["steps"][0]["allowed_tools"], ["Read", "Bash"])
        self.assertIs(out["steps"][0]["optional"], True)
        self.assertEqual(out["steps"][0]["loop"], {"max_iterations": 2})
        self.assertEqual(self.BASE["steps"][0]["model"], "sonnet")
        self.assertEqual(self.BASE["budget_usd"], 6)

    def test_nothing_to_set_returns_the_same_sequence(self):
        self.assertIs(variants.apply_overrides(self.BASE, None), self.BASE)

    def test_bad_overrides(self):
        for item, text in (
            ("budget", "must look like NAME=VALUE"),
            ("name=x", "use one of budget_usd, max_retries, model, instructions, max_parallel, or STEP/KEY (use --param"),
            ("params.x=1", "use --param for parameters"),
            ("zz/model=x", "no step zz; steps: a, b.c"),
            ("a/skill=x", "cannot be set from the command line"),
            ("a/gate=x", "cannot be set from the command line"),
            ("b.c/run=rm", "cannot be set from the command line"),
            ("budget_usd=", "the value is empty"),
            ("a/allowed_tools=[unclosed", "cannot read the value"),
        ):
            with self.subTest(item=item), self.assertRaises(ValueError) as ctx:
                variants.apply_overrides(self.BASE, [item])
            self.assertIn(text, str(ctx.exception))

    def test_an_override_is_validated_like_the_file(self):
        out = variants.apply_overrides(seq_of({"id": "a", "run": "true"}), ["a/retries=-1"])
        fails("`retries`", out)
        out = variants.apply_overrides(seq_of({"id": "a", "prompt": "x"}), ["a/effort=huge"])
        fails("`effort`", out)


class TestDefaults(unittest.TestCase):
    def test_defaults_fill_only_what_a_step_does_not_set(self):
        seq = seq_of({"id": "c", "prompt": "x", "model": "opus"}, {"id": "k", "skill": "seq-build"},
                     {"id": "r", "run": "true"}, {"id": "w", "wait": "approval"},
                     defaults={"model": "haiku", "max_turns": 7, "timeout_min": 3, "retries": 1, "env": {"A": "1"},
                               "effort": "low", "disallowed_tools": ["Bash(curl:*)"], "allowed_tools": ["Read"]}, model="sonnet")
        out = variants.prepare(seq)
        c, k, r, w = out["steps"]
        self.assertEqual((c["model"], k["model"]), ("opus", "haiku"))
        self.assertEqual((k["max_turns"], k["timeout_min"], k["effort"]), (7, 3, "low"))
        self.assertEqual(k["disallowed_tools"], ["Bash(curl:*)"])
        self.assertEqual((r["timeout_min"], r["retries"], r["env"]), (3, 1, {"A": "1"}))
        self.assertNotIn("model", r)
        self.assertNotIn("max_turns", r)
        self.assertEqual(set(w), {"id", "wait"})
        self.assertNotIn("max_turns", seq["steps"][1])
        runner.validate(out)

    def test_defaults_win_over_the_top_level_model_and_the_step_wins_over_both(self):
        seq = seq_of({"id": "a", "skill": "x"}, {"id": "b", "skill": "x", "model": "opus"}, defaults={"model": "haiku"}, model="sonnet")
        a, b = variants.prepare(seq)["steps"]
        self.assertEqual((a["model"], b["model"]), ("haiku", "opus"))

    def test_bad_defaults(self):
        for defaults in ({"gate": []}, {"skill": "x"}, ["model"], "model"):
            with self.subTest(defaults=defaults), self.assertRaises(ValueError) as ctx:
                variants.prepare(seq_of({"id": "a", "skill": "x"}, defaults=defaults))
            self.assertIn("`defaults` must be a mapping with keys from", str(ctx.exception))

    def test_a_default_that_does_not_fit_is_caught_by_validation(self):
        fails("`effort`", variants.prepare(seq_of({"id": "a", "prompt": "x"}, defaults={"effort": "huge"})))


class TestSetValuesAreChecked(CommandCase):
    def refuse(self, *sets, steps=None):
        path = self.base / "s.yaml"
        path.write_text(yaml.safe_dump({"name": "s", "steps": steps or [{"id": "a", "prompt": "x"}]}))
        err = io.StringIO()
        argv = ["run", str(path), "b", "--target", str(self.target)]
        for item in sets:
            argv += ["--set", item]
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = runner.main(argv)
        self.assertEqual(code, 2, sets)
        self.assertIn("error:", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        self.assertFalse(self.target.exists(), sets)

    def test_a_bad_set_value_exits_2_before_any_folder_exists(self):
        for item in ("budget_usd=abc", "budget_usd=-1", "budget_usd=true", "budget_usd=.nan", "budget_usd=.inf", "max_retries=abc",
                     "model=3", "a/model=[x]", "a/max_budget_usd=abc", "a/allowed_tools=Read", "a/allowed_tools=[1, 2]",
                     "a/loop=3", "a/loop={max_iterations: abc}", "a/max_turns=0"):
            with self.subTest(item=item):
                self.refuse(item)

    def test_a_good_set_value_is_accepted(self):
        path = self.base / "s.yaml"
        path.write_text(yaml.safe_dump({"name": "s", "steps": [{"id": "a", "run": "true"}]}))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(runner.main(["run", str(path), "b", "--target", str(self.target), "--set", "budget_usd=2.5",
                                          "--set", "a/retries=1"]), 0)


class TestPromptFiles(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.gettempdir()) / "sequences-tests" / uuid.uuid4().hex
        (self.base / "home" / "prompts").mkdir(parents=True)
        (self.base / "seqdir").mkdir()
        patcher = mock.patch.dict(os.environ, {"SEQUENCES_HOME": str(self.base / "home")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def prep(self, step, base=None):
        return variants.prepare(seq_of(dict({"id": "a"}, **step)), base)["steps"][0]

    def test_found_in_the_content_homes_prompts_folder(self):
        (self.base / "home" / "prompts" / "review.md").write_text("Review {{brief}}\n")
        self.assertEqual(self.prep({"prompt_file": "review.md"})["prompt"], "Review {{brief}}\n")

    def test_found_next_to_the_sequence_file(self):
        (self.base / "seqdir" / "local.md").write_text("local text")
        self.assertEqual(self.prep({"prompt_file": "local.md"}, self.base / "seqdir")["prompt"], "local text")

    def test_the_home_wins_over_the_folder_next_to_the_file(self):
        (self.base / "home" / "prompts" / "x.md").write_text("home")
        (self.base / "seqdir" / "x.md").write_text("beside")
        self.assertEqual(self.prep({"prompt_file": "x.md"}, self.base / "seqdir")["prompt"], "home")

    def test_subfolders_are_fine(self):
        (self.base / "home" / "prompts" / "sub").mkdir()
        (self.base / "home" / "prompts" / "sub" / "p.md").write_text("deep")
        self.assertEqual(self.prep({"prompt_file": "sub/p.md"})["prompt"], "deep")

    def test_refused_inputs(self):
        (self.base / "home" / "prompts" / "empty.md").write_text("  \n")
        (self.base / "home" / "prompts" / "ok.md").write_text("ok")
        for step, text in (
            ({"prompt_file": "nope.md"}, "prompt file nope.md not found"),
            ({"prompt_file": "/etc/hostname"}, "relative path without .."),
            ({"prompt_file": "../x.md"}, "relative path without .."),
            ({"prompt_file": "sub/../../x.md"}, "relative path without .."),
            ({"prompt_file": ""}, "must be a file name"),
            ({"prompt_file": 5}, "must be a file name"),
            ({"prompt_file": "empty.md"}, "is empty"),
            ({"prompt_file": "ok.md", "prompt": "both"}, "both `prompt` and `prompt_file`"),
        ):
            with self.subTest(step=step), self.assertRaises(ValueError) as ctx:
                self.prep(step, self.base / "seqdir")
            self.assertIn(text, str(ctx.exception))

    def test_a_link_that_leaves_the_prompts_folder_is_refused(self):
        outside = self.base / "outside.md"
        outside.write_text("secret")
        (self.base / "home" / "prompts" / "link.md").symlink_to(outside)
        (self.base / "dir").mkdir()
        (self.base / "dir" / "p.md").write_text("secret")
        (self.base / "home" / "prompts" / "dirlink").symlink_to(self.base / "dir")
        for name in ("link.md", "dirlink/p.md"):
            with self.subTest(name=name), self.assertRaises(ValueError) as ctx:
                self.prep({"prompt_file": name})
            self.assertIn("leaves its folder", str(ctx.exception))

    def test_a_link_to_a_sibling_file_of_the_prompts_folder_is_refused_and_a_linked_prompts_folder_is_fine(self):
        (self.base / "home" / "config.json").write_text("{}")
        (self.base / "home" / "prompts" / "cfg.md").symlink_to("../config.json")
        with self.assertRaises(ValueError) as ctx:
            self.prep({"prompt_file": "cfg.md"})
        self.assertIn("leaves its folder", str(ctx.exception))
        shared = self.base / "dotfiles" / "prompts"
        shared.mkdir(parents=True)
        (shared / "s.md").write_text("shared text")
        moved = self.base / "home2"
        moved.mkdir()
        (moved / "prompts").symlink_to(shared)
        with mock.patch.dict(os.environ, {"SEQUENCES_HOME": str(moved)}):
            self.assertEqual(self.prep({"prompt_file": "s.md"})["prompt"], "shared text")

    def test_a_link_inside_the_folder_is_fine(self):
        (self.base / "home" / "prompts" / "real.md").write_text("fine")
        (self.base / "home" / "prompts" / "alias.md").symlink_to(self.base / "home" / "prompts" / "real.md")
        self.assertEqual(self.prep({"prompt_file": "alias.md"})["prompt"], "fine")

    def test_a_binary_or_oversized_file_names_itself_in_the_error(self):
        (self.base / "home" / "prompts" / "bad.md").write_bytes(b"\xff\xfe")
        (self.base / "home" / "prompts" / "big.md").write_text("x" * (variants.MAX_PROMPT_BYTES + 1))
        for name, text in (("bad.md", "cannot read prompt file bad.md"), ("big.md", "prompt file big.md is over 100 KB")):
            with self.subTest(name=name), self.assertRaises(ValueError) as ctx:
                self.prep({"prompt_file": name})
            self.assertIn(text, str(ctx.exception))
        (self.base / "home" / "prompts" / "adir").mkdir()
        with self.assertRaises(ValueError):
            self.prep({"prompt_file": "adir"})

    def test_a_prompt_file_makes_a_valid_prompt_step(self):
        (self.base / "home" / "prompts" / "p.md").write_text("do it")
        runner.validate(variants.prepare(seq_of({"id": "a", "prompt_file": "p.md"})))


class TestValidation(unittest.TestCase):
    def test_a_prompt_alone_is_a_claude_step_and_a_skill_may_carry_one(self):
        runner.validate(seq_of({"id": "a", "prompt": "do x"}, {"id": "b", "skill": "seq-build", "prompt": "extra"}))
        self.assertTrue(runner.is_claude({"id": "a", "prompt": "x"}))
        self.assertEqual(runner.kind_of({"id": "a", "prompt": "x"}), "claude")

    def test_every_step_still_needs_exactly_one_kind(self):
        text = "needs exactly one of `skill`, `prompt`, `wait`, `run` or `python`"
        fails(text, seq_of({"id": "a"}))
        fails(text, seq_of({"id": "a", "skill": "x", "run": "true"}))
        fails("only for Claude steps", seq_of({"id": "a", "run": "true", "prompt": "x"}))
        fails("only for Claude steps", seq_of({"id": "a", "wait": "approval", "prompt": "x"}))

    def test_claude_only_keys_are_refused_on_command_steps(self):
        for key, value in (("system", "s"), ("effort", "low"), ("disallowed_tools", ["Bash(x:*)"])):
            fails("Claude steps" if key != "system" else "only for Claude steps", seq_of({"id": "a", "run": "true", key: value}))

    def test_key_value_checks(self):
        fails("`prompt` must be non-empty", seq_of({"id": "a", "prompt": " "}))
        fails("`system` must be non-empty", seq_of({"id": "a", "prompt": "x", "system": 5}))
        fails("`effort`", seq_of({"id": "a", "prompt": "x", "effort": "turbo"}))
        fails("`disallowed_tools`", seq_of({"id": "a", "prompt": "x", "disallowed_tools": "Bash"}))
        fails("`disallowed_tools`", seq_of({"id": "a", "prompt": "x", "disallowed_tools": [""]}))
        fails("`env`", seq_of({"id": "a", "prompt": "x", "env": {"A": "1"}}))
        fails("`env`", seq_of({"id": "a", "run": "true", "env": {"SEQ_X": "1"}}))
        fails("`env`", seq_of({"id": "a", "run": "true", "env": {"1A": "1"}}))
        fails("`env`", seq_of({"id": "a", "run": "true", "env": {"A": [1]}}))
        fails("`env`", seq_of({"id": "a", "run": "true", "env": ["A=1"]}))
        fails("`optional`", seq_of({"id": "a", "run": "true", "optional": "yes"}))
        fails("not for approval steps", seq_of({"id": "a", "wait": "approval", "optional": True}))
        fails("`title`", seq_of({"id": "a", "run": "true", "title": 5}))
        fails("`instructions`", seq_of({"id": "a", "run": "true"}, instructions=" "))
        fails("unknown parameter", seq_of({"id": "a", "run": "true", "when": {"param": "x", "equals": "1"}}))

    def test_estimate_checks(self):
        for est in ({"minutes": -1}, {"minutes": True}, {"hours": 1}, {"cost_usd": "1"}, [1], {"tokens_in": float("inf")}):
            with self.subTest(est=est):
                fails("`estimate`", seq_of({"id": "a", "run": "true", "estimate": est}))
        runner.validate(seq_of({"id": "a", "run": "true", "estimate": {"minutes": 2, "tokens_in": 0, "tokens_out": 5, "cost_usd": 0.5}}))

    def test_good_values_pass(self):
        runner.validate(seq_of(
            {"id": "a", "prompt": "x", "system": "s", "effort": "xhigh", "disallowed_tools": ["Bash(curl:*)"], "title": "T",
             "optional": True, "when": {"param": "p", "equals": "1"}},
            {"id": "b", "run": "true", "env": {"A": "x", "B": 2, "C": True}}, params={"p": "1"}))

    def test_bad_values_are_refused_at_load_time_not_in_the_middle_of_a_run(self):
        one = {"id": "a", "prompt": "x"}
        for seq, text in (
            (seq_of(one, budget_usd="abc"), "`budget_usd` must be a positive number"),
            (seq_of(one, budget_usd=-1), "`budget_usd`"),
            (seq_of(one, budget_usd=0), "`budget_usd`"),
            (seq_of(one, budget_usd=True), "`budget_usd`"),
            (seq_of(one, budget_usd=float("nan")), "`budget_usd`"),
            (seq_of(one, budget_usd=float("inf")), "`budget_usd`"),
            (seq_of(one, max_retries=0), "`max_retries` must be a positive whole number"),
            (seq_of(one, max_retries=1.5), "`max_retries`"),
            (seq_of(one, max_retries="3"), "`max_retries`"),
            (seq_of(one, model=3), "`model` must be a non-empty name"),
            (seq_of(dict(one, model=["x"])), "step a: `model` must be a non-empty name"),
            (seq_of(dict(one, model=" ")), "step a: `model`"),
            (seq_of({"id": "a", "skill": ""}), "step a: `skill` must be a non-empty name"),
            (seq_of({"id": "a", "skill": 5}), "step a: `skill`"),
            (seq_of(dict(one, max_turns="x")), "step a: `max_turns` must be a positive whole number"),
            (seq_of(dict(one, max_turns=0)), "`max_turns`"),
            (seq_of(dict(one, max_budget_usd="x")), "step a: `max_budget_usd` must be a positive number"),
            (seq_of(dict(one, max_budget_usd=-2)), "`max_budget_usd`"),
            (seq_of(dict(one, allowed_tools="Read")), "step a: `allowed_tools` must be a non-empty list of tool names"),
            (seq_of(dict(one, allowed_tools=[1, 2])), "`allowed_tools`"),
            (seq_of(dict(one, allowed_tools=[""])), "`allowed_tools`"),
            (seq_of(dict(one, loop=3)), "step a: `loop` must be a mapping"),
            (seq_of(dict(one, loop={"max_iterations": "x"})), "`max_iterations` a positive whole number"),
            (seq_of(dict(one, loop={"max_iterations": 0})), "`loop`"),
        ):
            with self.subTest(text=text):
                fails(text, seq)

    def test_huge_numbers_and_empty_tool_lists_are_refused(self):
        one = {"id": "a", "prompt": "x"}
        fails("`budget_usd`", seq_of(one, budget_usd=10 ** 400))
        fails("`max_turns`", seq_of(dict(one, max_turns=10 ** 400)))
        fails("`max_budget_usd`", seq_of(dict(one, max_budget_usd=10 ** 400)))
        fails("`timeout_min`", seq_of({"id": "a", "run": "true", "timeout_min": 10 ** 30}))
        fails("at most 10080", seq_of(dict(one, timeout_min=10081)))
        fails("from 0 to 1000", seq_of({"id": "a", "run": "true", "retries": 1001}))
        fails("from 0 to 1000", seq_of({"id": "a", "run": "true", "retries": 10 ** 400}))
        fails("non-empty list of tool names", seq_of(dict(one, allowed_tools=[])))
        runner.validate(seq_of(dict(one, timeout_min=10080, max_turns=10 ** 6), budget_usd=1e12))
        runner.validate(seq_of({"id": "a", "run": "true", "retries": 1000, "timeout_min": 600}, budget_usd=1000))

    def test_ordinary_values_still_pass(self):
        runner.validate(seq_of({"id": "a", "skill": "seq-build", "model": "opus", "max_turns": 10, "max_budget_usd": 1.5,
                                "allowed_tools": ["Read", "Bash"], "loop": {"max_iterations": 4}},
                               budget_usd=2.5, max_retries=2, model="sonnet"))
        runner.validate(runner.load_sequence("build-app"))

    def test_a_bad_params_block_stops_validation(self):
        fails("must use letters", seq_of({"id": "a", "run": "true"}, params={"1x": 1}))


class TestRunWithVariants(CommandCase):
    def test_params_reach_command_steps_as_environment(self):
        steps = [{"id": "show", "run": 'echo "$SEQ_PARAM_MODE|$SEQ_PARAM_DEPTH|$SEQ_PARAM_FLAG"'}]
        code = self.run_seq(steps, params={"mode": "fast", "depth": 3, "flag": True}, extra=["--param", "mode=slow"])
        self.assertEqual(code, 0)
        self.assertEqual(self.output("show"), "slow|3|true\n")
        self.assertEqual(self.state["params"], {"mode": "slow", "depth": "3", "flag": "true"})

    def test_unknown_missing_and_bad_params_stop_the_run_before_anything_exists(self):
        steps = [{"id": "a", "run": "true"}]
        for kwargs, extra, text in (
            ({"params": {"m": "x"}}, ["--param", "zz=1"], "unknown parameter zz"),
            ({"params": {"m": None}}, [], "parameter m is required"),
            ({"params": {"m": {"default": "a", "choices": ["a"]}}}, ["--param", "m=b"], "not one of a"),
            ({}, ["--param", "bad"], "must look like NAME=VALUE"),
        ):
            with self.subTest(text=text):
                err = io.StringIO()
                path = self.base / "x.yaml"
                path.write_text(yaml.safe_dump({"name": "x", "steps": steps, **kwargs}))
                with contextlib.redirect_stderr(err):
                    code = runner.main(["run", str(path), "brief", "--target", str(self.target), *extra])
                self.assertEqual(code, 2)
                self.assertIn(text, err.getvalue())
                self.assertFalse(self.target.exists())

    def test_step_env_is_rendered_and_cannot_replace_seq_variables(self):
        steps = [{"id": "e", "run": 'echo "$GREETING|$SEQ_STEP"', "env": {"GREETING": "hi {{who}} on {{step}}", "SEQ_STEP": "x"}}]
        err = io.StringIO()
        path = self.base / "x.yaml"
        path.write_text(yaml.safe_dump({"name": "x", "steps": steps, "params": {"who": "Ann"}}))
        with contextlib.redirect_stderr(err):
            self.assertEqual(runner.main(["run", str(path), "b", "--target", str(self.target)]), 2)
        self.assertIn("`env`", err.getvalue())
        steps[0]["env"] = {"GREETING": "hi {{who}} on {{step}} for {{brief}}"}
        self.assertEqual(self.run_seq(steps, params={"who": "Ann"}, brief="the brief"), 0)
        self.assertEqual(self.output("e"), "hi Ann on e for the brief|e\n")

    def test_a_false_condition_skips_the_step_and_the_run_goes_on(self):
        steps = [{"id": "a", "run": "echo a"},
                 {"id": "b", "run": "echo b", "when": {"param": "mode", "equals": "full"}},
                 {"id": "c", "run": "echo c"}]
        self.assertEqual(self.run_seq(steps, params={"mode": "quick"}), 0)
        self.assertEqual([self.state["steps"][i]["status"] for i in "abc"], ["done", "skipped", "done"])
        self.assertEqual(self.state["steps"]["b"]["attempts"], 0)
        self.assertIn("step b skipped, its condition is not met", (self.run_dir / "changelog.md").read_text())
        self.assertIn("| b | skipped | 0 |", (self.run_dir / "summary.md").read_text())
        self.assertFalse((self.run_dir / "outputs" / "b.txt").exists())

    def test_a_true_condition_runs_the_step(self):
        steps = [{"id": "b", "run": "echo b", "when": {"param": "mode", "equals": "full"}}]
        self.assertEqual(self.run_seq(steps, params={"mode": "full"}, extra=["--param", "mode=full"]), 0)
        self.assertEqual(self.state["steps"]["b"]["status"], "done")

    def test_a_param_given_on_the_command_line_decides_the_condition(self):
        steps = [{"id": "b", "run": "echo b", "when": {"param": "mode", "in": ["full", "deep"]}}]
        self.run_seq(steps, params={"mode": "quick"}, extra=["--param", "mode=deep"])
        self.assertEqual(self.state["steps"]["b"]["status"], "done")

    def test_a_bash_condition_runs_in_the_target_with_the_run_environment(self):
        steps = [{"id": "a", "run": "touch marker"},
                 {"id": "yes", "run": "echo yes", "when": {"bash": "test -f marker && test -n \"$SEQ_RUN_DIR\""}},
                 {"id": "no", "run": "echo no", "when": {"bash": "test -f missing"}},
                 {"id": "par", "run": "echo par", "when": {"bash": 'test "$SEQ_PARAM_M" = x'}}]
        self.assertEqual(self.run_seq(steps, params={"m": "x"}), 0)
        self.assertEqual([self.state["steps"][i]["status"] for i in ("yes", "no", "par")], ["done", "skipped", "done"])

    def test_all_conditions_in_a_list_must_hold(self):
        steps = [{"id": "a", "run": "echo", "when": [{"param": "m", "equals": "x"}, {"bash": "false"}]}]
        self.run_seq(steps, params={"m": "x"})
        self.assertEqual(self.state["steps"]["a"]["status"], "skipped")

    def test_a_condition_that_cannot_run_counts_as_false(self):
        (self.base / "brief.md").write_text("b\n")
        step, state = {"id": "a", "when": {"bash": "true"}}, {"target": str(self.base)}
        with mock.patch.object(runner.subprocess, "Popen", side_effect=OSError("no bash")):
            self.assertFalse(runner.condition_ok(step, state, self.base))
        self.assertTrue(runner.condition_ok(step, state, self.base))

    def test_a_condition_that_runs_too_long_is_killed_with_its_children(self):
        (self.base / "brief.md").write_text("b\n")
        pidfile = self.base / "child.pid"
        step = {"id": "a", "when": {"bash": f"sleep 300 & echo $! > {pidfile}; wait"}}
        real = runner.subprocess.Popen

        def quick(*args, **kw):
            proc = real(*args, **kw)
            real_wait = proc.wait
            proc.wait = lambda timeout=None: real_wait(timeout=1)
            return proc
        with mock.patch.object(runner.subprocess, "Popen", quick):
            self.assertFalse(runner.condition_ok(step, {"target": str(self.base)}, self.base))
        pid = int(pidfile.read_text())
        import time
        time.sleep(0.3)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_an_optional_step_that_fails_is_skipped_and_the_run_finishes(self):
        steps = [{"id": "nice", "run": "exit 3", "optional": True}, {"id": "after", "run": "echo after"}]
        self.assertEqual(self.run_seq(steps), 0)
        self.assertEqual(self.state["status"], "done")
        self.assertEqual([self.state["steps"][i]["status"] for i in ("nice", "after")], ["skipped", "done"])
        self.assertIn("optional step nice used its attempts and was skipped", (self.run_dir / "changelog.md").read_text())
        self.assertEqual(self.state["last_failure"], "")

    def test_a_required_step_that_fails_still_blocks(self):
        steps = [{"id": "must", "run": "exit 3"}, {"id": "after", "run": "echo after"}]
        self.assertEqual(self.run_seq(steps), 1)
        self.assertEqual(self.state["status"], "blocked")

    def test_an_optional_step_gets_all_its_attempts_first(self):
        steps = [{"id": "nice", "run": "echo x >> tries; exit 1", "optional": True, "retries": 2}]
        self.assertEqual(self.run_seq(steps), 0)
        self.assertEqual((self.target / "tries").read_text().count("x"), 3)

    def test_set_overrides_a_step_key_and_is_remembered_for_resume(self):
        steps = [{"id": "a", "run": "echo a"}, {"id": "ok", "wait": "approval"},
                 {"id": "post", "run": 'echo "$X"', "env": {"X": "from file"}}]
        code = self.run_seq(steps, extra=["--set", 'post/env={"X": "from set"}'])
        self.assertEqual(code, 3)
        self.assertEqual(self.state["sets"], ['post/env={"X": "from set"}'])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(runner.sys, "stdin", io.StringIO("")):
            self.assertEqual(runner.main(["resume", str(self.run_dir), "--approve"]), 0)
        self.assertEqual((self.run_dir / "outputs" / "post.txt").read_text(), "from set\n")

    def test_a_bad_set_stops_the_run_before_anything_exists(self):
        err = io.StringIO()
        path = self.base / "x.yaml"
        path.write_text("name: x\nsteps:\n  - {id: a, run: 'true'}\n")
        with contextlib.redirect_stderr(err):
            self.assertEqual(runner.main(["run", str(path), "b", "--target", str(self.target), "--set", "a/skill=x"]), 2)
        self.assertIn("cannot be set from the command line", err.getvalue())
        self.assertFalse(self.target.exists())

    def test_params_survive_resume_and_new_params_get_their_defaults(self):
        steps = [{"id": "ok", "wait": "approval"}, {"id": "post", "run": 'echo "$SEQ_PARAM_A|$SEQ_PARAM_B"'}]
        self.run_seq(steps, params={"a": "x"}, extra=["--param", "a=given"])
        path = self.base / "cmds.yaml"
        path.write_text(yaml.safe_dump({"name": "cmds", "steps": steps, "params": {"a": "x", "b": "new"}}))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.main(["resume", str(self.run_dir), "--approve"]), 0)
        self.assertEqual((self.run_dir / "outputs" / "post.txt").read_text(), "given|new\n")
        self.assertEqual(json.loads((self.run_dir / "run.json").read_text())["params"], {"a": "given", "b": "new"})

    def test_a_required_param_added_after_the_run_began_is_an_error_on_resume(self):
        steps = [{"id": "ok", "wait": "approval"}, {"id": "post", "run": "true"}]
        self.run_seq(steps)
        path = self.base / "cmds.yaml"
        path.write_text(yaml.safe_dump({"name": "cmds", "steps": steps, "params": {"need": None}}))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(runner.main(["resume", str(self.run_dir), "--approve"]), 2)
        self.assertIn("parameter need is required", err.getvalue())

    def test_hand_edited_params_and_sets_in_run_json_are_clean_errors(self):
        steps = [{"id": "ok", "wait": "approval"}, {"id": "post", "run": "true"}]
        self.run_seq(steps)
        for key, bad in (("params", {"a": 1}), ("params", ["a"]), ("sets", "x"), ("sets", [1])):
            with self.subTest(key=key, bad=bad):
                state = json.loads((self.run_dir / "run.json").read_text())
                state[key] = bad
                (self.run_dir / "run.json").write_text(json.dumps(state))
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(runner.main(["resume", str(self.run_dir), "--approve"]), 2)
                self.assertIn("error:", err.getvalue())
                self.assertNotIn("Traceback", err.getvalue())
                state[key] = [] if key == "sets" else {}
                (self.run_dir / "run.json").write_text(json.dumps(state))

    def test_list_names_the_parameters(self):
        home = self.base / "home"
        (home / "sequences").mkdir(parents=True)
        (home / "sequences" / "p.yaml").write_text(yaml.safe_dump({"name": "p", "params": {"mode": "x", "n": 1}, "steps": [{"id": "a", "run": "true"}]}))
        (home / "sequences" / "q.yaml").write_text(yaml.safe_dump({"name": "q", "params": {"1x": 1}, "steps": [{"id": "a", "run": "true"}]}))
        with mock.patch.dict(os.environ, {"SEQUENCES_HOME": str(home)}):
            text = runner.list_sequences()
        self.assertIn("p: [runs commands] [params: mode, n]", text)
        self.assertIn("q: [runs commands]\n", text + "\n")


class TestClaudeStepVariants(RunnerCase):
    def go(self, steps, *extra, scenario=None, **top):
        path = self.base / "v.yaml"
        path.write_text(yaml.safe_dump({"name": "v", "steps": steps, **top}))
        (self.base / "scenario.json").write_text(json.dumps(scenario or {}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = runner.main(["run", str(path), "write about cats", "--target", str(self.target), *extra])
        self.run_dir = next((self.target / ".sequence" / "runs").iterdir())
        return code

    def test_a_prompt_step_sends_its_own_text_and_needs_no_skill_marker(self):
        code = self.go([{"id": "ask", "prompt": "Summarize: {{brief}}. Style: {{style}}. Step {{step}}, try {{attempt}}."}],
                       "--param", "style=terse", params={"style": "plain"}, scenario={"ask": [{"marker": False}]})
        self.assertEqual(code, 0)
        prompt = self.calls()[0]["prompt"]
        self.assertTrue(prompt.startswith("STEP ask attempt 1. Do this:\nSummarize: write about cats. Style: terse. Step ask, try 1."))
        self.assertNotIn("/sequences:", prompt)
        self.assertIn("PARAM style: terse", prompt)
        self.assertIn(f"RUN_DIR: {self.run_dir}", prompt)

    def test_a_prompt_starting_with_a_dash_or_slash_cannot_be_read_as_a_flag_or_command(self):
        for text in ("- list things", "/exit", "--help"):
            self.go([{"id": "ask", "prompt": text}], scenario={"ask": [{}]})
            prompt = self.calls()[-1]["prompt"]
            self.assertTrue(prompt.startswith("STEP ask"))
            self.assertIn(text, prompt)
            (self.target / ".sequence" / "runs" / self.run_dir.name).rename(self.target / ".sequence" / f"old{len(text)}")

    def test_a_skill_step_gets_instructions_and_its_own_prompt_after_the_skill_line(self):
        steps = [{"id": "build", "skill": "seq-build", "prompt": "Also add {{topic}}."}]
        self.go(steps, "--param", "topic=tests", instructions="House rule: {{brief}}", params={"topic": "x"},
                scenario={"build": [{"commit": False}]})
        prompt = self.calls()[0]["prompt"]
        self.assertTrue(prompt.startswith("/sequences:seq-build step=build attempt=1\n"))
        self.assertIn("ADDITIONAL INSTRUCTIONS:\nHouse rule: write about cats\n\nAlso add tests.\n", prompt)

    def test_instructions_reach_a_prompt_step_as_general_instructions(self):
        self.go([{"id": "ask", "prompt": "Do it"}], instructions="Be brief.", scenario={"ask": [{}]})
        self.assertIn("GENERAL INSTRUCTIONS:\nBe brief.\n", self.calls()[0]["prompt"])

    def test_effort_system_and_extra_denials_reach_the_claude_command(self):
        steps = [{"id": "ask", "prompt": "Do it", "effort": "high", "system": "You are {{step}} for {{brief}}.",
                  "disallowed_tools": ["Bash(curl:*)", "WebFetch"], "allowed_tools": ["Read"]}]
        self.go(steps, scenario={"ask": [{}]})
        argv = self.calls()[0]["argv"]
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        self.assertEqual(argv[argv.index("--append-system-prompt") + 1], "You are ask for write about cats.")
        denied = argv[argv.index("--disallowedTools") + 1:]
        self.assertEqual(denied[:5], runner.DEFAULT_DENY)
        self.assertEqual(denied[5:], ["Bash(curl:*)", "WebFetch"])
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "Read")

    def test_no_effort_or_system_flags_unless_asked(self):
        self.go([{"id": "ask", "prompt": "Do it"}], scenario={"ask": [{}]})
        argv = self.calls()[0]["argv"]
        self.assertNotIn("--effort", argv)
        self.assertNotIn("--append-system-prompt", argv)
        self.assertEqual(argv[argv.index("--disallowedTools") + 1:], runner.DEFAULT_DENY)

    def test_a_prompt_step_with_no_gate_fails_when_the_call_does_not_succeed(self):
        for number, act in enumerate(({"raw": "Not logged in. Please run /login"}, {"subtype": "error_during_execution"},
                                      {"subtype": "error_max_turns"}, {"subtype": "success", "is_error": True,
                                                                       "result": "Invalid API key. Please run /login"})):
            with self.subTest(act=act):
                self.target = self.base / f"app{number}"
                code = self.go([{"id": "a", "prompt": "write note.txt"}], scenario={"a": [act]})
                self.assertEqual(code, 1)
                state = json.loads((self.run_dir / "run.json").read_text())
                self.assertEqual(state["status"], "blocked")
                self.assertEqual(state["steps"]["a"]["attempts"], 3)
                self.assertRegex((self.run_dir / "errors.md").read_text(), r"\[claude\] step (ended with|reported an error)")

    def test_an_error_result_fails_a_prompt_step_even_with_a_passing_gate_and_a_gated_optional_step_is_skipped(self):
        steps = [{"id": "a", "prompt": "x", "gate": [{"bash": "true"}], "loop": {"max_iterations": 2}, "optional": True},
                 {"id": "b", "run": "echo after"}]
        code = self.go(steps, scenario={"a": [{"subtype": "success", "is_error": True, "result": "Invalid API key"}]})
        self.assertEqual(code, 0)
        state = json.loads((self.run_dir / "run.json").read_text())
        self.assertEqual((state["steps"]["a"]["status"], state["steps"]["a"]["attempts"]), ("skipped", 2))
        self.assertIn("step reported an error: Invalid API key", (self.run_dir / "errors.md").read_text())

    def test_a_prompt_step_with_no_gate_passes_when_the_call_succeeds(self):
        self.assertEqual(self.go([{"id": "a", "prompt": "say hi"}], scenario={"a": [{}]}), 0)

    def test_a_skill_step_keeps_its_old_rule_that_the_gates_decide(self):
        self.assertEqual(self.go([{"id": "build", "skill": "seq-build"}], scenario={"build": [{"subtype": "error_max_turns"}]}), 0)

    def test_a_prompt_step_gets_a_clear_failure_when_the_prompt_is_too_long_for_the_command_line(self):
        code = self.go([{"id": "a", "prompt": "x"}], "--param", "big=" + "y" * 400_000, params={"big": ""},
                       scenario={"a": [{}]})
        self.assertEqual(code, 1)
        self.assertIn("could not start claude", (self.run_dir / "errors.md").read_text())

    def test_a_prompt_step_still_runs_its_gates(self):
        steps = [{"id": "ask", "prompt": "Write out.txt", "gate": [{"files": ["out.txt"]}], "loop": {"max_iterations": 2}}]
        code = self.go(steps, scenario={"ask": [{"run_files": {"other.txt": "x"}}, {"run_files": {"out.txt": "x"}}]})
        self.assertEqual(code, 0)
        self.assertEqual(len(self.calls()), 2)
        self.assertIn("PREVIOUS FAILURES", self.calls()[1]["prompt"])

    def test_defaults_apply_to_prompt_steps_and_the_model_override_still_wins(self):
        steps = [{"id": "ask", "prompt": "x"}]
        self.go(steps, defaults={"model": "opus", "effort": "low"}, scenario={"ask": [{}]})
        argv = self.calls()[0]["argv"]
        self.assertEqual((argv[argv.index("--model") + 1], argv[argv.index("--effort") + 1]), ("opus", "low"))

    def test_set_changes_the_model_of_one_step(self):
        self.go([{"id": "ask", "prompt": "x", "model": "sonnet"}], "--set", "ask/model=haiku", scenario={"ask": [{}]})
        argv = self.calls()[0]["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "haiku")

    def test_tokens_and_time_are_recorded_per_step_and_summed_in_the_summary(self):
        self.go([{"id": "ask", "prompt": "x"}], scenario={"ask": [{"usage": {
            "input_tokens": 5, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 900, "output_tokens": 40}}]})
        state = json.loads((self.run_dir / "run.json").read_text())
        st = state["steps"]["ask"]
        self.assertEqual((st["tokens_in"], st["tokens_out"]), (1005, 40))
        self.assertGreaterEqual(st["seconds"], 0)
        self.assertRegex((self.run_dir / "summary.md").read_text(), r"Used: \d+ s, 1k tokens in, 40 out")

    def test_a_claude_binary_is_needed_for_a_prompt_step(self):
        with mock.patch.dict(os.environ, {"SEQUENCE_CLAUDE_BIN": "/nonexistent/claude"}):
            err = io.StringIO()
            path = self.base / "v.yaml"
            path.write_text(yaml.safe_dump({"name": "v", "steps": [{"id": "ask", "prompt": "x"}]}))
            with contextlib.redirect_stderr(err):
                self.assertEqual(runner.main(["run", str(path), "b", "--target", str(self.target)]), 2)
        self.assertIn("claude binary not found", err.getvalue())

    def test_token_counts_cope_with_odd_usage(self):
        for usage in (None, [], {"input_tokens": "x", "output_tokens": True, "cache_read_input_tokens": -4},
                      {"input_tokens": float("inf")}):
            self.assertEqual(runner.token_counts({"usage": usage}), (0, 0))
        self.assertEqual(runner.token_counts({}), (0, 0))
        self.assertEqual(runner.token_counts({"usage": {"input_tokens": 2.0, "cache_creation_input_tokens": 3, "output_tokens": 4}}), (5, 4))


class TestPromptFileRun(RunnerCase):
    def test_a_prompt_file_in_the_home_is_sent_with_its_templates_filled(self):
        home = self.base / "home"
        (home / "prompts").mkdir(parents=True)
        (home / "prompts" / "ask.md").write_text("Write about {{brief}} in {{lang}}.\n")
        path = self.base / "v.yaml"
        path.write_text(yaml.safe_dump({"name": "v", "params": {"lang": "Czech"}, "steps": [{"id": "ask", "prompt_file": "ask.md"}]}))
        (self.base / "scenario.json").write_text(json.dumps({"ask": [{}]}))
        with mock.patch.dict(os.environ, {"SEQUENCES_HOME": str(home)}), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(runner.main(["run", str(path), "cats", "--target", str(self.target)]), 0)
        self.assertIn("Write about cats in Czech.", self.calls()[0]["prompt"])


class TestReferenceExamples(unittest.TestCase):
    REF = (content.REPO / "docs" / "REFERENCE.md").read_text()

    def test_every_example_in_the_variations_section_is_a_valid_sequence(self):
        import re
        section = self.REF.split("## Prompt steps, parameters and other variations")[1].split("\n## ")[0]
        home = Path(tempfile.gettempdir()) / "sequences-tests" / uuid.uuid4().hex
        (home / "prompts").mkdir(parents=True)
        (home / "prompts" / "review.md").write_text("Review the code.\n")
        found = []
        with mock.patch.dict(os.environ, {"SEQUENCES_HOME": str(home)}):
            for block in re.findall(r"```yaml\n(.*?)```", section, re.S):
                data = yaml.safe_load(block)
                if isinstance(data, dict) and "steps" in data:
                    seq = variants.prepare(data)
                    runner.validate(seq)
                    variants.resolve_params(seq, ["detail=sales"] if "detail" in (seq.get("params") or {}) else None)
                    found.append(data["name"])
        self.assertEqual(found, ["summarize", "report", "maybe-lint", "build-and-review", "fetch-and-explain"])

    def test_the_reference_names_every_new_key_and_flag(self):
        for word in ("params", "defaults", "instructions", "prompt_file", "system", "effort", "disallowed_tools", "env", "when",
                     "optional", "title", "estimate", "--param", "--set", "sequence plan", "history.jsonl", "plan.md"):
            self.assertIn(word, self.REF)
        for key in variants.STEP_SETTABLE:
            self.assertIn(f"`{key}`", self.REF)
        for key in variants.TOP_SETTABLE:
            self.assertIn(f"`{key}`", self.REF)

    def test_the_settable_keys_in_the_docs_match_the_code(self):
        section = self.REF.split("### Overrides on the command line")[1].split("\n### ")[0]
        listed = section.split("`STEP/KEY=VALUE` sets a key of one step:")[1].split(".")[0]
        names = set(__import__("re").findall(r"`(\w+)`", listed))
        self.assertEqual(names, set(variants.STEP_SETTABLE))


if __name__ == "__main__":
    unittest.main()
