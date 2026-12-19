# 任务调度与并行执行改进计划

## 1. 文档状态

- 类型：架构设计与实施计划
- 范围：`build_wheel` 的任务调度、并行执行、失败恢复和工作区隔离
- 当前阶段：设计阶段，暂不修改运行时代码
- 设计原则：保持现有角色权限模型和消息协议兼容，逐步把调度器升级为持久化、资源感知、可恢复的 DAG 调度器

## 2. 背景与现状

当前系统已经具备以下基础能力：

- 任务依赖形成 DAG，依赖完成后才允许启动下游任务。
- 同一角色的任务串行执行，复用同一个 agent session。
- 角色写路径重叠时不允许并行。
- 任务失败后可以交给 recovery role 决定是否重试。
- 任务可以通过 `BUILD_WHEEL_BLOCKED` 请求人工介入。
- 角色之间通过显式 contact edge 发送消息。
- `runtime.parallel` 限制同时运行的 agent 数量。

当前实现仍存在以下限制：

1. `RunEngine._launch()` 使用按 `pending` 顺序扫描的 first-fit 策略，只考虑依赖、角色冲突和写路径冲突，没有优先级、资源池、公平性或背压。
2. `running`、失败次数、Future 和部分调度状态只存在内存中。runner 崩溃后，无法准确恢复已领取但未完成的任务。
3. `activity.jsonl` 主要是观察日志，不是完整的调度事实来源。任务 claim、资源占用和 lease 没有原子持久化。
4. agent 是否存活主要通过 stdout/stderr 输出判断。正常的长时间静默任务可能被误杀，持续输出但已经失去进展的任务也可能无法识别。
5. 目前只处理写路径之间的冲突，没有处理一个任务写入、另一个任务读取同一路径时的读写冲突。
6. coordinator 动态创建任务时没有数量限制、队列背压或资源预算。
7. 当前使用 LangGraph 组织控制流程，但没有配置持久化 checkpointer，LangGraph 本身还没有承担 durable execution 的职责。
8. 多个任务共享同一个工作区。简单放宽路径冲突规则会增加吞吐，但也会引入中间状态、覆盖修改和不可预测的合并问题。

## 3. 目标与非目标

### 3.1 目标

- 将任务生命周期建模为可持久化、可恢复的状态机。
- 将并行度扩展为全局容量、命名资源池、角色 session、路径锁和显式互斥组的组合约束。
- 使用 ready queue 和确定性的调度评分选择任务，而不是依赖计划文件顺序。
- 在 runner 崩溃、机器重启和 worker 超时后恢复未完成任务。
- 对 transient failure 使用带退避和 jitter 的任务级重试。
- 将人工介入建模为正式的可恢复暂停状态。
- 限制动态任务生成，避免 coordinator 无界地产生任务。
- 提供足够的事件和指标，让 TUI 能够展示排队、资源占用、lease 和重试状态。
- 保持现有计划格式可运行，新增配置字段全部可选。

### 3.2 非目标

- 第一阶段不引入远程 worker 集群或外部消息队列。
- 第一阶段不改变角色权限和 contact edge 的安全边界。
- 第一阶段不直接删除共享工作区模式。
- 第一阶段不追求 exactly-once agent execution。执行语义明确为 at-least-once，并通过幂等约束降低重复执行风险。
- 第一阶段不把 recovery role 变成新的全局调度器。

## 4. 目标架构

调度系统分为控制面和执行面两层。

### 4.1 控制面

控制面负责：

- 维护 DAG、任务状态和 attempt 历史。
- 计算 ready task。
- 选择调度顺序。
- 原子地领取任务并预留资源。
- 创建和回收 lease。
- 处理成功、失败、暂停、取消和超时。
- 将事件写入持久化存储。
- 向执行面提交一个带 `run_id`、`task_id` 和 `attempt_id` 的 agent request。

### 4.2 执行面

执行面只负责：

- 按指定角色权限启动一个 agent。
- 周期性发送 heartbeat。
- 返回结构化的成功、失败、阻塞或取消结果。
- 保留 agent session 和原始诊断信息。

执行面不应自行决定全局调度、资源分配或重试次数。

## 5. 任务状态模型

建议使用以下状态：

```text
PENDING
  -> READY
  -> LEASED
  -> RUNNING
  -> SUCCEEDED

RUNNING -> RETRY_WAIT -> READY
RUNNING -> WAITING_HUMAN
RUNNING -> FAILED
RUNNING -> CANCELLED
```

状态含义：

