# Sub2API Phase 2A · US2 单节点测试

本目录仅适用于独立的 US2、命名空间 `sub2api-2a` 和合成数据。测试域名固定为 `p2a.xiaohust.dpdns.org`。上线、迁移、跨机接管、主域名和清理卷均不在本阶段。不要把这里允许 HTTP 私有 mock 的设置带入生产。

## 从断点恢复

本轮实际状态见仓库外 `$HOME/.local/share/sub2api-2a/runs/<RUN>/final.md`。在仓库根目录打开 Bash，载入该轮自己保存的 `resume.sh`。确认 `E`、`P`、`KUBECONFIG` 和 `RUN`，保持 umask 077。不要将私有目录、凭据、kubeconfig、真实请求、完整日志或备份复制进 Git。再次执行只使用原登记，禁止因断网或重试轮换密钥。

本轮收尾已按用户选择停用 Caddy、自动签发和隧道 443。保留 Caddy 卷及原 Helm 记录。不要在接续管理检查时重新发布 edge。管理客户端不需要 `-https`。如用户已删除测试 A，以前的 HTTPS 验收见该 RUN 的证据，不能再直接执行依赖域名的业务检查。

首次使用时需要 Python 3.12、requirements.txt 内的依赖、Helm 和 kubectl 对应主次版、Docker Desktop 本机 desktop-linux、age、WireGuard、OpenSSH、Git。K3s 安装器和 amd64 二进制由 versions.lock 指定，缓存为 `$BASE/cache/install.sh` 和 `$BASE/cache/k3s`。先核实官方校验清单，再使用受审查的文件。离线流程不会补拉镜像，缺依赖时退出。

| 入口 | 作用 |
|---|---|
| `bin/host plan network` 和 `bin/host plan k3s` | 仅显示本地预期路径、注册状态和安装包检查。现机差异需在核对目标后另查 |
| `bin/publish build app` 和 `bin/publish build edge` | 在本地构建 linux/amd64 镜像，写本轮引用。应用取 Git HEAD 的受控文件，要求应用构建输入干净 |
| `bin/check offline` | 断网容器运行镜像、规则、PG 恢复、Redis AOF、Caddy 路由、应用初始化和请求验收。不会操作集群 |
| `bin/host register network` | 核实带外救援和 SSH 公钥认证后使用 `--host-firewall --rescue-verified`。只可首次登记 |
| `bin/host apply firewall` 和 `bin/host confirm firewall --rescue-verified` | 只增加独立 inet 表。确认前不启用开机加载，五分钟内没有确认则撤回。保留两个救援会话并复核两次新登录 |
| `bin/host apply network` 和 `bin/host confirm network` | 前者开启五分钟自动撤回，后者通过隧道验证后配合 `--rescue-verified` 取消定时器 |
| `bin/host register cluster` | 已核对单节点、API 及两侧 UID，已创建命名空间且标记 phase 后，登记 UID |
| `bin/secrets init`、`monitoring`、`edge` | 分阶段创建不可变的测试 Secret，拒绝覆盖。Cloudflare Token 仅通过隐藏提示输入 |
| `bin/publish deploy <release>` | 按实施手册 G4 到 G6 顺序单独发布。首次 app 使用 `--bootstrap`。edge 必须指定 `--acme staging` 或 `--acme production` |
| `bin/publish rollback app --revision N` | 校验历史成功版本、旧镜像及迁移记录。回退不改变数据库、DNS 和独立 Secret |
| `bin/check --help` | 列出逐项检查。每次单独保存证据和 verdict，重新执行不会覆盖上一轮结果 |

## 进入 G2 前

