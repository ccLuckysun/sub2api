# Phase 2C · 5.1 双节点部署与回退

本包只做离线交付。阶段 5 全程保留 `xiaohust.dpdns.org` 唯一指向 US2 的 A 记录。US2 仍是唯一控制面和数据节点，入口互备不能覆盖 PG、Redis 或 US2 整机故障。包内没有凭据、镜像归档、远程客户端或自动发布入口。

## 离线复验

在本目录执行。使用 Python 3.12、PyYAML 6.0.4、Helm 4.3.2 和本机 Docker Desktop 的 `desktop-linux` Unix 套接字。预先缓存 `caddy:2-alpine`、`prom/prometheus:v3.16.0`，缺失即停。

```bash
set -eu
P="$HOME/.local/share/sub2api-prod/venv/bin/python"
export KUBECONFIG=/dev/null
"$P" -B check.py
"$P" -B -m unittest -v test_dual
"$P" -B smoke.py
out=$(mktemp)
trap 'rm -f "$out"' EXIT
"$P" -B check.py --emit > "$out"
"$P" -B check.py --validate "$out"
```

- `SHA256SUMS` 覆盖除自身外的全部文件。另行核对交付摘要，禁止把输出、密钥或缓存写回包内。校验失败先审查差异，勿直接刷新摘要。仓库内还会与相邻生产包核对 `transport.json`。
- `render.sha256` 固定 8 个对象的完整结构。5.3 若 US1 分到 `10.42.N.0/24`，将实际第三段填入 `--us1-subnet N`，导出、复验使用同一参数。只允许 1–255，仅替换 US1 两条网关 /32。先核对两处完整入站列表，再还原默认网关计算基线指纹。单独记录新输出的指纹和来源实测结果，禁止放宽到整段。
- `smoke.py` 全部使用 `--network=none --pull=never`。只在内存中把签发及外部证书替换为 `tls internal`，检查 Caddy 路由树、监听、鉴权、探测及接管参数。合成采集配置和正式规则只读挂载给 promtool。离线结果不证明真实签发、指标存在、策略生效或链路可用。

## 预算与依赖

| 节点 | 应用 | 内存上限 / GOMEMLIMIT | PG 开 / 闲 | 其他约束 |
|---|---|---|---|---|
| US1 · 2C，1,967.62 MiB | A，初始 0，交接时 1 | 1024 Mi / 800 MiB | 25 / 5 | Redis 池 32，Recreate，禁止新旧 Pod 并存 |
| US2 · 4C，4 GiB | B，现网 1，保持不变 | 850 Mi / 650 MiB | 30 / 8 | PG 18.6 上限 640 Mi，Redis 8 上限 320 Mi、256mb noeviction |

PG 合计 55/100，留 45。A 请求 100m、384 Mi，请求体预算 256 MiB，边缘上限 256 MB。US1 根盘约余 31.85 GiB，2 Gi 本地卷无独立配额。4.4 记录 B 的 RSS 峰 706.66 MiB，US2 可用内存最低 1,409.45 MiB，PG 峰 18，Redis 峰 3.55 MiB，TSDB 32.54/128 MiB。加入 Agent、第二份应用和新增采集后重新测余量。

## 获准后的顺序

