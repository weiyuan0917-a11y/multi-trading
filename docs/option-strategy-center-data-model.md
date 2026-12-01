# 期权策略中心：第二阶段数据关系

状态：第二阶段第六步、下一阶段三个步骤及产品化第一步已实现：历史记录已有 dry-run/commit 对账入口，ExecutionFeedback 已统一字段，审批发布和受控切换具备跨文件 operation journal 与恢复对账，Release 已执行 Evidence gate；统一工作区显示迁移、恢复和证据门禁健康度，历史发布支持只读 Evidence 审计；未解决项与每次迁移执行仍保存为独立报告。真实验收补充了当前版本 Evidence 和券商环境只读预检，仍未宣称模拟账户或 Worker 已验收。

## 第一阶段边界

主导航统一为“期权策略中心”。五个工作区为总览、计划与参数、实验与验证、发布与运行、复盘与迭代。沿用 `/strategy-plans` 与 `/agent-strategy-lab` 路径，老链接继续有效。导航携带 `instance / run_id / candidate_id / experiment_view`；切换实例清除研究与候选身份。

总览展示当前保存配置与证据；参数编辑集中在计划工作区；实验保留候选验证、矩阵、回放、诊断；发布工作区集中参数差异、人工批准、受控切换和运行风险操作；复盘沿用日志与反馈入口。当前计划配置 API 支持 0DTE、1DTE；中长线保留原实验能力，暂不伪造计划页面。

验证、发布、运行分别展示。监控 `identity.release_id/config_hash` 是预期版本，实际版本来自 `deployment.actual_release_id/actual_config_hash/version_loaded`；必须有实际版本及匹配指纹才能显示已加载。发布或请求回滚都不能代替 Worker 确认。第一阶段不改变交易算法、审批闸门、执行权限和持仓恢复流程。

## 已确定的实体与关系

```mermaid
erDiagram
    STRATEGY_PLAN ||--o| PLAN_DRAFT : has
    STRATEGY_PLAN ||--o{ STRATEGY_VERSION : owns
    STRATEGY_VERSION ||--o{ EXPERIMENT : input_version
    EXPERIMENT ||--o{ CANDIDATE : produces
    STRATEGY_VERSION ||--o{ CANDIDATE : references
    CANDIDATE ||--o{ EVIDENCE : validates
    STRATEGY_VERSION ||--o{ RELEASE : publishes
    RELEASE ||--o{ RELEASE_EVIDENCE : binds
    EVIDENCE ||--o{ RELEASE_EVIDENCE : supports
    RELEASE ||--o{ DEPLOYMENT_REQUEST : requests
    WORKER_SESSION ||--o{ RUNTIME_ACTIVATION : confirms
    RELEASE ||--o{ RUNTIME_ACTIVATION : loaded_as
    RUNTIME_ACTIVATION ||--o{ EXECUTION_FEEDBACK : attributed_entry
    STRATEGY_VERSION ||--o{ STRATEGY_VERSION : parent
```

