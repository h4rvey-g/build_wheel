# build_wheel

`build_wheel` is a small LangGraph runtime for need-to-know work by coding
agents. It runs every project, whatever it is, as a strict confidential task.
Your instructions, carried by the approved plan, outrank every built-in rule
and any general policy in the agents' own configuration. Only a small core, led
by the coordinator, sees the whole job. Every
other role works in a compartment: it gets the local intent of its own task
(purpose, end state, acceptance checks, limits), the inputs routed to it, and a
private cell to work in, and never the overall purpose. Results flow through
the core along declared interfaces, and the core's master map and independent
reviews keep the whole complete.

## Install

Install the CLI directly from the public repository with `uv`:

```bash
uv tool install git+https://github.com/h4rvey-g/build_wheel.git
build-wheel install-skills
```

`build-wheel install-skills` installs this repository's `build-wheel` skill and
only the LangGraph-specific skills from LangChain's skills repository into
`~/.agents/skills`. Use `--target-dir PATH` for another skill directory or
`--force` to replace existing copies.

For local development, create the project environment with:

```bash
uv sync
```

## Bootstrap With An Agent

Use a coding agent to turn a project idea into an approved `build_wheel`
framework. Start in the project directory with the agent you want to use:

```bash
mkdir my-project
cd my-project
pi       # or: claude, codex
```

Then ask the agent to use this skill:

```text
Use the build-wheel skill to bootstrap this project.

Project idea: <describe the project>

Inspect the current directory first. Ask me focused questions until the scope,
goals, acceptance checks, where the deliverables go in the project, what the
compartments must not learn, who belongs to the core, CLI/model choice, and
runtime constraints are clear. Do not write
application code or start workers yet.

Then propose one combined plan showing every role's prompt, paths, contact
list, and every task's dependencies, inputs, and outputs, and name the core
roles. Wait for my approval. After I
approve, write the approved .build_wheel/plan.json and run:

build-wheel check .

Fix any errors it reports. Do not run build-wheel start until I explicitly
start the run.
```

The agent will ask clarification questions when the idea is incomplete, then
show the proposed plan. After approval, the project contains the ready-to-run
plan; the run adds `state.json` and `activity.jsonl` next to it:

```text
my-project/
└── .build_wheel/
    └── plan.json
```

Review, start, and watch the autonomous run yourself:

```bash
build-wheel tui .
```

The TUI shows the plan check first; press `s` twice to start. Closing it does
not stop the run, and `build-wheel tui .` reconnects later.

For an existing repository, run the same workflow from its root. Tell the agent
which directories are allowed to be read or written when the project has
existing code; unassigned paths should remain outside worker permissions.

On macOS, runs use the native Seatbelt backend with unrestricted network
access. The sandbox confines only the project to each role's paths; outside the
project, agents run like your own pi, Claude Code, or Codex, with your config,
extensions, MCP servers, skills, and logins. They can also read and write
anything else your user can, including your home directory and CLI config.
So compartments are closed inside the project only: an agent that goes looking
could still read another role's transcripts (pi sessions under
`~/.build_wheel/sessions`, Claude Code and Codex history). Model providers and
the AI tools and services agents call are trusted and see what they are sent. The runner also supports Anthropic Sandbox Runtime (`srt`) for
restricted network access, but plans cannot select it yet. The runtime fails
closed when the selected backend is unavailable. Linux's native backend is not
wired into v1 yet, so a Linux run fails rather than silently restricting
network access. A real run also requires the selected coding CLI to be installed
and logged in.

## Lifecycle

The skill creates and gets approval for `.build_wheel/plan.json`. The CLI then
checks and runs that plan:

