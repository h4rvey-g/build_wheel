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

build-wheel prepare .

Do not run build-wheel start until I explicitly start the run.
```

The agent will ask clarification questions when the idea is incomplete, then
show the proposed plan. After approval, the project contains the ready-to-run
framework metadata:

```text
my-project/
└── .build_wheel/
    ├── plan.json
    ├── state.json
    └── activity.jsonl
```

Start and monitor the autonomous run yourself:

```bash
build-wheel start .
build-wheel tui .
```

The TUI can be closed without stopping the run. Reconnect or inspect it later:

```bash
build-wheel status .
build-wheel tui .
build-wheel resume .
build-wheel stop .
```

For an existing repository, run the same workflow from its root. Tell the agent
which directories are allowed to be read or written when the project has
existing code; unassigned paths should remain outside worker permissions.

On macOS, unrestricted-network runs use the native Seatbelt backend. Plans
that choose restricted network access use Anthropic Sandbox Runtime (`srt`),
which must be installed and available on `PATH`. The runtime fails closed when
the selected backend is unavailable. Linux's native backend is not wired into
v1 yet, so an unrestricted Linux run fails rather than silently restricting
network access. A real run also requires the selected coding CLI to be installed
and logged in.

## Lifecycle

The skill creates and gets approval for `.build_wheel/plan.json`. The CLI then
prepares and runs that plan:

```bash
build-wheel prepare .
build-wheel start .
build-wheel tui .
build-wheel status .
build-wheel resume .
build-wheel stop .
```

`start` runs detached. `tui` shows activity only. Agent transcripts remain in
the selected CLI's system-managed session storage, in per-run/per-role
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
