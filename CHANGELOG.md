# Changelog

All notable changes to the sequence runner. Newest first. Version numbers follow the milestones in the git history; `python -m sequence --version` prints the current one.

## 0.8.0 (2026-12-08): steps that talk to you

### Added

- **`interactive: true`** on a Claude step runs Claude on your terminal so it can interview you (see "Interactive steps" in the reference). It needs a terminal, otherwise the run waits (exit 3) until you `resume` in one. The plan lists it as `interactive` and says the run needs you.

## 0.7.0 (2026-12-08): worktrees for parallel steps, machine limits, checks before a run

### Added

- **Worktrees for parallel steps.** Steps of a parallel batch each get their own git worktree and branch, and their work is merged into the target when the round ends. A conflict fails the step with the file names and it reruns on top of the merged work. `worktree: false` on a step and `resources: {worktrees: false}` switch it off. The runner deletes nothing: `summary.md` lists the worktrees and the command to remove them.
- **Machine limits** (`resources:` in a sequence or in `config.json`): a step starts only while enough memory is free and the load is low (it waits and says why), parallel steps start a few seconds apart, and every step runs under hard caps for memory, CPU and tasks through `systemd-run --user --scope` where that exists. A step over its cap is killed alone.
- **`needs:` and `sequence doctor`.** A sequence lists checks (with a fix hint, `optional`, and `when` on parameters). `doctor` prints the limits and the checks, and `run` stops before starting when a required one fails (`--skip-checks` overrides).
- **Stuck steps stop early.** A step that fails the same way 3 times in a row (`same_failure_limit`) blocks the run with that reason instead of using all its retries.
- **Marker file.** A skill marker may be written to `marks/<step>-<attempt>.txt`, so a step is not failed because the model could not edit `changelog.md`.

### Changed

- Claude and command steps run under the hard caps by default where systemd is available.

## 0.6.0 (2026-12-06): steps that run at the same time

### Added

- **`max_parallel`** (1 to 16, default 3): how many steps of one run may work at once. **`parallel: true`** on a step puts it in a batch with the `parallel` steps next to it. Existing sequences have no `parallel` steps, so they run exactly as before. Rules, budget sharing, retries and interrupts are in the reference under "Parallel steps".
- The plan counts the longest path for time and every step for tokens and cost, and says which steps run together.
- `--set max_parallel=N` and `--set STEP/parallel=true`.

### Changed

- Claude calls now start in their own process group, so Ctrl+C and SIGTERM end the call and anything it started.

## 0.5.0 (2026-11-24): a plan before every run, and many more ways to shape a sequence

### Added