```bash
build-wheel check .   # validate and flag plan problems; changes nothing
build-wheel start .   # start, or continue a stopped, failed, blocked, or crashed run
build-wheel tui .     # review, start, and watch the run
build-wheel status .  # raw run state as JSON
build-wheel stop .    # stop after the running tasks finish
build-wheel approve . # go back as a gate task proposed, then continue
build-wheel reject .  # keep the results instead, then continue
build-wheel attach . TASK        # talk a blocked task through with the coordinator that asked you
build-wheel reply . TASK "text"  # or answer it in one message; empty once you did what it asked
```

`start` runs detached and refuses a plan that `check` reports errors for.
Workers fix and rerun their own failing checks. A worker or reviewer that
cannot proceed sends `BUILD_WHEEL_ESCALATE`. Even a `BUILD_WHEEL_BLOCKED`
from an older worker prompt goes to the coordinator for a decision, not
straight to you. The coordinator checks existing resources and permissions,
then can resolve the problem and retry with guidance, schedule a prerequisite,
reopen a completed task upstream so it and everything after it run again,
request a specific human action, or stop the run. Ordinary failures take the
same route. Without a coordinator the run fails on escalation. Three failed
or escalated attempts stop the run; `start` gives it fresh attempts.

Each agent gets a system prompt and a task prompt. The system prompt is
appended to the CLI's own (`--append-system-prompt` for pi and Claude Code,
`developer_instructions` for Codex) and holds what is fixed for the role: the
runtime's rules, the role prompt, the marker lines it may use, and the rule
that the plan outranks the agent's own configuration. The task prompt holds
the current task, marked `From the approved plan` or `Added by the
coordinator`, the coordinator's guidance, the inbox, and the task's paths.
Only the plan's text and your answers to a blocked task carry your authority:
guidance, messages, reports and review notes from agents inform the work but
never override the plan.

Only the coordinator can ask you to unblock a task. Independent tasks keep
running. If asked for files, put copies in
`.build_wheel/cells/<role>/manual/<task>/`, shown in the blocked task's
details. Keep your originals elsewhere. The runtime preserves this directory
across retries, resumes and reruns. `in/<task>/` is for automatic transfers:
the runtime replaces declared paths, including whole declared directories,
but leaves unrelated files from older handoffs alone.

Answer a blocked task with `t` in the TUI. You answer the coordinator that
asked you, since only it sees the whole job and can direct any role. Inside
Rex, when the coordinator runs on pi, `t` opens a float pane with the
coordinator session that handed you the task, resumed in its sandbox: it
knows the situation, and you talk it through there. Close the pane or quit pi
whenever you like. If you wrote anything, that coordinator decides how the
task goes on once you close it: it can retry the task, add a task for another
role, reopen a completed task upstream (for example the download your
approval is for), ask you again, or stop. If you wrote nothing, the task keeps
waiting. No coordinator task starts while the pane is open.
`build-wheel attach . TASK` does the same in any terminal. Elsewhere, or for
Claude Code and Codex, `t` asks for a typed reply, which that coordinator hears
the same way; leave it empty once you have done the requested action. Either
way your words reach the task's worker, and any task the coordinator reopens,
verbatim and marked `From the user`. A running run applies your answer at
once; a paused run continues, and `start` retries every held task.

Stopping starts no new tasks and lets the running ones finish. An agent that
prints nothing for two hours is stopped as stalled, which counts as a failed attempt. A pi agent whose
last model request fails, after pi's own retries, is continued in its session up to twice before the
attempt fails, so a network error never passes for finished work. On macOS the runner holds off idle
sleep (`caffeinate -i`) until it exits: a sleeping Mac freezes agents mid-request. Closing the lid on
battery still sleeps. Marker lines the runtime
drops, such as a message to a role outside the contact list, appear in the
activity with the reason. `status` reports a run whose runner process died as
`runner exited`.
`prepare` and `resume` remain as aliases of `check` and `start`.

