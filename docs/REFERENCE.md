# sequences reference

The full manual: how the runner works, every option, the sequence file format, gates, the run folder and the safety model. For a short start, see the [README](../README.md). New to sequences? Run `./setup`, then follow the [tutorial](TUTORIAL.md). Release notes are in the [changelog](../CHANGELOG.md).

Version 0.8.0, one shipped sequence (`build-app`), verified with live runs. See [Limitations](#limitations).

## Contents

- [Why this exists](#why-this-exists)
- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Install](#install)
- [Quick start](#quick-start)
- [Where your sequences live](#where-your-sequences-live)
- [Your defaults (config.json)](#your-defaults-configjson)
- [Setup wizard](#setup-wizard)
- [Use it from inside Claude Code](#use-it-from-inside-claude-code)
- [CLI reference](#cli-reference)
- [The build-app sequence](#the-build-app-sequence)
- [Writing a sequence](#writing-a-sequence)
- [Command and code steps](#command-and-code-steps)
- [Prompt steps, parameters and other variations](#prompt-steps-parameters-and-other-variations)
- [Parallel steps](#parallel-steps)
- [Interactive steps](#interactive-steps)
- [Machine limits](#machine-limits)
- [Checks before a run](#checks-before-a-run)
- [The plan before a run](#the-plan-before-a-run)
- [Gates](#gates)
- [Checklists](#checklists)
- [Step skills](#step-skills)
- [Run folder](#run-folder)
- [Budget and cost](#budget-and-cost)
- [Timed runs and usage limits](#timed-runs-and-usage-limits)
- [Safety model](#safety-model)
- [Testing](#testing)
- [Measured behaviour of claude -p](#measured-behaviour-of-claude--p)
- [Limitations](#limitations)
- [Roadmap](#roadmap)
- [Repository layout](#repository-layout)
- [License](#license)

## Why this exists

Asking one long Claude session to "build an app" has predictable failure modes: the context fills with its own history, the model marks its own work as done, a skipped requirement is never noticed, and cost is unbounded. Sequences address those directly:

| Problem | What sequences do about it |
|---|---|
| Context rot over a long session | Every step is a fresh `claude -p` call. State lives on disk, not in the conversation. |
| The builder grades its own work | The builder may only set `built`. A separate reviewer step, in a fresh context and on a different model tier, is the only one allowed to set `passes`. |
| "Done" is claimed, not proven | The runner runs the gate commands itself after every step. The model's own report is never trusted. |
| A skipped or forgotten step | A step must prove it loaded its skill (marker token check). Required output files must exist. |
| Runaway cost or endless loops | Per-call turn and dollar limits, a run budget, and attempt caps. When they run out the run stops as `blocked`. |
| Moving the goalposts | The spec and the test script are frozen after the spec step. A later step that edits them fails and the files are restored. |
| Irreversible actions | The run ends at an approval step for a human. Nothing in v0 deploys or pushes. |

A hook is not used as the hard gate on purpose. A Stop hook can be bypassed (a crashed or timed-out callback counts as allow), so the enforcement lives in the runner, outside the model.

## How it works

```
 sequence run build-app "brief" --target ./my-app
            |
            v
   +-------------------+     fresh `claude -p` call per step
   |  runner (Python)  | --------------------------------------+
   +-------------------+                                       |
            ^                                                  v
            |  gate results, state                    +------------------+
            |                                         |  step skill      |
   run folder on disk  <------ files, changelog ------|  (spec/build/    |
   (.sequence/runs/...)                               |   test)          |
                                                      +------------------+

 spec  ->  build  ->  test  ->  approve (human)
             ^          |
             +----------+   a failed test sends the run back to build
```

1. **One call per step.** Each step runs `claude -p --setting-sources project --plugin-dir <repo>/plugin`. Your user hooks, plugins and `CLAUDE.md` do not leak in. The prompt starts with `/sequences:<skill>`, so the step skill is named explicitly instead of hoping a description matches.
2. **Gates run after the call.** The runner runs the step's gates itself (see [Gates](#gates)).
3. **Retry with the failure attached.** A failed gate retries the step with the failure text in the prompt. Defaults: 3 attempts per step, 8 for the build loop. A failed `test` step goes back to `build` (`on_fail`). When attempts run out the run stops as `blocked` with the reason in `summary.md`.
4. **Resume.** `resume` continues a stopped run. A blocked run gets a fresh set of attempts for the stuck step. Attempt numbers keep counting up so old artifacts are never overwritten.
5. **Approval.** The `approve` step stops the run. With a terminal it asks `y/N`. Without one (a background shell, CI) it exits with code 3 and waits for `resume --approve`.

## Requirements

- Python 3.10 or newer
- [Claude Code](https://code.claude.com) CLI installed and logged in (the runner shells out to `claude`)
- `git` (the target project is made a git repo if it is not one yet)
- Linux or macOS with `bash` (gate commands and the generated `check.sh` are bash)
- One Python dependency: `pyyaml`

No API key is needed. The runner uses whatever login your `claude` CLI already has.

## Install

The short way is `./setup` (see [Setup wizard](#setup-wizard)). By hand:

```bash
git clone <this repository> ~/Projects/sequences
cd ~/Projects/sequences
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
./venv/bin/python -m sequence list
```

The runner finds `claude` on `PATH`, then falls back to the newest VS Code extension binary. Override with:

```bash
export SEQUENCE_CLAUDE_BIN=/path/to/claude
```

## Quick start

```bash
cd ~/Projects/sequences
./venv/bin/python -m sequence run build-app \
  "Build a Python CLI that converts temperatures between Celsius and Fahrenheit" \
  --target ~/Projects/temp-convert
```

The run takes roughly 5 to 15 minutes and, on the measured runs, cost about 0.7 to 1.2 USD in list-price terms (see [Budget and cost](#budget-and-cost)). It stops at the approval step:

```
Status: **awaiting_approval** (step approve needs a human)
Cost: $0.66 of $6.00

| Step | Status | Attempts | Cost |
|---|---|---|---|
| spec | done | 1 | $0.30 |
| build | done | 1 | $0.13 |
| test | done | 1 | $0.22 |
| approve | pending | 0 | $0.00 |

Features: 6 total, 6 built, 6 passing
```

Look at the result in the target folder and the run folder, then approve:

```bash
./venv/bin/python -m sequence resume ~/Projects/temp-convert/.sequence/runs/<run folder> --approve
```

## Where your sequences live

The runner code and the content you edit can live in different places. The editable parts are:

| Part | Folder in a content home | Bundled example in this repo |
|---|---|---|
| Sequence files | `sequences/<name>.yaml` | `sequences/` |
| Checklists | `checklists/<name>.yaml` | `checklists/` |
| Step skills (the shareable building blocks) | `blocks/` (a Claude Code plugin: `.claude-plugin/plugin.json` and `skills/<skill>/SKILL.md`) | `plugin/` |

A content home is any folder with that layout. The runner looks things up in the home first and falls back to the bundled examples, so it works with or without a home.

- `SEQUENCES_HOME=/path/to/home` selects a home. An empty value (`SEQUENCES_HOME=`) turns the home off and uses only the bundled examples.
- Without the variable the home is `~/.claude/sequences`, if that folder exists. This puts your sequences next to your other Claude Code skills and agents. It can be a symlink to a folder in a notes or dotfiles repository.
- A `blocks/` folder replaces the bundled `plugin/` as a whole when it contains `.claude-plugin/plugin.json`, so copy all the step skills you need into it.
- `python -m sequence list` prints where each sequence was found. A sequence with the same name in the home hides the bundled one.

To start your own home:

```bash
mkdir -p ~/.claude/sequences/{sequences,checklists}
cp sequences/build-app.yaml ~/.claude/sequences/sequences/
cp checklists/app-basics.yaml ~/.claude/sequences/checklists/
cp -r plugin ~/.claude/sequences/blocks
```

## Your defaults (config.json)

A `config.json` in the content home holds your own defaults. `./setup` writes it from your plan and usage level, and you can edit it by hand. Every key is optional, unknown keys are ignored, and a bad value stops the runner with `error: <path>: ...` (exit 2) before anything starts.

```json
{
  "pause_at": 80,
  "limit_buffer_min": 3,
  "budget_cap_usd": 5,
  "model_overrides": {"opus": "sonnet"}
}
```

| Key | Effect |
|---|---|
| `pause_at` | Default for `--pause-at`: percent of the 5-hour session at which a run waits for the reset before its next Claude call. `100` never pauses early. |
| `limit_buffer_min` | Default for `--limit-buffer`: minutes to wait after a usage limit resets. |
| `budget_cap_usd` | A sequence's own `budget_usd` is held under this number. An explicit `--budget` still wins, and `resume --budget` too. |
| `model_overrides` | Each step runs on the model on the right wherever its sequence names the model on the left. One lookup only, so `{"opus": "sonnet", "sonnet": "haiku"}` never turns opus into haiku. |

Command line options beat the file. `pause_at`, `limit_buffer_min` and `model_overrides` are copied into `run.json` when a run starts, so a resumed run keeps the values it began with and editing the file during a run changes nothing for that run. A bad file still stops `run` and `resume` at the start.

## Setup wizard

`./setup` in the repository root checks the machine, interviews you and installs what you choose. It uses only the Python standard library, so it works on a fresh clone before any dependency exists.

| Command | What it does |
|---|---|
| `./setup` | Checks the machine, then a menu: interview with Claude Code, interview with another AI, or plain questions in the terminal. |
| `./setup --check [--json]` | Only checks Python, bash, git, `claude`, pyyaml, tmux, your PATH and what is installed. Exit 1 if something required is missing. |
| `./setup --prompt` | Prints the interview prompt (`docs/setup-interview.md` plus the machine checks) for any AI tool. |
| `./setup --interview claude \| prompt \| terminal` | Skips the menu. |
| `./setup --answers FILE [--plan P] [--usage U] [--project DIR]` | Applies answers from a JSON file, without an interview. The three flags override the file. |
| `./setup --plan P --usage U --project DIR` | The same, with no file. |
| `--dry-run` | Shows the plan and changes nothing, also after an interview. |
| `--yes` | Applies without asking, also after an interview. Without a terminal and without `--yes` it prints the plan and exits 3. A failed dependency install stops the steps after it. Exit codes: 0 done, 1 a step failed, 2 bad input or cancelled, 3 not applied, 130 interrupted. |

The interview only collects answers. A fixed plan turns them into changes, shows each one first, and asks before it acts. Setup never overwrites a file it did not write. A file it wrote itself carries a stamp (`installed by sequences setup` plus a short digest, or `written_by` in `config.json`). A later run updates such a file only while its digest still matches, so a file you edited by hand is left alone and reported, and so is anything else that already exists. Appending the CLAUDE.md line never rewrites the rest of the file, and a new file is created only if it still does not exist when setup applies the plan.

| Answer key | Values (default first) | What it changes |
|---|---|---|
| `plan` | `unsure`, `pro`, `max5`, `max20`, `team`, `api` | `pause_at`, `budget_cap_usd` and `models` defaults |
| `usage` | `regular`, `light`, `heavy` | `budget_cap_usd` (x0.5, x1, x1.5) and `pause_at` (heavy: 5 lower, except `api`) |
| `project` | folder, or empty (default: where you ran setup, unless that is this repository) | where `launcher` and `claude_md` may live |
| `home` | `~/.claude/sequences`, a path, or `"skip"` | the content home. A path other than the default is exported as `SEQUENCES_HOME` by the launcher and the command |
| `samples` | `["build-app"]`, `"all"`, `"none"` | which bundled sequences (and all checklists) are copied into `home` |
| `copy_skills` | `false`, `true` | copies `plugin/` to `home/blocks` (the copy stops following updates) |
| `launcher` | `"user"`, `"project"`, `"skip"` | where the `/sequence` skill is installed |
| `claude_md` | `"project"` (with a project, else `"skip"`), `"user"`, `"skip"` | where the one-line rule is appended |
| `command` | `true`, `false` | the `sequence` command in `~/.local/bin` |
| `install_deps` | `true`, `false` | a `venv` here with pyyaml |
| `models` | from the plan; `"as-written"`, `"no-opus"`, `"cheap"` or a mapping | `model_overrides` |
| `pause_at`, `limit_buffer_min`, `budget_cap_usd` | numbers | override the profile numbers |

The profile numbers are starting points chosen by the author, not measured plan limits:

| Plan | `pause_at` | `budget_cap_usd` (regular use) | `models` |
|---|---|---|---|
| `pro` | 75 | 3 | `no-opus` |
| `max5` | 85 | 6 | `as-written` |
| `max20` | 90 | 10 | `as-written` |
| `team` | 85 | 6 | `as-written` |
| `api` | 100 (never) | 6 (real money) | `as-written` |
| `unsure` | 75 | 3 | `no-opus` |

Another AI tool only runs the interview. Sequences itself always calls `claude -p`.

## Use it from inside Claude Code

`entry/sequence/SKILL.md` is a thin `/sequence` slash command. It has `disable-model-invocation: true`, so Claude only runs it when you type it. Its whole job is to launch the runner and relay the summary. It never performs a step itself, never edits the target project, and never passes `--approve` without your reply.

`./setup` installs it for you with the runner command rewritten for your clone. By hand:

```bash
ln -s ~/Projects/sequences/entry/sequence ~/.claude/skills/sequence
```

If you cloned somewhere other than `~/Projects/sequences`, edit the runner command prefix at the top of `entry/sequence/SKILL.md`.

Optional but recommended: add one line to your global `~/.claude/CLAUDE.md` so multi-step jobs go through the runner instead of being improvised:

```
- Multi-step jobs that match a saved sequence (for example build-app) go through `/sequence run <name> "<brief>"`, never improvised step by step
```

Then in any Claude Code session:

```
/sequence list
/sequence run build-app "Build a todo CLI in Python" --target ~/Projects/todo
/sequence status <run folder>
/sequence resume <run folder>
```

Measured: a fresh `claude -p` session given `/sequence run ...` made two tool calls (start the runner, read its output), changed no project file and stopped at the approval prompt. Launcher cost was under one cent. The launcher does not guarantee behaviour on its own; the runner is what enforces it.

## CLI reference

```
python -m sequence --version
python -m sequence list
python -m sequence plan <name | path/to/file.yaml> ["<brief>"] [--param NAME=VALUE]... [--set [STEP/]KEY=VALUE]...
python -m sequence doctor <name | path/to/file.yaml> [--target DIR] [--param NAME=VALUE]...
python -m sequence run <name | path/to/file.yaml> "<brief>" --target <dir> [--budget USD]
                       [--param NAME=VALUE]... [--set [STEP/]KEY=VALUE]...
                       [--at TIME | --in DURATION] [--pause-at PERCENT] [--limit-buffer MIN] [--skip-checks] [--json]
python -m sequence status <run folder> [--json]
python -m sequence resume <run folder> [--approve | --reject] [--budget USD]
                          [--now | --at TIME | --in DURATION] [--pause-at PERCENT] [--limit-buffer MIN] [--json]
```

| Command | What it does |
|---|---|
| `list` | Prints the sequences in `sequences/`, marking those that run commands and naming their parameters. |
| `plan` | Prints the time, token and cost overview of a sequence without starting it. See [The plan before a run](#the-plan-before-a-run). |
| `--param`, `--set` | Parameters and one-run overrides. See [Prompt steps, parameters and other variations](#prompt-steps-parameters-and-other-variations). They are kept for `resume`. |
| `run` | Creates the target folder (and a git repo in it if needed), creates a run folder, executes the steps. `<name>` is a file in `sequences/` without `.yaml`, or a path to any sequence file. `--budget` overrides the sequence's `budget_usd`. |
| `status` | Prints `summary.md` of a run. |
| `resume` | Continues a run that stopped (blocked, interrupted or waiting for approval). `--approve` answers yes to the next approval step only; a later approval step waits again for its own yes. `--reject` answers no, and the run stops as blocked. `--budget` sets a new total budget, useful after a budget block. |
| `--at`, `--in`, `--now` | Timing of a start or a resume. See [Timed runs and usage limits](#timed-runs-and-usage-limits). |
| `--pause-at`, `--limit-buffer` | How the runner treats a nearly full or exhausted Claude usage window. Same section. Defaults can come from [config.json](#your-defaults-configjson). |
| `--json` | For `run` and `resume`: prints one JSON line when the run folder exists (`{"event": "started", "run_dir": ...}`), one with the plan (`{"event": "plan", "steps", "total", "low", "high", "worst_case_usd", "budget_usd", "basis", "notes"}`), one for every wait (`{"event": "waiting", "until", "reason"}`) and one at the end (`{"event": "finished", "status", "reason", "total_cost", "budget_usd", "exit"}`) instead of the summary. For `status`: the same fields from `run.json`, plus `wait_until` and `wait_reason` while a wait is pending. `exit` is `null` for a run that is still in progress (running or waiting). Made for programs that start runs, such as a scheduler. |

Exit codes: `0` done, `1` blocked, `2` bad input or setup error, `3` waiting for a human, `130` interrupted (Ctrl+C or SIGTERM; `run.json` is saved as `interrupted` and the run can be resumed).

Bad input (a missing folder, a corrupt `run.json`, a bad budget, an empty brief, no `claude` binary) exits `2` with an `error:` line and no traceback.

## The build-app sequence

`sequences/build-app.yaml` takes a short brief and produces a small working app in a git repo, tested by a separate reviewer.

| Step | Skill | Model | What it does | Main gates |
|---|---|---|---|---|
| `spec` | `seq-spec` | opus | Writes `spec.md`, `features.json` (3 to 8 independently testable features, all `built: false, passes: false`) and `check.sh` (one command that runs the whole test suite). Writes nothing into the target. | files exist, features schema valid, skill marker |
| `build` | `seq-build` | sonnet | Implements features in the target with tests and commits, creates `README.md` and `.gitignore`, runs `check.sh`, sets `built: true` per feature. May not set `passes`. | `features_only [built]`, `check.sh` passes, all built, frozen files untouched |
| `test` | `seq-test` | opus | Independent reviewer in a fresh context. Runs the real program from a temp directory, sets `passes` per feature, writes `results.json` for the review items. May not change the target. | `features_only [passes]`, `target_unchanged`, checklist, all pass |
| `approve` | (human) | none | Stops and shows the summary. | none |

If `test` fails, the run loops back to `build` with the failure text, up to the attempt caps. Default budget is 6 USD.

Example of a real loop: the reviewer found that bad input printed a traceback (checklist item APP-06), the runner sent the run back to `build`, and the second `test` passed.

## Writing a sequence

A sequence is a YAML file. Put it in `sequences/` of your [content home](#where-your-sequences-live) (or in this repository's `sequences/`), or pass its path to `run`.

```yaml
name: build-app
description: Spec, build and independently test a small app from a short brief, then stop for human approval.
budget_usd: 6        # total for the run
max_retries: 3       # default attempts per step
steps:
  - id: spec
    skill: seq-spec
    model: opus
    max_turns: 20
    max_budget_usd: 1.5
    freeze: [spec.md, check.sh]
    gate:
      - files: [spec.md, features.json, check.sh]
      - features_schema: true

  - id: build
    depends_on: [spec]
    skill: seq-build
    model: sonnet
    max_turns: 40
    max_budget_usd: 2
    loop: {max_iterations: 8}
    allowed_tools: [Read, Glob, Grep, Write, Edit, Bash]
    gate:
      - features_only: [built]
      - bash: 'bash "$SEQ_RUN_DIR/check.sh"'
      - all_built: true

  - id: test
    depends_on: [build]
    skill: seq-test
    model: opus
    on_fail: build
    allowed_tools: [Read, Glob, Grep, Write, Edit, Bash]
    gate:
      - features_only: [passes]
      - target_unchanged: true
      - checklist: checklists/app-basics.yaml
      - all_pass: true

  - id: approve
    wait: approval
```

### Top-level keys

| Key | Meaning |
|---|---|
| `name` | Name of the sequence. Used in the run folder name (sanitised). |
| `description` | Shown by `list`. |
| `budget_usd` | Total budget for the run. Default 6. |
| `max_retries` | Default attempt cap per step. Default 3. |
| `model` | Default model for steps without one. Default `sonnet`. |
| `params` | Named values the run can take, with defaults. See [Parameters and templates](#parameters-and-templates). |
| `defaults` | Step keys applied to every step that does not set them. See [Defaults](#defaults). |
| `instructions` | Text added to the prompt of every Claude step. Can use `{{name}}` templates. |
| `steps` | Non-empty list, run in order. |

### Step keys

Each step has exactly one of `skill`, `wait`, `run` or `python`, or a `prompt` on its own (a Claude step without a skill file).

| Key | Meaning |
|---|---|
| `id` | Unique step name. |
| `skill` | Name of a skill in the content home's `blocks/skills/` (or the bundled `plugin/skills/`). The prompt starts with `/sequences:<skill>`. |
| `wait: approval` | Human approval step. No Claude call. |
| `run` | A bash script, run directly. No Claude call, no cost. See [Command and code steps](#command-and-code-steps). |
| `python` | A Python snippet, run directly with the runner's interpreter. No Claude call, no cost. |
| `retries` | Extra attempts for a `run` or `python` step. Default 0, so a failing command is final, unless the step has `on_fail`: then it gets `max_retries` attempts in total. |
| `model` | `opus`, `sonnet`, `haiku` or a full model id. |
| `max_turns` | `--max-turns` for the call. Default 30. |
| `max_budget_usd` | `--max-budget-usd` for the call, capped by what is left of the run budget. Default 2. |
| `timeout_min` | Wall clock timeout for the call. Default 20 for a Claude step, 10 for a `run` or `python` step. |
| `allowed_tools` | Tools the step may use. Default `Read, Glob, Grep, Write, Edit`. |
| `loop: {max_iterations: N}` | Attempt cap for this step, replacing `max_retries`. |
| `on_fail` | Step to go back to when this step runs out of fixes, for example the `test` step uses `build`. Must name this or an earlier step. |
| `depends_on` | Earlier steps this one needs. Validated at load time. |
| `freeze` | Plain file names in the run folder to copy aside after this step passes. Every later step is checked against the copies. |
| `gate` | List of gates, one key per entry. |
| `prompt`, `prompt_file`, `system`, `effort`, `disallowed_tools` | Shape a Claude step. See [Prompt steps](#prompt-steps-and-instructions). |
| `env` | Extra environment variables for a `run` or `python` step. |
| `when`, `optional` | Run a step only under a condition, or let it fail without stopping the run. See [Conditions and optional steps](#conditions-and-optional-steps). |
| `title`, `estimate` | A label and a hand-written estimate for the [plan](#the-plan-before-a-run). |

The runner validates the file before any Claude call: unique ids, one step kind per step, non-empty `run` and `python` text, a valid `retries`, known gate names, plain file names in `freeze`, and `depends_on` and `on_fail` pointing backward.

## Command and code steps

A `run` step is a bash script. A `python` step is a Python snippet. Both run directly, with no Claude call, so they are fast, deterministic and free. Use them for the parts of a job that need no judgment: install dependencies, run a formatter, fetch data, transform a file, call a script, send a request.

```yaml
name: ship-check
steps:
  - id: install
    run: |
      python3 -m venv venv
      ./venv/bin/pip install -r requirements.txt

  - id: build
    skill: seq-build                 # a Claude step

  - id: test
    run: ./venv/bin/python -m unittest discover -s tests
    on_fail: build                   # failing tests go back to build, with the test output attached

  - id: stats
    python: |
      import os
      brief = os.environ["SEQ_BRIEF"]
      print(len(brief.split()), "words in the brief")

  - id: report
    run: |
      cat "$SEQ_OUT_STATS" > "$SEQ_RUN_DIR/report.txt"
    gate:
      - files: [report.txt]
```

Write the script as a YAML block scalar (`run: |`). A plain one-line value breaks on `: ` or ` #` inside the command.

**What a step gets**

| | |
|---|---|
| Working directory | The target folder. |
| `SEQ_TARGET`, `SEQ_RUN_DIR` | Paths of the target and the run folder. |
| `SEQ_BRIEF` | The brief, exactly as given. A brief over about 128 KB cannot go through the environment, and the step fails with a clear message. |
| `SEQ_STEP`, `SEQ_ATTEMPT` | Step id and attempt number. |
| `SEQ_OUT_<ID>` | Path of the stdout file of each earlier `run` or `python` step that has passed (steps before this one in the file only). The id is upper-cased and every character that is not a letter or digit becomes `_`, so `make-it` gives `SEQ_OUT_MAKE_IT`. Two command steps whose names collide this way are rejected at load time. |
| Python imports | The target folder is on `PYTHONPATH`, so a snippet can `import` the project it is working on. |

**Passing data between steps.** The stdout of a step that passed, gates included, is kept as `<run folder>/outputs/<id>.txt`. A later `run` or `python` step reads it through `SEQ_OUT_<ID>`. A Claude step reads the same file if its skill tells it to.

**Pass and fail.** Exit code 0 passes. Anything else fails, and so does a timeout. A `run` script is executed with `bash -e -o pipefail`, so it stops at the first failing line. The failure message (exit code plus the last 40 lines of output) goes to `errors.md`, and when the step has `on_fail` it is put into the prompt of the step it goes back to. That is how a failing test run feeds a Claude fix step. Full stdout and stderr stay in `steps/<id>-<n>/stdout.txt` and `stderr.txt`, and the script itself in `command.sh` or `code.py`.

**Attempts.** One attempt by default, because rerunning a deterministic command rarely helps. Set `retries: N` for a flaky one. A step with `on_fail` and no `retries` gets `max_retries` attempts, like a Claude step. For a command step the cap counts failed attempts only, so running again after a loop-back through it costs nothing. A loop still ends: every loop-back is caused by a failure, and each step's failure count is never reset (except by `resume`).

**Gates and budget.** The step's `gate` list runs after the command, so a command that exits 0 but leaves the wrong files still fails. These steps cost $0.00 and are never blocked by an exhausted budget. A sequence made only of `run`, `python` and `wait` steps does not need the `claude` binary at all.

**Timeouts.** `timeout_min` (default 10, any positive number). On timeout the whole process group is killed, so a command that started background processes does not leave them behind. A process that deliberately leaves the group (`setsid`) is not killed, and neither are background children of a step that exits normally.

**Trust.** A `run` or `python` step is code that runs as you, with your environment, and the Claude deny list does not apply to it. Treat a sequence file with command steps like a Makefile: read it before running one you did not write. `list` marks such sequences with `[runs commands]`. The first line of every executed command goes to the changelog and the full script is kept in the step folder. `resume` reads the sequence file again, so editing a file between a stop and a resume changes what runs. The brief is passed in the environment, never pasted into the script, so `"$SEQ_BRIEF"` is safe even when the brief contains quotes or `$(...)`. Do not build a script by pasting the brief into it some other way.

**Not included.** No `{{ }}` templating inside `run` and `python` code (use the `SEQ_` and `SEQ_PARAM_` environment variables, which cannot inject code), and no structured items passed between steps. Data moves as text files. Conditions and parameters are described in [Prompt steps, parameters and other variations](#prompt-steps-parameters-and-other-variations).

## Prompt steps, parameters and other variations

A sequence can be programmed (command and code steps), prompted (steps that carry their own instruction), or both, and almost every part of it can be varied in the YAML or, for a single run, on the command line. Every example below is checked by the test suite.

### Prompt steps and instructions

A step with a `prompt` and no `skill` is a Claude step that needs no skill file: the instruction is in the sequence.

```yaml
name: summarize
params:
  length: {default: short, choices: [short, long]}
instructions: Write plain text, no markdown headings.
defaults: {model: haiku}
steps:
  - id: write
    title: Write the summary
    prompt: |
      Summarize this in a {{length}} paragraph and save it as summary.txt in {{target}}:
      {{brief}}
    effort: low
    gate:
      - bash: 'test -s "$SEQ_TARGET/summary.txt"'
```

| Key | Meaning |
|---|---|
| `prompt` | Instruction text. On its own it makes a Claude step. Next to a `skill` it is added after the skill line as extra instructions. Can use `{{name}}`. |
| `prompt_file` | A file to read the prompt from, instead of `prompt`. Looked up in the `prompts/` folder of your content home, then in the folder of the sequence file. A relative path without `..`, and a link inside `prompts/` that leaves the folder is refused. At most 100 KB. Read when the sequence loads, so a missing file is an error before any Claude call. |
| `system` | Added to the system prompt (`--append-system-prompt`). Can use `{{name}}`. |
| `effort` | `low`, `medium`, `high`, `xhigh` or `max` (`--effort`). |
| `disallowed_tools` | More tool patterns to deny, for example `["Bash(curl:*)", "WebFetch"]`. They are added to the built-in deny list (`rm`, `sudo`, `git push`, `git reset --hard`, `git clean`), never instead of it. |
| `instructions` (top level) | Added to every Claude step, under `GENERAL INSTRUCTIONS` for a prompt step and `ADDITIONAL INSTRUCTIONS` for a skill step. |

A prompt step is sent as `STEP <id> attempt <n>. Do this:` followed by the text, so a prompt that starts with `-` or `/` cannot be read as a flag or a slash command. The step also gets the usual `RUN_DIR`, `TARGET`, `STEP` and `ATTEMPT` lines, one `PARAM name: value` line per parameter, and the failures of the previous attempt. There is no skill marker, so the `skill_used` check does not apply; every other gate, retry, budget and permission rule does. Because nothing else proves that the call worked, a prompt step whose call does not end in success (not logged in, an error result, out of turns, timed out, could not start) counts as failed and is retried, even with no gate.

### Parameters and templates

`params` declares named values. A run takes the default, or `--param NAME=VALUE` replaces it.

```yaml
name: report
params:
  audience: managers            # a plain value is a default
  detail:                       # an empty value is required
  format:
    default: md
    choices: [md, txt]
    description: file type of the report
steps:
  - id: write
    prompt: Write a report for {{audience}} about {{detail}} as report.{{format}} in {{target}}.
  - id: copy
    run: cp "$SEQ_TARGET/report.$SEQ_PARAM_FORMAT" "$SEQ_RUN_DIR/final.$SEQ_PARAM_FORMAT"
    env:
      NOTE: "made for {{audience}}"
```

- Names use letters, digits and `_`, do not start with a digit, are not built-ins and differ even when upper-cased (`x` and `X` would both be `SEQ_PARAM_X`). Values are text. YAML reads some unquoted values as other types (`yes` and `no` as booleans, `12:30` or `010` as numbers), so quote them: `"12:30"`.
- `required: false` without a default means an empty default (not allowed together with `choices`, which then needs a default).
- A parameter is a mapping with `default`, `required`, `choices` and `description`, or a plain value, or empty for required.
- An unknown name, a missing required parameter and a value outside `choices` stop the run with exit 2 before a run folder exists.
- `{{name}}` is replaced in `prompt`, `prompt_file` text, `system`, `instructions` and `env` values. Built-ins: `{{brief}}`, `{{target}}`, `{{run_dir}}`, `{{step}}` and `{{attempt}}`. An unknown name is an error when the sequence loads.
- Command steps get each parameter as `SEQ_PARAM_<NAME>` (upper case). Scripts are never templated, so a parameter value cannot become code.
- The resolved values are saved in `run.json`, so `resume` keeps them. A parameter added to the file later gets its default on `resume`, and a required one that was never given is an error.

### Defaults

`defaults` gives every step a value for a key it does not set itself. Allowed keys: `model`, `max_turns`, `max_budget_usd`, `timeout_min`, `allowed_tools`, `disallowed_tools`, `effort`, `system` (Claude steps) and `timeout_min`, `retries`, `env` (command steps). A key that does not fit a step is skipped for that step. Precedence, highest first: the step's own key, `defaults`, then the top-level `model` and `max_retries`.

### Conditions and optional steps

```yaml
name: maybe-lint
params:
  depth: {default: quick, choices: [quick, full]}
steps:
  - id: build
    run: python3 -m compileall -q .
  - id: deep-check
    when: {param: depth, equals: full}        # skipped unless --param depth=full
    run: python3 -m unittest discover
  - id: format
    when:
      - bash: command -v black                # every condition in a list must hold
      - {param: depth, in: [quick, full]}
    optional: true                            # failing here does not stop the run
    run: black --check .
```

- `when` is a condition or a list of them, all of which must hold. A condition is `param: NAME` with one of `equals`, `not_equals`, `in`, `not_in`, or `bash: COMMAND` (runs in the target with `SEQ_TARGET`, `SEQ_RUN_DIR`, `SEQ_STEP`, `SEQ_BRIEF` and the `SEQ_PARAM_` variables, 60 second limit and the whole process group is killed after it, true on exit 0, false on any error).
- A step whose condition is false gets the status `skipped` and costs nothing. It is checked once, when the run first reaches the step. After a loop-back (`on_fail`) a step that was skipped is checked again, and a step that has already run is simply run again.
- `optional: true` means that a step that has used all its attempts is marked `skipped` and the run goes on. Retries and gates apply first. Not for approval steps.

### Overrides on the command line

`--set` changes one value for one run without editing the file, and `resume` applies it again.

```bash
sequence run build-app "..." --target ~/Projects/x --set budget_usd=3 --set build/model=haiku --set 'test/allowed_tools=[Read, Grep]'
```

- Numbers are checked when the sequence loads: positive and at most 1e12, `timeout_min` at most 10080 (a week), `retries` from 0 to 1000, and `allowed_tools` is a non-empty list.
- `KEY=VALUE` sets a top-level key: `budget_usd`, `max_retries`, `model`, `instructions` or `max_parallel`.
- `STEP/KEY=VALUE` sets a key of one step: `model`, `max_turns`, `max_budget_usd`, `timeout_min`, `allowed_tools`, `disallowed_tools`, `effort`, `system`, `prompt`, `retries`, `env`, `optional`, `title`, `loop` or `parallel`.
- The value is read as YAML, so `3`, `true` and `[a, b]` keep their type. The result is validated like the file, so a bad value stops the run with exit 2.
- What a step runs (`skill`, `run`, `python`), its `gate` and its `when` stay in the file. Use `--param` for parameters.

### More examples

A skill step with extra instructions, a hand-written estimate and a prompt file (put `review.md` in the `prompts/` folder of your content home):

```yaml
name: build-and-review
instructions: Prefer the standard library.
steps:
  - id: build
    skill: seq-build
    prompt: Also write a short usage section in the README.
    estimate: {minutes: 4, cost_usd: 0.4}
  - id: review
    prompt_file: review.md
    model: opus
    effort: high
    system: You review code and never edit it.
    disallowed_tools: ["Bash(curl:*)"]
    allowed_tools: [Read, Glob, Grep]
```

Command, prompt and command again, with environment variables:

```yaml
name: fetch-and-explain
steps:
  - id: fetch
    run: |
      mkdir -p data
      date -u > data/stamp.txt
    env: {REGION: eu}
  - id: explain
    prompt: Read data/stamp.txt in {{target}} and write explain.txt saying what it is.
    gate:
      - bash: 'test -s "$SEQ_TARGET/explain.txt"'
    max_budget_usd: 0.5
  - id: archive
    run: tar czf "$SEQ_RUN_DIR/out.tgz" data explain.txt
```

## Parallel steps

`max_parallel` (a whole number from 1 to 16, default 3) is how many steps of one run may work at the same time. Steps run one after another unless you mark them `parallel: true`. Steps with `parallel: true` that sit next to each other in the file form a batch: the batch starts together, at most `max_parallel` at once, and the next step starts only when every step of the batch is done.

```yaml
max_parallel: 3
steps:
  - id: research-tech
    prompt: "Research the stack for {{brief}}. Write tech.md in RUN_DIR."
    parallel: true
  - id: research-product
    prompt: "Research competitors for {{brief}}. Write product.md in RUN_DIR."
    parallel: true
  - id: plan
    skill: seq-plan
```

- Each step keeps its own attempts, failure text and gates. A step that fails is tried again in the next round while finished mates stay done. When a step uses up its attempts the run stops as blocked after the round, and `resume` runs only the steps that are not done.
- The run budget is split between the Claude steps that start together, and their costs are added to the run.
- A usage limit in one step pauses the whole run until the reset, then retries only the limited steps. The early pause at `pause_at` is checked before every call.
- Ctrl+C or SIGTERM kills every running step.
- A parallel step cannot be a `wait` step and cannot use `on_fail`, `freeze` or the `checklist`, `features_only` and `target_unchanged` gates, because those belong to one step at a time. Two steps of one batch cannot `depends_on` each other.
- **Each parallel step works in its own git worktree** (a checkout of the target on its own branch, under the run folder in `worktrees/`) when the target is a git repo with at least one commit and the batch has more than one step. When a round ends the runner merges the finished steps' branches into the target one by one (work left uncommitted is committed for the step). A merge that conflicts, or a target with uncommitted changes, fails that step with the file names, and it runs again on top of the merged work. Steps that only write into the run folder can set `worktree: false` to skip the checkout. `resources: {worktrees: false}` turns worktrees off for the sequence. Without a commit in the target, steps share the folder, so give each its own files.
- Files that git ignores (`.env`, `node_modules`, build folders) are not in a worktree. A step that needs them sets `worktree: false`. Before a batch the runner commits any uncommitted work of earlier steps ("Work done before the parallel steps"), skipping git hooks for its own commits, and it refuses to start while a rebase, merge or cherry-pick is half done or the index has conflicts.
- The runner never deletes the worktrees. `summary.md` lists them with the command to remove them when you are done.
- Change it for one run with `--set max_parallel=1` (back to one at a time) or `--set STEP/parallel=true`.

## Interactive steps

`interactive: true` on a `skill` or `prompt` step hands the keyboard to Claude for that step, so it can ask a person questions (requirements, a design interview). The runner starts the normal Claude screen on your terminal with the step's prompt, and the step ends when you type `/exit`. Then the gates run as usual, so a step that has to leave a file (for example `requirements.md`) still fails and is asked again when it does not.

```yaml
- id: interview
  skill: seq-grill-requirements
  interactive: true
  model: opus
  allowed_tools: [Read, Glob, Grep, Write, Edit, WebSearch, WebFetch]
  gate:
    - files: [requirements.md]
```

- It needs a terminal. Without one (cron, `--json` from a script) the run stops as `awaiting_approval` (exit 3) with the reason, and `resume` from a terminal continues.
- In a new project folder Claude first asks whether you trust the folder. Choose Yes.
- Ctrl+C belongs to Claude while the step runs. Cost and tokens of the conversation are not measured, so the budget does not count them and the history does not learn from them. The plan shows the step as `interactive`, about 10 minutes, and tells you the run needs you.
- An interactive step cannot be `parallel`, and has no `max_turns`, `max_budget_usd` or `timeout_min`: you end it.

## Machine limits

Parallel steps, builds and emulators can use all the memory of a machine. The runner keeps a step from doing that.

```yaml
resources:            # in the sequence file, or in config.json; the sequence wins
  min_free_gb: 6      # a step starts only while this much memory is free, else it waits
  max_load: 0.75      # ... and the load average per CPU core is at or under this
  step_memory_gb: 8   # hard cap on one step and everything it starts (0 = none)
  step_cpu_percent: 400
  step_tasks: 4000
  launch_gap_s: 3     # pause between two parallel steps starting, so memory use shows before the next check
  wait_min: 30        # minutes to wait for room, then the run stops as blocked (resume tries again)
  worktrees: true
```

- The start checks apply to every step. A step waits (a line on stderr says why) until there is room, then goes on.
- The hard caps use `systemd-run --user --scope` (Linux with systemd). A step over its memory cap is killed alone and retried, and its failure text says so. Where systemd is missing the caps are skipped and only the start checks apply. `sequence doctor` shows which you have.
- Parallel steps start `launch_gap_s` apart. The sequence's `max_parallel` is the most that run at once, the limits decide how many actually can.
- `SEQUENCE_RESOURCES=off` in the environment switches the limits off (the test suite does).

A step that fails the same way `same_failure_limit` times in a row (default 3) stops the run as blocked instead of using up all its attempts, because trying the same thing again will not help. `resume` gives it fresh tries. A step's skill marker line may be written to `marks/<step>-<attempt>.txt` instead of appended to `changelog.md`, which avoids the common failure of a model not being allowed to edit the log.

## Checks before a run

A sequence can list what it needs. `sequence doctor NAME [--target DIR] [--param ...]` prints the machine limits and runs each check without spending tokens. `run` runs the same checks first and stops with exit 2 when a required one fails; `--skip-checks` starts anyway.

```yaml
needs:
  - name: JDK 17
    run: java -version 2>&1 | grep -q 17
    fix: sudo apt install openjdk-17-jdk
  - name: KVM for the emulator
    run: test -w /dev/kvm
    optional: true                      # shown as a warning, never blocks
    when: {param: emulator, equals: "yes"}   # parameters only
```

Each check is a bash command run in the target (30 seconds at most) with `SEQ_TARGET` and the `SEQ_PARAM_*` variables.

## The plan before a run

Every `run` starts by printing a plan: what will run, roughly how long it takes, how many tokens it uses and what it may cost. It only informs. Nothing waits for it, nothing stops because of it, and a problem while making it is reported (`plan unavailable: ...`) and the run goes on.

```
Plan for build-app: 4 steps (spec, build, test, approve)
Numbers from 3 earlier runs of this sequence.

| Step | Kind | Model | Time | Tokens in | Tokens out | Cost | Basis |
...
Expected: 6 min, 1.1M tokens in (mostly cached input), 22k out, $0.90.
Likely range: 4 min to 15 min, $0.60 to $2.10.
Worst case within the step caps: $6.00 (run budget $6.00).
```

- It goes to stderr (stdout stays the summary) and is saved as `plan.md` in the run folder. With `--json` it is a `{"event": "plan", ...}` line instead. `resume` prints the plan for the steps that are left.
- `sequence plan <name> ["brief"] [--param ...] [--set ...]` prints the same overview without starting anything.
- **Where the numbers come from**, in this order: earlier runs of the same sequence (the median per step, and the lowest and highest once there are three runs), an `estimate:` on the step (`minutes`, `tokens_in`, `tokens_out`, `cost_usd`, any of them), and built-in defaults measured on small runs (a Claude step: 50 s, $0.30 on opus; 30 s, $0.10 on sonnet; 15 s, $0.01 on haiku; a command step: 10 s). Defaults are marked `rough default` and shown with a wide range.
- **History** is one line per finished run in `history.jsonl` in your content home: step names, attempts, cost, tokens and seconds. Never the brief or any text. Without a content home nothing is stored and the defaults are used. Delete the file to start over.
- **Tokens in** counts fresh input, cache writes and cache reads, which is why it looks large. It is what Claude Code reports.
- **Worst case** is each Claude step's `max_budget_usd` times its attempt cap, held to the run budget. The expected cost above the budget is noted, and still does not stop the run.
- Steps skipped by a `when` on a parameter are left out. A `bash` condition cannot be known in advance, so that step is counted and noted.
- `model_overrides` from [config.json](#your-defaults-configjson) change which default is used, and the summary of a finished run shows what was really used (`Used: ...`).

## Gates

Every gate returns pass or fail with a message. All gates for a step run, and every failure is collected and fed to the retry. A gate that crashes fails closed. A malformed gate entry is rejected at load time.

| Gate | Argument | Passes when |
|---|---|---|
| `skill_used` | automatic, every `skill` step | The step wrote its marker line to `changelog.md` (see below). |
| `frozen` | automatic on steps without `freeze` | Files frozen by an earlier step are byte-identical. On failure they are restored. |
| `files` | list of names | Each file exists in the run folder and is not empty. |
| `bash` | command | The command exits 0. Runs in the target folder with `SEQ_RUN_DIR` and `SEQ_TARGET` set. stdin is closed. 600 s timeout. |
| `features_schema` | `true` | `features.json` has a non-empty list of features with exactly the keys `id, description, steps, built, passes`, unique ids, and `built` and `passes` both false. |
| `features_only` | list of fields | Only the listed fields changed since the step started, and they are real booleans. A tampered file is restored from the snapshot. |
| `all_built` | `true` | Every feature has `built` exactly `true`. |
| `all_pass` | `true` | Every feature has `passes` exactly `true`. |
| `target_unchanged` | `true` | Tracked files, HEAD and untracked files in the target are unchanged (cache folders such as `__pycache__`, `.pytest_cache`, `.coverage`, `htmlcov` are ignored). Used on review-only steps. |
| `checklist` | path | See [Checklists](#checklists). |

### How `skill_used` works

A slash-invoked skill in `claude -p` emits no `Skill` tool event, so the runner cannot see the call. Instead each step skill contains a marker token (`SEQ-MARK-...`) and must append `<token> step=<id> attempt=<n>` to `changelog.md` as its last action. A step that never loaded its skill has no reason to know the token. The attempt number is part of the line and attempt numbers never repeat, so a line from an earlier attempt cannot satisfy a later one.

The token sits in a file a step could read, so this checks that the skill was used. It is not a security boundary.

### Anti-tampering

- `features.json` is snapshotted before each step. If a step changes a field it may not change, the file is restored from the snapshot.
- `spec.md` and `check.sh` are frozen after `spec`. A builder that weakens the check script fails the `frozen` gate and the file is restored.
- `results.json` is moved aside before a step with a checklist gate, so a review result cannot be pre-written or reused from an earlier attempt.

## Checklists

A checklist is a YAML list of requirements with an id and a way to verify each one (`checklists/app-basics.yaml`):

```yaml
items:
  - id: APP-02
    requirement: The automated test suite passes (check.sh)
    verify: 'bash: bash "$SEQ_RUN_DIR/check.sh"'
  - id: APP-03
    requirement: Every feature in spec.md has at least one automated test
    verify: review
```

- `verify: "bash: <cmd>"` is run by the runner itself in the target. Its result does not depend on the model.
- `verify: review` is judged by the reviewer step, which writes pass or fail per id with a one-line evidence to `results.json`. This is the only place the runner takes the model's word, and only for items that cannot be checked mechanically.

The shipped checklist has six items: README exists, tests pass, every feature has a test, no committed secrets or key files, `.gitignore` and a commit exist, and bad input gives a clear error instead of a traceback.

## Step skills

Step skills ship as a Claude Code plugin in `plugin/` and are loaded only by the runner through `--plugin-dir`. Nothing is written to your `~/.claude` or to the target project.

```
plugin/
  .claude-plugin/plugin.json
  skills/
    seq-spec/SKILL.md
    seq-build/SKILL.md
    seq-test/SKILL.md
```

Each skill receives its context as arguments in the prompt:

```
/sequences:seq-build step=build attempt=2
RUN_DIR: <run folder>
TARGET: <target project>
STEP: build
ATTEMPT: 2
PREVIOUS FAILURES, fix these first:
<gate output of the last failed attempt>
```

To add a step skill, create `plugin/skills/seq-<name>/SKILL.md`, give it a unique `SEQ-MARK-<random>` token, tell it to append the marker line as its last action, and reference it from a sequence with `skill: seq-<name>`.

## Run folder

`<target>/.sequence/runs/<timestamp>-<name>/`. The `.sequence/` folder is added to `.git/info/exclude`, so it never ends up in the target's commits.

```
run.json          state: status, per-step attempts, cost, tokens and seconds, budget, source file,
                  parameters and --set overrides, pending wait (wait_until, wait_reason),
                  session usage, limit waits
brief.md          the brief you gave
plan.md           the plan printed at the start: time, tokens and cost estimate
spec.md           written by spec, frozen afterwards
features.json     the feature list with built and passes flags
check.sh          one-command test script, frozen afterwards
checklist.yaml    copy of the checklist used by the test step
results.json      the reviewer's verdicts for the review items
changelog.md      marker lines and one runner line per attempt
errors.md         every gate failure, per step and attempt
decisions.md      assumptions the steps wrote down
summary.md        human-readable result, rewritten at every stop
frozen/           copies of frozen files
outputs/<id>.txt  stdout of each successful run or python step
steps/<id>-<n>/   prompt.md, result.json, gate.log, features.json snapshot
                  (run and python steps: command.sh or code.py, stdout.txt, stderr.txt)
```

`summary.md` ends every run. It lists status, cost against budget, what was used (time and tokens), the step table, feature counts and, for a blocked run, the last failure.

## Budget and cost

- Each call gets `--max-turns` and `--max-budget-usd`, the latter capped by what is left of the run budget.
- The runner adds up `total_cost_usd` from each call and stops with `blocked: budget exhausted` when less than 0.05 USD is left. `resume --budget N` raises the total.
- Both per-call limits can overshoot slightly (measured: `--max-turns 2` ran 3 turns, `--max-budget-usd 0.001` spent 0.002).
- `total_cost_usd` is a client-side estimate at API list prices. On a subscription login it is not an invoice.
- A call that times out or returns unreadable output is recorded as cost 0, so that spend is not counted.

Measured on live runs: a todo CLI cost 0.66 USD, a word-count CLI that needed one build/test loop cost 1.11 USD, and a deliberately failing gate cost 0.03 USD for three attempts.

## Timed runs and usage limits

### Timed start

`run` and `resume` can wait before they start:

| Option | Meaning |
|---|---|
| `--at HH:MM` | The next time the local clock shows that time: today if it is still ahead, otherwise tomorrow. |
| `--at "YYYY-MM-DD HH:MM"` | That local date and time. Must be in the future and less than 30 days away. |
| `--in DURATION` | Wait this long first. Units `h`, `m`, `s`, combinable: `45s`, `90m`, `2h`, `1h30m`. Less than 30 days. |
| `--now` (`resume` only) | Skip a wait that is still pending, including a usage-limit wait. |

`--at` and `--in` exclude each other, and `--now` excludes both. The run folder is created at once, so the brief is saved and `status` works. Until the start the run has status `waiting`, `run.json` has `wait_until` and `wait_reason`, and `summary.md` has a `Held until` line. The wait is slept in slices of at most 30 seconds on the wall clock, so Ctrl+C and SIGTERM act at once and a suspended laptop is on time when it wakes. A stopped runner keeps the wait in `run.json`, and `resume` waits out what is left (or `resume --now` skips it, or `resume --in 10m` replaces it). Bad values exit with code 2 before a run folder is created.

The runner process must stay alive while it waits: use `tmux`, `screen` or `nohup`.

### Usage limits

A Claude subscription has a 5-hour usage window. A sequence handles it in two ways, both of which stop all work, wait, and then go on with the same step:

1. **Limit wait.** When a Claude call ends on a usage limit, the runner reads the reset time from the message (the exact `|<epoch>` form, or a wall-clock time such as `resets 3pm (America/New_York)`, `resets Thu 9am` or `resets Nov 28, 9am`, read in the zone the message names), waits until the reset plus `--limit-buffer` minutes (default 3), and runs the step again. Only Claude's own limit wording counts, and only on a call that did not end cleanly, so a step that merely talks about limits, or a tool that prints `API rate limit exceeded`, is an ordinary result.
2. **Early pause.** The runner records the 5-hour usage that Claude Code reports with each call (a `rate_limit_event` in the stream). Before the next Claude call, if the window is `--pause-at` percent full or more (default 90) and its reset is still ahead, the runner waits for the reset first, so a step is not cut off halfway. `--pause-at 100` turns this off.

After a limit wait:

- The call that hit the limit is recorded (`steps/<id>-<n>/result.json`, a line in `changelog.md`, its cost) but does not count toward the attempt cap, and no gate runs on its partial work. `run.json` counts these as `limit_hits` per step.
- The next call gets a `RESUMING` note in its prompt: the previous call stopped early because of the usage limit, so it should check what exists and continue where it stopped.
- If the message gives no usable reset time (none, already past, or more than 8 days away), the runner tries again after 30 minutes.
- After 12 calls in one run that really ended on the limit, it stops as `blocked`, so a limit that never clears cannot loop forever. Early pauses do not count toward the 12, and `resume` starts the count again.
- The retry is checked against the state from before the stopped call (`features.json`, `target_unchanged`), so a half-finished call cannot slip a forbidden change past the gates. Honest partial progress that the step is allowed to make is kept. A change you make to the target yourself during the pause also counts against the retry of a review-only step (`target_unchanged`).

Shell and Python steps cost no tokens and never wait for the usage window.

`--pause-at` and `--limit-buffer` are stored in `run.json` and kept by `resume`, which can change them for later waits. A wait that is already stored stays until it ends. `resume --now` drops it, and `resume --in` or `--at` replaces it. Both also drop the stored usage numbers, because the old numbers would only trigger the same pause again.

What is and is not verified: the early pause was run against the real CLI (the pause, a SIGTERM during the wait, and `resume --now`). The reading of limit messages is tested with simulated messages; the exact wording Claude prints for a real limit is matched against known phrases ("You've hit your limit", "session limit", "5-hour limit reached", "out of extra usage") but a new wording would be treated as an ordinary failure, and the early pause would still protect most runs. The usage numbers are a 0 to 1 fraction in the observed output (Claude Code 2.1.x); if they disappear or change shape, the early pause does nothing and the limit wait still works.

## Safety model

- The runner, not the model, decides pass or fail. The model's own report is never trusted.
- Every step is started with a deny list: `Bash(rm:*)`, `Bash(sudo:*)`, `Bash(git push:*)`, `Bash(git reset --hard:*)`, `Bash(git clean:*)`. The deny list is added after the step's own `allowed_tools`, so it cannot be dropped by a sequence file.
- Permission mode is `dontAsk`: anything not in `allowed_tools` is refused rather than prompted.
- The brief is user text. It is written to a file and never placed in a shell command.
- Run folder names are sanitised, so a sequence name cannot escape `.sequence/runs/`.
- A sequence file and a step skill are prompts with tool access. Read them before running ones you did not write.
- A `run` or `python` step is code that runs as you, outside the deny list. See [Command and code steps](#command-and-code-steps).
- Nothing in v0 pushes, deploys or touches anything outside the target and the run folder.
- A wait never touches anything either: it only sleeps, and the run folder holds the whole state.

## Testing

```bash
./venv/bin/python -m unittest discover -s tests -p "test_*.py" -v
```

439 tests. They use `tests/fake_claude.py`, a stand-in binary driven by a scenario file, so they cost no tokens and need no login. They cover: gates passing and failing, retry and cap behaviour, budget exhaustion, a missing skill marker, tampering with `features.json`, `check.sh` and `results.json`, resume after a block and after an interrupt, the approval step with and without a terminal, bad input to the CLI, custom sequence files and path safety, and command and code steps (environment, data passing, strict failure, retries, timeout and process cleanup, gates after a command, a command step looping back to a Claude step), timed runs (limit messages and reset times, the early pause, waits and resume, bad timing options, real sleeping and signals with short waits, and the tutorial examples), plans, parameters, templates, conditions, prompt steps and overrides (`test_plan.py`, `test_variants.py`), and setup (profiles, answer checks, every install step on a throwaway home, never overwriting your files, the terminal interview, the AI prompt, and the config file the runner reads).

Tests leave temporary folders under `/tmp/sequences-tests/`.

## Measured behaviour of claude -p

Findings that shaped the design are in `docs/spike.md`. Short version:

- `--bare` returned "Not logged in" with an OAuth login, so isolation uses `--setting-sources project`.
- A slash-invoked skill in print mode emits no `Skill` tool event, hence the marker token.
- `--max-turns` and `--max-budget-usd` stop with `error_max_turns` and `error_max_budget_usd`, and both overshoot a little.
- Plugin skills load from any working directory with `--plugin-dir` plus `--setting-sources project`.
- Without a closed stdin `claude -p` waits about 3 seconds, so the runner passes `stdin=DEVNULL`.
- `--output-format stream-json --verbose` prints a `rate_limit_event` with the 5-hour usage and its reset time, followed by the same `result` object that `--output-format json` prints. The runner uses the stream for that reason.

## Limitations

- Steps with the `Bash` tool can run any command that is not on the deny list. There is no sandbox yet.
- `approve` can be answered by anything that can run `resume --approve`. The `/sequence` launcher forbids doing that without your reply, but nothing enforces it.
- A gate command that starts a background process and leaves it running makes the gate wait for its 600 second timeout.
- Cost is an estimate, and timeouts are counted as zero.
- A usage-limit wait needs the runner process to stay alive. A powered-off machine does nothing until you resume.
- A limit message that gives a wall-clock time without a zone is read at the UTC offset of the moment it arrives, so a daylight saving change before the reset can shift it by an hour. Messages normally name their zone.
- The `skill_used` token check proves skill use, not skill obedience.
- Only one sequence ships. There is no router and no nested sequences. Parallel steps are single steps in one batch: whole chains of steps (a build, its test and its merge) cannot yet run side by side in their own lanes.
- Not verified: how real `claude` resolves deny against allow in edge cases, and bypasses of the `Bash(rm:*)` prefix match.
- Linux tested. macOS should work, Windows is not supported (bash gates).

## Roadmap

Ideas, not built. The runner and gates in this repository are the foundation they would build on.

- A `SEQUENCE.md` format: YAML frontmatter plus a `# Steps` section with one `##` heading per step, each with a small machine-readable block and the step's prompt in prose.
- Shared step blocks that sequences include by reference with a pinned version and a frozen copy in the run folder, plus shared output-format blocks enforced by a gate.
- Parallel steps in their own git worktrees, a file-ownership check so units never overlap, and a merge step (the current parallel steps share one folder).
- Human checkpoint steps that loop back to a coding step with the reviewer's notes, with a loop cap.
- A `sequence check` lint command and more shipped sequences.

## Repository layout

```
setup               run this first: checks the machine and installs sequences (see Setup wizard)
sequence/            runner.py (loop, state, claude calls, waits), gates.py, limits.py (usage limits), content.py (where content is found),
                     config.py (config.json defaults), wizard.py (the setup wizard), claude_bin.py (finds claude),
                     plan.py (the plan before a run, history), variants.py (parameters, templates, defaults, conditions, overrides), __main__.py
sequences/           bundled example: build-app.yaml
checklists/          bundled example: app-basics.yaml
plugin/              bundled example step skills, loaded with --plugin-dir
entry/sequence/      the /sequence launcher skill for Claude Code
tests/               unit tests and fake_claude.py
docs/TUTORIAL.md     setup and lessons
docs/setup-interview.md   the interview prompt for any AI tool
docs/REFERENCE.md    this manual
CHANGELOG.md         release notes
AGENTS.md            tells an AI agent how to set up sequences
.claude/skills/sequences-setup/   the /sequences-setup command for Claude Code
docs/spike.md        what was measured about claude -p
requirements.txt     pyyaml
```

## License

MIT. See [LICENSE](../LICENSE).
