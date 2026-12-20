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
   checks, default coding CLI/model, how many tasks may run at once
   (`runtime.parallel`, default 3), fixed control roles, project roles, tasks,
   dependencies, and communication edges. Split work as described under
   Splitting work.
4. Show every role's prompt, read paths, write paths, and contact list.
5. Ask the user to approve the plan. Do not start agents before approval.

## Role contract

Every role has exactly this shape:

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

Use project-root-relative paths. `write` implies `read`. Contact edges are
directed and default-deny. Preset roles use the same shape as project roles.
A role may add `"instances": N` (default 1) when several of its tasks should
run at once, each in its own agent session.

The fixed roles are coordinator, recovery, git, and qa, and they use the
ordinary role shape. Two have runtime behavior: the coordinator is the only role
that can add tasks (for existing roles) and picks the role of tasks that have
none, and recovery runs when a task fails to
choose between retrying it and stopping the run. A task that fails three times
stops the run: no new tasks start, and the running ones finish. git and qa are presets without special behavior. The coordinator
may read project source and run metadata and may write only `.build_wheel/`
plus explicitly listed project documents.

Tasks whose dependencies are done run in parallel, up to `runtime.parallel`.
A role runs at most `instances` tasks at once, and tasks that write a common
path take turns. A role reads its inbox only when one of its tasks starts, so
a message is sure to be read only by a task that depends on the sender's task.
Write every ordering the plan relies on as a dependency.

## Task options

A task needs `id` and `prompt`; these fields are optional:

- `role`: omit it to let the coordinator pick the role when the task's
  dependencies are done. Prefer naming the role, so `check` can verify
  permissions; omit it only when the right role depends on earlier results.
- `write`: paths inside the role's `write` that this task alone writes. Give
  each task of a multi-instance role its own paths (for example
  `results/<task-id>`), or they take turns.
- `review: {"by": "<role>", "prompt": "<what to check>"}`: the reviewer checks
  the work inside the task, and the worker revises until the reviewer passes
  it. Do not unroll review rounds into separate tasks or cap the number of
  rounds; put what the reviewer must check in its role prompt or `review.prompt`.
- `gate: {"may_rerun_from": ["<upstream task>"], "approve": "human" | "auto"}`:
  the task may send the work back to one of those upstream tasks, which reruns
  it and everything after it as a new iteration. Use a gate where a verdict can
  invalidate earlier work, such as a novelty or validity check. Keep `human`
  (the default) wherever a rerun could bias results, for example once an
  analysis plan is locked or results are seen; `auto` suits checks made before
  that point.

Keep one role as the owner of each atomic task. When several roles must
collaborate on one logical feature, add a `collaborations` entry and put the
subtasks in the same collaboration with `collaboration_id`:

```json
{
  "collaborations": {
    "feature": {
      "owner": "coordinator",
      "participants": ["coordinator", "backend", "qa"],
      "max_messages": 50
    }
  },
  "tasks": [
    {"id": "build", "role": "backend", "collaboration_id": "feature"},
    {"id": "test", "role": "qa", "collaboration_id": "feature", "depends_on": ["build"]}
  ]
}
```

`depends_on` is the execution DAG. A subtask that needs another subtask's
result must depend on it; independent subtasks can run in parallel. The
runtime accepts forward references within one coordinator task batch, but
rejects unknown dependencies and cycles. Coordinator-created subtasks inherit
the current collaboration when omitted. Collaboration messages are scoped and
may carry a type, reply reference, and artifact references.

## Problems during a task

Workers finish their own tasks. The runtime tells every worker that a failed
check means: find the cause, fix it within its paths, and rerun the checks
until they pass. About 98 in 100 problems should end that way. Write failure
handling in task prompts as fix-and-rerun too; a prompt that says "stop on
failure" or "ask before retrying" leaves the worker one way to stop, blocking,
which pauses the task for a person.

When the fix lies in another role's paths, or the plan leaves a judgment call
open, the worker asks the coordinator for a suggestion: it messages the
coordinator with the problem and the option it chose, then carries on with that
option. The coordinator reads it only in a task that depends on the sender's,
so give such roles a contact edge to the coordinator and the coordinator a task
that depends on theirs; there it answers, or adds a follow-up task for the role
that owns the fix.

Blocking covers the remaining 2 in 100: something only a person can provide,
such as access, credentials, or a choice the approved plan leaves to the user.
The worker blocks its task with the exact action required. Tasks that don't
depend on it keep running; `start` reruns it once the person has done it.

## Splitting work

Give work its own role only when one of these holds:

- it needs different permissions, for example the only role that may read
  `.env`;
- it produces something checkable on its own, such as a data audit, a
  literature map, or a protocol;
- it writes a separate part of the project, a feature area with its own paths,
  so it can run in parallel with the rest.

Never split one feature by layer (backend, frontend, API contract). No layer
can be verified alone, the contract is guessed before either side exists, and
the reasoning behind it is lost between agent sessions. Give one role every
layer of its feature, and one task per step that can be checked.

## After approval

Write the approved combined plan to `.build_wheel/plan.json`, then check it
without starting anything:

```bash
build-wheel check .
```

Fix every `error:` line and rerun. Review `warning:` lines with the user,
especially contact edges that may never deliver: a message is sure to be read
only by a recipient task that depends on the sender's task, so add the
dependency or drop the edge. For a collaboration warning, add the missing
contact edges: every member must be able to contact the owner, and each
subtask's role must be able to contact the roles of subtasks that depend on it.

Tell the user to review and start the run themselves:

```bash
build-wheel tui .
```

The other lifecycle commands are `start` (also continues a stopped, failed,
blocked, or crashed run), `status`, `stop`, and `approve` or `reject` for a
rerun a gate proposed. Activity logs contain progress and
decisions, not raw conversations.

## Completion

QA decides whether the approved acceptance checks pass. Do not claim completion
without QA's report.
