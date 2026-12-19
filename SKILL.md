---
name: build-wheel
description: Use when a user wants an autonomous multi-agent software project built from a brief, with explicit agent prompts, project-root file permissions, and allowlisted agent communication.
---

# build-wheel

Use this skill to prepare an autonomous coding run. The user must approve the
proposed plan before execution starts; after approval there is no routine human
decision point.

## Intake

1. Inspect the target project without changing source files.
2. Ask focused questions when the brief, goals, acceptance checks, ownership,
   or runtime constraints are insufficient to complete the project. Do not ask
   for routine implementation choices.
3. Propose one combined plan containing the project brief, observable acceptance
   checks, default coding CLI/model, fixed control roles, project roles, tasks,
   dependencies, and communication edges.
4. Show every role's prompt, read paths, write paths, and contact list.
5. Ask the user to approve the plan. Do not start agents before approval.

## Role contract

Every role has exactly this shape:

```json
{
  "prompt": "Role instructions",
  "permissions": {
    "read": ["contracts"],
    "write": ["frontend"],
    "contact": ["backend"]
  }
}
```

Use project-root-relative paths. `write` implies `read`. Contact edges are
directed and default-deny. Preset roles use the same shape as project roles.

The fixed roles are coordinator, recovery, git, and qa, and they use the
ordinary role shape. Two have runtime behavior: the coordinator is the only role
that can add tasks (for existing roles), and recovery runs when a task fails to
choose between retrying it and stopping the run. A task that fails three times
stops the run. git and qa are presets without special behavior. The coordinator
may read project source and run metadata and may write only `.build_wheel/`
plus explicitly listed project documents.

Tasks run one at a time in dependency order, and a role reads its inbox only
when one of its tasks starts. Give a role tasks after the points where other
roles need to reach it.

## After approval

Write the approved combined plan to `.build_wheel/plan.json`, then check it
without starting anything:

```bash
build-wheel check .
```

Fix every `error:` line and rerun. Review `warning:` lines with the user,
especially contact edges that can never deliver: a role reads its inbox only
when its next task starts, so a message to a role with no later task is never
read.

Tell the user to review and start the run themselves:

```bash
build-wheel tui .
```

The other lifecycle commands are `start` (also continues a stopped, failed, or
crashed run), `status`, and `stop`. Activity logs contain progress and
decisions, not raw conversations.

## Completion

QA decides whether the approved acceptance checks pass. Do not claim completion
without QA's report.
