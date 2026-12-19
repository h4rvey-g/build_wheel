# build_wheel

`build_wheel` is a small LangGraph runtime for running coding agents with
explicit prompts, project-root permissions, and directed communication edges.

## Install

Install the CLI directly from the public repository with `uv`:

```bash
uv tool install git+https://github.com/h4rvey-g/build_wheel.git
build-wheel install-skills
```

`build-wheel install-skills` installs this repository's `build_wheel` skill and
only the LangGraph-specific skills from LangChain's skills repository into
`~/.agents/skills`. Use `--target-dir PATH` for another skill directory or
`--force` to replace existing copies.

For local development, create the project environment with:

```bash
uv sync
```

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