| 实体 | 身份与主要字段 | 关系和写入规则 |
| --- | --- | --- |
| StrategyPlan | `plan_id, owner_id, instance, name, strategy_family, symbol_or_universe, archived_at` | 长期身份，不使用 run_id 充当计划；同一 owner/instance 可有多个计划；账户属于发布目标，一个计划可以用于多个账户 |
| PlanDraft | `draft_id, plan_id, revision, base_version_id, base_config_hash, changes, updated_at` | 每个计划最多一个当前草稿；可以修改；保存需比较 revision/base，防止覆盖他人修改 |
| StrategyVersion | `version_id, plan_id, parent_version_id, config_snapshot, config_hash, schema_version, engine_version, created_at, origin` | 提交冻结完整有效策略配置；记录显式值与默认值解析口径；不可覆盖或重用 ID。编辑候选、调参、矩阵晋升均产生新版本；同参数可以复用已有版本，但必须保留产生过程 |
| Experiment | `experiment_id, plan_id, input_version_id, kind, request_snapshot, dataset_id, engine_version, created_at` | 一次研究任务使用一个输入版本，可产生多个候选；生成器、LLM 提示/模型标识及矩阵网格属于任务快照，不属于发布参数 |
| Candidate | `candidate_id, experiment_id, version_id, title, generator, created_at` | 每个候选明确指向一个冻结版本；实验输入与各输出版本可以不同；候选是版本在某次实验中的角色，不作为永久策略身份 |
| Evidence | `evidence_id, candidate_id, version_id, config_hash, kind, dataset_id, engine_version, execution_model, windows, gates, result, artifact_ref, created_at` | 每次验证、真实回放或观察追加证据。不得覆盖旧验证，也不得把编辑前的验证移到新版本；缺失元数据标为 unknown |
| Release | `release_id, plan_id, version_id, owner_id, account_id, broker_provider, execution_environment, approval_id, evidence_set_hash, execution_policy_snapshot, created_at` | 人工批准绑定版本、账户、环境和当时使用的证据集合；发布记录不可修改。发布有效配置含执行策略快照，但不含密钥 |
| DeploymentRequest | `request_id, release_id, worker_target_id, previous_release_id, operation, requested_at, status, rejection_reason` | 普通加载、切换、回滚均为请求；状态 requested/accepted/applied/rejected/cancelled。只有 Worker 确认才 applied；回滚引用既有 Release，不改写历史版本 |
| WorkerSession | `session_id, owner_id, account_id, broker_provider, instance, worker_target_id, started_at, stopped_at` | 每次进程启动一个会话；重启是新会话；一次会话可受控加载多个发布版本 |
| RuntimeActivation | `activation_id, session_id, release_id, request_id, actual_config_hash, loaded_at, heartbeat_at` | Worker 确认加载时追加；实际版本以该记录为依据，不能从发布配置推断。每个会话同一时刻只有一个当前激活 |
| ExecutionFeedback | `event_id, owner_id, account_id, position_id, order_id, fill_id, entry_activation_id, entry_release_id, management_activation_id, event_type, evidence_kind, occurred_at, metrics` | 开仓归属于入场时的激活与发布。切换后的旧仓平仓仍计入原入场版本；管理版本另记；跨版本多腿交易按持仓/腿归属聚合，不能仅按成交时的当前版本关联 |

发布与运行目标的身份为 `(owner_id, account_id, broker_provider, execution_environment, instance, worker_target_id)`。实例类型 0DTE/1DTE 与 Worker 的 instance_id 不是同一种 ID。

`version_id` 是主键，`config_hash` 是完整性指纹，不能用哈希代替跨实体外键。哈希算法需版本化；同一哈希可能对应不同计划、不同账户发布。同一策略配置在不同引擎版本、数据集或成交模型下的结果不得自动合并。

## 证据口径与状态投影

Evidence.kind 固定区分 `synthetic_proxy / real_option_replay / shadow_signal / paper_fill / live_fill`。真实历史盘口回放仍是模拟成交；影子观察记录信号，不等于券商模拟成交。发布需要的证据由 strategy_family 与执行环境的审批政策确定，不能只看 passed=true。

不要把 draft、validated、published、running 放进一个可随意修改的状态字段。前端投影分三个维度：

1. **验证**：当前版本尚无证据、待验证、通过、未通过、证据过期；使用当前版本的 Evidence，不借用已发布版本的结果。
2. **发布**：未批准、已批准、已发布、请求加载、加载确认、切换拒绝、请求回滚、回滚确认；来自 Release、DeploymentRequest、RuntimeActivation。
3. **运行**：无会话、运行中、暂停开仓、心跳过期、异常、停止；同时显示运行版本是否等于目标版本。旧版本可以继续运行，验证通过也可以尚未发布。

状态页面返回证据时间与来源。过期、读取失败、归属不匹配时显示待确认，不沿用绿色状态。风险开关是单独的审计事件，不删除证据，也不自动改变验证结论。

## 当前文件的迁移映射

