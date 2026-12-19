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
access. The runner also supports Anthropic Sandbox Runtime (`srt`) for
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
build-wheel start .   # start, or continue a stopped, failed, or crashed run
build-wheel tui .     # review, start, and watch the run
build-wheel status .  # raw run state as JSON
build-wheel stop .    # stop after the current task
```

`start` runs detached and refuses a plan that `check` reports errors for.
A failed task goes to the recovery role, which retries it or stops the run; a
task that fails three times stops the run, and `start` continues it with fresh
attempts. `status` reports a run whose runner process died as `runner exited`.
`prepare` and `resume` remain as aliases of `check` and `start`.

`tui` is one screen: the run order on the left, details for the selected row
on the right, and activity, newest first, at the bottom. The `project` row
shows the plan check (contact edges that can never deliver, paths two roles can
write, roles that can read `.env`), the acceptance checks, and the brief. A
task row shows its dependencies, permissions, inbox, last error, and prompt.
Messages appear in the activity with the task that will read them, since a role
reads its inbox only when its next task starts. The footer shows only the keys
that work in the current state: `s` start or continue, `x` stop, `e` edit the
plan, `f` filter activity to the selected role. Starting and stopping take two
presses. Runner output goes to `.build_wheel/runner.log`. Agent transcripts
remain in the selected CLI's system-managed session storage, in per-run/per-role
namespaces.

## Role model

Roles are intentionally small:

```json
{
  "prompt": "Implement the backend.",
  "permissions": {
    "read": ["contracts"],
    "write": ["backend"],
    "contact": ["frontend"]
  }
}
```

The runtime validates project-relative paths, makes writes readable, and
rejects contacts that are not present in the plan. It serializes tasks through
the execution queue while retaining the plan's permission model.

## Development

```bash
uv run python -m unittest discover -s tests -v
```