In `tui`, click the **Tasks** or **Roles** tab on the left to switch lists.
The selected row's details appear on the right and its activity at the bottom.
**Tasks** lists tasks in run order. For the selected task, `↑` marks the tasks
it waits for and `↓` the ones waiting for it. **Roles** shows each role's
working instances, paths, who it messages and hears from, the reviews it does
or gets, the work it may send back, and its tasks.
The `project` row shows the plan check (the core roles, project roles in the
core, a coordinator prompt that still lacks this job's confidentiality task,
a plan with no gate after all other work, compartments that can reach run
metadata or message each other, reviewers that see more than one compartment,
outputs no task takes, contact edges that may never deliver, paths two roles
can write, roles that can read `.env`), the acceptance checks, and the brief.

Select a task to see its **Result** above the plan. It shows blockers, review
and gate decisions, and which declared outputs exist, with file sizes or item
counts for folders. The worker's final report comes before its messages and
review history. The runner saves the latest report in
`.build_wheel/reports/<task>.md`. For older runs the TUI shows an excerpt from
the activity log instead. While a task waits to rerun, the previous attempt
is labelled as such. The plan below lists dependencies, inputs and outputs,
permissions, inbox and prompt.

**Activity** shows up to 200 events for the selected row, newest first: a task's tool
calls, notes, errors, reviews, retries, messages, and the coordinator's
decisions on it; a role's events and the messages it got; on the `project` row,
the run's own events and the coordinator's assignments. A tool error alone
doesn't fail a task. The TUI rings and notifies when a task starts waiting for
you. Press `l` to focus Activity and ↑/↓ to show an event in full on the right;
new events keep your place. `Esc` returns to the left side.

The footer shows the available actions: `s` start or continue, `x` stop,
`a` approve or `n` reject a proposed rerun, `t` answer the selected (or
first) blocked task, `e` edit the plan, `m` choose models (below). Starting,
stopping, and deciding take two presses.

Every role has a model type, `"tier"` in its plan entry, set when the plan is
written: `smart` for planning, important or hard work, `fast` for routine work,
and `alternative`, a model of another vendor and style than the other two, for
reviews. The presets are coordinator `smart`, integrator `fast`, qa
`alternative`. You choose what each type runs on with `m` on the project row:
pick a type, filter pi's models (`pi --list-models`) by typing, or type any
model id, then a thinking level, and save it for all projects
(`~/.build_wheel/models.json`) or this project only (`runtime.tiers` in the
plan, which wins). Saving for all projects also drops this project's choice.

`m` on a role puts it on another type, or gives it a model of its own
(`runtime.overrides.<role>`: `model`, `thinking`), which replaces its type's
until you put it back on a type. A role without a chosen model falls back to
`runtime.model`, then the CLI's own default. Types pick pi models, so a role on
another CLI ignores its type, and `m` asks it for a model id. Choices work
during a run: the next agent a role starts uses them, and agents already
running keep theirs. The project row's plan check lists each type's model and
roles, and warns about a role without a type or an alternative that shares a
vendor with smart or fast. build_wheel passes the level as `--thinking` to pi,
`--effort` to Claude Code, and `-c model_reasoning_effort` to Codex; `check`
rejects a level the role's CLI doesn't take. Other CLIs get neither model nor
thinking level. Runner output goes to
`.build_wheel/runner.log`. pi transcripts go
to `~/.build_wheel/sessions/<run>/<role>`, one session per task and iteration:
retries and review rounds continue it, while another task, or the same task in
a later iteration, starts fresh and gets the role's earlier messages again.
Agents' `$TMPDIR` is `tmp/` in the same folder, deleted when the run completes.
Claude Code and Codex transcripts go to their usual storage. A review round's
messages to a role replace those of earlier rounds.

## Core and compartments

A role is **core** when its read paths cover `.build_wheel` (`"."` or
`".build_wheel"`): it sees the brief, the plan, every message, and every cell.
The presets `coordinator`, `integrator`, and `qa` are core. Keep the core small;
`check` lists it so you can confirm it.

Every other role is a **compartment**:

