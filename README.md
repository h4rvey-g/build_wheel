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
two built-in auditors each make a **fresh model call** in a session of their own.
The plan auditor reads the two input snapshots. The need auditor reads your
request and, for each compartment, only the text that role will receive. Neither
can read anything else in the project or write to it, and neither is a task in
the plan. Together they can take half an hour or more on a large plan. They use the plan's default CLI
(pi, Claude Code or Codex) with the `dirty` model selected in the plan.
The same sandbox and provider trust limits described above
apply. Don't put secrets in either file.

The auditor maps the requirements to tasks and evidence, then walks through
the run as the runtime would execute it:

- where each task gets what its prompt needs;
- whether a rejection can go back to the task that must change;
- what ends each loop if nothing ever passes;
- whether the goal can be reached at all, and how early the run finds out;
- obvious waste: redundant tasks and checks, work that goes on after its
  outcome is settled, records the runtime keeps already, needless complexity.
  Compartments, independent verifiers and roles you asked for are not waste.

The need auditor checks whether each role is told what its choices depend on (see
[Who is told what](#who-is-told-what)), and whether you have said what the result
adds and for whom, what it should resemble, and what would make it worthless. For
an open job, such as finding a result or designing a product, a missing answer
becomes a question to you and blocks the PASS.

The plan auditor also looks for a path where every gate passes but the user goal is unmet.
For example, a reproducible negative study doesn't satisfy a request to
continue exploring until a novel lead is found. Limits and the outcome when no
lead qualifies need explicit agreement.

What a normal run would hit, and the planner can fix, is a finding and blocks
the plan. Anything less likely, cheap, or following from your own choice is a
risk: `check` and the TUI show it as a warning, and it doesn't block. A model's
judgment varies between audits of the same plan, so read the risks of a PASS.

- **PASS** (exit 0): review the exact version, and its risks, before starting it.
- **REVISE** (exit 2): repair the plan and check again.
- **CLARIFY** (exit 2): resolve the questions with the user, record the
  answers and check again. Do not silently weaken the goal.

Missing inputs, errors and ambiguous replies also block launch; a reply in the
wrong form gets one more turn first. The TUI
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
build-wheel steer . "Have fetch use the local copy and add a check before report"
build-wheel stop .    # stop after the running tasks finish
build-wheel approve . # go back as a gate task proposed, then continue
build-wheel reject .  # keep the results instead, then continue
build-wheel attach . TASK        # talk a blocked task through with the coordinator that asked you
build-wheel reply . TASK "text"  # or answer it in one message; empty once you did what it asked
```

**During a live run**, press `c` anywhere in the TUI or use
`build-wheel steer . "…"` to ask the coordinator a question or give an
instruction. Name the task IDs if you have particular work in mind. You don't
need to wait for a blocker. Commands queue in order; a busy coordinator
finishes its current decision first. Check **project → Activity** for the
response, redirects and rejected instructions, or read
`.build_wheel/activity.jsonl`. Commands and replies are logged; keep
credentials out of them. Sending a command never starts or resumes a run.

Whatever in a command holds beyond one attempt, such as how to write or what to
leave out, the coordinator makes a rule for the roles it concerns. A rule quotes
your words exactly, stands in those roles' system prompts from their next start,
and survives reruns and restarts; Activity shows it as `your rule from now on`.
Finished work isn't redone at once: the final gate checks every command you gave,
except plain questions, and sends back work that misses one.

The coordinator can add or change tasks, guide pending work, stop new starts,
or redirect a running task. For each redirect it chooses whether to let the
current CLI call finish (`after`) or stop that task's process group, including
its tools (`interrupt`). The latter can leave partial writes and cannot undo
external actions. Other workers keep running. Once the old call exits, its
result and messages are discarded without counting a failure. The worker
continues with the files on disk, the updated task and the coordinator's
task-specific guidance, not your full command. pi reuses the task session.
Normal dependencies, reviews and approvals still apply, even if the command
arrived during review. Use `t` for a blocked task and `a`/`n` for a rerun
proposal.

`start` runs detached and refuses a plan that `check` reports errors for.
Workers fix and rerun their own failing checks. A worker or reviewer that
cannot proceed sends `BUILD_WHEEL_ESCALATE`. Even a `BUILD_WHEEL_BLOCKED`
from an older worker prompt goes to the coordinator for a decision, not
straight to you. The coordinator checks existing resources and permissions,
and sees what the task's out folder actually holds, then can resolve the
problem and retry with guidance, schedule a prerequisite, change the task
itself (see below), reopen a completed task upstream so it and the work its new
result reaches run again, request a specific human action, or stop the run. Ordinary
failures take the same route. Without a coordinator the run fails on escalation. Three failed
or escalated attempts stop the run; `start` gives it fresh attempts.

The coordinator can change the plan's tasks while the run goes on, in any of
its replies, with `BUILD_WHEEL_CHANGE`: a task's `prompt`, `depends_on`,
`inputs` or `outputs`, and a gate's `may_rerun_from`. So a missing input or a
task that a loop reruns for nothing is fixed once, not noted every round. A
change lasts for the rest of the run and applies from the task's next start; a
finished task keeps its result until the work goes back to it. The brief, the
acceptance checks, roles, paths, models, reviews and gate prompts stay as you
approved them, and no change may let a task skip a gate or reviewed task it
waits for. The changes in one reply apply together or not at all; if they don't
fit, the coordinator gets one turn to correct them. They take no approval:
the activity shows each with its reason, and `state.json` keeps the approved and
the changed task under `changed_tasks`. `plan.json` stays as audited. If you
rewrite a changed task there, your version replaces the coordinator's.

Each agent gets a system prompt and a task prompt. The system prompt is
appended to the CLI's own (`--append-system-prompt` for pi and Claude Code,
`developer_instructions` for Codex) and holds what is fixed for the role: the
runtime's rules, the role prompt, your rules for it, the marker lines it may use, and the rule
that the plan outranks the agent's own configuration. The task prompt holds
the current task, marked `From the approved plan`, `Added by the
coordinator` or `Changed by the coordinator`, the coordinator's guidance, the inbox, and the task's paths.
Your live commands go to the coordinator as your instructions. Workers get
the plan, your rules and your answers to a blocked task as your instructions; where an
answer conflicts with the plan, your answer wins. Guidance,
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
`c` command the coordinator, `a` approve or `n` reject a proposed rerun,
`t` answer the selected (or first) blocked task, `e` edit the plan, `m` choose
models (below), `?` explain the symbols and keys. Starting, stopping, and
deciding take two presses.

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

## Who is told what

Compartments don't see the brief, but a role that doesn't know what its work is for
can only follow its wording. `project.need_to_know` tells each role the facts its
choices depend on, and nothing more:

```json
"need_to_know": [
  {"text": "The result is for readers of a cardiology journal.", "roles": ["analyst", "validator"]}
]
```

The runtime puts each fact in the system prompt of the roles it names, which must
be given, and of no other compartment. Core roles see every fact with who was told
it. `check` warns about roles that are told nothing. The need auditor must state for
every compartment what it decides and what it needs to know, and quote the words
that tell it. The runtime checks each quote against the text that role gets, and a
gap blocks the PASS. The TUI lists all facts
for your approval. What only emerges during the run reaches roles as a declared
input, such as a brief the coordinator writes after a decision.

A worker or reviewer that lacks a criterion can ask the coordinator with
`BUILD_WHEEL_ESCALATE {"question": "..."}`. The coordinator answers with what that
role may know, or makes the choice itself, and the worker goes on in its session.
Questions aren't failed attempts, up to three per task; Activity shows them.

## Your rules

`project.rules` in the plan holds your lasting instructions, in your words:

```json
"project": {
  "brief": "...",
  "acceptance": ["..."],
  "rules": [{"text": "Do not correct for multiple testing within a round.", "roles": ["analyst", "writer"]}]
}
```

The runtime puts each rule in the system prompt of the roles it names, or of
every role without `roles`, for the whole run. Whoever reviews those roles' work or
may send it back is told too, so no reviewer asks for what you ruled out; core
roles see all rules. Rules outrank task prompts, guidance and review notes, and
the later of two conflicting ones wins.

The gate after all other work gets everything you asked for as a numbered list:
the original request, the audit's coverage rows, your clarifications and
approved changes, the rules, your live commands and your replies. Its
`BUILD_WHEEL_PASS` must show each item met, with evidence. A pass that leaves one
out is refused: the gate gets one more turn, then the attempt fails. If you give
a command while it runs, it judges again. This needs a core role, normally `qa`;
`check` warns otherwise. The evidence is still a model's own judgment.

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
  letting the work through. It may send the work back to an upstream task. That task
  runs again as the next iteration, and so does everything after it that its new
  result reaches; superseded outputs are moved to
  `out/<task>.before-iteration-<n>`, and the task starts from a copy of them, so it
  corrects its work instead of starting over (a gate that only judges the redone
  work starts afresh). A compartment keeps its earlier result, shown as `not run
  again`, when its definition, rules, messages and declared inputs are all the
  same as in its last finished run, byte for byte, and no upstream task of its own
  role or with write access to a path it reads has run since. Core tasks, the
  final gate and tasks without declared inputs always run again. If the task the
  work goes back to is a compartment, it sees only its findings and the gate's `note`, not which gate objected or why;
  compartments after it hear only that work they depend on was redone, and a
  task that hadn't run yet starts as usual. With
  `"approve": "human"` (the default) the run waits for `approve` or `reject`;
  `"auto"` applies it at once. Use human approval wherever redoing work could
  bias the result, such as after an analysis protocol is locked. `check`
  requires one gate that depends on every other task, normally the final QA,
  so the run completes only after that gate's `BUILD_WHEEL_PASS`.

### Findings

A gate lists each fault it finds with the task to act on it and a status:

- `blocking`: it would refuse the work for this fault alone. Only these send work
  back, and a pass can't leave one open.
- `minor`: the work passes with it. The task gets it whenever it next runs, but
  nothing reruns for it. Addressed to `next`, it reaches the tasks that depend
  directly on the gate, such as what a write-up must mention.

Only the task a finding names sees it, besides core roles. The runtime numbers
findings `F1`, `F2` and so on, and keeps them in `state.json` under `findings`;
the TUI shows open ones with their task and gate, and the final gate gets
everything other gates left open.

A gate that judges again first decides without its earlier findings, so they
don't steer its look at the work. The same session is then shown all of them and
must say what became of each: `fixed`, still `blocking` or `minor`, or
`withdrawn` with a reason. To ask for the opposite of an earlier finding it must
name that finding and say why it was wrong. A decision that doesn't add up gets
one turn to correct it, then the attempt fails.

Rounds have no limit. When two reruns in a row bring no fewer blocking findings than
the best round before them, or a gate reverses itself, Activity shows that the
gate `is going round`, and the coordinator is asked to change the approach
before the next attempt: the task's definition, a disputed criterion, or an
upstream task. The count then starts anew. Gates with `"approve": "human"` skip
this, since you see every round.

Reviews inside a task (`review`) keep their notes and session as before.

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