| 当前记录 | 第二阶段目标 | 迁移约束 |
| --- | --- | --- |
| owner 下的 `strategy_plans/<instance>/draft.json` | 默认 StrategyPlan + PlanDraft | 首次为每个现有 owner/instance 创建一个默认计划；保存稳定映射，不用页面中文名作主键 |
| `plan_runs/<run_id>.json` 与现有实验 runs | Experiment + Candidate + StrategyVersion + Evidence | 历史候选 ID 如 `plan_2` 不是全局唯一；用 `(owner_id, instance, run_id, candidate_id)` 导入并生成新身份 |
| `candidate.plan_origin` 的 revision/base_revision/target_hash | Version.origin + Draft/Version 关系 | 原始 revision 是草稿修订号，不直接作为 version_id；迁移后提交版本不再依赖“最新草稿仍是同一修订” |
| 候选 strategy_config 与 strategy_config_patch | Version.config_snapshot + parent_version_id | 优先完整快照；只有 patch 且基线无法还原的历史记录标 legacy_unresolved，禁止据此新增发布 |
| approvals 与配置中的 strategy_release 元数据 | Release + ReleaseEvidence | 在 owner、实例、账户范围内核对 approval/run/candidate/hash；无法确定账户或证据关联时标 unresolved，不猜测补齐 |
| live_worker_config.json | 当前目标配置投影 | 保留现有 Worker 接口；由 Release 投影，页面不另设第二份有效参数源。受控更新用 baseline hash 乐观锁 |
| release control / runtime state / heartbeats | DeploymentRequest + WorkerSession + RuntimeActivation | 预期版本与实际版本分别迁移。缺少 loaded_at/实际指纹时不生成“已确认加载”记录 |
| shadow trial / journal / fill feedback | Evidence 或 ExecutionFeedback | 只保留可证实的关联；不能把 shadow_signal 转成 paper_fill/live_fill。无入场归属的旧成交进入 unknown_version 分组 |

初期沿用 owner 下的本地存储，通过一个 repository 层读写新实体并生成旧配置投影；暂不引入平行数据库。每个实体原子写入，跨记录发布用 append-only 发布日志、幂等键与恢复校验，避免“配置写成功但发布记录失败”成为无来源版本。

## 第二阶段接口契约

以下为待实现契约，第一阶段没有新增这些接口：

- GET plans / plan detail：返回稳定 plan_id、当前 draft、版本列表、实例与目标账户。
- PUT draft：携带 expected_revision/base_version_id；冲突返回 409。
- POST draft/submit：携带幂等键，返回冻结 version_id、experiment_id、candidate_id；相同提交返回相同身份。
- POST experiments：显式 input_version_id；任务完成后所有输出候选带 version_id。
- POST candidates/validate：绑定 version_id/config_hash；新参数必须先生成新版本；返回新 evidence_id。
- POST releases：显式 version_id、evidence_ids、目标账户/环境与 expected_target_config_hash；校验 owner、版本指纹、审批政策与证据时效，冲突返回 409。
- POST deployment requests：显式 release_id/worker_target_id；复用现有持仓归属、安全切换与恢复检查。
- GET `/agent-strategy-lab/workspace-snapshot`：一次返回 plan/version/candidate/release/actual_activation 的明确关系与迁移问题列表；支持 `instance`，可选 `run_id/candidate_id`，替代页面自行猜测关联。接口只读，历史候选 ID 会按 owner、实例、run、candidate 生成稳定投影 ID。
- GET `/agent-strategy-lab/workspace-overview`：返回 owner 级跨实例策略总览；0DTE 和 1DTE 的版本、发布、实际激活、验证、Evidence gate 和 unresolved 会在同一读模型中汇总。单个实例读取失败会保留为 `attention_reasons`，不会让其它实例消失。
- POST `/agent-strategy-lab/workspace-migration/reconcile`：默认 `dry_run=true`，返回版本、证据、发布的计划动作、冲突和 unresolved；`dry_run=false` 需要 `option_auto_trading` 权限，只追加关系明确的 canonical 记录并保存 migration report。旧源文件始终保持不变。
- GET `/agent-strategy-lab/workspace-recovery`：只读检查审批发布和受控切换的 operation journal，返回最后完成阶段与缺失文件。
- POST `/agent-strategy-lab/workspace-recovery/reconcile`：需要 `option_auto_trading` 权限；对控制文件存在但 canonical DeploymentRequest 缺失的场景执行幂等补写，其余不完整审批只标记 `recovery_required`，不重建未知配置。
- GET `/agent-strategy-lab/workspace-evidence-policy`：只读重新评估 canonical Release 的 Evidence gate；不改写 Release 冻结的 `evidence_policy`，并把历史 `not_checked` 发布单独标记出来。
- GET `/agent-strategy-lab/workspace-evidence-policy/config`：读取 owner/实例级 Evidence gate 配置；配置按默认规则、模拟/实盘环境和策略族覆盖项解析。
- PUT `/agent-strategy-lab/workspace-evidence-policy/config`：需要 `option_auto_trading` 权限，携带 `expected_revision` 后原子校验并保存后续发布使用的门禁配置；版本冲突返回 409。发布会把解析后的 `policy_key`、`config_source`、`config_revision` 和阈值冻结在 Release 的 `evidence_policy` 中，修改配置不会改变历史 Release。