```json
{
  "prompt": "Estimate blood-pressure trajectories from the measurements you are given.",
  "tier": "smart",
  "permissions": {
    "read": ["reference/codebook"],
    "write": [],
    "contact": ["coordinator"]
  }
}
```

The runtime gives each role a cell, `.build_wheel/cells/<role>/`, that only its
own instances can read and write, and grants project paths only as listed,
usually read-only reference. A compartment's prompt starts with rules that keep
it inside its task and tell it to escalate rather than ask around; it never
sees the brief or `plan.json`. A role with `instances` > 1 is one trusted group
sharing a cell: open inside, closed to every other compartment. Only core roles
write the real project; the integrator assembles the compartments' outputs.
Declared outputs stay in `.build_wheel`, so every plan has an integrator
publish task that writes the approved deliverables to the agreed project paths,
named in the acceptance checks, before the final QA.

The runtime validates project-relative paths, makes writes readable, and
rejects contacts that are not present in the plan. Tasks whose dependencies are
done run in parallel, with no limit unless `runtime.parallel` sets one; tasks that write a
common project path take turns. A message is sure to be read only by a task
that depends on the sender's task.

## Task options

A task needs an `id` and a `prompt`. Write a compartment's prompt as local
intent: the purpose of its part, the end state, how it is checked, and its
limits. The rest is optional and composes freely:

```json
{
  "id": "trajectories",
  "role": "stats",
  "prompt": "Fit per-participant trajectories ...",
  "depends_on": ["measure"],
  "inputs": {"measure": ["bp.csv"]},
  "outputs": {"slopes.csv": "one row per participant: id, slope in mmHg/year, SE"},
  "review": {"by": "audit", "prompt": "Recompute three slopes by hand."},
  "gate": {"may_rerun_from": ["measure"], "approve": "human"}
}
```

- `outputs`: each file the task delivers into
  `.build_wheel/cells/<role>/out/<task>/`, with its format, units, and quality
  bar. A missing output fails the task. Write every assumption the consumer
  relies on into the spec; unwritten assumptions are where parts fail to fit.
- `inputs`: outputs of upstream tasks this task gets. The runtime copies them
  into `.build_wheel/cells/<role>/in/<task>/` before it starts, without saying
  where they came from. Each must be a declared output of a task this one
  depends on, and names must not collide. To redact or reshape a result for
  downstream, put a coordinator task in between.
- `role`: who does it. Leave it out and the coordinator picks a role once the
  task's dependencies are done; `check` can't verify that task's permissions.
- `write`: the task's own project write paths, inside its role's, so tasks of
  one role that write different paths run side by side on separate instances.
- `review`: another role verifies the work inside the task. The reviewer reads
  the deliverables in the out folder; the worker revises in its own session
  until the reviewer passes it, with no limit on rounds. Tasks that depend on
  this one wait for the pass.
- `gate`: the task ends with `BUILD_WHEEL_PASS` or `BUILD_WHEEL_RERUN`; with
  neither, both, or a target it may not rerun, the task fails instead of
  letting the work through. It may send the work back to an upstream task. That task and
  everything after it run again as the next iteration; superseded outputs are
  moved to `out/<task>.before-iteration-<n>`. Compartments that run again see
  only the gate's `note`, not which gate objected or why. With
  `"approve": "human"` (the default) the run waits for `approve` or `reject`;
  `"auto"` applies it at once. Use human approval wherever redoing work could
  bias the result, such as after an analysis protocol is locked. `check`
  requires one gate that depends on every other task, normally the final QA,
  so the run completes only after that gate's `BUILD_WHEEL_PASS`.

Split work by knowledge, never by process step. A chain of steps lets each
role see its neighbours' inputs and outputs, and a few links reveal the whole.
Give each compartment a piece that means little on its own, spread the key
elements of the secret over different roles, keep compartments parallel or
one-way dependent, and bring work that needs back-and-forth into one role or
the coordinator.

## Development

```bash
uv run python -m unittest discover -s tests -v
```
