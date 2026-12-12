# 双实例配置、容量与状态边界

本文适用于[本地双实例实验](multi-instance-lab.md)。最后一列只说明未来如何注入配置。本阶段没有集群配置、生产迁移或外部访问。Go 进程只读环境变量和本地配置，无需 Kubernetes API 权限。

## 配置对照

默认值指后端的默认行为。实验覆盖值来自 `deploy/multi-instance/compose.yaml`，请勿照抄实验的测试地址或内部 HTTP 设置作为公网配置。两端的“同一目标”允许不同主机名或网络路径。

| Compose 输入或来源 | 容器变量 | 默认和必填条件 | 两实例要求及实验取值 | 未来来源 |
|---|---|---|---|---|
| 实验显式开启 | `MULTI_INSTANCE_ENABLED` | 关闭，开启后须显式注入两项共享密钥 | 都为 true，非法布尔值报错 | ConfigMap |
| 同名临时变量 | `JWT_SECRET` | 单实例支持数据库持久化兜底，多实例至少 32 字节 | 两端完全相同，必须与库内已有 JWT 密钥一致 | Secret 的 secretKeyRef |
| 同名临时变量 | `TOTP_ENCRYPTION_KEY` | 单实例缺失时可生成，多实例必填，64 个十六进制字符 | 两端完全相同，即使还未启用二次验证也要配置 | Secret 的 secretKeyRef |
| 运行模板 | `AUTO_SETUP`、`SKIP_SETUP` | 默认关闭 | 全新库仅 A 先自动初始化，成功后 B 跳过向导。已初始化环境分离初始化步骤 | 初始化流程与 ConfigMap |
| 临时管理员信息 | `ADMIN_EMAIL`、`ADMIN_PASSWORD` | 仅初始化使用 | 仅 A，虚构身份和新口令 | 初始化专用 Secret |
| 模板常量 | `DATABASE_HOST`、`DATABASE_PORT`、`DATABASE_SSLMODE` | localhost、5432、prefer | 同一测试 PG，A 经 fault，B 直达 pg，隔离网内使用 disable | ConfigMap |
| `POSTGRES_USER`、`POSTGRES_DB` | `DATABASE_USER`、`DATABASE_DBNAME` | 默认 postgres、sub2api | 实验两端均为 lab，实际使用同一库和同一 schema | ConfigMap |
| `POSTGRES_PASSWORD` | `DATABASE_PASSWORD` | 测试库必须提供 | A、B 与测试库一致 | Secret |
| 同名变量 | `DATABASE_MAX_OPEN_CONNS`、`DATABASE_MAX_IDLE_CONNS` | 256、128 | 实验每实例 20、5，按总容量分配 | ConfigMap |
| 同名变量 | `REDIS_HOST`、`REDIS_PORT`、`REDIS_DB` | localhost、6379、0 | 同一 Redis 逻辑库，A 经 fault，B 直达 redis | ConfigMap |
| `REDIS_PASSWORD` | `REDIS_PASSWORD` | 默认空，实验必须提供 | 两端与测试 Redis 一致 | Secret |
| 同名变量 | `REDIS_POOL_SIZE`、`REDIS_MIN_IDLE_CONNS` | 1024、128 | 每实例 32、2，另留订阅及管理连接 | ConfigMap |
| 同名变量 | `RUN_MODE` | standard | 都用 standard，启用真实结算路径 | ConfigMap |
| 同名变量 | `GATEWAY_CONCURRENCY_SLOT_TTL_MINUTES` | 30 分钟 | 均为 1 分钟，按有效期三分之一与 20 秒的较小值续期 | ConfigMap |
| 同名变量 | `GATEWAY_SCHEDULING_SLOT_CLEANUP_INTERVAL` | 30 秒 | 两端 2 秒；新请求也原子清理过期成员 | ConfigMap |
| 同名变量 | `GATEWAY_OPENAI_WS_MAX_INGRESS_CONNECTIONS_PER_API_KEY` | 64 | 实验设为 1，以验证跨节点互斥。接入租约 60 秒，每 20 秒续期 | ConfigMap |
| 同名变量 | `SERVER_READY_TIMEOUT` | 750ms，必须大于 0 | PG、Redis 并行探活，共享一份超时预算 | ConfigMap |
| 同名变量 | `SERVER_PRE_DRAIN_DELAY`、`SERVER_DRAIN_TIMEOUT` | 2500ms、30s | 前者包含在总预算内且须更短。容器宽限 45s | ConfigMap 和 Pod 终止宽限期 |
| 调度与容器元数据 | `INSTANCE_ID` | 实验标识，不是授权依据 | A、B 不同。证据还核对容器 ID、PID、启动时刻、TCP 来源和每进程生成的请求前缀 | Downward API 的 Pod 名、UID |
| 实验模板 | `PRICING_REMOTE_URL`、`PRICING_HASH_URL` | 默认有远程来源 | 隔离网络仅指向 mock，使用同一镜像内置定价文件 | 固定版本的价格源及 ConfigMap |
| 实验入口 | `PROBE` | 仅供 Caddy | 旧版 /health 加业务请求，候选版 /readyz。每秒探测，超时 1 秒，连续两次失败摘除、两次成功恢复 | 反代和探针配置 |

