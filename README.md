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
runtime constraints are clear. Confirm the concrete models for all roles
and the independent plan auditor before checking the plan. Do not write
application code or start workers yet.

Record my original request and answers in .build_wheel/requirements.json
without credentials. Confirm the record with me. Write the proposed plan to
.build_wheel/plan.json and run build-wheel check . for the independent audit.
Fix gaps in the plan; ask me about conflicts or changes to my requirements.

Show me the audited plan and findings, including every role's prompt, paths,
contacts and every task's dependencies, inputs and outputs. Name the core
roles. Wait for my approval. I will start the run myself.
```

The auditor reviews the proposed work before approval. The project workers
start only when you start the run. Keep this directory private and Git-ignored:

```text
my-project/
└── .build_wheel/
    ├── requirements.json  # user's words, clarifications and explicit changes
    ├── plan.json          # executable plan
    ├── plan-audit.json    # latest completed review
    └── plan-history/      # per-review snapshots and evidence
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

## Choose models during planning

Before `check`, set concrete model IDs in `.build_wheel/plan.json`. For example,
replace the IDs below with ones available to your CLI:

```json
{
  "runtime": {
    "cli": "pi",
    "tiers": {
      "smart":       {"model": "provider/planner"},
      "fast":        {"model": "provider/worker"},
      "alternative": {"model": "another-provider/reviewer"},
      "dirty":       {"model": "provider/plan-auditor"}
    }
  }
}
```

The coordinator uses `smart`, the integrator `fast`, and QA `alternative`.
The independent plan auditor **requires** `runtime.tiers.dirty.model` for
the plan's default CLI, including Claude Code and Codex. It never inherits
the QA or shared model. A thinking level is optional.