1. US2 使用宿主机 nftables，未依赖云防火墙。确认带外控制台与 SSH 主机指纹。救援口为限速的公网 IPv4 TCP 22，要求禁用密码和交互认证。UDP 51820 允许对端漫游。所有其他公网新入站与容器转发默认拒绝，保留 DHCP 客户端所需的回复。拒绝规则绑定实际公网入口网卡，网卡变更前应在控制台复核规则。禁止全局清空防火墙。
2. 私有 asset.json 包含 asset、hostname、publicIP、fingerprint、tunnel 和 access（host-nft-wg-roaming）。删除旧 source 字段。保留独立 `$P/ssh_rescue` 供公网应急使用，固定主机指纹，禁用跳板、转发和密码。登录时用 `ssh -F "$P/ssh_rescue" "$TARGET"`。在启用规则前保存原规则，保持两个独立连接。确认防火墙后再启用第二个五分钟定时器，单独试运行 WireGuard，失败时只撤回隧道。
3. 按手册准备服务端 WireGuard 和 age，仅交换公钥。Mac 的 mac.key、mac.pub、server.pub 与 p2amac.conf 均留在私有目录。Mac 两种客户端只可选一个。启用系统 wg-quick 时只路由 10.88.0.2/32，验证小包、禁止分片及隧道 SSH 后再确认。
4. 本轮使用不需要 sudo 的 mac-netstack 模式。WireGuard 的 IPv4 UDP 套接字默认跟随系统路由，不改默认路由、DNS 或现有 VPN。需要直连指定物理网卡时可显式传入 `-bind-interface en0`。默认隧道 MTU 为 1280，可用 `-mtu` 调整。运行 `"$K/mac/build.sh"` 校验模块并构建客户端。在加载本轮环境后用 `"$BASE/cache/us2-wireguard"` 启动，默认 90 分钟后退出，按需指定 `-duration 3h`，最长 26 小时。它先完成握手及两组 ICMP 测试，再提供仅本机 127.0.0.1 的端口映射。22882 指向 10.88.0.2:22，16443 指向 10.88.0.2:6443。SSH 保留原 HostKeyAlias，Kubernetes 客户端必须设置 tls-server-name 为 10.88.0.2 并验证原 CA 与 UID。仅 G5 加 `-https` 才有 18443 到测试 443 的映射。若切换客户端，先正常停止旧进程。私有 target.json 的 client 值、ssh_config 和独立 kubeconfig 必须对应实际模式，不要同时使用同一 peer 的两个客户端。
5. 只有在确认 G2 通过后才安装 K3s。核实私有 kubeconfig、创建并标记命名空间、登记集群后执行 `check cluster`。K9s 和 Headlamp 使用短期 `$P/view.yaml`。保留管理员 kubeconfig 在私有目录。G4 到 G8 继续按手册逐段执行，任何失败或缺少证据都要停在对应关口。

## 远端演练的边界

- 存储与 Helm 独立，先按手册核对、应用 storage/2a.yaml。只管理已登记的目录，拒绝自动删除或回退存储。策略测试先于 B 启动。PostgreSQL、Redis、mock 和应用 B 限制进出站，监控及数据库仅限内部。查看 Grafana 只用回环端口转发。
- 监控规则和面板通过仓库内相对符号链接复用。请保留目录结构。主机指标采集服务与加密备份定时器随 `host apply backup` 安装，需先在 Mac 生成并另存恢复密钥。定时备份仅限本轮允许的配置和 Secret。测试 Redis 使用独立新空间，不恢复旧租约。
- G5 仅在通过 staging 且核对唯一测试 A 后执行 `host apply https`，只放行已认证的隧道对端 10.88.0.3。通过 `host restore https` 收回，重启后默认关闭。证书和 TLS 主机名仍是测试域名，公网 443 不开。这不证明公网直连和真实出口地址，原计划 A06 项须另行记录。
- `check backup-pull` 在 Mac 私有临时目录解密并核对清单，使用 Docker Desktop 本地已锁定的 PG18 镜像，禁网且禁拉取，验证 pg_restore 目录和数据块。US2 的备份脚本独立核对目录并读完标准输入。Mac 验证完成后，US2 复核同一密文的 SHA-256，在 node-exporter 文本指标目录原子更新异机副本时间。时间取自源快照，重拉旧副本不能使其变新。超过 26 小时或指标缺失触发 `P2AOffsiteBackup`。G7 需要确认停写、空队列与排空。恢复库采用独立数据库角色。失败后先核对恢复对象，再按手册恢复源 B，避免两个 B 同时运行。
- 本轮 Mac 用户级 LaunchAgent 为 `org.xiaohust.sub2api-2a-backup`，入口及清单保存在 `$E/mac-pull/`。上海时间每天 12:00 执行，登录时和每小时检查是否需要补拉。依赖当前工作区、登录用户、Docker Desktop、本机测试密钥及锁定镜像。优先复用现有隧道，仅在没有其他客户端时临时开启管理客户端，并只关闭自己启动的进程。用 `launchctl print "gui/$(id -u)/org.xiaohust.sub2api-2a-backup"` 查看状态。两端保留已有副本，未启用自动删除。
- 部署应用时启用基础和 V2 指标，保持请求样本采集关闭。账号标签只在启动时登记前 10 个可用名称。新合成账号归入 unknown，核查覆盖率提示时需同时比对 eligible、recorded、请求阶段计数和账本。
- 大请求超限和总预算耗尽的专项、客户端真实 IP、告警效果、受控重启、排空时序、跨轮复验与资源保留由实施者另行核对。

## 管理链路与 G8 验收（手册 v1.2）

管理文件只按可达性、恢复和完整性验收。记录握手、小包与大包收发、重连次数、文件字节数、摘要和时间。420 秒仅用于防止传输挂起。未完成或摘要不符的尝试没有通过证据。新版本的完整校验记录会绑定目标、SSH、对端公钥和 MTU。同一 RUN 可用 `check cluster --reuse-transfer N` 引用第 N 次绑定一致的完整 8 MiB 成功记录，并对新 64 KiB 文件做真实往返。既有第 3 次重启后复测已完成 8 MiB 全量验证，沿用该次证据，无需再跑。US1 与 US2 间的性能验证留给 2C。