所有可访问 ID 必须校验 owner。实验与候选必须属于同一计划/实例；ReleaseEvidence 的 version_id/hash 必须与 Release 一致；RuntimeActivation 的账户、环境与 WorkerSession/Release 必须一致。跨账户运行只允许单独创建 Release。

Evidence gate 配置文件位于 `data/owners/<owner>/strategy_workspace/<instance>/evidence_policy.json`，默认规则包括证据最大有效期、最少证据数量、是否要求通过、允许的证据类型和执行模型；`environment_defaults` 按 `live/paper/unknown` 覆盖证据类型，`overrides` 再按 `strategy_family` 与执行环境覆盖阈值。文件带有递增 `revision` 和历史快照，保存配置只影响下一次受控发布，审计接口默认使用当前配置重新评估，而 Release 内的冻结结果继续保留。

## 已实现的第一步

`api/services/strategy_workspace_repository.py` 提供 owner 边界、JSON 完整性、legacy runs/plan_runs/Worker runtime 的只读读取；遇到损坏、归属不一致、重复 run_id 或缺少身份时返回 `migration.unresolved`，不会修复源文件。`api/services/strategy_workspace_service.py` 将旧记录投影为稳定的 Plan、Draft、Version、Experiment、Candidate、Evidence、Release、WorkerSession、RuntimeActivation 关系。历史验证标签会归一到固定的 `synthetic_proxy / real_option_replay / shadow_signal / paper_fill / live_fill` 类型；发布只有在候选与账户能够唯一确认时才建立版本关联，否则保留 unresolved。实际加载时间缺失时保持 `loaded_at=null`，最近心跳不能冒充加载确认。

`GET /agent-strategy-lab/workspace-snapshot` 已接入现有 owner 身份校验；暂不替代旧的 plan-overview、runs、approval 和 runtime 写入路径。它现在也会读取显式版本、证据、发布、切换请求、运行时激活和执行反馈记录，并返回 `canonical` 读模型与完整的 `legacy_projection.plan_overview`。canonical 读模型固定提供当前 StrategyVersion、Release、RuntimeActivation、待处理 DeploymentRequest、证据状态和未解决迁移数量；旧 Worker 心跳只有在追加 RuntimeActivation 后才会进入 canonical 实际激活，不会被历史投影冒充。

## 已实现的第二步

`api/services/strategy_version_service.py` 在 `data/owners/<owner>/strategy_workspace/<instance>/versions.json` 与 `evidence.json` 中维护追加式账本。版本记录包含完整安全配置快照、`config_hash`、`parent_version_id`、来源、操作和幂等键；写入后不允许覆盖。Evidence 只追加，必须引用已存在的 `version_id`，并保存当时的证据类型、结果、数据窗口和来源。

现有动作与新账本的关系如下：

| 动作 | StrategyVersion | Evidence |
| --- | --- | --- |
| 草稿提交 | `draft_submit`；候选和研究记录带 `strategy_version_id` | 尚未验证时不生成通过证据 |
| 候选重验证/一键调参 | `candidate_revalidation`；以源候选版本为 `parent_version_id` | 每次验证追加一条，失败结果也保留 |
| 矩阵研究排名 | 每个排名组合生成 `matrix_promotion` 版本 | 记录矩阵收益、胜率、平仓数、窗口与数据集 |

重复提交使用相同幂等键会返回原记录；相同幂等键携带不同配置或结果会返回冲突。没有 owner 的旧研究记录不会被强行写入新账本，继续由迁移 unresolved 标记。工作区快照会优先使用这些显式版本和证据关系，旧记录仍按只读映射补齐。

## 已实现的第三步

`api/services/strategy_version_service.py` 新增六类追加式记录：

| 记录 | 文件 | 关系 |
| --- | --- | --- |
| Release | `releases.json` | 审批创建新的 `approval_release` StrategyVersion，再由 Release 引用该版本及当时可确认的 Evidence 集合；保留旧的 `release_id/config_hash` 兼容字段 |
| DeploymentRequest | `deployment_requests.json` | 受控切换请求引用 `version_id/release_id`，请求仍写入原 `strategy_release_control.json`，Worker 闸门和持仓检查不变 |
| RuntimeActivation | `activations.json` | 只有运行时实际发布 ID 与指纹匹配目标、进程和心跳有效时才追加；`loaded_at` 只取 Worker 明确写入的时间，缺失时保持为空 |
| ExecutionFeedback | `feedback.json` | 日研究只把带明确 `strategy_release_release_id` 且能解析到 Release/Version 的成交追加进来；无法解析的成交保留在原报告并计入未关联数量 |