1. **5.2 人工批准**入群、网络增量、监控、签发、端口交接和恢复窗口。只为 `us1.xiaohust.dpdns.org`、`us2.xiaohust.dpdns.org` 添加对应节点的仅 DNS 记录。Cloudflare DNS-01 限定目标区域。密钥和独立非空十六进制探测令牌仅在目标端受控注入，不进 Git、命令行、日志或 Helm。保留两端原配置、规则句柄、证书和运行状态。
2. **5.3 归档**。4.4 无法量化旧入口份额，曾有 3 条 HTTP/3 502。复核旧地址的连接、错误和在途流量，交接前再查。归档并验读 Compose 配置与卷清单。停用 sub2api、postgres、redis、grafana、prometheus、alertmanager，关闭其自动重启，保持 `sub2api-caddy` 占用 80/443 并仅转发 US2 HTTPS 443。保护 `/opt/sub2api/{data,postgres_data,redis_data,caddy_data,caddy_config}`。新建独立空目录 `/srv/sub2api-prod/app`，1000:1000、0700。
3. **5.3 入群**。按 `chart/release.json` 校验 K3s v1.36.7+k3s1 与安装脚本、Caddy v2.11.9 二进制和 Cloudflare 模块、Node Exporter v1.12.1 来源。替换 PUBLIC_IF、WG 端点及公钥，WG_MTU 初值 1420，私钥占位符仅填 root 专用文件路径。US2 仅增补 Peer 和规则，保留 Mac、现网 443 及管理回路。核对 wg0、Agent 身份和标签、PodCIDR、Flannel、DNS、节点就绪及实际来源地址。Agent 令牌仅由 token-file 引用。安装 US1 节点采集单元，确认仅 US2 经 wg0 采集 9100。
4. **5.4 链路**。低峰同一 900 秒窗口，双向各累计最多 33,554,432 B，含模拟 HTTP 来回开销，发送前预扣，达到上限即停止发送。只用隔离合成载荷，记录隧道与跨 Pod MTU、大包摘要、字节、时延、抖动、丢包、吞吐和业务基线。任一超时、断流、摘要差异、新增 US2 5xx、业务受影响或监控失真立即停两边。建议停测线为 US2 p95 超过同期基线 1.5 倍，或 US2 / US1 可用内存低于 768 / 384 MiB。指标未知先停，复核后再决定。链路未通过不交接。
5. **5.5 应用**。核实集群和命名空间身份、restricted、deny-all 和既有策略。核验可信 linux/amd64 归档后在 US1 本机调用 `host_us1.import_image(path)`，校验归档、按需导入、比对 CRI 标签与配置 ID，漂移即停。核对 A/B 同版、三个共享 Secret 版本及 US2 数据源。仅部署复验过的 8 对象一次，核对静态卷 Bound、Retain、调度和策略后才单独将 A 调至 1。验证就绪、池占用和双向直达。后续重放基线会将 A 停至 0。
6. **5.5 交接**。APP_A/B_UPSTREAM 分别填对应 Service 的 ClusterIP:8080，禁止填边缘地址。STAGING_BIND 固定 10.88.0.1，先在独立运行目录用 18443 测试新入口，沿用受控证书存储，禁与正式进程并行写同一存储。检查 SNI、证书链、私有路径 404、无令牌/错误令牌/查询串/非 GET 均 404，正确探测只命中本机。停暂存实例。PUBLIC_BIND 填各自公网接口地址。US1 单元按 `sub2api-prod-edge.service` 安装，确保动态用户可读无密配置，环境文件由 systemd 读取。单次互斥交接，先排空并停旧 Caddy，确认端口释放后立即启动 A 边缘，失败立即恢复旧转发。交接有短暂端口空窗。复查旧地址、真实 IP、主域解析及两端本机探测。
7. **US2 切换**。旧转发退出前保留原可信代理配置。确认退出后再启用本包 US2 模板，移除旧代理信任，主域沿用现有 tls_cert/tls_key，探测域单独 DNS-01。复核外部证书续期和换证加载责任。两端只按本机优先直接访问应用，禁止代理链与计费请求重试。
8. **5.6 模拟**。逐方向运行独立进程，WG_BIND 只填本机 wg0 地址。18444 仅供隔离演练，两个上游都指向无业务凭据的模拟服务，仅撤销模拟本地网关就绪。禁停生产应用、调用真实模型或扣费。记录两次三连成功耗时、失败、重复和账务差额，不预设合格秒数。结束停进程，收回两端 18444 和暂存 18443 规则。5.7 人工评定并另行授权后才可 5.8 先升级 US1，复核可接管再升级 US2。

**监控交接**。保留 US2 五个任务和原 Alertmanager 接收器。按现网填写 HOST、PG、REDIS 的 METRICS 和 PATH，APP_A/B_METRICS 填对应 ClusterIP:9091。5.3 先只增 us1-host，A 就绪后再启用完整七目标。仓库未提供现网五条规则的完整表达式，本包沿用名称和用途，阈值为候选值。加载前逐项比对现网规则及 stats 输出，确认 node、PG、Redis 序列和标签有值，保留现网有效表达式。4.4 的 HTTP 5xx 为 3/6,348，新规则按应用统计 5 分钟比例超过 1% 持续 2 分钟，不覆盖 WS 升级后错误。复查七目标、八规则、通知及 TSDB 增长。

## 本机辅助函数与回退

- `verify_old_compose_archive` 接受服务名到 stopped/exited 或 running 的映射，以及按绝对目录索引的快照。每项含 is_dir、is_symlink、realpath、dev、ino，旧卷还须有归档比对确认的 untouched。函数只判读证据，不操作文件。
- `check_link_budget` 输入方向 `us1->us2` 或反向、累计字节、窗口秒数、新增 5xx、p95 比、两机可用 MiB、摘要一致性及超时数。返回假和原因时立即停测。`evaluate_failover_drill` 每个入口单独输入按单调秒 ts 排列的事件。type 依次为 revoke、若干 request、restore、若干 request、billing。请求带唯一 id、布尔 ok 和成功节点 peer/local，失败、重复或错误节点打断连续计数。末项 delta 必须为零。
- **交接前故障**立即停测并保留证据，旧 Caddy 继续转发。仅撤回新增采集、暂存、演练和不再依赖的网络增量，保留管理通道。若 A 已启用，先撤其流量、排空再缩至 0。
- **交接后故障**先确认 US2 B、共享数据和证书可独立服务，恢复 US2 原边缘配置及旧转发来源信任。停止 US1 新单元并阻止自动重启，核实 80/443 释放，恢复旧规则和原 `sub2api-caddy` 单容器，验证转发、真实 IP、就绪及错误率。撤回 US2 双节点采集和路由后排空 A，保留卷、Secret、归档、账务和审计证据。禁止整套 Compose 启动、卸载命名空间、删除 PVC 或回滚数据库。US2 不可独立承载、写入不明或账差时暂停变更并人工对账，绝不启旧库。