- `PENDING`：任务已经存在，但依赖尚未全部满足。
- `READY`：依赖已满足，等待资源调度。
- `LEASED`：调度器已经原子领取任务并预留资源，尚未确认 worker 已启动。
- `RUNNING`：worker 已启动，lease 仍然有效。
- `RETRY_WAIT`：本次 attempt 失败，等待退避时间结束。
- `WAITING_HUMAN`：任务需要访问权限、凭据或人工决策。
- `SUCCEEDED`：任务成功完成，结果已经持久化。
- `FAILED`：任务达到失败策略，或者错误被判定为不可重试。
- `CANCELLED`：任务被显式取消。

依赖未满足不应单独存储为一个状态。调度器从 DAG 和上游状态推导任务是否可以进入 `READY`，避免状态之间产生矛盾。

### 5.1 多 role 协作

一个原子 task 仍然只有一个 owner role。需要多个 role 协作的逻辑任务使用 `collaborations` 容器，子任务通过 `collaboration_id` 归属到同一个协作上下文：

```json
{
  "collaborations": {
    "auth-feature": {
      "owner": "coordinator",
      "participants": ["coordinator", "backend", "qa"],
      "max_messages": 50
    }
  },
  "tasks": [
    {"id": "build", "role": "backend", "collaboration_id": "auth-feature"},
    {"id": "test", "role": "qa", "collaboration_id": "auth-feature", "depends_on": ["build"]}
  ]
}
```

`depends_on` 是协作内部以及全局任务的唯一执行依赖图。所有依赖完成后，下游 task 才能启动；独立子任务可以并行。协作消息带有类型、回复关联和 artifact 引用，并按 `collaboration_id` 隔离。动态子任务可以前向引用同一批次中后声明的任务，但未知依赖和依赖环会被拒绝；未指定 `collaboration_id` 的动态子任务继承父 task 的协作上下文。

## 6. 持久化模型

第一阶段使用 Python 标准库 SQLite，避免先引入额外基础设施。建议在 `.build_wheel/run.db` 中建立以下逻辑表：

### `tasks`

- `run_id`
- `task_id`
- `role`
- `prompt`
- `depends_on`
- `priority`
- `state`
- `created_at`
- `updated_at`
- `dynamic_parent`

### `attempts`

- `run_id`
- `task_id`
- `attempt_id`
- `attempt_number`
- `state`
- `started_at`
- `finished_at`
- `error`
- `blocker`
- `exit_code`

### `leases`

- `run_id`
- `task_id`
- `attempt_id`
- `owner_id`
- `claimed_at`
- `heartbeat_at`
- `expires_at`

### `resource_claims`

- `run_id`
- `task_id`
- `attempt_id`
- `resource_name`
- `amount`

### `messages`

保留现有消息字段，并增加：

- `message_id`
- `run_id`
- `sender_task`
- `recipient_role`
- `created_at`
- `read_at`

### `events`

保留 `activity.jsonl` 的可读输出，同时将调度关键事件写入数据库：

- task created
- task ready
- task leased
- task started
- heartbeat received
- task succeeded
- task failed
- retry scheduled
- task blocked
- lease expired
- task cancelled
- run finished

每次状态变化和资源 claim 必须在同一个事务中完成。例如：

```text
READY
  -> 创建 attempt_id
  -> 写入 lease
  -> 写入 resource_claims
  -> 更新任务为 LEASED
  -> 提交事务
  -> 启动 worker
```

如果进程在提交事务后、启动 worker 前崩溃，恢复逻辑可以回收过期的 `LEASED` 任务。如果进程在 worker 已经产生副作用后崩溃，系统按 at-least-once 语义重新执行，任务 prompt 和工具调用必须尽量幂等。

## 7. 调度算法

### 7.1 Ready queue

每个调度循环执行：

1. 读取依赖状态，生成所有满足依赖的 `READY` 任务。
2. 忽略已经被取消、失败或等待人工的任务。
3. 对 ready task 计算调度分数。
4. 按分数从高到低尝试分配资源。
5. 成功分配的任务原子 claim，随后启动 worker。
6. 任务结束后释放资源，更新状态，并重新计算受影响的下游任务。

### 7.2 调度评分

第一版使用确定性的评分函数：

```text
effective_priority =
    explicit_priority
    + critical_path_weight
    + aging_weight
```

- `explicit_priority`：计划显式指定的优先级，默认值为 0。
- `critical_path_weight`：下游最长依赖链的估计权重，优先推进会影响更多下游的任务。
- `aging_weight`：任务等待越久，分数逐步增加，避免低优先级任务饥饿。

