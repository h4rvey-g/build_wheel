---
name: build_wheel
description: Use when a user wants an autonomous multi-agent software project built from a brief, with explicit agent prompts, project-root file permissions, and allowlisted agent communication.
---

# build_wheel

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

The fixed roles are coordinator, recovery, git, and qa. They are ordinary role
definitions, not special prompt formats. The coordinator may read project
source and run metadata and may write only `.build_wheel/` plus explicitly
listed project documents. Temporary judge-approved file access is task-scoped.

## After approval

Write the approved combined plan to `.build_wheel/plan.json`, then prepare the
runtime without starting it:

```bash
build-wheel prepare .
```

Tell the user to start the detached run explicitly:

```bash
build-wheel start .
```

The available lifecycle commands are `start`, `tui`, `status`, `resume`, and
`stop`. Activity logs contain progress and decisions, not raw conversations.

## Completion

QA decides whether the approved acceptance checks pass. Do not claim completion
without QA's report.