无生产峰值资料时使用 30 分钟参考档。保留原 `load-profile.json` 与 `load-profile.sha256`。本轮短档也已冻结，续执行时不要重建。仅在新的 RUN 首次准备短档时，从仓库根目录加载该轮环境后执行以下命令。

```bash
(
  set -euC
  umask 077
  cat "$K/env/reference-short.json" > "$E/load-profile-short.json"
  shasum -a 256 "$E/load-profile-short.json" | awk '{print $1}' > "$E/load-profile-short.sha256"
)
```

执行 `"$K/bin/check" offline` 核对两份文件及各自摘要。完成 G5–G7、核实隧道有效期及近期备份后，按下表选择一种参数传给 `"$K/bin/check" load --profile`。基线、预热、稳态、突发、恢复的时长单位均为分钟。

| 参数 | 适用范围 | 窗口 | 稳态备份和异机拉取 |
|---|---|---|---|
| `"$E/load-profile-short.json"` | 仅参考强度 | 5 / 3 / 15 / 2 / 5 | 后 5 分钟完成备份并启动拉取 |
| `"$E/load-profile.json"` | 完整参考档或有依据的目标档 | 15 / 10 / 60 / 5 / 15 | 后 30 分钟完成备份并启动拉取 |

若管理文件传输跨窗，记录开始、完成及超出窗口的秒数。验收仍须核对同一快照摘要、独立解密和完整可读性，业务延迟、错误率、采样、账务与 120 秒对账期限保持不变。

首次开始时 `load/selection.json` 记录档位及摘要。同一 RUN 的重试沿用该选择，按新编号保存结果。保留中断前采样和已完成窗口，不拼接或补造样本。大请求专项、对账和受控重启时间另计。参考强度即使通过，实际容量仍待定，禁止据此切流。

Mac 通过固定主机指纹的隧道 SSH 启动只读 `monitoring/load_sample.py`。US2 在一条连接中按单调时钟每 5 秒读取测试容器的 cgroup v2 计数器、节点、PG 和 Redis，保留真实时间与缺失序号。US2 不安装常驻采样进程。Prometheus 保持 30 秒采集。采样不足、容器不齐、异常重启或资源越界都会阻断验收。

参考负载使用 HTTP/1.1 持久连接。首次握手计时，业务 POST 不重放。DNS 在发压前和约每 30 秒独立核验，结果超过 60 秒或地址改变即阻断。mock 控制只经临时回环端口转发，业务流量仍通过 HTTPS/WSS。稳态与突发共用连接和合成账号，切换时只提高普通请求速率。按发起时间分窗，稳态结束后 120 秒内核对其请求 ID，突发结束后再对齐两窗总账。HTTP 与 SSE 核对客户端请求 ID，WS 逐轮比对响应 ID 与模拟上游调用记录。计费去重键为 API Key ID 与请求 ID 的组合，同一账号的等价 WS 计费可以拥有相同指纹。

`load/<序号>/sse-delivery.jsonl` 记录序号是否连续、完成标记和每条消息到达时间，不写入正文。大请求专项另计，每个成功项都保留字节数、实际延迟和计费标识。查看自动检查时，先确认最高编号的 verdict，再核对窗口数据，保留之前失败和中断的记录。

重启后按手册复验。`check verify` 核对全部必做项最新记录、故障残留、恢复环境、备份和对账。未启动 `observe` 不影响验收，已启动但失败或中断须处理。2A 无需等待 24 小时。A01–A12 仍须逐项签字，仅可放行准备 2B。生产切流后的 24～72 小时观察归 2B，严禁在生产使用此处的合成写入工具。

## 动态出口下的接续

Mac 的默认解析可能为代理合成地址。本轮先在有主机指纹固定的 US2 隧道会话内核对测试名解析，必须只对应登记的公网 IPv4。独立核对真实 DNS 和 Cloudflare 控制台，不能用代理合成的地址做通过证据。`bin/secrets edge --prepare-only` 只在 Mac 终端用隐藏提示首次保存测试凭据，不访问集群。正常的 `bin/secrets edge` 再按目标守卫创建不可变 Secret。不要在命令行粘贴 Token 或把私有目录放进仓库。

本地 `$BASE/cache/age-linux.tar.gz` 对应 versions.lock 的 age 条目。备份脚本使用单独的 /usr/local/lib/sub2api-2a/age，不改系统默认程序。Mac 私钥只用于本地解密。不要把私钥传到 US2。第一次正常启动或任何故障演练前，须核对当前备份的时间、摘要和可读性。

配置修复可在已有备份、schema 核对通过并且镜像匹配离线结果的情况下使用 `bin/publish deploy app --reuse-app`。初始配置过渡保留同一镜像，实际版本升级则使用常规发布命令。Grafana 仅加载锁定镜像内置的插件，网络策略只允许访问集群 DNS 和 Prometheus。