相同分数使用以下稳定排序：

1. 依赖深度更高的任务优先。
2. 创建时间更早的任务优先。
3. `task_id` 字典序作为最终 tie-breaker。

后续可以加入基于历史运行时间的关键路径估算，但不应让运行时统计破坏调度的可重复性。

### 7.3 背压与 backfill

如果最高优先级任务暂时无法获得资源，可以运行不会消耗其所需资源的低优先级任务。背压规则必须保证：

- 不超过全局 agent capacity。
- 不超过每个命名资源池的容量。
- 不违反角色 session 锁、读写路径锁和显式 mutex。
- 动态任务队列超过上限时停止继续生成任务。

## 8. 资源模型

保持 `runtime.parallel` 兼容，并将其解释为默认 `agent` 资源池容量。新增资源配置可以采用以下形式：

```json
{
  "runtime": {
    "parallel": 3,
    "pools": {
      "agent": 3,
      "network": 2,
      "expensive_llm": 1
    },
    "scheduler": {
      "policy": "critical_path_fair",
      "max_dynamic_tasks": 100,
      "max_queue_depth": 200
    }
  },
  "tasks": [
    {
      "id": "integration-test",
      "role": "qa",
      "priority": 80,
      "resources": {
        "agent": 1,
        "network": 1
      },
      "mutex": ["shared-test-environment"],
      "retry": {
        "max_attempts": 3,
        "backoff": "exponential",
        "jitter": true
      }
    }
  ]
}
```

兼容规则：

- 没有 `resources` 的任务默认消耗 `agent: 1`。
- 没有 `pools` 时，根据 `runtime.parallel` 创建 `agent` pool。
- 没有 `mutex` 时不增加显式互斥约束。
- 同一 role 默认继续使用一个 session，因此 role lock 仍然存在。

## 9. 文件访问与并行安全

当前的 write/write 冲突检查应升级为路径读写锁：

- 多个 reader 可以并行。
- writer 独占路径及其子路径。
- reader 与 writer 在路径重叠时不能并行。
- `.` 仍然表示整个项目。
- 角色 session lock、路径 lock 和显式 mutex 必须同时满足，任务才可以被 claim。

第一阶段继续使用共享工作区，并将保守的路径锁作为正确性约束。不能仅仅删除 write conflict 检查来提高并发度。

第二阶段增加可选工作区模式：

```json
{
  "workspace": "shared"
}
```

或：

```json
{
  "workspace": "isolated"
}
```

`isolated` 模式使用独立 git worktree。任务成功后提交 commit 或 patch，由 merge queue 统一合并。合并前必须经过冲突检测和验证，未经 merge gate 的结果不能直接写入主工作区。

## 10. Lease、heartbeat 与超时

agent 执行不能只依赖普通文本输出判断是否存活。每个 running attempt 应维护：

- `heartbeat_interval`
- `heartbeat_timeout`
- `task_timeout`
- `lease_expires_at`

三者职责不同：

- heartbeat timeout：worker 是否失联。
- task timeout：任务总执行时间是否超限。
- idle output timeout：仅作为辅助诊断，不作为唯一的存活判断。

lease 过期后，调度器应：

1. 记录 `lease_expired` 事件。
2. 终止仍可见的 worker process group。
3. 释放资源 claim。
4. 根据 retry policy 创建新的 attempt，或者将任务标记为 `FAILED`。

恢复必须使用同一个 `run_id` 和 `task_id`，但每次重试创建新的 `attempt_id`。

## 11. 重试与失败处理

恢复策略应从 recovery role 中拆分出来：

- 调度器负责重试计数、退避、资源释放和状态迁移。
- recovery role 可以负责错误分类或提供策略建议。

建议支持以下决策：

```text
retry
fail
pause_for_human
cancel_downstream
```

默认重试策略：

- 指数退避，例如 `1s -> 2s -> 4s -> 8s`。
- 加入 jitter，避免多个任务同时重试形成 thundering herd。
- 限制最大尝试次数。
- 限制最大总耗时。
- 支持不可重试错误类型。
- 对整个 run 设置可选的失败预算。

人工阻塞使用 `WAITING_HUMAN`：

- 保留原任务、attempt、blocker 和上下文。
- 只阻塞依赖该任务的下游任务。
- 不占用 agent、network 或其他运行资源。
- 人工完成后，只重新调度该任务，不重新执行无关的成功任务。

## 12. 动态任务、fan-out 与 join

