# sequences

Saved, repeatable, multi-step Claude Code runs with checks the model cannot talk its way past.

A sequence is a YAML file with steps such as `spec`, `build`, `test`, `approve`. A small Python runner executes each step as its own fresh `claude -p` call, checks the result with its own code, retries a failed step with the failure attached, enforces attempt and budget caps, and stops at a human approval step. A step can also run a shell command or Python with no model and no cost. A run can start at a chosen time and rides out a Claude usage limit by itself.

Status: version 0.8.0, one shipped sequence (`build-app`), 520 unit tests, verified with live runs.

## Start here

```bash
git clone <this repository> ~/Projects/sequences
cd ~/Projects/sequences
./setup
```

`./setup` checks your machine and then interviews you about how you work: which Claude plan you have (Pro, Max, Team, API key), how much you will run, where you use Claude Code, and what to install. Then it shows you every change and asks before it makes any. Pick how the interview happens:

| Way | How |
|---|---|
| Claude Code (recommended) | `./setup` and choose 1. Claude explains sequences, asks the questions, and sets everything up. |
| Claude Code in VS Code | Open this folder, open the Claude panel and type `/sequences-setup`. |
| Another AI (Cursor, Copilot Chat, Codex, Gemini CLI, ...) | Tell it: `Read docs/setup-interview.md and follow it.` Or run `./setup --prompt` and paste the result. |
| No AI | `./setup --interview terminal` asks the same questions in the terminal. |
| A script | `./setup --plan max5 --usage regular --project ~/Projects/my-app --yes` |

Sequences itself always runs on Claude Code. Another AI only does the interview.

What setup can install, each one optional:

- a `venv` with the one dependency (pyyaml)
- your content home (`~/.claude/sequences`) with the example sequences to edit, and a `config.json` with defaults for your plan: how early a run pauses before your usage runs out, a cost cap per run, and which models steps use
- the `/sequence` command for Claude Code, for every project or just one
- a one-line rule in a `CLAUDE.md` so long jobs go through the runner
- a `sequence` command in `~/.local/bin`

It never overwrites a file it did not write. `./setup --dry-run` shows the plan and changes nothing, and running it again is safe. The numbers it picks for each plan are starting points, not measured limits, and you can change any of them.

## What you need

- Python 3.10 or newer, `git`, and `bash` (Linux or macOS; on Windows use WSL)
- [Claude Code](https://code.claude.com) installed and logged in, to run Claude steps. No API key is needed.

`./setup --check` tells you what is missing.

## Your first run

```bash
sequence list
sequence run build-app "Build a Python CLI that converts temperatures between Celsius and Fahrenheit" --target ~/Projects/temp-convert
```

Or in a Claude Code session: `/sequence run build-app "..." --target ~/Projects/temp-convert`. A run takes 5 to 15 minutes and stops at the approval step. Look at the result, then approve with `sequence resume <run folder> --approve`. Without the `sequence` command, use `./venv/bin/python -m sequence` instead.

## Make it yours

A sequence can be programmed, prompted, or both. Steps run commands or Python, or carry their own prompt with no skill file. Almost everything can be set in the YAML or changed for one run:

- parameters with defaults and choices (`--param audience=managers`), filled into prompts as `{{audience}}`
- `defaults` for every step, extra `instructions` for every prompt, a `system` prompt, `effort` and extra denied tools per step
- steps that run only `when` a parameter or a command says so, and `optional` steps that may fail
- `--set build/model=haiku` or `--set budget_usd=3` to change one value for one run

Before every run you get a plan: expected time, tokens and cost, learned from your earlier runs. It only informs, it never stops the run. `sequence plan <name>` shows it without running anything. See the [reference](docs/REFERENCE.md#prompt-steps-parameters-and-other-variations) and the [tutorial](docs/TUTORIAL.md).

## Why use it

| Problem with one long Claude session | What sequences do about it |
|---|---|
| The context fills with its own history | Every step is a fresh call. State lives on disk. |
| The builder marks its own work as done | A separate reviewer step is the only one allowed to mark a feature as passing. |
| "Done" is claimed, not proven | The runner runs the checks itself after every step. |
| Cost has no ceiling | Per-call limits, a run budget and attempt caps. A run stops as `blocked` when they run out. |
| The usage limit stops the work | The run waits for the reset, adds a few minutes, and carries on. |
| Nothing stops before something irreversible | The run ends at an approval step for a human. |

## Learn more

- [Tutorial](docs/TUTORIAL.md): setup, then twelve short lessons, from a first sequence to timed runs and usage limits.
- [Reference](docs/REFERENCE.md): every option, key and gate, the run folder, the safety model and the limitations.
- [Setup interview](docs/setup-interview.md): the prompt any AI follows to set you up.
- [Changelog](CHANGELOG.md): what changed in each version.

Run the tests with `./venv/bin/python -m unittest discover -s tests -p "test_*.py"`. They use a fake `claude`, so they cost nothing.

## License

MIT. See [LICENSE](LICENSE).