Every request using the `dirty` tier, including the plan auditor, starts its
build-wheel system text with the bundled body of [dafeiyu.md](https://github.com/ZiChuanLan/some-magic/blob/636556696e3f66920317431f7ff51b1ac0147f4f/dafeiyu.md).
This is a style reference; role permissions, required questions and output
formats still apply. There is no runtime download. A different tier or an
explicit role model does not get this prefix, even for the same model ID.

For each declared project role, the order is `runtime.overrides.<role>.model`,
then its tier's model (pi only), then an explicit shared `runtime.model`.
You don't have to fill unused tiers. An unresolved model blocks `check`
**before any model call**. The check validates the selection, not provider
availability. You can edit JSON or use `m` in the TUI before checking.

## Plan audit

For a new project, `build-wheel init .` creates both input templates. For
an existing plan, add `.build_wheel/requirements.json` before the next start
or resume. Record the user's request separately from the planner's brief:

```json
{
  "original_prompt": "Generate a PDF report and revise it until a reviewer approves it.",
  "clarifications": [{"question": "Destination?", "answer": "results/report.pdf"}],
  "approved_changes": []
}
```

Redact credentials. Preserve the original wording and append only explicit
changes as user statements. The CLI cannot authenticate a transcript:
review this file before approving the plan.

`build-wheel check .` performs local structural checks first. If they pass,
it makes a **fresh model call** in a separate session. The built-in auditor
can read only the two input snapshots inside the project, cannot write to
the project and is not a task in the plan. It uses the plan's default CLI
(pi, Claude Code or Codex) with the `dirty` model selected in the plan.
The same sandbox and provider trust limits described above
apply. Don't put secrets in either file.

The auditor maps the requirements to tasks and evidence, then looks for a
path where every gate passes but the user goal is unmet. For example, a
reproducible negative study doesn't satisfy a request to continue exploring
until a novel lead is found. Limits and the outcome when no lead qualifies
need explicit agreement.

- **PASS** (exit 0): review the exact version before starting it.
- **REVISE** (exit 2): repair the plan and check again.
- **CLARIFY** (exit 2): resolve the questions with the user, record the
  answers and check again. Do not silently weaken the goal.

Missing inputs, errors and ambiguous replies also block launch. The TUI
project row shows the saved review. Starting or resuming checks the SHA-256
hashes of the effective plan and requirements locally without another model
call. Editing either input (including in-plan model settings) requires a
fresh check before the next launch. The background runner verifies the same
audit again. This covers the starting plan, not tasks added during execution.

## Lifecycle

```bash
build-wheel check .   # validate, run the independent auditor and save the verdict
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
and sees what the task's out folder actually holds, then can resolve the
problem and retry with guidance, schedule a prerequisite, reopen a completed
task upstream so it and everything after it run again, request a specific
human action, or stop the run. Ordinary failures take the
same route. Without a coordinator the run fails on escalation. Three failed
or escalated attempts stop the run; `start` gives it fresh attempts.

Each agent gets a system prompt and a task prompt. The system prompt is
appended to the CLI's own (`--append-system-prompt` for pi and Claude Code,
`developer_instructions` for Codex) and holds what is fixed for the role: the
runtime's rules, the role prompt, the marker lines it may use, and the rule
that the plan outranks the agent's own configuration. The task prompt holds
the current task, marked `From the approved plan` or `Added by the
coordinator`, the coordinator's guidance, the inbox, and the task's paths.
Only the plan's text and your answers to a blocked task carry your authority;
where an answer conflicts with the plan, your answer wins. Guidance,
messages, reports and review notes from agents inform the work but never
override the plan.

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
Errors and warnings come first; the notes to confirm, including the audit's
coverage, are counted there and listed below the brief.

When something waits for you, a banner above the lists shows it in full with
the keys that answer it: a blocked task's question, a proposed rerun, or why
the run failed. If plan errors keep the run from continuing, it says so
instead of offering `s`. A damaged `state.json` shows as `state unreadable`
and turns starting off, so the run's progress isn't overwritten. Unreadable
lines in the activity log are skipped and counted in the Activity title.

Select a task to see its **Result** above the plan. It shows blockers, review
and gate decisions, and whether the declared outputs exist. After a rerun moved
them aside, it gives the folder they are in now. The worker's final report comes before its messages and
review history. The runner saves the latest report in
`.build_wheel/reports/<task>.md`. For older runs the TUI shows an excerpt from
the activity log instead. While a task waits to rerun, the previous attempt
is labelled as such. The plan below lists what the task needs and the files it
takes from each task, its outputs with their sizes (item counts for folders),
its inbox and its prompt. The inbox has only messages no earlier task of the
role has read. Paths appear only when the task narrows its role's; the role's
own are on the **Roles** tab.

**Activity** shows up to 200 rows for the selected row, newest first: a task's tool
calls, notes, errors, reviews, retries, messages, and the coordinator's
decisions on it; a role's events and the messages it got; on the `project` row,
the run's own events and the coordinator's assignments. An agent's tool calls in
a row fold into one `▸` row with the latest call; `Enter` lists them all. A
step names its role only when it isn't the task's own, and on the Roles tab it
names the task. Paths inside the agent's own cell are shortened; the full event
has them whole. A tool error alone doesn't fail a task. The TUI rings and notifies when a task starts waiting for
you. Press `l` to focus Activity and ↑/↓ to show an event in full on the right;
new events keep your place. `Esc` returns to the left side.

The footer shows the available actions: `s` start or continue, `x` stop,
`a` approve or `n` reject a proposed rerun, `t` answer the selected (or
first) blocked task, `e` edit the plan, `m` choose models (below), `?` explain
the symbols and keys. Starting, stopping, and deciding take two presses.

On the project row, `m` selects the model for a tier. For pi you can filter
the list or type a model ID, then save it for this plan only or for this plan
and future projects. `init` copies the defaults in `~/.build_wheel/models.json`
into the new plan. Subsequent changes to the defaults don't change existing
plans. For an older project, confirm and save each missing choice in the plan.

On a role, `m` selects its tier or an individual model. Explicit live model
changes apply to the next agent, not one already running. After a plan edit,
run `check` again before the next start or resume. The project row shows the
planned models and flags missing choices. Thinking levels are passed as
`--thinking` to pi, `--effort` to Claude Code and `-c model_reasoning_effort`
to Codex.

Runner output goes to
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
  bar. An output that is missing, an empty file or a folder without a file
  gets the worker one more turn in its session, before any review round; if
  it is still missing, the task fails. Write every assumption the consumer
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
  moved to `out/<task>.before-iteration-<n>` (a retry within an iteration
  keeps its earlier attempt's work). If the task the work goes back to is a
  compartment, it sees only the gate's `note`, not which gate objected or why;
  compartments after it hear only that work they depend on was redone, and a
  task that hadn't run yet starts as usual. With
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