- **A plan before every run.** `run` prints, then saves as `plan.md`, what will run, the expected time, tokens in and out and cost, a likely range, and the worst case within the step caps. It only informs: it never stops, delays or changes the run, and a problem while making it is reported and the run goes on. `resume` prints the plan for the steps that are left. With `--json` it is a `plan` event. `sequence plan <name>` shows it without starting anything.
- **Where the numbers come from:** your earlier runs of the sequence (a line of numbers per finished run in `history.jsonl` in the content home, never the brief), an `estimate:` on the step, then built-in defaults measured on small runs. Each row says which.
- **Prompt steps.** A step with `prompt` and no `skill` is a Claude step that needs no skill file. `prompt` next to a `skill` adds instructions after the skill line. `prompt_file` reads the prompt from a file in the content home's `prompts/` folder or next to the sequence.
- **Parameters.** `params` declares named inputs with defaults, `choices`, `required` and `description`. `--param NAME=VALUE` sets one. `{{name}}` is filled into prompts, system prompts, instructions and `env` values, with the built-ins `{{brief}}`, `{{target}}`, `{{run_dir}}`, `{{step}}` and `{{attempt}}`. Command steps get `SEQ_PARAM_<NAME>`. Scripts are never templated.
- **More step keys:** `system` (system prompt addition), `effort`, `disallowed_tools` (more denied tools, added to the built-in deny list), `env` (command steps), `when` (run only if a parameter test or a bash command says so), `optional` (a step that runs out of attempts is skipped and the run goes on), `title` and `estimate`. A skipped step has the status `skipped`.
- **More sequence keys:** `defaults` (keys applied to every step that does not set them), `instructions` (added to every Claude step's prompt) and `params`.
- **`--set [STEP/]KEY=VALUE`** changes a tuning key for one run without editing the file, for example `--set build/model=haiku` or `--set budget_usd=3`. It is validated like the file and applied again on `resume`.
- **Tokens and time are recorded** per step in `run.json`, and `summary.md` shows what a run used.
- `list` names each sequence's parameters. Tutorial lessons 13 and 14, and a reference section with examples that the tests check.

### Changed

- With `--json` there is now a `plan` event between `started` and the last event.
- A step needs exactly one of `skill`, `prompt` (alone), `wait`, `run` or `python`.
- The `/sequence` launcher knows `plan` and `--param`, and shows the plan to the user.

## 0.4.0 (2026-11-24): setup wizard and a new README

Downloading sequences now ends in one command, `./setup`, that interviews you and installs it the way you work.

### Added

- **`./setup`**, a runnable file next to the README. It checks the machine (Python, bash, git, `claude`, pyyaml, tmux, PATH), then interviews you and installs what you choose: a `venv` with pyyaml, a content home with the example sequences, the `/sequence` command for Claude Code (for every project or one), a one-line rule in a `CLAUDE.md`, and a `sequence` command in `~/.local/bin`. It uses only the Python standard library, so it runs on a fresh clone.
- **Four ways to do the interview.** With Claude Code (`./setup`, or `/sequences-setup` in VS Code), with any other AI tool (`docs/setup-interview.md`, `AGENTS.md` or `./setup --prompt`), with plain questions in the terminal (`--interview terminal`), or without an interview (`--answers FILE`, or `--plan`, `--usage`, `--project`).
- **Plans and usage levels.** The interview asks for your plan (Pro, Max 5x, Max 20x, Team, API key, not sure) and usage (light, regular, heavy) and turns them into starting defaults: how early a run pauses before your usage runs out, a cost cap per run, and the models steps use. Every number can be changed.
- **`config.json` in the content home**, read by the runner: `pause_at`, `limit_buffer_min`, `budget_cap_usd` and `model_overrides`. Command line options still win. A bad file stops the run with exit 2 and names the file and the key.
- `--dry-run` shows the plan and changes nothing. `--yes` applies without asking. Without a terminal and without `--yes` the plan is shown and the exit code is 3.
- `./setup --check [--json]` and `./setup --prompt`.
- `docs/setup-interview.md`, `AGENTS.md` and the `/sequences-setup` command for Claude Code.

### Changed

- **The README is new and short.** It leads with `./setup`. The full manual moved to `docs/REFERENCE.md`, with new sections on `config.json` and the wizard.
- The models a run uses (`model_overrides`) are fixed when the run starts, like `pause_at`, so a resumed run keeps them.
- `find_claude` moved from `runner.py` to `sequence/claude_bin.py` so the wizard can use it without pyyaml. `runner.find_claude` still works.

### Safe by design

- Setup shows every change first and asks before it acts. `--dry-run` and `--yes` work after an interview too.
- It never overwrites a file it did not write. A file it wrote carries a stamp with a digest of its content, so a later run updates it only while it is untouched. A file you edited by hand is left alone and reported.
- A new file is created only if it still does not exist when the plan is applied, and the CLAUDE.md line is appended without rewriting the file.
- If the dependency install fails, the steps after it are not run.
- It deletes nothing.
- Odd input gives a clear `error:` line and exit 2, never a traceback. Ctrl-C and Ctrl-D stop cleanly.
- `./setup` on Python older than 3.10 says so instead of crashing.

## 0.3.0 (2026-11-23): timed runs and usage-limit waits

A run can now start at a chosen time, and it survives a Claude usage limit by itself: it stops all work, waits for the limit to reset, and carries on as if nothing had happened.

### Added

- **Timed start.** `run` and `resume` take `--at HH:MM` (the next such local time), `--at "YYYY-MM-DD HH:MM"`, or `--in 90m` (also `45s`, `2h`, `1h30m`). The run folder is created at once, then the runner waits and starts.
- **Usage-limit wait.** When a Claude call stops on a usage limit, the runner reads the reset time from the message (epoch, or a wall-clock time with its zone), waits until the reset plus 3 minutes, and runs the same step again. The call that hit the limit does not use up an attempt, and the retry is told to continue where the previous call stopped.
- **Early pause.** Before each Claude call the runner checks how full the 5-hour session is. At 90 percent or more it waits for the reset first, so a step is not cut off halfway. Needs the usage numbers that Claude Code prints; without them only the usage-limit wait applies.
- **Options.** `--limit-buffer MIN` (default 3) changes the delay after the reset. `--pause-at PERCENT` (default 90) moves the early pause threshold; `100` turns it off. Both are saved in `run.json` and kept on `resume`.
- **`resume --now`** skips a wait that is still pending, including the early pause.
- **Visible state.** While waiting, `run.json` has status `waiting` with `wait_until` and `wait_reason`, and `summary.md` shows a "Held until" line. `summary.md` also shows the session usage. `status --json` includes the wait. With `--json` the runner prints a `waiting` event.
- **`--version`.**
- **Tutorial** (`docs/TUTORIAL.md`) and this changelog.

### Changed

- Claude calls now use `--output-format stream-json --verbose` instead of `json`. The result is the same; the stream also carries the usage numbers.
- A stopped runner (Ctrl+C, SIGTERM) in the middle of a wait keeps the wait in `run.json`, and `resume` waits out what is left.
- `status --json` reports `"exit": null` instead of `2` for a run that is still running or waiting.

### Limits

- The runner must stay alive while it waits. Use `tmux`, `screen` or `nohup`. If it is stopped, `resume` picks the wait up again.
- A run gives up with status `blocked` after 12 calls that really ended on the limit, so a limit that never clears cannot loop forever. Early pauses do not count, and `resume` starts the count again.
- If a limit message names no usable reset time, the runner tries again after 30 minutes.
- Waits use the wall clock, so a suspended laptop is on time when it wakes, but a powered-off machine does nothing until you resume.

## 0.2.0 (2026-11-22): command and code steps

### Added

- **`run:` steps** run a bash script (`bash -e -o pipefail`) and **`python:` steps** run a Python snippet, both with no Claude call and no cost. They get `SEQ_TARGET`, `SEQ_RUN_DIR`, `SEQ_BRIEF`, `SEQ_STEP`, `SEQ_ATTEMPT` and `SEQ_OUT_<ID>`.
- Data passing: the stdout of a passed command step is kept as `outputs/<id>.txt`.
- `retries` for command steps, `timeout_min` for them too (default 10, kills the whole process group).
- Gates, `on_fail` loop-backs and attempt caps work on command steps. A command step counts only its failures, so a loop through it stays bounded.
- A sequence with only command and approval steps runs without the `claude` binary.
- `list` marks sequences that run commands with `[runs commands]`.

### Changed

- Step ids must start with a letter or digit and use only letters, digits, `_`, `.` and `-`.
- Loading rejects a bad `timeout_min` and two command steps whose `SEQ_OUT_` names collide.
- A failure text keeps both its start and its end.
- `SIGHUP` stops a run cleanly, except when the runner was started with `nohup`.

## 0.1.0 (2026-11-16 to 2026-11-18): the first runner

### Added

- The runner (`run`, `resume`, `status`, `list`): one fresh `claude -p` call per step, state in a run folder, gates run by the runner itself, retries with the failure attached, attempt caps and a run budget.
- Gates: `skill_used` (marker token), `files`, `bash`, `features_schema`, `features_only`, `all_built`, `all_pass`, `target_unchanged`, `checklist`, and `frozen` files.
- The `build-app` sequence with the `seq-spec`, `seq-build` and `seq-test` step skills, and a checklist.
- Approval step: asks `y/N` in a terminal, exits with code 3 without one, and continues with `resume --approve` (or stops with `--reject`).
- A content home (`SEQUENCES_HOME`, default `~/.claude/sequences`) for your own sequences, checklists and step skills.
- The `/sequence` launcher skill for Claude Code.
- `--json` output for programs that start runs, and a resumable run after Ctrl+C or SIGTERM.
- The reviewer's evidence and notes go to the step that fixes the work, and a run blocked at a review resumes by fixing first, with fresh attempts.
- `docs/spike.md`: what was measured about `claude -p` before the design was fixed.
