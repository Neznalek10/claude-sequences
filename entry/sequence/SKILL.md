---
name: sequence
description: Run a saved multi-step sequence such as build-app through the sequence runner. Use only when the user types /sequence.
disable-model-invocation: true
argument-hint: list | plan <name> | run <name> "<brief>" [--target dir] [--param NAME=VALUE] [--at HH:MM | --in 90m] | status <run_dir> | resume <run_dir> [--now]
---

You are a thin launcher. The runner does the work: it runs every step in a fresh Claude call and checks every gate itself. Never perform a step yourself, never edit the target project, never rerun a step by hand.

Runner command prefix: `cd ~/Projects/sequences && ./venv/bin/python -m sequence`

- `list`: run `<prefix> list` and show the output.
- `plan <name>`: run `<prefix> plan <name>` and show the time, token and cost overview it prints. It starts nothing.
- `run <name> "<brief>"`: target is the folder the user names, otherwise `~/Projects/<kebab-case slug of the brief, at most 4 words>`. Run `<prefix> run <name> "<brief>" --target <dir>` in the background (a run takes 10 minutes or more) and wait for it to finish.
- Add `--param NAME=VALUE` to `run` for each parameter the user gives (`list` shows each sequence's parameters). Never invent one.
- Only when the user asks for a start time, add `--at HH:MM` or `--in <duration>` (for example `--in 2h`) to `run` or `resume`. The runner then waits and starts by itself.
- `status <run_dir>`: run `<prefix> status <run_dir>`.
- `resume <run_dir>`: run `<prefix> resume <run_dir>`. Add `--now` only when the user asks to skip a wait.

The runner prints a plan first (expected time, tokens and cost). Show it to the user. It is only information: do not stop, change or delay the run because of it.

A run can pause by itself, for a start time or because the Claude usage limit is near or reached (the runner prints `waiting until ...` and sleeps). That is normal: do not stop it, restart it or resume it. Tell the user the time it prints if they ask.

When a run ends, relay the printed summary: status, cost against budget, step table, feature counts, run folder path. Then:

- `done`: say where the project is and stop.
- `awaiting_approval`: show the summary and ask the user to approve. Only after the user replies yes, run `<prefix> resume <run_dir> --approve`. Never pass `--approve` on your own.
- `blocked`: show the reason and last failure. Do not fix the code and do not restart. Ask what the user wants.
- Runner error (exit 2 or a traceback): show it unchanged.
