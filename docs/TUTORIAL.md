# Sequences tutorial

This tutorial takes you from a fresh clone to running real sequences, then walks through what else sequences can do, one short lesson at a time. The first lessons cost nothing because they use no Claude calls at all. Real Claude calls start at lesson 6, and the cost is stated where it matters.

Reference material (every key, gate and flag) is in the [reference](REFERENCE.md). The release notes are in the [changelog](../CHANGELOG.md).

## Contents

- [Part 1: Setup](#part-1-setup)
- [Part 2: Lessons](#part-2-lessons)
  - [Lesson 1: Your first sequence](#lesson-1-your-first-sequence)
  - [Lesson 2: What a run leaves behind](#lesson-2-what-a-run-leaves-behind)
  - [Lesson 3: Passing data between steps](#lesson-3-passing-data-between-steps)
  - [Lesson 4: Gates, blocked runs and resume](#lesson-4-gates-blocked-runs-and-resume)
  - [Lesson 5: Retries](#lesson-5-retries)
  - [Lesson 6: Your first Claude run](#lesson-6-your-first-claude-run)
  - [Lesson 7: Your own step skill](#lesson-7-your-own-step-skill)
  - [Lesson 8: Sending failures back for a fix](#lesson-8-sending-failures-back-for-a-fix)
  - [Lesson 9: Budget and caps](#lesson-9-budget-and-caps)
  - [Lesson 10: Timed runs](#lesson-10-timed-runs)
  - [Lesson 11: Surviving the usage limit](#lesson-11-surviving-the-usage-limit)
  - [Lesson 12: Long runs in the background and from Claude Code](#lesson-12-long-runs-in-the-background-and-from-claude-code)
  - [Lesson 13: The plan before a run](#lesson-13-the-plan-before-a-run)
  - [Lesson 14: Prompts, parameters and conditions](#lesson-14-prompts-parameters-and-conditions)
- [Part 3: Cheat sheet and troubleshooting](#part-3-cheat-sheet-and-troubleshooting)

## The idea in one minute

A sequence is a YAML file with a list of steps. A step is one of:

| Step kind | Key | What runs | Cost |
|---|---|---|---|
| Claude step | `skill` | A fresh `claude -p` call that follows a step skill | Tokens |
| Prompt step | `prompt` | A fresh `claude -p` call with the instruction written in the sequence (lesson 14) | Tokens |
| Shell step | `run` | A bash script | Free |
| Python step | `python` | A Python snippet | Free |
| Approval step | `wait: approval` | Nothing: the run stops until a human says yes | Free |

A small Python runner executes the steps in order. After every step it runs the checks (gates) itself, instead of believing what Claude says about its own work. A failed step is retried or sent back for a fix, and when the attempts or the budget run out the run stops and says why. All state lives in a folder on disk, so a stopped run can be resumed.

## Part 1: Setup

### What you need

- Linux or macOS with `bash` and `git`
- Python 3.10 or newer
- For Claude steps (lesson 6 onwards): the [Claude Code](https://code.claude.com) CLI, installed and logged in

No API key is needed. The runner uses the login your `claude` CLI already has. Lessons 1 to 5 and 10 need no Claude at all.

### Install

The quick way is the setup script. It checks your machine, interviews you (with Claude Code, with another AI, or with plain questions) and installs what you choose, including the `sequence` command from the next section:

```bash
git clone <this repository> ~/Projects/sequences
cd ~/Projects/sequences
./setup
```

The manual way shows what it does:

```bash
git clone <this repository> ~/Projects/sequences
cd ~/Projects/sequences
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

### A shortcut to type less

Every command in this tutorial is written as `sequence ...`. If you ran `./setup` and said yes to the `sequence` command, you already have it: skip this section. Otherwise define it once as a shell function (add the line to `~/.bashrc` or `~/.zshrc` to keep it):

```bash
sequence() { PYTHONPATH=~/Projects/sequences ~/Projects/sequences/venv/bin/python -m sequence "$@"; }
```

It works from any folder, so relative paths in the lessons just work. If you cloned somewhere else, change both paths.

### Check that it works

```bash
sequence --version
sequence list
```

`--version` prints something like `sequence 0.8.0`. `list` shows the sequences the runner can find. Out of the box that is `build-app`.

If you plan to use Claude steps, also check that `claude --version` works in your terminal. The runner looks for `claude` on your `PATH`. If it is somewhere else, point to it:

```bash
export SEQUENCE_CLAUDE_BIN=/full/path/to/claude
```

### A folder for the lessons

All lessons put their files in one folder, so you can find them and delete them later:

```bash
mkdir -p ~/sequence-demo/files
cd ~/sequence-demo/files
```

Sequence files go in `~/sequence-demo/files`. Each lesson sends its results to `--target ~/sequence-demo/<name>`.

## Part 2: Lessons

### Lesson 1: Your first sequence

Goal: run a sequence with one shell step and one approval step, and see how the runner stops for a human.

Save this as `hello.yaml`:

```yaml
name: hello
description: Say hello without calling Claude.
steps:
  - id: greet
    run: |
      echo "Hello from step $SEQ_STEP"
      echo "The brief says: $SEQ_BRIEF"
  - id: approve
    wait: approval
```

Run it:

```bash
sequence run hello.yaml "learn sequences" --target ~/sequence-demo/hello
```

The runner creates the target folder (and a git repo in it), runs `greet`, then reaches `approve` and asks:

```
Approve and finish? [y/N]
```

Answer `n` for now. The run stops as `blocked` with the reason "step approve not approved". That is how a human says no. Run the same command again (it creates a new run), answer `y`, and the run finishes as `done`.

What you learned:

- `run:` is a bash script. Write it as a block (`run: |`), because a one-line value breaks on `: ` or ` #` inside the command.
- `$SEQ_BRIEF` is the text you gave on the command line. It reaches the script as an environment variable, never pasted into the script, so quotes and `$(...)` inside it are harmless.
- `wait: approval` is where a person sits between the work and the word "finished". Without a terminal (a background job, a script) the runner does not hang: it exits with code 3 and waits for `resume --approve`. Try it by running the command again with `< /dev/null` at the end.

### Lesson 2: What a run leaves behind

Goal: know where everything is, because you will look there when something goes wrong.

Every run gets its own folder inside the target: `<target>/.sequence/runs/<timestamp>-<name>/`. The `.sequence/` folder is excluded from git automatically.

```bash
ls ~/sequence-demo/hello/.sequence/runs/
```

Open the newest run folder. The files you will use most:

| File | What it is |
|---|---|
| `summary.md` | The result in plain words: status, cost, a table of steps, the last failure if blocked |
| `run.json` | The machine-readable state: status, attempts and cost per step |
| `changelog.md` | One line per attempt, written by the runner |
| `errors.md` | Every failure, per step and attempt |
| `outputs/<id>.txt` | The output of each shell or Python step that passed |
| `steps/<id>-<n>/` | One folder per attempt, with `stdout.txt`, `stderr.txt` and the script that ran |

You can print the summary of any run without opening the folder:

```bash
sequence status ~/sequence-demo/hello/.sequence/runs/<run folder>
```

Nothing in the run folder is hidden state. If a run stops, everything you need to understand why is in these files.

### Lesson 3: Passing data between steps

Goal: use the output of one step in the next.

Save as `pipeline.yaml`:

```yaml
name: pipeline
description: Pass data from one step to the next.
steps:
  - id: count
    python: |
      import os
      words = os.environ["SEQ_BRIEF"].split()
      print(len(words))

  - id: report
    run: |
      n=$(cat "$SEQ_OUT_COUNT")
      echo "The brief has $n words" | tee "$SEQ_RUN_DIR/report.txt"
    gate:
      - files: [report.txt]
```

```bash
sequence run pipeline.yaml "count the words in this brief" --target ~/sequence-demo/pipeline
```

The run finishes as `done`. Look at the report:

```bash
cat ~/sequence-demo/pipeline/.sequence/runs/*/report.txt
```

It says `The brief has 6 words`.

What you learned:

- A `python:` step is a snippet run with the runner's Python. Whatever it prints becomes its output.
- The output of a step that passed is kept in `outputs/<id>.txt`. A later shell or Python step reads it through `SEQ_OUT_<ID>`: the id in capital letters, with every character that is not a letter or digit turned into `_`. So the step `make-it` gives `SEQ_OUT_MAKE_IT`.
- `SEQ_RUN_DIR` is the run folder and `SEQ_TARGET` is the project folder. Write results for later steps (or for gates) into the run folder, and project files into the target.
- `gate:` lists checks the runner makes after the step. `files: [report.txt]` fails the step when `report.txt` is missing or empty, even if the script itself exited with 0.

### Lesson 4: Gates, blocked runs and resume

Goal: see a run stop on a failure, fix the problem yourself, and continue.

Save as `gate-demo.yaml`:

```yaml
name: gate-demo
description: A check that fails until the work is right.
steps:
  - id: write
    run: |
      echo "draft" > "$SEQ_TARGET/notes.txt"

  - id: check
    run: |
      grep -q final "$SEQ_TARGET/notes.txt" || { echo "notes.txt does not say final" >&2; exit 1; }
```

```bash
sequence run gate-demo.yaml "gate demo" --target ~/sequence-demo/gate
```

The run stops:

```
Status: **blocked** (step check used all 1 attempts)

| Step | Status | Attempts | Cost |
|---|---|---|---|
| write | done | 1 | $0.00 |
| check | failed | 1 | $0.00 |

Last failure:
[run] exit 1
notes.txt does not say final
```

The exit code of the runner is 1. The failure text is the exit code plus the last lines of output, so write your checks so that they say what is wrong.

Fix the problem, then continue the same run:

```bash
echo final > ~/sequence-demo/gate/notes.txt
sequence resume ~/sequence-demo/gate/.sequence/runs/<run folder>
```

`resume` does not start over. `write` stays done, and only `check` runs again (a blocked step gets a fresh set of attempts). This time it passes and the run finishes as `done`.

What you learned:

- A shell or Python step passes when it exits with 0 and its gates pass. Anything else is a failure.
- A shell step gets one attempt unless you say otherwise (next lesson).
- `blocked` is not a crash. It is the runner telling you that it will not go on by itself, with the reason in `summary.md`.
- The same idea protects Claude steps: the runner decides pass or fail, never the model.

### Lesson 5: Retries

Goal: let a flaky step try again.

Save as `flaky.yaml`:

```yaml
name: flaky
description: A step that fails twice before it works.
steps:
  - id: flaky
    retries: 3
    run: |
      n=$(cat "$SEQ_TARGET/count" 2>/dev/null || echo 0)
      n=$((n+1))
      echo "$n" > "$SEQ_TARGET/count"
      echo "try $n"
      [ "$n" -ge 3 ]
```

```bash
sequence run flaky.yaml "flaky demo" --target ~/sequence-demo/flaky
```

The summary shows `flaky | done | 3`: it failed twice and passed on the third attempt. `retries: 3` allows up to 4 attempts in total. Change it to `retries: 1` and run it again in a fresh target to see it block after 2.

What you learned: `retries: N` gives a shell or Python step N extra attempts. Use it for things that fail for outside reasons (a network call, a busy service), not to hide a bug. Every failed attempt is recorded in `errors.md`.

### Lesson 6: Your first Claude run

Goal: run a sequence that uses Claude, and see a reviewer that is not the builder.

The repository ships with one real sequence, `build-app`. It takes a short brief and does four steps:

1. `spec` writes the requirements, a list of testable features and a one-command test script.
2. `build` implements the features with tests, in the target project.
3. `test` is a reviewer in a fresh context. It runs the real program and is the only step allowed to mark a feature as passing.
4. `approve` stops for you.

If `test` finds a problem, the run goes back to `build` with the reviewer's notes attached.

```bash
sequence run build-app \
  "Build a Python CLI that converts temperatures between Celsius and Fahrenheit" \
  --target ~/sequence-demo/temp-convert --budget 3
```

A run like this takes 5 to 15 minutes. On the measured runs it cost about 0.7 to 1.2 USD in list-price terms; `--budget 3` stops it from spending more than 3 USD whatever happens. While it runs, nothing is printed until the end. In another terminal you can watch `changelog.md` in the run folder grow.

It ends at the approval step. Look at the project in `~/sequence-demo/temp-convert`, then approve:

```bash
sequence resume ~/sequence-demo/temp-convert/.sequence/runs/<run folder> --approve
```

What you learned:

- Each Claude step is its own fresh `claude -p` call, so the context never fills up with the history of the whole job.
- The builder cannot grade its own work. The gates check that it only changed what it may change.
- `--approve` answers yes to the next approval step only. A second approval step waits for its own yes.

### Lesson 7: Your own step skill

Goal: write your own Claude step and mix it with code steps.

A Claude step names a skill. The skills live in a plugin folder, and your own sequences, checklists and skills live together in a content home. Create a small one for the tutorial:

```bash
mkdir -p ~/sequence-demo/home/sequences
mkdir -p ~/sequence-demo/home/blocks/.claude-plugin
mkdir -p ~/sequence-demo/home/blocks/skills/seq-note
```

Create `~/sequence-demo/home/blocks/.claude-plugin/plugin.json`:

```json
{
  "name": "sequences",
  "version": "0.1.0",
  "description": "My own step skills for the sequence runner."
}
```

Create `~/sequence-demo/home/blocks/skills/seq-note/SKILL.md`:

```markdown
---
name: seq-note
description: Tutorial step. Writes a short note about the brief into the target folder. Used only by the sequence runner.
---

The arguments below this text give RUN_DIR, TARGET, STEP and ATTEMPT. You start with a clean context.

1. Read RUN_DIR/brief.md.
2. Write TARGET/note.md: a title line, then exactly three bullet points about the brief, one per line.
3. Last action: append exactly one line to RUN_DIR/changelog.md, built from the token below and the STEP and ATTEMPT arguments:

   SEQ-MARK-Note7c1f step=<STEP> attempt=<ATTEMPT>
```

The last step is the marker. Each skill contains a unique token that only exists in its own file. The step must write it, with its step name and attempt number, to the changelog. The runner checks for that line, so a step that never loaded its skill fails. (The token proves the skill was used. It is not a security boundary.)

Create `~/sequence-demo/home/sequences/note.yaml`:

```yaml
name: note
description: Write a short note with Claude, then check and transform it with code.
budget_usd: 0.5
steps:
  - id: write
    skill: seq-note
    model: haiku
    max_turns: 8
    max_budget_usd: 0.3
    gate:
      - bash: 'test "$(wc -l < "$SEQ_TARGET/note.md")" -ge 4'

  - id: shout
    run: |
      tr a-z A-Z < "$SEQ_TARGET/note.md" > "$SEQ_TARGET/NOTE-UPPER.md"
      cat "$SEQ_TARGET/NOTE-UPPER.md"
```

Point the runner at your home and run it:

```bash
export SEQUENCES_HOME=~/sequence-demo/home
sequence list
sequence run note "why sleep matters for athletes" --target ~/sequence-demo/note
```

It takes under a minute and costs about one cent with the `haiku` model. In `~/sequence-demo/note` you now have `note.md` (written by Claude) and `NOTE-UPPER.md` (made by the code step).

What you learned:

- `SEQUENCES_HOME` selects your content home. Without it the runner uses `~/.claude/sequences` if that folder exists, and the bundled examples otherwise. `SEQUENCES_HOME=` (empty) turns the home off.
- A `blocks/` folder replaces the bundled `plugin/` as a whole. In this tutorial home, `build-app` is still listed but its skills are missing, so do not run it with this home. Copy `plugin/skills/seq-*` into your `blocks/skills/` if you want both.
- Per-step settings: `model` (`opus`, `sonnet`, `haiku`), `max_turns`, `max_budget_usd`, `allowed_tools` and `timeout_min`.
- A step's `gate` list is where you put your own checks. A `bash` gate passes when the command exits 0.
- Claude steps and code steps mix freely in one sequence, and the same gates, retries and budget apply to both.

When you are done with this lesson, `unset SEQUENCES_HOME` to go back to the default.

### Lesson 8: Sending failures back for a fix

Goal: let a failing check send its output to a Claude step that fixes the problem.

Add `on_fail` to a step, naming the earlier step to go back to. Save as `~/sequence-demo/home/sequences/note-checked.yaml`:

```yaml
name: note-checked
description: Write a note, check it with code, and send failures back to the writer.
budget_usd: 1
steps:
  - id: write
    skill: seq-note
    model: haiku
    max_turns: 8
    max_budget_usd: 0.3

  - id: check
    run: |
      bullets=$(grep -c '^- ' "$SEQ_TARGET/note.md")
      [ "$bullets" -eq 3 ] || { echo "note.md has $bullets bullets, it must have exactly 3" >&2; exit 1; }
    on_fail: write
```

When `check` fails, the runner goes back to `write` and starts it again with the failure attached to the prompt:

```
PREVIOUS FAILURES, fix these first:
[run] exit 1
note.md has 5 bullets, it must have exactly 3
```

Then `check` runs again. This loop is how a failing test run feeds a Claude fix step, with the failure text in its prompt. In `build-app` the `test` step goes back to `build` the same way.

What you learned:

- A step with `on_fail` gets `max_retries` attempts in total (3 unless you set it in the file). When they are used up the run stops as `blocked`.
- The loop is bounded. For a shell or Python step the cap counts failures only, so running it again after a loop-back costs nothing. Every trip around the loop is caused by a failure, and failures are never reset (except by `resume`), so no loop can run forever.
- For a Claude step, `loop: {max_iterations: N}` sets its own attempt cap in place of `max_retries`.

### Lesson 9: Budget and caps

Goal: know what can spend money, and how the runner stops it.

There are three layers:

| Layer | Setting | What it limits |
|---|---|---|
| The run | `budget_usd` in the file, or `--budget` on the command line | Total spend. The run stops as `blocked: budget exhausted` when less than 0.05 USD is left |
| One call | `max_budget_usd` and `max_turns` on a step | One Claude call. Both can overshoot a little |
| Attempts | `max_retries`, `retries`, `loop` | How many times a step may fail |

Shell and Python steps cost nothing and are never blocked by an exhausted budget. A Claude step that hits its turn or dollar limit is judged by its gates like any other: if the work is not there, it fails and is tried again.

If a run blocks on budget and you want to go on, raise the total:

```bash
sequence resume <run folder> --budget 5
```

The cost figure is the CLI's own estimate at list prices. On a subscription it is not an invoice, but it is the right number to compare runs with.

### Lesson 10: Timed runs

Goal: start a run later, for example overnight.

`run` and `resume` accept a start time:

```bash
sequence run pipeline.yaml "plan for tomorrow" --target ~/sequence-demo/later --at 03:00
sequence run pipeline.yaml "plan for tomorrow" --target ~/sequence-demo/later --in 90m
```

| Option | Meaning |
|---|---|
| `--at HH:MM` | The next time the local clock shows that time (today if it is still ahead, otherwise tomorrow) |
| `--at "YYYY-MM-DD HH:MM"` | A date and time in local time. Must be in the future and less than 30 days away |
| `--in DURATION` | Wait this long first: `45s`, `90m`, `2h`, `1h30m` |

The runner creates the run folder at once, prints a line, and sleeps:

```
waiting until 2026-11-24 03:00:00: scheduled start. Ctrl+C stops, `resume` continues.
```

While it waits, `run.json` says `"status": "waiting"` and `summary.md` has a line `Held until 2026-11-24 03:00: scheduled start`. When the time comes, the run starts.

You can change your mind. Press Ctrl+C (the wait is saved in `run.json`), then:

```bash
sequence resume <run folder>            # waits out what is left of the time
sequence resume <run folder> --now      # starts immediately
sequence resume <run folder> --in 10m   # replaces the wait with a new start
```

The waiting process has to stay alive. Lesson 12 shows how to leave it running in the background. Try the idea safely with a short wait:

```bash
sequence run pipeline.yaml "scheduled run" --target ~/sequence-demo/timed --in 5s
```

What you learned: timing is a property of a run, stored in `run.json`, so it survives Ctrl+C and `resume`. The runner measures the wall clock, so a laptop that sleeps through the wait is on time when it wakes up. A machine that is switched off does nothing until you resume.

### Lesson 11: Surviving the usage limit

Goal: let a long run ride out a Claude usage limit without you.

Claude subscriptions have a 5-hour usage window. A long sequence can run into it. Without help the step that hits the limit fails, and the run stops. The runner handles this itself, in two ways.

**1. The early pause.** After every Claude call the runner notes how full the 5-hour window is. Before the next Claude call it checks the number. At 90 percent or more it stops all work and waits for the window to reset, so the next step is not cut off halfway:

```
waiting until 2026-11-23 19:43:00: session usage 94%, window resets 19:40, continuing 3 min later. Ctrl+C stops, `resume` continues.
```

**2. The limit wait.** If a call stops on the limit anyway, the runner reads the reset time from Claude's message and waits for it:

```
waiting until 2026-11-23 19:43:00: usage limit reached, window resets 19:40, continuing 3 min later. Ctrl+C stops, `resume` continues.
```

In both cases the runner continues 3 minutes after the reset, on the same step, with nothing lost:

- The call that hit the limit does not use up one of the step's attempts, and no gate runs on its half-finished work.
- The next call is told that the previous one stopped early because of the limit, and that it should check what already exists and continue where it stopped instead of starting over.
- The run folder, the budget and the cost so far carry on unchanged.

You control it with two options (on `run` and on `resume`, saved in `run.json`):

| Option | Default | Meaning |
|---|---|---|
| `--pause-at PERCENT` | 90 | How full the session may be before the early pause. `100` turns the early pause off and keeps only the limit wait |
| `--limit-buffer MIN` | 3 | Minutes to wait after the reset before going on |

To see it work without waiting for a real limit, use the two-step sequence below with a very low threshold. Save as `~/sequence-demo/home/sequences/two-notes.yaml` (it uses the skill from lesson 7):

```yaml
name: two-notes
description: Two Claude steps in a row, to watch the usage-limit pause.
budget_usd: 0.8
steps:
  - id: first
    skill: seq-note
    model: haiku
    max_turns: 8
    max_budget_usd: 0.3
  - id: second
    skill: seq-note
    model: haiku
    max_turns: 8
    max_budget_usd: 0.3
```

```bash
export SEQUENCES_HOME=~/sequence-demo/home
sequence run two-notes "why sleep matters" --target ~/sequence-demo/two --pause-at 1
```

The first step runs. Then the runner sees a session that is "at least 1 percent full" and prints the waiting line. Press Ctrl+C, and look at `summary.md`: it says `Status: interrupted`, with a `Held until` line. Now continue without waiting:

```bash
sequence resume ~/sequence-demo/two/.sequence/runs/<run folder> --now
```

The second step runs and the run finishes. (`--now` skips the stored wait and the stored usage number, which would only trigger the same pause again.)

Things to know:

- **Leave it running.** The runner has to be alive during the wait. Run it in `tmux`, `screen` or with `nohup` (lesson 12). If it is killed, `resume` picks the wait up again.
- **Command steps never wait.** They cost no tokens, so they run even when the session is nearly full.
- **Bounded.** After 12 calls in one run that really ended on the limit, it stops as `blocked`, so a limit that never clears cannot loop forever. `resume` starts the count again.
- **Unknown reset time.** If the message names no usable time, the runner tries again after 30 minutes.
- **Weekly limits** work the same way, as long as the reset is less than 8 days away.
- **The early pause needs the usage numbers** that Claude Code prints with each call. If a future version stops printing them, the early pause quietly does nothing, and the limit wait still works.
- The usage numbers are a fraction (0.94 means 94 percent), as observed with Claude Code 2.1.

### Lesson 12: Long runs in the background and from Claude Code

Goal: leave a run unattended, and start sequences from inside Claude Code.

**In the background.** Use a terminal multiplexer if you have one:

```bash
tmux new -s seq
sequence run build-app "Build a todo CLI in Python" --target ~/sequence-demo/todo --pause-at 85
# detach with Ctrl+B then D, and come back later with: tmux attach -t seq
```

Or `nohup`. It cannot run a shell function, so spell the command out:

```bash
nohup env PYTHONPATH="$HOME/Projects/sequences" "$HOME/Projects/sequences/venv/bin/python" -m sequence \
  run build-app "Build a todo CLI in Python" --target ~/sequence-demo/todo \
  > ~/sequence-demo/todo.log 2>&1 &
```

A run without a terminal never hangs at an approval step. It stops with exit code 3, and `summary.md` says `awaiting_approval`. You approve from any terminal:

```bash
sequence resume <run folder> --approve
```

To check on a run, `sequence status <run folder>` prints the summary, and `--json` prints the state for a program.

**From inside Claude Code.** The repository includes a small launcher skill. Link it once:

```bash
ln -s ~/Projects/sequences/entry/sequence ~/.claude/skills/sequence
```

Then, in any Claude Code session:

```
/sequence list
/sequence run build-app "Build a todo CLI in Python" --target ~/Projects/todo
/sequence status <run folder>
/sequence resume <run folder>
```

The launcher only starts the runner and relays the summary. It never does a step itself and never approves for you. A run that pauses for the usage limit is normal: the launcher leaves it alone.

### Lesson 13: The plan before a run

Goal: see roughly how long a run takes, how many tokens it uses and what it costs, before it starts.

Every `run` begins with a plan, printed to the screen and saved as `plan.md` in the run folder. It only informs: nothing waits for it and nothing stops because of it. To look at one without starting anything:

```bash
sequence plan build-app "a todo command line app"
```

```
Plan for build-app: 4 steps (spec, build, test, approve)
Numbers from built-in defaults.

| Step | Kind | Model | Time | Tokens in | Tokens out | Cost | Basis |
|---|---|---|---|---|---|---|---|
| spec | claude | opus | 50 s | 250k | 5k | $0.30 | rough default |
...
Expected: 2 min, 670k tokens in (mostly cached input), 13k out, $0.70.
Likely range: 65 s to 7 min, $0.35 to $2.10.
Worst case within the step caps: $6.00 (run budget $6.00).
```

Read it like this:

- **Expected** is the typical case. **Likely range** is the spread. **Worst case** is every Claude step using its full budget for every attempt it may take, held to the run budget. A cost above the budget is mentioned in the notes, and the run still starts.
- **Tokens in** is large because it counts the context Claude reads again on every turn (cache reads). It is the number Claude Code reports.
- **Basis** says where each number comes from. At first they are rough defaults measured on small runs. After runs finish, the plan uses your own history: the median of earlier runs, and their lowest and highest once there are three. History is one line of numbers per run (no text) in `history.jsonl` in your content home, so it needs a content home (`~/.claude/sequences`, see the reference).

You can also tell the plan what you know. Save this as `slow-job.yaml`:

```yaml
name: slow-job
steps:
  - id: crunch
    title: Crunch the numbers
    estimate: {minutes: 3}
    run: sleep 2
  - id: approve
    wait: approval
```

```bash
sequence plan slow-job.yaml
```

The table now shows 3 min for `crunch`, with the basis `from the sequence file`. `estimate` takes `minutes`, `tokens_in`, `tokens_out` and `cost_usd` (any of them), and your own history replaces it once there is some.

What you learned: a plan is information, built from history, the sequence file and defaults, in that order. `resume` prints the plan for the steps that are left.

### Lesson 14: Prompts, parameters and conditions

Goal: change what a sequence does without writing a skill, and without editing it for every run.

First the free part. Save this as `vary.yaml`:

```yaml
name: vary
description: Parameters, a condition and an optional step, with no Claude call.
params:
  mode: {default: quick, choices: [quick, full]}
  who: friend
steps:
  - id: hello
    env: {GREETING: "hello {{who}}"}
    run: echo "$GREETING, mode is $SEQ_PARAM_MODE"
  - id: deep
    when: {param: mode, equals: full}
    run: echo "the long check ran"
  - id: nice
    optional: true
    run: |
      echo "this step may fail"
      exit 1
  - id: wrap-up
    run: echo "finished after the optional failure"
```

```bash
sequence plan vary.yaml
sequence run vary.yaml "try parameters" --target ~/sequence-demo/vary
sequence run vary.yaml "try parameters" --target ~/sequence-demo/vary-full --param mode=full --param who=Ann
sequence run vary.yaml "try parameters" --target ~/sequence-demo/vary --param mode=huge
```

In the first run `deep` is `skipped` (its condition is false) and `nice` is `skipped` too (it failed, and it is optional), yet the run ends `done`. The second run does the long check. The third is refused with `error: parameter mode: 'huge' is not one of quick, full`, before any folder is made.

Change one value for one run, without editing the file, with `--set`:

```bash
sequence run vary.yaml "try parameters" --target ~/sequence-demo/vary-set --set 'hello/env={GREETING: "hi there"}'
```

Now a Claude step with no skill, only a prompt. It costs about a cent on haiku. Save this as `note-prompt.yaml`:

```yaml
name: note-prompt
params:
  topic: cats
defaults: {model: haiku}
steps:
  - id: write
    prompt: Write two sentences about {{topic}} into note.txt in {{target}}.
    effort: low
    max_turns: 6
    max_budget_usd: 0.3
    gate:
      - bash: 'test -s "$SEQ_TARGET/note.txt"'
```

```bash
sequence run note-prompt.yaml "a short note" --target ~/sequence-demo/prompt --param topic=owls
cat ~/sequence-demo/prompt/note.txt
```

What you learned:

- `params` give a sequence named inputs. `{{name}}` fills them into prompts, system prompts, instructions and `env` values. Scripts get them as `SEQ_PARAM_<NAME>` instead, so a value can never become code.
- `when` skips a step, with a parameter test or a `bash:` command. `optional: true` lets a step fail without stopping the run.
- A step with `prompt` and no `skill` needs no skill file. Gates, retries, budgets and the deny list apply to it like to any other Claude step. `system`, `effort`, `disallowed_tools`, `defaults` and `instructions` shape it further, and `prompt_file` reads a long prompt from a file.
- `--set STEP/KEY=VALUE` changes one value for one run, and `resume` applies it again.

## Part 3: Cheat sheet and troubleshooting

### Commands

```
sequence --version
sequence list
sequence plan <name | file.yaml> ["<brief>"] [--param NAME=VALUE] [--set [STEP/]KEY=VALUE]
sequence run <name | file.yaml> "<brief>" --target <dir> [--budget USD] [--at TIME | --in DURATION]
                                          [--param NAME=VALUE] [--set [STEP/]KEY=VALUE]
                                          [--pause-at PERCENT] [--limit-buffer MIN] [--json]
sequence status <run folder> [--json]
sequence resume <run folder> [--approve | --reject] [--budget USD] [--now | --at TIME | --in DURATION]
                             [--pause-at PERCENT] [--limit-buffer MIN] [--json]
```

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Done |
| 1 | Blocked (read `summary.md`) |
| 2 | Bad input or setup error (an `error:` line says what) |
| 3 | Waiting for a human (`resume --approve`) |
| 130 | Interrupted by Ctrl+C or SIGTERM (resumable) |

### Step keys at a glance

| Key | For | Meaning |
|---|---|---|
| `id` | all | Unique name |
| `skill` | Claude step | Step skill to run |
| `run` / `python` | code step | Script or snippet |
| `prompt` / `prompt_file` | Claude step | The instruction itself (alone), or extra text next to a `skill` |
| `wait: approval` | approval step | Stop for a human |
| `model`, `max_turns`, `max_budget_usd` | Claude step | Limits for the call |
| `allowed_tools`, `disallowed_tools` | Claude step | Tools the step may use, and more to deny |
| `system`, `effort` | Claude step | System prompt addition, effort level |
| `env` | code step | Extra environment variables |
| `when`, `optional` | any step | Run only under a condition, or may fail without stopping the run |
| `title`, `estimate` | any step | A label and a hand-written estimate for the plan |
| `timeout_min` | Claude and code steps | Wall clock timeout |
| `retries` | code step | Extra attempts |
| `loop: {max_iterations: N}` | any step | Attempt cap |
| `on_fail` | any step | Earlier step to go back to on failure |
| `gate` | any step | Checks the runner makes after the step |
| `freeze` | any step | Files to lock after the step passes |

### Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `error: claude binary not found` | Put `claude` on your `PATH` or set `SEQUENCE_CLAUDE_BIN` |
| A Claude step fails with "Not logged in" | Log in with the `claude` CLI first. The runner uses that login |
| `mapping values are not allowed here` when loading | A one-line `run:` contains `: ` or ` #`. Use a block: `run: |` |
| `step X needs exactly one of skill, prompt, wait, run or python` | A step has none of them, or two |
| Blocked with "used all N attempts" | Open `summary.md`, read the last failure, fix it, then `resume` |
| Blocked with "budget exhausted" | `resume --budget <higher total>` |
| Exit code 3 and nothing happens | The run waits at an approval step: `resume --approve` |
| A run seems stuck and prints nothing | It may be waiting. Check `status`, or look for `"status": "waiting"` in `run.json` |
| `resume` waits when you want it to go | Add `--now` |
| The runner was killed during a wait | `resume <run folder>` waits out what is left |
| A step fails with `skill seq-x not used: changelog.md has no line ...` | The skill did not write its marker line. Check that the last instruction in its `SKILL.md` is intact |

### Where next

- The [reference](REFERENCE.md) documents every key, gate and file in detail, plus the safety model and the limitations.
- `sequences/build-app.yaml`, `plugin/skills/` and `checklists/app-basics.yaml` are the working example of a real sequence, its step skills and a checklist.
- `docs/spike.md` records what was measured about `claude -p` before the design was fixed.
- Read a sequence file before you run one you did not write. A `run` or `python` step is code that runs as you.