审批会优先引用候选已经验证过的不可变版本；只有旧候选缺少版本时才创建 `approval_release_backfill` 版本，并保留候选版本作为父版本。批准记录、live config 的 `strategy_release` 和 canonical Release 同时携带 `strategy_version_id`。受控切换请求在存在 canonical Release 时追加 DeploymentRequest；没有迁移完成的旧发布仍可按原逻辑运行，但不会伪造版本关联。运行状态查询保持原来的 `not_published / pending_worker_runtime / runtime_version_mismatch / loaded` 判定，并在 `loaded` 时幂等追加 RuntimeActivation。

反馈归属按成交事件中记录的发布 ID 解析，不按当前配置、时间邻近或最新版本推断。成交发生在切换之后但属于旧仓时，仍由 Worker 记录的入场发布 ID决定；缺少入场归属的历史成交不会被写入 canonical feedback。

## 已实现的第四步

`workspace-snapshot` 现在同时返回两层结果：`canonical` 是版本关系的主读模型，包含当前 `StrategyVersion`、`Release`、`RuntimeActivation`、待处理 `DeploymentRequest`、当前证据状态和迁移未解决数量；`legacy_projection.plan_overview` 是计划页暂时需要的运行、采集和参数展示投影。旧 Worker 心跳只有在明确加载时间、实际指纹和发布关系均满足时才进入 `canonical.current_activation`，历史运行投影不会自动升级为已确认加载。

前端的 `useOptionStrategySnapshot` 已从 `plan-overview` 切换到统一快照，并在兼容层把 canonical Release 映射回旧计划类型。计划总览、工作区导航和实验室发布区使用同一组 `version_id/release_id/evidence_ids`；`runtime-monitor` 仍只负责实时进程、心跳、行情和持仓风险，不能替代版本关系。实验室保留旧动作接口，以便在后续完成写入 API 迁移前继续执行审批、回滚和受控切换。

## 已实现的第五步

DeploymentRequest 的初始记录从 `status=requested` 开始，状态转换追加到独立的 `deployment_request_events.json`，读取时物化为最新状态并保留历史计数，不修改原始请求。受控切换在 Worker 明确应用目标版本、或控制文件明确进入 `applying/rejected/cancelled` 时追加对应事件；加载确认会把请求推进为 `applied`，但仍要求 `RuntimeActivation` 带有明确 `loaded_at` 和实际指纹。

每次运行进程使用独立 `WorkerSession` 记录，Session 身份包含 Worker 进程标记，重启不会复用旧会话。RuntimeActivation 现在关联 `session_id`、`request_id` 和兼容的旧发布 ID；workspace snapshot 同时返回 `worker_sessions`、请求最新状态和当前会话，发布页面可以区分请求状态、进程会话和实际加载确认。

## 已实现的第六步

`api/services/strategy_workspace_migration_service.py` 提供历史数据迁移对账。它以 workspace snapshot 为输入，将旧 live config、实验候选、验证结果、审批发布和运行投影映射到 StrategyVersion、Evidence、Release；每个动作都有 source_ref、目标 ID、幂等键和状态。缺少配置、计划、账户、版本或证据关系，以及候选/发布歧义，都进入 `unresolved` 或 `conflict`，不会写入半成品。

`POST /agent-strategy-lab/workspace-migration/reconcile` 的 dry-run 和 commit 使用同一套确定性 ID 计算。commit 只追加 `versions.json`、`evidence.json`、`releases.json` 和 `migration_reports.json`，不修改 `runs.json`、`approvals.json`、`live_worker_config.json` 或运行时文件。重复执行不会重复创建版本、证据和发布；每次 commit 的执行结果仍作为审计报告追加保存。workspace snapshot 现在也返回 `migration_reports`，便于后续页面显示迁移健康度。

## 下一阶段第一步

`append_execution_feedback` 现在将成交反馈标准化为固定事件类型和显式归属字段：`account_id`、`broker_provider`、`position_id`、`order_id`、`fill_id`、`entry_release_id`、`entry_activation_id`、`management_release_id`、`management_activation_id`、`evidence_kind` 和 `metrics`。旧的 `release_id/activation_id` 继续保留为兼容别名，原始 payload 也完整保留。事件类型别名会归一到 `execution_fill`、`position_opened`、`position_closed` 等有限集合，未知值进入 `unknown_execution`，不会丢失原始标签。

