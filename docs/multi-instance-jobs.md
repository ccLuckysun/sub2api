# Sub2API 双实例后台任务审计

第一阶段以 [服务装配](../backend/internal/service/wire.go)、[进程入口](../backend/cmd/server/main.go) 和 [停机顺序](../backend/cmd/server/wire.go) 为起点，核对其启动的定时任务、周期扫描和后台队列。下表说明源码提供的保护与剩余风险。A10 仅对定时账号测试执行双实例竞争和停机接管实验。其他任务的保护措施来自静态核查，不能据此宣称全部通过故障演练。

## A10 如何验证一个真实周期任务

[ScheduledTestRunnerService](../backend/internal/service/scheduled_test_runner_service.go) 每分钟启动一次，延后 10 秒扫描到期计划。两个实例都可以扫描。[ClaimDue](../backend/internal/repository/scheduled_test_repo.go) 在请求上游前，按计划 ID 和原定执行时间认领本次任务。PostgreSQL 同时检查计划是否启用、是否到期、版本时间是否未变，以及下一次计划时间是否仍在将来。只有更新一行的实例继续执行。它使用原有表，无需额外建表。

| 项目 | 含义 |
|---|---|
| 业务周期键 | `(scheduled_test_plans.id, next_run_at)`，时间取本次认领之前的值。人工编辑计划会改变 `updated_at`，使旧快照失效。 |
| 锁与超时 | PostgreSQL 在单条条件更新期间持有行锁，提交或回滚即释放。没有单独的租约 TTL。调用方给认领请求 5 秒截止时间。日志的 `elapsed_us` 包含排队和数据库往返，实际持锁时间可能更短。 |
| 外部副作用 | 获胜实例用真实 `AccountTestService.RunTestBackground` 向隔离模拟上游发送请求，随后保存测试结果。锁已在请求之前释放。 |
| 失败处理 | 未抢到、发生数据库错误或停机取消后均不发起新请求。停机也会取消尚在等待的扫描。事务未提交时，仍到期的计划可以再次被认领。 |
| 接管边界 | 已提交的周期最多发起一次调度。若认领提交后进程立即崩溃，该周期可能漏执行，存活实例在下个到期周期接管。`last_run_at` 表示认领开始时间，结果表记录实际执行时间。不同周期的慢请求可能重叠。外部请求与结果入库没有跨系统原子事务。 |

运行方法见[隔离实验手册](multi-instance-lab.md)。在新一轮实验完成启动后执行 `./deploy/multi-instance/lab.sh test A10`，或随 `test all` 运行。[验收驱动](../deploy/multi-instance/leader.py) 将明细写入本轮 `cases/A10/`。每次使用全新的合成账号、计划和请求标识。

1. 测试端在首个扫描前锁住这条测试计划。PostgreSQL 在隔离库内沿阻塞关系计数，确认两个不同连接都在尝试同一类认领更新后放行。等待有截止时间，失败退出会回滚未提交事务。证据仅保留竞争者数量和时间，排除查询正文、服务日志与凭据。
2. 对照两个实例各自的计划 ID、周期、认领开始时间、耗时和结果。首周期必须有一次获胜和一次落选，模拟接收端必须只记录一次进入和一次正常完成，数据库必须只增加一条成功结果。
3. 在首周期内停止获胜实例。确认存活实例没有重启，在紧邻的下一周期获胜并产生一次新请求和一条成功结果。持续观察到第二周期结束，检查迟到的重复请求，再禁用测试计划并恢复被停实例。
4. `competition` 与 `takeover` 分开判定。查看同目录下的 `scheduled-*.jsonl`、`observations.json` 和 `verdict.json`。缺少双方真实竞争证据时不得判通过。实际结果和接管耗时以该轮原始记录为准。

## 按业务对象防重或接管

下表中的函数和类型可在 [service](../backend/internal/service/) 或 [repository](../backend/internal/repository/) 下按名称定位。

