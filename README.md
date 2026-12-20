# build_wheel

`build_wheel` is a small LangGraph runtime for running coding agents with
explicit prompts, project-root permissions, and directed communication edges.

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
goals, acceptance checks, agent roles, file ownership, communication edges,
CLI/model choice, and runtime constraints are clear. Do not write application
code or start workers yet.

Then propose one combined plan showing every role's prompt, read paths, write
paths, contact list, tasks, and dependencies. Wait for my approval. After I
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
anything else your user can, including your home directory and CLI config. The runner also supports Anthropic Sandbox Runtime (`srt`) for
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
```

`start` runs detached and refuses a plan that `check` reports errors for.
A failed task goes to the recovery role, which retries it or stops the run; a
task that fails three times stops the run, and `start` continues it with fresh
attempts. Stopping starts no new tasks and lets the running ones finish.
Workers fix and rerun their own failing checks, and message the coordinator when
the fix belongs to another role. A worker that needs something only a person can
provide (access, credentials, a choice the approved plan leaves to the user)
blocks its task with that action instead of failing; tasks that don't
depend on it keep running, and once you have done it, `start` reruns the task. An agent that prints nothing for two hours is
stopped as stalled, which counts as a failed attempt. Marker lines the runtime
drops, such as a message to a role outside the contact list, appear in the
activity with the reason. `status` reports a run whose runner process died as
`runner exited`.
`prepare` and `resume` remain as aliases of `check` and `start`.

`tui` is one screen: the run order on the left, details for the selected row
on the right, and activity, newest first, at the bottom. `r` switches the left
side between the run order and the roles: each role's working instances, paths,
who it messages and hears from, its collaborations, the reviews it does or gets,
the work it may send back, and its tasks. The `project` row
shows the plan check (contact edges that may never deliver, collaboration
members that can't reach each other, paths two roles can write, roles that can
read `.env`), the acceptance checks, and the brief. A
task row shows its dependencies, permissions, inbox, last error or blocker, and
prompt.
Messages appear in the activity with the task that will read them, since a role
reads its inbox only when its next task starts. The footer shows only the keys
that work in the current state: `s` start or continue, `x` stop, `a` approve or
`n` reject a proposed rerun, `e` edit the plan, `f` filter activity to the
selected role. Starting, stopping, and deciding take two presses. Runner output goes to `.build_wheel/runner.log`. pi transcripts go
to `~/.build_wheel/sessions/<run>/<role>`, so a role resumes its session; Claude
Code and Codex transcripts go to their usual storage.

## Role model

Roles are intentionally small:

```json
{
  "prompt": "Build sign-in end to end: API, page, and tests.",
  "permissions": {
    "read": ["docs"],
    "write": ["server/auth", "web/auth", "tests/auth"],
    "contact": ["qa"]
  }
}
```

The runtime validates project-relative paths, makes writes readable, and
rejects contacts that are not present in the plan. Tasks whose dependencies are
done run in parallel, up to `runtime.parallel` (default 3). Each role has
`instances` agent sessions (default 1), so that many of its tasks can run at
once; tasks that write a common path take turns. A message is sure to be read
only by a task that depends on the sender's task.

## Task options

A task needs an `id` and a `prompt`. The rest is optional and composes freely:

```json
{
  "id": "draw",
  "role": "analyst",
  "prompt": "Plot the primary comparison from the frozen tables.",
  "depends_on": ["analyze"],
  "write": ["reports/figures/primary"],
  "review": {"by": "figure-audit", "prompt": "Check the exported PDFs at print size."},
  "gate": {"may_rerun_from": ["lock"], "approve": "human"}
}
```

- `role`: who does it. Leave it out and the coordinator picks a role once the
  task's dependencies are done; `check` can't verify that task's permissions.
- `write`: the task's own write paths, inside its role's. The sandbox and the
  scheduler use them instead of the role's, so tasks of one role that write
  different paths run side by side on separate instances.
- `review`: another role reviews the work inside the task. The worker and the
  reviewer take turns until the reviewer emits a pass, with no limit on rounds;
  the worker revises in its own session, and tasks that depend on this one wait
  for the pass. Other tasks keep running meanwhile.
- `gate`: the task may send the work back to an upstream task. That task and
  everything after it run again as the next iteration; results are kept, and
  later prompts say what was superseded and why. With `"approve": "human"`
  (the default) the run waits for `approve` or `reject`; `"auto"` applies it at
  once. Use human approval wherever redoing work could bias the result, such as
  after an analysis protocol is locked.

Split roles by feature area, never by layer. A backend role and a frontend role
for one feature can't verify anything until both halves land, and the contract
between them is guessed before either exists. Give a role every layer of its
feature; separate roles pay off when they need different permissions, produce
something checkable on its own, or write separate parts of the project and can
therefore run in parallel.

## Collaborations

Keep one owner per atomic task. When one logical feature needs several roles, group its tasks in a collaboration:

```json
{
  "collaborations": {
    "auth-feature": {
      "owner": "coordinator",
      "participants": ["coordinator", "backend", "frontend", "qa"],
      "max_messages": 50
    }
  },
  "tasks": [
    {
      "id": "backend",
      "role": "backend",
      "collaboration_id": "auth-feature",
      "prompt": "Implement the API"
    },
    {
      "id": "integration",
      "role": "qa",
      "collaboration_id": "auth-feature",
      "depends_on": ["backend"],
      "prompt": "Run the integration checks"
    }
  ]
}
```

`depends_on` remains the execution dependency graph. A task starts only after every listed task succeeds, so use it whenever one subtask needs another subtask's result. Independent subtasks can run in parallel. A task's role must be a participant in its collaboration. Collaboration messages are scoped and can include `type`, `in_reply_to`, and `artifact_refs`; the runtime rejects messages sent outside the collaboration. `check` warns when a member can't contact the collaboration owner, or when a task's role can't contact the role of a task in the same collaboration that depends on it.

Coordinator-created tasks inherit the current collaboration when no `collaboration_id` is specified. A batch may refer to a task declared later in the same output, but unknown dependencies and dependency cycles are rejected.

## Development

```bash
uv run python -m unittest discover -s tests -v
```