日研究归档优先用 canonical release ID，同时兼容旧的 legacy release ID 查找 RuntimeActivation；缺少明确版本、账户或成交身份的记录仍进入 unlinked，不按时间邻近或当前配置猜测归属。这样入场版本和管理版本可以分别记录，切换后的旧仓平仓不会被错误归到当前版本。

## 下一阶段第二步

`operation_journal.json` 以 append-only 阶段事件记录审批发布和受控切换的跨文件写入。审批发布阶段依次记录 canonical records、live config、approved draft、approval history 和 run history；受控切换记录 control file、canonical request 和最终同步。`workspace-recovery` 会把已完整落盘但未写入最终状态的操作标记为 `recovered`，把缺少文件的操作标记为 `recovery_required`。控制文件明确存在而 canonical DeploymentRequest 缺失时可以安全按原 request_id 幂等补写；审批配置缺失时只报告，不凭部分字段重新生成发布配置。

## 下一阶段第三步

`evaluate_evidence_policy` 提供 `evidence_gate.v1`。审批发布至少需要一条 `passed=true` 的 Evidence；live 环境拒绝只有 `synthetic_proxy` 或 `shadow_signal` 的证据，并按当前解析后的最大有效期检查证据时间。策略族可以增加额外 gate，例如 `oa_orb_credit_60m_0dte` 必须带 `orb_native_vertical_credit.v1` 执行模型。gate 结果、证据类型计数、时效和 blockers 会冻结到 Release；失败返回冲突，不会写入 Release。底层兼容调用可以保留 `not_checked`，审批入口必须显式执行 gate。

产品化审计通过 `audit_release_evidence_policies` 重新计算每个 Release 的当前门禁结果，保留 `frozen_status` 与当前 `policy.status` 两个维度。它是只读检查，不能把历史验证补写到旧版本，也不能把失败发布改成通过；统一工作区将 `passed / failed / not_checked / 无发布版本` 显示为独立健康项。

## 实施顺序与验收

第二阶段六步和下一阶段三个步骤均已实现。隔离数据迁移验收已完成：dry-run 与重跑均无未解决项，旧源文件保持不变。产品化第一步已完成迁移/恢复/Evidence gate 统一状态条和只读审计接口；后续转入按账户/策略族配置 gate、多计划对照和全量验收矩阵。当前这些工作不会改变交易算法，只改变数据治理、恢复能力和发布闸门。

产品化第二步已把跨实例总览升级为待办工作台。`workspaceOverviewActions` 将 unavailable、unresolved、验证失败、Evidence gate 失败和受控加载待确认转换为实例级动作；experiments 与 release 动作携带 `view=validation` 或 `view=approvals` 深链接。总览筛选默认显示需关注实例，可切换全部、运行中或未发布。该步骤仍只读取现有 overview 和 snapshot，不新增审批、迁移或交易动作。

全量验收矩阵见 [期权策略中心全量验收矩阵](./option-strategy-center-acceptance-matrix.md)。当前后端验收已覆盖提交幂等、并发草稿冲突、旧版本证据保留、候选改参失效、同名候选跨 run 不串联、owner/账户隔离、发布成功但加载失败、请求回滚未确认、带旧仓切换后的收益归属、旧记录无法确定归属、配置投影不完整后的恢复，以及跨实例总览。

产品化第三项已完成隔离测试数据下的生产页面浏览器验收，覆盖导航上下文、跨实例同名候选、未保存草稿保护、筛选与空状态、读取失败、过期监控、回滚待确认和桌面/手机布局。跨实例待办与实例行现在统一遵守草稿锁定，待办随筛选更新；未知健康项不再显示通过图标。模拟账户发布与运行的端到端验收尚未完成，详见 [浏览器验收记录](./option-strategy-center-browser-acceptance.md)。

未发布的保存配置现在按同来源、同计划及完整配置指纹关联唯一持久化 StrategyVersion，避免继续使用迁移前的投影 ID；独立 Evidence 也进入统一快照。1DTE 历史配置已完成幂等迁移，真实回放已支持按美国交易日映射下一交易日到期合约，但当前共同历史不足滚动验证门禁。券商只读预检可检查连接能力；具体模拟或实盘环境仍应由部署者在券商端核实。模拟账户发布与运行闭环仍未验收，当前阻塞为没有通过 Evidence、1DTE 未声明本地模拟账户和券商模拟环境未核实。