| 任务 | 当前保护 | 风险和后续验证 |
|---|---|---|
| ScheduledTestRunnerService | 计划行条件更新，按到期周期认领 | A10 覆盖正常竞争和获胜者停机。不可将旧版先执行后更新的进程与新版混跑。 |
| AccountExpiryService | `AutoPauseExpiredAccounts` 仅更新仍可调度且已到期行，按实际变更 ID 写调度事件 | 双机均会扫描。变更与事件写入之间失败可能延迟缓存更新。 |
| ProxyExpiryService | `sweepOneExpiredProxyOnExec` 在事务中复核状态、期限和回退配置，更新成功后才改投账号 | 双扫描有开销。跨多个代理的处理和后续调度事件并非同一个事务。 |
| UsageCleanupService | `ClaimNextPendingTask` 用 `FOR UPDATE SKIP LOCKED` 认领，回收超时运行任务 | 任务过久会被再次认领。需核对超时与单批删除时间、过期持有者回写。 |
| AuthCacheInvalidationWorker | `Claim` 带工作进程 ID 和租约，失效事件可重投 | 执行后未确认会重投。各实例的本地缓存仍依赖订阅或 TTL 收敛。 |
| SchedulerSnapshotService | 轮询调度事件、周期重建。清理有 `TryAcquireCleanupLock`，分组生命周期有 60 秒租约，分桶重建锁为 30 秒 | 这些锁分别保护对应步骤。要检查重复事件、水位推进和慢重建。 |
| TokenRefreshService | `OAuthRefreshAPI` 对凭据键加进程锁和共享刷新锁，刷新前复读数据库 | 共享锁报错会退回进程内互斥。单边 Redis 故障时两端可能同时轮换凭据，真实账号接入前需验证或改为安全跳过。 |
| OpenAIQuotaAutoResetService | 扫描锁为 55 秒。兑换按账号、抵扣项和周期计算稳定幂等键与请求 ID | 扫描锁异常仍会继续。应验证幂等执行配置和上游对同一请求 ID 的处理。 |
| GeminiCachedContentService | 修改意图绑定令牌和 2 分钟租约，`TakeOverStaleMutation` 接管过期记录 | 需测试上游修改与本地状态提交之间中断的恢复。 |
| BatchImageWorkerRuntime | 队列消费使用任务锁和心跳，另有延迟任务迁移、失活任务回收、未提交计费预留回收 | 需检查处理超过锁期、上游已提交而本地未落库等场景，逐笔核对结算。 |
| PromptService / Runner | [提示词审计工作器](../backend/internal/securityaudit/prompt_worker.go) 使用任务认领、版本号、续租、过期回收 | 外部审核请求可能被重试。核查迟到结果不会覆盖接管后的版本。 |
| ConcurrencyService / UserMessageQueueService | 并发按令牌续期、按过期时间清理。消息串行锁清理会再次核对 PTTL | 所有副本用相同的租约配置。旧版启动清理会破坏新旧共同使用的槽位，升级前需停止旧版。 |
| IdempotencyCleanupService / AuditLogService 保留期清理 | 按过期条件或保留期批量删除 | 重复扫描增加数据库负载。保留期必须覆盖业务重放窗口。 |
| UserPlatformQuotaUsageFlusher | 启用时从 Redis 弹出脏键，批量写回绝对值，失败尝试重新入队。默认关闭 | 弹出后崩溃可能漏刷，旧快照可能覆盖较新写入。启用前需核对并发重置与快照版本。 |

## 有选主保护的任务

[通用选主函数](../backend/internal/service/leader_lock.go) 优先使用 Redis，异常时可退到 PostgreSQL advisory lock。锁持有期间可阻止使用同一把锁的执行者并发进入，任务结束即释放。**单边 Redis 断联时，两端可能分别拿到不同后端的锁。** 仅靠互斥也无法阻止同周期内先后执行两次。外部通知、备份和其他不可重复操作需要独立的业务周期记录或接收端幂等校验。