保留 `BUILD_WHEEL_TASK` 作为兼容协议，但所有动态任务必须经过 admission control：

- 每个 coordinator task 的最大子任务数。
- 每个 run 的最大动态任务数。
- 动态任务的最大待运行队列长度。
- 动态任务允许使用的角色集合。
- 动态任务允许请求的资源集合。

后续应增加显式 map/join 模型：

```text
analyze-input
  -> map item-1
  -> map item-2
  -> map item-3
  -> join-results
```

map task 负责生成受限的子任务集合，join task 在所有子任务满足成功策略后运行。这样比让 coordinator 任意打印任务 marker 更容易恢复、分析和展示。

## 13. 停止、取消与恢复

保留当前 graceful stop 语义：

- 不再领取新任务。
- 已运行任务继续执行。
- 运行任务结束后进入 `STOPPED`。
- 可以通过 `start` 或 `resume` 继续。

增加 hard cancel：

- 终止所有 worker process group。
- 释放所有资源 claim 和 lease。
- 将 running task 标记为 `CANCELLED` 或 `RETRY_WAIT`，由配置决定。
- 记录取消原因和操作者。

runner 重启时应按以下顺序恢复：

1. 获取 run-level lock，阻止两个 runner 同时调度同一个 run。
2. 扫描 `LEASED` 和 `RUNNING` attempt。
3. 校验 heartbeat 和 lease 是否仍然有效。
4. 回收过期 lease。
5. 保留已经 `SUCCEEDED` 的任务，不重复执行。
6. 重新生成 ready queue。
7. 继续运行或根据 stop request 进入停止流程。

## 14. TUI 与可观测性

TUI 应在现有任务状态的基础上增加：

- ready queue 中的等待时间。
- 当前 attempt 和历史 attempt 数量。
- lease 剩余时间。
- heartbeat 最近时间。
- 任务使用的资源池和占用量。
- 任务被阻塞的具体原因：依赖、资源、锁、人工介入或退避。
- retry countdown。
- 当前资源池使用率。
- scheduler decision event，例如任务因哪个约束未被选中。

关键指标建议包括：

- queue wait time
- task run time
- retry count
- lease expiry count
- resource utilization
- blocked duration
- scheduler throughput
- failure rate by role and task type

## 15. 分阶段实施

### 阶段一：持久化调度内核

目标：让任务状态和资源 claim 在 runner 崩溃后仍然可恢复。

工作项：

- 新增 SQLite repository。
- 引入 task、attempt、lease、resource claim 和 event 模型。
- 将 `RunEngine` 的内存 `running`、`failures` 替换为持久化状态。
- 增加 run-level lock。
- 实现 `READY -> LEASED -> RUNNING` 的原子迁移。
- 实现 lease 回收和 runner restart recovery。
- 保持现有 `state.json`、`activity.jsonl` 和旧计划的读取兼容。

### 阶段二：资源感知 ready queue

目标：让并行执行由资源和调度策略共同决定。

工作项：

- 增加任务 priority、resources、mutex 和 retry 配置。
- 实现命名资源池。
- 将现有 role lock 和 write path lock 纳入统一 admission check。
- 将路径冲突升级为读写锁。
- 实现 critical path、aging 和稳定 tie-breaker。
- 增加动态任务数量和队列深度限制。

### 阶段三：执行可靠性

目标：减少误杀、忙循环和恢复时的状态丢失。

工作项：

- 增加 worker heartbeat。
- 区分 heartbeat timeout、task timeout 和 idle output timeout。
- 实现 exponential backoff 和 jitter。
- 支持不可重试错误。
- 将 `WAITING_HUMAN` 变成正式的可恢复状态。
- 增加 graceful stop 和 hard cancel 的清晰边界。

### 阶段四：隔离工作区与 merge queue

目标：在不破坏主工作区的前提下提升高冲突任务的并行度。

工作项：

- 为任务创建独立 git worktree。
- 任务完成时生成 commit 或 patch artifact。
- 建立串行 merge queue。
- 合并前运行冲突检测、测试和权限校验。
- 对合并失败执行重试、rebase 或人工介入。
- 在 TUI 中展示 worktree、commit 和 merge 状态。

### 阶段五：显式 map/join 与多 worker 扩展

目标：支持受控 fan-out，以及未来的多进程或多机器 worker。

工作项：

- map/join task 类型。
- 受限的动态任务生成协议。
- worker registration 和 capability labels。
- 按资源 capability 选择 worker。
- 需要时再引入外部队列或服务化调度器。