多实例校验发生在初始化前。任一进程都不能单靠本机判断另一台机器的 TOTP 密钥是否相同。实验预检逐项核对注入值，再通过跨实例 2FA 验证。未来两端要引用同一版本的 Secret，并保留原用户解密所需的密钥。旧进程仍带有启动清理逻辑，禁止在一个 Redis 库里交替启动旧版和候选版。

## 容量与时间上界

- PostgreSQL 实验上限从 `SHOW max_connections` 读取，空库时记入 empty.json。应用池上限合计 40，管理预留 10，合计 50 低于测试库上限 100。额外的迁移、监听、集成测试和滚动更新重叠进程仍需单独预算。未来双机测试应按实际连接数、延迟、宿主内存与资源限制复核。
- Redis 需要同一独立实例，Lua 会同时更新用户或账号的多个键和索引，不支持将相关键分散在 Redis Cluster 不同槽。普通用户、账号分别执行强制限额，普通 API Key 槽只统计。等待者按唯一成员续期，旧整数保留至原 TTL。后台每维度每批最多处理 1000 个索引，过期积压会延迟索引整理，实际准入会先清理过期成员。
- 实验回收预算为 60 秒租约加 2 秒清理周期和 3 秒调度余量。以强杀信号发出到 B 第一次成功为准。正常断连与租约丢失分开处理，后者会取消仍在排空的上游。极长进程冻结、Redis 数据被清除及整机网络分区需要另做故障演练。
- 健康 Redis 条件下，API Key 吊销需删除 L2 并广播 L1 失效。L1 为 15 秒加最多 10% 抖动，另留 1.5 秒观测余量，实验 K 为 18 秒。若 L2 删除失败，300 秒加抖动的缓存可能继续生效，此时不能沿用 K。
- 计费使用 1000 输入和 100 输出 token，单价 C 为 0.00120000。10 笔请求在低负载环境以 5 秒任务超时加 15 秒异步结算预算核验，D 为 20 秒。排队饱和、强杀前尚未落库的异步任务不在该上界保障内。

## 进程内状态与本地写入

| 状态 | 位置与实现 | 双实例处理和后续验证 |
|---|---|---|
| 安装配置与锁 | setup.GetDataDir、config.yaml、安装锁 | 每个实例独立数据目录，避免并发覆盖。必须显式提供共享密钥，保护本地配置文件 |
| 页面及图片 | handler/page_handler.go 在定价数据目录的 pages 下读取页面和同名图片目录 | 内容随镜像发布或只读同步。只写一个节点会出现轮询结果不一致 |
| 生成图片 | image_storage 默认关闭，启用后读取对象存储配置 | 共享桶、前缀和读取策略。实验不连接真实对象存储，双机测试需另验上传与异节点读取 |
| 插件包、进程与套接字 | plugin_manager.go、plugin_package.go 的安装目录、runtime 和子进程 | 本地解包和进程状态不共享。核验两端版本、签名、恢复和停用传播，不能跨机共享运行套接字 |
| 价格表、模型与配置缓存 | pricing_service.go 写入缓存和校验文件，部分配置缓存保存在进程内 | 固定同一初始版本。后续核对变价、管理员设置和模型更新的收敛时间 |
| 日志、临时流、备份与升级 | logger、openai_first_output_timeout、backup_service、update_service | 按实例分开落盘、限额和采集。采用统一镜像更新。备份应由受控单任务执行，不依赖节点本地文件恢复 |
| 并发与限速 | Redis 租约、账号负载缓存、面板限速、API Key L1、异常请求本机防护 | 账号负载本地缓存默认 200ms，不替代 Redis 最终准入。进程内去抖、滥用防护和缓存容量会随副本增加，复核叠加限额 |
| 长连接与异步队列 | HTTP/SSE、WebSocket、usage worker 和批量结算队列 | 在途请求归所在进程。撤销就绪后按预算排空，WS 关闭后由客户端重新认证，不能承诺不断线。结算去重键为请求 ID 和 API Key ID，并校对指纹 |

周期任务详见[任务清单](multi-instance-jobs.md)。双实例共享 PG 和 Redis 的拓扑仍有数据服务单点。只有完成本阶段独立复验才可进入隔离双机测试，届时需单独验证跨节点网络、各自 Caddy 到本机 Pod、实际回源健康检查、权重以及监控资源开销。