| 任务 | 当前保护 | 风险和后续验证 |
|---|---|---|
| DashboardAggregationService | 定期聚合使用 5 分钟通用锁，分组用量回填另有锁 | 检查启动回填、手工重算与周期聚合的水位及重复计算开销。 |
| SubscriptionExpiryService | 到期状态批量更新。提醒扫描使用 5 分钟通用锁，发送前检查投递记录 | 邮件发送成功后才写记录。发送和写记录之间失败可能重复提醒。 |
| BackupService | 定时备份使用 35 分钟通用锁，另有每 5 分钟的失活记录恢复和记录更新保护 | 检查超长备份、手动操作与恢复清理交错，核对对象存储和记录。 |
| PaymentOrderExpiryService | 订单对账与到期扫描使用 3 分钟通用锁 | 真实支付渠道未参与本地实验。接入前需按订单核对回调、对账和履约幂等。 |
| UpstreamBillingProbeService | `RunDue` 同时争用运行锁及按时间分组的频率锁 | 真实探测会消耗上游额度。启用前检查探测频率和重试。 |
| OllamaCloudUsageService / OpenCodeGoUsageService | 各自周期扫描使用 2 分钟通用锁 | 显式请求或独立探测仍可并发，核对接口频率和写回的新旧顺序。 |
| OpsMetricsCollector / OpsAggregationService / OpsCleanupService | 采集、小时聚合、天聚合、清理的锁分别为 90 秒、15 分钟、10 分钟、30 分钟，存在 PG 回退。清理含渠道监控日维护 | 验证单边 Redis 故障和超时。简单模式的清理路径可绕过选主。 |
| OpsAlertEvaluatorService | 运行设置控制 Redis 选主，默认锁期 90 秒，获取报错时跳过 | 关闭分布式锁或未配置客户端会失去保护。需验证告警投递去重和故障期间漏报。 |
| OpsScheduledReportService | 标准模式用 Redis 选主，默认 5 分钟，另存每种报告的最近运行时间 | 写入运行时间后发送失败可能漏报。简单模式或缺客户端时可无锁。 |
| ChannelMonitorV2Aggregator | 被动分钟汇总用 PostgreSQL advisory lock | 检查延迟事实、重复汇总和水位。与主动渠道探测分别评估。 |

## 各进程独立运行的任务

| 任务 | 双实例影响及建议 |
|---|---|
| ChannelMonitorRunner | 主动探测的 `inFlight` 只保护本进程。同一监控可能重复请求上游和写样本。启用前应增加按监控及周期的共享认领，或采用已有的被动监测。 |
| BatchImageCleanupService | 检查状态后先调用供应商删除，再写删除标记。两个扫描者可同时发出删除请求。启用前检查供应商删除幂等性或增加任务认领。 |
| CNProviderBalanceCheckService | 实例独立轮询提供方余额和配额，可能重复请求及乱序回写。启用前核算双倍频率并评估共享调度。 |
| OpenAICodexVersionSyncService / ClaudeCodeVersionSyncService | 每个副本可检查远端版本并更新设置。注意请求放大、设置缓存刷新与版本一致性。 |
| PricingService / PluginManager | 各自同步价格、重读本地文件及协调插件运行状态。应比较资源内容摘要及生效版本，不能假定两个独立卷自动一致。 |
| DeferredService | 每个进程定期批量写账号最后使用时间，数据库按 ID 加行锁。较晚写入的旧批次可能导致时间回退，后续可采用单调时间更新。 |
| TimingWheelService / OpsService / APIKeyService / 审计 ConfigManager | 时间轮、运行设置刷新、鉴权失效订阅、审计配置刷新与订阅都应逐实例运行。监控订阅中断和本地缓存滞后。 |
| OpsSystemLogSink / OpsIngressRejectAggregator / AuditLogService 写入 / OpsSampleWriter / OpsRuntime | 只处理本进程事件、覆盖率与状态采样。保留实例标识，停止前排空，按实例区分采集结果。 |
| EmailQueueService / SubscriptionService 维护队列 / BillingCacheService / UsageRecordWorkerPool / UsageBillingLaneCombiner | 各副本独立消费本地队列。发送去重或计费幂等依赖共享存储和业务键。强杀可能丢失尚未持久化的本地任务。 |
| OAuth 会话、摘要会话缓存、OpenAI WS 连接池、Live 观察、在途余额预留、系统操作锁续期 | 清理与心跳归持有会话、请求或操作的进程负责。跨实例重连须重新验证身份；共享记录依赖令牌、版本或租约。客户端应处理原连接关闭。 |

本地实验停用真实外联，未验证真实通知、第三方额度、支付或对象存储。后续隔离双机测试应优先覆盖单边网络故障、双节点时钟偏差、长任务超过租约，以及外部请求成功但本地写入失败的窗口。