## 16. 验收标准

### 调度正确性

- 任务依赖未满足时不会被 claim。
- 同一 role session 不会重叠执行。
- 读写路径冲突不会并行。
- 显式 mutex 不会被同时占用。
- 任何资源池都不会超过容量。
- 相同事件历史和计划得到相同的调度顺序。

### 恢复能力

- runner 在任务 claim 后、worker 启动前崩溃时，任务最终可以恢复。
- runner 在任务执行中崩溃时，过期 lease 可以被回收。
- runner 重启不会重置 attempt count。
- 已经成功完成的任务不会因为 runner 重启而重新执行。
- 一个任务等待人工时，不会阻塞没有依赖它的任务。

### 重试与背压

- transient failure 使用指数退避和 jitter。
- 不可重试错误不会进入无限重试。
- 达到最大 attempt 后任务进入 `FAILED`。
- 动态任务超过预算时被拒绝，并记录明确原因。
- 高优先级任务不会被低优先级任务长期饿死。

### 可观测性

- 每个任务都能看到 attempt、状态、资源、lease 和错误信息。
- TUI 能显示任务是等待依赖、等待资源、等待锁、退避还是等待人工。
- 关键状态迁移都有结构化事件。
- 旧的 `activity.jsonl` 仍然可以用于诊断。

### 兼容性

- 现有没有新增调度字段的 plan 可以继续运行。
- `runtime.parallel` 仍然有效。
- 现有角色权限、contact edge 和 marker 协议继续受限执行。
- 不引入绕过沙箱或权限校验的执行路径。

## 17. 主要风险与决策

### 共享工作区风险

在阶段四完成前，不能通过简单放宽路径锁来追求吞吐。共享工作区下的高并行会产生中间状态、覆盖修改和测试污染。

### at-least-once 风险

任务可能在副作用完成后、成功事件写入前被重新执行。任务 prompt、脚本和外部操作必须尽量幂等。涉及不可逆副作用时，应使用显式审批或独立资源锁。

### 调度复杂度风险

第一阶段只实现命名资源池、路径锁和确定性的 ready queue。不要一开始同时引入分布式 worker、复杂 gang scheduling 和外部队列。

### LangGraph 使用边界

LangGraph 可以继续用于高层流程和状态转换，但持久化任务事实、lease 和资源 claim 应由明确的 repository 负责。不能把线程池状态或 LangGraph 内存 state 当成唯一的恢复依据。

## 18. 参考范式

- Temporal durable execution、task queue 和 retry policy：
  - https://docs.temporal.io/durable-execution
  - https://docs.temporal.io/task-queue
  - https://docs.temporal.io/encyclopedia/retry-policies
- Apache Airflow pools、priority weight 和 dynamic task mapping：
  - https://airflow.apache.org/docs/apache-airflow/stable/administration-and-deployment/pools.html
  - https://airflow.apache.org/docs/apache-airflow/stable/administration-and-deployment/priority-weight.html
  - https://airflow.apache.org/docs/apache-airflow/stable/authoring-and-scheduling/dynamic-task-mapping.html
- Ray logical resources 和 placement groups：
  - https://docs.ray.io/en/latest/ray-core/scheduling/resources.html
  - https://docs.ray.io/en/latest/core/scheduling/placement-group.html
- LangGraph persistence、interrupts 和 durable execution：
  - https://docs.langchain.com/oss/python/langgraph/persistence
  - https://docs.langchain.com/oss/python/langgraph/durable-execution

## 19. 本次已实现

本次代码改动完成了协作模型的第一阶段切片：

- 增加 `collaborations` 计划对象，声明 owner、participants 和消息预算。
- 保持一个原子 task 只有一个 owner role，通过 `collaboration_id` 归属到逻辑协作。
- 静态 task 继续使用 `depends_on`，只有所有依赖完成后才会启动下游 task。
- 动态 task 支持同批次前向依赖，并拒绝未知依赖、依赖自身和依赖环。
- coordinator 创建的子任务在未指定时继承父 task 的 collaboration。
- 消息增加类型、协作范围、回复关联、artifact 引用和持久化 `message_id`。
- 协作消息按 collaboration 隔离，并限制最大消息数。
- TUI 显示 task 的协作 owner 和参与 role。
- 增加模型、运行时、消息协议、动态依赖和 TUI 测试。

以下内容仍属于后续阶段：SQLite durable scheduler、lease/heartbeat、任务级 backoff、实时 mailbox、隔离 worktree 和 merge queue。
