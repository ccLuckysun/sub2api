# Mac 本地 K3s 生产集群管理与发版

## 1. 概览与安全边界

在 Mac 上用当前普通用户运行 `deploy/k3s-ops/k3s-ops`。严禁 `sudo` 或 `root`。本机 `us2-wireguard` 使用用户态 netstack，只在回环地址提供入口，不改变全局网络、VPN 或 DNS，服务器无需安装额外组件。目标是 `us1`（`10.88.0.1`）和 `us2`（`10.88.0.2`）组成的生产集群，业务命名空间为 `sub2api-prod`。

阶段 1 提供 Headlamp、k9s 和监控视图（第 4–6 节）。阶段 2 在 Mac 本地构建 `linux/amd64` 应用镜像，通过 WireGuard / SSH 双端分发，无需公网镜像仓库。发版与一键回滚均先替换 US1，再替换 US2，依靠对端接管流量实现零中断目标。同一工作负载采用 `Recreate`，禁止新旧 Pod 并存（第 8–9 节）。

**真实查看须获阶段 3 人工授权。真实发版与回滚须另获阶段 4 低峰操作授权。** 下文命令均从仓库根目录运行。相应授权前仅用 `--dry-run` 或 `check.py`，两者都不访问远端、不读取真实生产或 2A 配置。预演采用内置默认值，输出中的 `verified`、`ready` 和 `clean` 均为模拟结果。

```sh
deploy/k3s-ops/k3s-ops up --with-monitoring --dry-run --json
deploy/k3s-ops/k3s-ops down --dry-run
python3 -I -B deploy/k3s-ops/check.py
```

| Mac 默认监听地址 | 用途 | 启动条件 |
| --- | --- | --- |
| `127.0.0.1:16443` | Kubernetes API（HTTPS） | 隧道就绪 |
| `127.0.0.1:22882` | US2 SSH | 隧道就绪 |
| `127.0.0.1:14466` | 隔离的 Headlamp | 启动 Headlamp |
| `127.0.0.1:19090` | US2 Prometheus | 启用对应转发 |
| `127.0.0.1:19093` | US2 Alertmanager | 启用对应转发 |

## 2. 前置准备与受控目录

### Mac 本机依赖

| 依赖 | 路径与用途 |
| --- | --- |
| Python 3.12 | `python3`，管理脚本只用标准库，无需 PyYAML 或 `kubectl`。完整单测还调用 `openssl` 生成临时测试证书。 |
| `us2-wireguard` | 优先 `~/.local/share/sub2api-prod/bin/us2-wireguard`，缺失时可复用 `~/.local/share/sub2api-2a/cache/us2-wireguard` 的传输程序。设置 `SUB2API_WG_BIN` 后只查指定文件。 |
| Headlamp 0.46.0 | `/Applications/Headlamp.app`，默认执行包内的 `Contents/MacOS/Headlamp`，可用 `SUB2API_HEADLAMP_BIN` 指定。 |
| k9s（可选） | `/opt/homebrew/bin/k9s`，缺失时查 `/usr/local/bin/k9s`，可用 `SUB2API_K9S_BIN` 指定。 |
| Git、Docker Desktop 与 Buildx（构建） | 先启动 Docker Desktop，确保 `desktop-linux` 上下文使用本机 Unix 套接字，且同名构建器支持 `linux/amd64`。优先查 `/Applications/Docker.app/Contents/Resources/bin/docker`，再查 `/usr/local/bin/docker`、`/opt/homebrew/bin/docker`。设置 `SUB2API_DOCKER_BIN` 后只查指定文件。 |
| 系统工具 | 监控转发和双端操作使用 `/usr/bin/ssh`。进程与监听检查使用 `pgrep`、`ps` 和 `lsof`。 |

可执行文件须为可信的普通文件，不能是符号链接，组和其他用户不可写。隧道程序须归当前用户所有，Headlamp 与 k9s 也允许系统所有。若 Homebrew 路径是链接，请将对应变量指向已核实的实际可执行文件。

### 目录与权限

默认根目录为 `~/.local/share/sub2api-prod/`，可用 `SUB2API_OPS_ROOT` 指向仓库外的独立生产目录。下表采用相对路径。除上述传输程序回退外，生产配置与 `~/.local/share/sub2api-2a`、`~/.kube` 彻底隔离。私钥、令牌、真实 kubeconfig 和公网地址不得进入 Git、命令行参数、日志或计划文档。

从用户主目录到生产根目录的上级目录须归当前用户所有，组和其他用户不可写。生产根目录、配置目录和运行目录严格为 `0700`，受控文件须为 `0600` 普通文件且 `st_nlink == 1`，均归当前用户所有，禁止符号链接及 `..` 回溯。工具以 `umask 077` 创建所需目录和文件，发现已有权限异常会拒绝使用，不会自动修改权限。

| 路径 | 权限 | 内容 |
| --- | --- | --- |
| `~/.local/share/sub2api-prod/`、`private/`、`private/host/` | `0700` | 事先准备生产根目录与登记目录 |
| `private/host/cluster.uid` | `0600` | 必填，单行 `<CLUSTER_UUID>`，取自可信登记的 `kube-system` UID |
| `private/host/namespace.uid` | `0600` | 可选，单行 `<NAMESPACE_UUID>`，登记 `sub2api-prod` UID，须与集群 UID 不同 |
| `ops/`、`ops/runtime/`、`ops/headlamp/`、`ops/k9s/` | `0700` | 工具可按需创建，客户端数据分开存放 |
| `ops/kubeconfig` | `0600` | 仅在缺失时回退到 `private/kubeconfig` |
| `ops/ssh_config` | `0600` | US2 监控转发和双端操作需要，仅在缺失时回退到 `private/ssh_config` |
| `ops/ssh_us1_config` | `0600` | US1 默认别名 `sub2api-us1-prod`，缺失时回退到 `private/ssh_us1_config` |
| `ops/probe.token` | `0600` | 发版与回滚的 HTTPS 探针凭据，缺失时依次查 `private/host/probe.token`、`private/probe.token`。单行 16–256 个可打印 ASCII 字符，不含空白，可有一个行尾换行符 |
| `ops/releases/` | `0700` | 持久保存本地构建归档与发布账本 |
| `ops/releases/<tag>/` | `0700` | 每个标签独立存放 `app.tar`、`app.sha256`、`app.id`、`app.manifest`、`manifest.json`，文件均为 `0600` |
| `ops/releases/ledger.json` | `0600` | 记录构建、双端分发结果、已验证版本和上次验证时间 |
| `ops/view.json` | `0600` | 可选，存放视图、端口、SSH 别名、隧道时长及发版门禁配置 |
| `ops/runtime/state.json` | `0600` | 自动记录受管进程、隧道归属、端口、套接字和上次核验的集群 UID |

两个 UID 都须为规范的小写、带连字符、非零 UUID。示例中的尖括号均为占位符，仅在本机受控文件中替换。

### kubeconfig 示例

只保留一个上下文、一个集群和一个用户，示例统一命名为 `sub2api-prod`。当前上下文和命名空间必须为 `sub2api-prod`，集群与用户引用须匹配。API 走回环，按 `10.88.0.2` 验证服务端证书。

```yaml
apiVersion: v1
kind: Config
current-context: sub2api-prod
clusters:
  - name: sub2api-prod
    cluster:
      server: https://127.0.0.1:16443
      tls-server-name: 10.88.0.2
      certificate-authority-data: <BASE64_CA_CERT>
contexts:
  - name: sub2api-prod
    context:
      cluster: sub2api-prod
      user: sub2api-prod
      namespace: sub2api-prod
users:
  - name: sub2api-prod
    user:
      client-certificate-data: <BASE64_CLIENT_CERT>
      client-key-data: <BASE64_CLIENT_KEY>
```

保留生产 CA。客户端证书与私钥须成对提供，也可改用 `tokenFile` 引用受控令牌文件。禁止启用 `insecure-skip-tls-verify`，禁止设置 `proxy-url`、`exec`、`auth-provider`、用户名密码或身份模拟。

### SSH 示例与本地自检

转发时使用生产专用别名，`IdentityFile` 与 `UserKnownHostsFile` 均须在生产受控目录内，权限 `0600`。可用 `HostKeyAlias` 绑定已通过可信渠道核对的 US2 宿主机指纹。禁止 `ProxyJump`、`ProxyCommand`、`Include`、`Match` 以及自行配置转发。

```sshconfig
Host sub2api-us2-prod
    HostName 127.0.0.1
    Port 22882
    User <SSH_USER>
    HostKeyAlias <US2_PUBLIC_IPV4>
    StrictHostKeyChecking yes
    PreferredAuthentications publickey
    IdentityFile ~/.local/share/sub2api-prod/private/host/id_ed25519
    UserKnownHostsFile ~/.local/share/sub2api-prod/private/host/known_hosts
```

另为 US1 准备独立的 `ops/ssh_us1_config`。将两个文件占位符替换为生产受控目录内的绝对路径，事先核对主机指纹。沿用上面的公钥认证和禁止代理、跳板、转发等限制。即使启用中继，仍需两端 SSH 连接和远端非交互执行权限。

```sshconfig
Host sub2api-us1-prod
    HostName <US1_SSH_HOST>
    User <SSH_USER>
    IdentityFile <US1_IDENTITY_FILE>
    UserKnownHostsFile <US1_KNOWN_HOSTS_FILE>
    StrictHostKeyChecking yes
    PreferredAuthentications publickey
```

`ops/view.json` 缺失时使用默认值。`tunnel_duration` 默认 `120m`，最长 `26h`。各端口须为 1024 至 65535 的整数，五个本地端口不能重复。修改端口时须同步核对隧道实际监听、kubeconfig 和 SSH 配置。隧道启动参数只设置时长。发版与回滚的 API 入口固定为 `127.0.0.1:16443`。

| 阶段 2 视图字段 | 默认值与核查要点 |
| --- | --- |
| `ssh_us1_host_alias` | `sub2api-us1-prod`，须与 US1 配置匹配且与 US2 别名不同 |
| `us1_mem_min_mib` | 默认 `384` MiB。程序按配置值判定，生产按 `us1_mem_min_mib >= 384` 核对 |
| `main_domain` | `xiaohust.dpdns.org`，两个探针主机名分别设置 |
| `us1_probe_host`、`us2_probe_host` | 分别为 `us1.xiaohust.dpdns.org`、`us2.xiaohust.dpdns.org`，只填主机名 |

```sh
# 仅模拟检查项目，不读配置，不写文件
deploy/k3s-ops/k3s-ops check-config --init-view --with-ssh --dry-run --json
```

配置就位且允许读取本机生产文件后，可做以下离线自检。它会读取真实配置，无需连接集群。`--init-view` 仅在文件缺失时写入默认视图，随后检查 UID 与 kubeconfig。已有 US2 SSH 配置时会自动校验并运行本地 `ssh -G`，`--with-ssh` 要求该配置必须存在。此自检不检查 US1 SSH 或探针凭据。

```sh
deploy/k3s-ops/k3s-ops check-config --init-view --with-ssh
```

## 3. 一键启停与离线预演

入口为 `deploy/k3s-ops/k3s-ops`。所有子命令均支持 `-h` / `--help` 查看帮助、`--dry-run` 离线预演、`--json` 输出 JSON。后两项可放在子命令前或后。默认输出文本，错误信息写入标准错误。`--json` 单独使用仍会实际执行命令。

| 子命令 | 专用参数 | 默认行为 |
| --- | --- | --- |
| `up` | `--with-monitoring`、`--headless`、`--no-headlamp` | 拉起或复用隧道，核验身份、查询核心 Pod，打开或复用桌面 Headlamp。可同时转发两项监控、使用无窗口模式或跳过 Headlamp。跳过时忽略 `--headless`。 |
| `headlamp` | `--headless` | 同样建立已核验会话，打开或复用 Headlamp，不启动监控转发。 |
| `k9s` | `-A` / `--all-namespaces`、`-c` / `--command` 后接资源名、`--write` | 核验后在前台启动，默认只读、生产命名空间，预演默认资源为 `pods`。 |
| `forward` | `--target` 后接 `all`、`prometheus` 或 `alertmanager`，`--stop` | 核验后启动或复用转发，默认 `all`。停止时关闭整组受管转发，忽略目标选择，不新建隧道。 |
| `status` | `--verify-remote` | 只检查本机状态。加参数后通过已有隧道实时核验集群并查询核心 Pod，不会拉起隧道。 |
| `down` | `--respect-external-tunnel` | 关闭转发、Headlamp 与隧道并审计。共享隧道时先看第 6 节。 |
| `audit` | 无 | 独立检查本机残留，不执行清理。 |
| `check-config` | `--init-view`、`--with-ssh` | 检查本机生产配置，按需初始化视图或强制检查 SSH，详见第 2 节。 |
| `build` | `--tag`、`--allow-dirty` | 从干净工作区自动生成标签，本地构建、校验、归档并记账。 |
| `distribute` | `--tag`、`--release-dir`、`--wg-relay` | 默认分发最新本地构建，依次核对 US2、US1 的 CRI 镜像，不替换 Pod。 |
| `deploy` | `--tag`、`--skip-build`、`--allow-dirty`、`--wg-relay`、`--respect-external-tunnel` | 构建并分发，先替换 US1，门禁通过再替换 US2，保留复用隧道。 |
| `rollback` | `--to-tag`、`--wg-relay`、`--respect-external-tunnel` | 选择上一个已验证版本，按发版顺序执行相同门禁，保留复用隧道。 |
| `releases` | `--verify` | 列出本地账本，可额外复核所有本地构建归档。 |

**预演示例**

```sh
deploy/k3s-ops/k3s-ops --help
deploy/k3s-ops/k3s-ops up --headless --with-monitoring --dry-run
deploy/k3s-ops/k3s-ops up --no-headlamp --dry-run
deploy/k3s-ops/k3s-ops headlamp --headless --dry-run
deploy/k3s-ops/k3s-ops status --verify-remote --dry-run --json

# 阶段 2 只模拟步骤，不启动 Docker、连接生产或读写账本
deploy/k3s-ops/k3s-ops build --tag demo-r2 --allow-dirty --dry-run
deploy/k3s-ops/k3s-ops distribute --tag demo-r2 --wg-relay --dry-run
deploy/k3s-ops/k3s-ops deploy --dry-run --json
deploy/k3s-ops/k3s-ops deploy --skip-build --tag demo-r2 --respect-external-tunnel --dry-run
deploy/k3s-ops/k3s-ops rollback --to-tag demo-r1 --dry-run --json
deploy/k3s-ops/k3s-ops releases --verify --dry-run
```

**阶段 3 授权后的一次独占会话**。下文未带 `--dry-run` 的连接和收尾命令均针对真实会话。

```sh
deploy/k3s-ops/k3s-ops up
deploy/k3s-ops/k3s-ops status
# 完成第 4、5 节的查看后收尾
deploy/k3s-ops/k3s-ops down
deploy/k3s-ops/k3s-ops audit --json
```

需要同时打开监控时，用 `up --with-monitoring` 替换 `up`。只需隧道与身份报告时用 `up --no-headlamp`，稍后可单独运行 `headlamp`。复用已有 Headlamp 不会切换显示模式。

### 启动时的安全检查

1. 先在本地校验配置、UID 和 TLS 材料。只有 API 与 SSH 端口均属于同一个回环 `us2-wireguard` 进程时才复用隧道。
2. 启动客户端或监控转发前，通过回环 HTTPS 直连 Kubernetes API，仅用 GET 和 mTLS 或 Bearer 令牌核验身份。`kube-system` UID 必须与登记值一致。`sub2api-prod` 必须为 `Active`，UID 有效且与可选登记值一致。拒绝生产命名空间或节点上的 `sub2api.io/phase=2a` 标签。
3. 必须找到 `us1` 和 `us2`，各自唯一的 InternalIP 分别为 `10.88.0.1` 和 `10.88.0.2`。已有的 `sub2api.io/site` 标签必须与节点名一致。`identity.verified` 只表示身份通过，仍须人工检查标签是否齐全、节点和 Pod 是否就绪。
4. 身份核验或后续客户端启动抛错时，工具会尝试回滚本次新建的隧道，并按逆序停止本次新启的相关客户端，保留复用的隧道。失败后用 `audit --json` 核对。已启动的 k9s 返回非零状态时，仍需主动收尾。

启动器只通过清洗后的子进程环境设置生产 `KUBECONFIG`。Headlamp 另设 `HEADLAMP_CONFIG_KUBECONFIG`、`SHELL=/bin/sh`，用 `--user-data-dir` 指向独立的 `ops/headlamp/app-data/`。k9s 使用独立的 `K9S_CONFIG_DIR` 和 XDG 目录。启动器传给两者的 `ps` 可见参数中没有 `--kubeconfig`、`--token` 或凭据内容。

## 4. Headlamp 视图核查要点

默认查看独立桌面窗口。需要浏览器时，在未启动 Headlamp 的会话中运行 `deploy/k3s-ops/k3s-ops headlamp --headless`，打开 <http://127.0.0.1:14466>。

1. **上下文**。确认只显示 `sub2api-prod` 集群且当前上下文正确。如混入其他环境，立即停止操作并核查隔离配置。
2. **Nodes**。核对下表中的节点、地址、资源容量与标签。两台均应为 `Ready`，`MemoryPressure`、`DiskPressure`、`PIDPressure` 均应为 `False`。

| 节点 | InternalIP | 容量基线 | 标签 |
| --- | --- | --- | --- |
| `us1` | `10.88.0.1` | 2C / 约 2 GiB | `sub2api.io/site=us1` |
| `us2` | `10.88.0.2` | 4C / 4 GiB | `sub2api.io/site=us2` |

3. **Pods / Workloads**。切到 `sub2api-prod` 命名空间，逐项确认 `Running` 且 `Ready`，逐容器核对镜像版本、重启次数和实时日志（Logs），再看事件（Events）中是否出现调度失败、探针异常或反复重启。

| 工作负载或 Pod | 预期节点 | 核查重点 |
| --- | --- | --- |
| `prod-app-a` | `us1` | 按名称前缀找 Pod，工作负载策略为 `Recreate`，新旧 Pod 禁止并存 |
| `prod-app-b` | `us2` | 按名称前缀找 Pod，核对应用版本与就绪状态 |
| `prod-pg-0` | `us2` | 核对固定 Pod 名，检查数据库重启与存储事件 |
| `prod-redis-0` | `us2` | 核对固定 Pod 名，检查缓存服务重启与就绪事件 |

## 5. 可选快捷查看

### k9s

```sh
deploy/k3s-ops/k3s-ops k9s
deploy/k3s-ops/k3s-ops k9s -A -c nodes
deploy/k3s-ops/k3s-ops k9s --all-namespaces --command events
```

默认向 k9s 传入 `--readonly -n sub2api-prod`。`-A` 跨命名空间查看，`-c` 指定初始资源。只有明确获准写入时才使用 `k9s --write`，查看授权不包含写操作。日志在 `ops/k9s/logs/k9s.log`，截屏在 `ops/k9s/dumps/`，均位于 `0700` 受控目录中。退出 k9s 不会自动关闭隧道。

### Prometheus / Alertmanager 回环转发

```sh
deploy/k3s-ops/k3s-ops forward
deploy/k3s-ops/k3s-ops status
deploy/k3s-ops/k3s-ops status --verify-remote
# 查看完成后仅停止监控转发
deploy/k3s-ops/k3s-ops forward --stop
```

`forward` 默认等同 `forward --target all`。只需一项时可用 `forward --target prometheus` 或 `forward --target alertmanager`。已有转发覆盖所选目标时会复用，若要缩小范围先 `forward --stop` 再启动。SSH ControlMaster 经 `127.0.0.1:22882` 连接 US2，控制套接字为 `ops/runtime/ctl.sock`。

| Mac 浏览器入口 | US2 服务及回环地址 | 人工核对基线 |
| --- | --- | --- |
| <http://127.0.0.1:19090> | `sub2api-prod-prom.service` · `127.0.0.1:19090` | Targets 中 `7/7` 靶点正常，查询 `up` 确认每个靶点均为 `up=1`，Rules 中有 8 条规则 |
| <http://127.0.0.1:19093> | `sub2api-prod-alert.service` · `127.0.0.1:19093` | firing 告警为 0 |

`status` 检查隧道、Headlamp 和本地转发，`last_verified` 表示有历史核验记录。`status --verify-remote` 复核的是集群身份与 Pod 状态，监控指标仍需打开上述页面查看。

## 6. 一键安全收尾清零与独立审计

**先确认隧道归属。** 默认 `down` 会尝试停止所有检测到的 `us2-wireguard` 进程，包括外部启动的同名进程。仅在独占使用时执行以下命令。

```sh
deploy/k3s-ops/k3s-ops down
deploy/k3s-ops/k3s-ops audit --json
```

`down` 依次关闭监控转发与 `ctl.sock`、停止受管 Headlamp、清理 `ops/runtime/` 下的临时 `.pem` 文件和失效套接字、停止隧道，隧道停止成功后删除 `state.json`，最后自动审计。关闭桌面窗口不能代替收尾。持久配置、k9s 日志和截屏不会随之删除。

若与其他会话共用已运行的外部隧道，等分发、发版或回滚结束后，**用下列命令替代默认 `down`**。

```sh
deploy/k3s-ops/k3s-ops down --respect-external-tunnel
```

此模式只停止本会话记录为自有且 PID 匹配的隧道。跳过外部隧道时，检查 `preserved_external_tunnel`。本次内置审计仅豁免保留的隧道进程及能确认属于它们的 API、SSH 和 `18443` 监听，监控转发、Headlamp 端口、SSH 控制套接字、相关 SSH 进程和临时文件仍须清零。

**独立审计没有外部隧道豁免。** 待共享方结束后再用 `audit --json` 确认最终清零。要求 `dry_run` 为 `false`、`clean` 为 `true`，以下各项均为空。

| JSON 字段 | 应为零的项目 |
| --- | --- |
| `wg_pids` | `us2-wireguard` 进程 |
| `listening_ports` | 默认 `16443`、`22882`、`18443`、`14466`、`19090`、`19093` 的监听。按视图及状态记录核查端口，额外固定检查 `18443` |
| `ssh_sockets`、`ssh_pids` | `ops/` 下的套接字、当前用户相关的 SSH 进程 |
| `temp_files` | `ops/runtime/` 下的临时证书、私钥文件（`.pem`）及点开头的临时文件 |

## 7. 离线复验与常见故障排查

```sh
python3 -I -B deploy/k3s-ops/check.py
python3 -I -B deploy/k3s-ops/check.py --json
python3 -I -B -m unittest discover -s deploy/k3s-ops/tests -p "test_*.py" -v
```

`check.py` 扫描源码和文档，核对 `k3s-prod`（19/19）与 `k3s-dual`（27/27）摘要及 `transport.json` 一致性，并对 24 组命令分别检查文本和 JSON 输出（共 48 次预演）。成功返回 0，检查拒绝返回 1。单测使用隔离目录和本机回环测试服务，无需生产凭据。

### k3s-ops 退出码

| 退出码 | 含义 |
| --- | --- |
| `0` | 命令成功。审计通过时为 0，预演成功仅表示模拟通过 |
| `2` | 参数、用户权限、运行平台或配置隔离错误 |
| `3` | 隧道、身份核验、客户端、转发、本地调用、构建、分发或发版与回滚门禁失败，也包括 k9s 返回非零状态 |
| `4` | 收尾或独立审计发现残留，或启动回滚未完成 |

### 按错误码排查

命令加 `--json` 可查看错误的 `error` 与 `message`。独立审计发现残留时直接返回 `clean: false` 和明细，退出码为 4。

| 错误码 | 检查与处置 |
| --- | --- |
| `NO_SUDO` / `MAC_ONLY` | 回到 Mac 普通用户的登录终端，避免 root、sudo 或继承 `SUDO_UID` 的会话。 |
| `CONFIG_ISOLATION` / `PATH_INVALID` | 检查路径是否存在、属主、上级目录写权限、链接和配置引用。仅在确认是独立文件后按下例修复权限。 |
| `WG_MISSING` / `BINARY_INVALID` | 按第 2 节核对安装路径、执行权限和覆盖变量。检查是否误指向符号链接。 |
| `PORT_CONFLICT` / `TUNNEL_DEGRADED` | 查看 `audit --json` 的 PID 与监听端口。确认 API 和 SSH 由同一隧道进程监听，已有进程可能只开了一个端口。先确认归属，再由对应会话关闭后重试。 |
| `CLUSTER_UID_MISMATCH` / `TEST_ENV_DETECTED` / `NODE_TOPOLOGY_MISMATCH` | 立即停止连接，核对可信的生产 UID、隧道目标、测试标签、两节点 InternalIP 和站点标签。不要用本次返回值覆盖登记记录。 |
| `NAMESPACE_INACTIVE` / `NAMESPACE_UID_MISMATCH` | 确认生产命名空间仍为 `Active`，向维护者核实是否重建过命名空间。 |
| `TLS_KEY_LOG` | 在当前终端执行 `unset SSLKEYLOGFILE`，再启动已授权的会话。 |
| `HEADLAMP_PORT_CONFLICT` | 核对 `14466` 的监听者、隔离数据目录及记录的 PID，先由所属会话关闭冲突实例。 |
| `SSH_CONFIG_INVALID` / `SSH_PATH` | 对照 SSH 示例检查主机别名、地址、端口、指纹文件、私钥路径和公钥认证。US2 还可用本地 `check-config --with-ssh` 复核回环配置。 |
| `SOCKET_PATH_TOO_LONG` | `ops/runtime/` 下的 `ctl.sock`、`ops-us1.sock`、`ops-us2.sock` 完整路径均须短于 100 字节。先收尾，再用 `SUB2API_OPS_ROOT` 选择更短的独立受控目录，同步更新 SSH 文件引用。 |
| `FORWARD_PORT_CONFLICT` | 检查监控端口归属，必要时先用 `forward --stop` 关闭当前受管转发，再选择目标。 |
| `RESIDUE_DETECTED` / `ROLLBACK_FAILED` | 用 `audit --json` 逐项定位残留，按第 6 节选择收尾方式并复查。不要盲杀进程或手工删除仍在使用的套接字、状态文件。 |

### 阶段 2 构建与分发

| 错误码 | 检查与处置 |
| --- | --- |
| `DOCKER_MISSING` / `DOCKER_CONTEXT` | 检查第 2 节的客户端路径、执行权限和 `desktop-linux` 的本地套接字，拒绝远端上下文。 |
| `GIT_INVALID` / `DIRTY_WORKTREE` | 核对 HEAD 和 `git status --short`，包括未跟踪文件。优先提交，确认改动范围后才可用 `--allow-dirty`。 |
| `TAG_INVALID` / `IMAGE_EXISTS` | 按第 8 节选新标签，检查账本、归档目录及 Docker 本地同名镜像，不覆盖旧版本。 |
| `SOURCE_INVALID` / `SOURCE_CHANGED` | 检查源码越界、文件类型和准备期间 HEAD 变化，固定提交后重试。 |
| `PIN_INVALID` / `BUILD_INVALID` | 核对版本文件、Dockerfile、锁定摘要、pnpm 版本和导出目录，发现交付包异常先停止。 |
| `BUILD_COMMAND_FAILED` | 检查 Git、Docker Desktop、Buildx 平台支持、构建依赖及超时。 |
| `VERSION_MISMATCH` / `IMAGE_ID_MISMATCH` | 核对二进制版本、独立提交号与导出前后的镜像 ID，隔离异常构建。 |
| `ARCHIVE_INVALID` / `RELEASE_DRIFT` | 对照归档、摘要文件、清单及账本，用 `releases --verify` 复核。拒绝手工改写摘要放行。 |
| `LEDGER_INVALID` | 核查账本格式、标签唯一性与不可变构建字段，保留原件并核对可信备份。 |
| `RELEASE_INVALID` / `RELEASE_MISSING` | 确认受控目录名与标签一致，且账本有对应的 `built` 记录。 |
| `IDENTITY_INVALID` / `IMAGE_INVALID` | 停止传输，重查生产身份、节点、镜像引用与配置 ID。 |
| `SOCKET_BUSY` / `SSH_SOCKET_INVALID` / `SSH_STOP` | 先核对并行会话、套接字类型和属主，等待所属会话收尾并审计。 |
| `SSH_START` / `SSH_STOPPED` / `SSH_REMOTE_FAILED` | 分别检查双端 SSH 别名、密钥、指纹、隧道、远端非交互权限和超时。 |
| `STAGING_INVALID` / `TRANSFER_MISMATCH` | 检查远端临时目录、可用空间与传输 SHA-256，禁止导入不一致的归档。 |
| `RELAY_FAILED` | 核查两端 `wg0`、US2 临时监听和 nft 规则清理结果，不向公网开放端口。 |
| `CRI_IMAGE_DRIFT` | 对比两端 `repoTags` 和 `status.id` 与本地引用和 `app.id`，同名异物立即停止，禁止强制覆盖。 |

### 阶段 2 发版与回滚门禁

| 错误码 | 检查与处置 |
| --- | --- |
| `PROBE_TOKEN_INVALID` / `PROBE_FAILED` | 前者检查令牌路径、权限、字符与长度。后者核对探针域名解析、TLS、认证及 HTTPS 200，切勿打印令牌。 |
| `UNSAFE_ENDPOINT` / `FORBIDDEN_KUBE_MUTATION` | 核实回环 API 端口和允许的资源、方法。停止越界请求，不扩大权限。 |
| `KUBE_STATUS` / `KUBE_FAILURE` / `RELEASE_FORMAT` | 检查 API 状态、连接与响应字段，先确认变更是否已生效，再决定止损步骤。 |
| `DEPLOYMENT_INVALID` / `REVISION_INVALID` / `REVISION_DRIFT` | 核对部署身份、暂停或删除状态、修订号和并发变更。 |
| `STRATEGY_NOT_RECREATE` / `UNEXPECTED_REPLICAS` / `UNSAFE_CONTAINER` | 两端均须为单副本 `Recreate`、单个同名应用容器、本地生产镜像且 `imagePullPolicy: Never`。 |
| `NODE_SELECTOR_MISMATCH` / `POD_NODE_MISMATCH` | 核对 `sub2api.io/site`、节点选择器及实际调度节点。 |
| `BASELINE_SPLIT` / `BASELINE_IMAGE_DRIFT` | 两端版本分裂时停止发版，按第 9 节核对回滚目标。同标签 ID 不一致时先查清来源，禁止篡改账本。 |
| `COEXISTENCE_VIOLATION` | 同一应用有多个 Pod 计入并存检查，含 `Pending` 和尚未确认停止的旧 Pod。仅排除已标记删除且确认停止的 Pod（判定见第 8 节）。立即停止，查 ReplicaSet 与事件，禁止扩容或并行替换。 |
| `APP_NOT_READY` / `APP_CHANGED` / `PEER_CHANGED` | 查看两端就绪状态、UID 和 Pod IP，确认接管端稳定，暂停其他变更。 |
| `POD_INVALID` / `POD_IMAGE_DRIFT` | 检查 Pod UID、镜像引用及运行时配置 ID，与目标及 CRI 对照。 |
| `POD_FAILED` / `POD_TIMEOUT` / `POD_RESTART_EXCEEDED` | 查 Events、容器日志、镜像与探针。新 Pod 等待窗口为 120 秒，应用最多重启 1 次。重启后再次退出即拦截，无需等到第 2 次重启。 |
| `US1_MEMORY_LOW` | 核对 US1 可用内存采样和余量，缺样同样拦截，禁止调低阈值绕过。 |
| `US2_ACL_REFRESH_FAILED` | 核对宿主机刷新结果、`localout` 的 `policy accept` 和新 Pod 两个端口的 UID 例外，排查额外的 `drop` 或 `reject` 规则。不要清空防火墙或放宽网段。 |
| `DATA_POD_MISSING` / `DATA_POD_UNHEALTHY` / `DATA_POD_CHANGED` | 只读检查 PG、Redis 的唯一性、Ready、UID 和重启增量，出现变化立即止损。 |
| `PG_QUERY_FAILED` / `PG_BILLING_DELTA` / `PG_CONNECTIONS` | 核对只读查询、两表行数及客户端连接数，账差非零或连接数达到 55 即停，禁止改库平账。 |
| `PROM_QUERY_FAILED` / `PROM_TARGETS_DOWN` | 在 US2 检查监控查询与 Targets。基线必须立即满足 7/7，替换后允许最多 45 秒等待靶点恢复。 |
| `FIRING_ALERTS` / `NOTIFICATION_FAILURES` | 查 firing 告警和最近 5 分钟通知失败增量，处理原因后重新核验。 |
| `ROLLBACK_TARGET_UNAVAILABLE` | 核对目标是否为其他已验证版本，以及两端缓存或匹配的本地归档是否可用。缺少可信镜像则停止。 |

**权限修复示例**。仅在默认目录、当前用户拥有路径、各级无符号链接且文件为单链接普通文件时使用。发现链接应先核实来源，在受控目录重新准备独立文件，避免对链接目标直接改权。

```sh
chmod 700 "$HOME/.local/share/sub2api-prod/ops"
chmod 600 "$HOME/.local/share/sub2api-prod/ops/kubeconfig"
```

## 8. 一键构建、双端分发与零中断串行发版

**阶段 4 授权前只运行第 3 节的预演。** 授权后若要实时观察，先按第 9 节打开 Headlamp。常规发版只需以下一条命令，无需先单独执行构建或分发。

```sh
deploy/k3s-ops/k3s-ops deploy
```

默认以文本向标准错误输出阶段进度，成功后输出验收摘要。需要机器读取时用 `deploy --json`，此时不打印进度。**镜像分发先 US2 后 US1，应用替换先 US1 后 US2。** 分发成功只表示两端已有目标镜像。

### 构建、标签与离线完整性校验

1. 检查 Git HEAD 和 `git status --porcelain`。全仓有未提交改动或未跟踪文件都会阻断。优先提交，确需带改动构建时，先核对范围，再对 `build` 或执行构建的 `deploy` 显式传入 `--allow-dirty`。构建输入干净时取 HEAD 快照，输入有改动时取限定源码范围的工作树文件，排除被忽略的未跟踪文件。
2. 自动标签为提交号前 12 位加 `-r1` 起的可用序号，工作区有改动时追加 `-dirty`。也可用 `--tag <TAG>` 指定新标签，只填标签部分。长度 2–64，首位为小写字母或数字，其余可含小写字母、数字、点、下划线和短横线，禁止 `..` 和环境标记 `2a`。不要复用旧标签。自定义标签也会在账本记录 `dirty` 状态。
3. 只读使用 `deploy/k3s-prod/chart/release.json` 锁定的 Node.js、Go、Alpine、PostgreSQL 基础镜像摘要和 pnpm 版本。用 Docker Desktop 的 `desktop-linux` 构建器执行 `docker buildx build --platform linux/amd64 --load`。应用镜像只命名为 `local.invalid/sub2api-prod:<tag>`，不向公网仓库推送，也不从公网仓库拉取应用镜像。构建前应备齐锁定的基础镜像与依赖，构建步骤本身可能需要网络。
4. 本地以 `--network=none --pull=never` 运行镜像内二进制的 `--version`，分别核对 `<VERSION>-prod.<tag>` 和独立的完整或前 12 位提交号。再用 `docker save` 导出 `app.tar`，检查单一引用、OCI 索引、平台、清单、配置和各层摘要。Docker 镜像 ID 须与清单或配置摘要一致。
5. `app.sha256` 对应整个归档的 SHA-256，`app.manifest` 对应 OCI 清单摘要，`app.id` 对应 **CRI 配置 ID**。分发前从归档重新计算并核对这三个文件、目录内的 `manifest.json` 和账本。任何不一致都停止。

### 可选的分步交付

若要把构建或导入提前完成，可按下例分步操作。将示例标签替换为本次选定的新标签，每一步成功后再继续。

```sh
deploy/k3s-ops/k3s-ops build --tag demo-r2
deploy/k3s-ops/k3s-ops distribute --tag demo-r2 --wg-relay
deploy/k3s-ops/k3s-ops deploy --skip-build --tag demo-r2 --wg-relay
```

`distribute` 和 `deploy --skip-build` 省略标签时选择最新的本地构建。建议显式指定同一标签。`--skip-build` 仅跳过构建，仍会复验归档、分发并检查两端。`distribute` 也可用 `--release-dir "$HOME/.local/share/sub2api-prod/ops/releases/demo-r2"` 指定受控目录，必须是当前生产根下 `ops/releases/` 的直接子目录，与同时提供的标签一致。

- **US2** 通过 `us2-wireguard` 的 `127.0.0.1:22882` 使用 SSH。**US1** 默认通过 `ops/ssh_us1_config` 对应的 SSH 连接传输。工具先核验集群身份并建立双端独立的 SSH 主连接。
- **可选中继**。传入 `--wg-relay` 时，US1 缺镜像才从 US2 拉取归档，数据流为 `10.88.0.2 -> 10.88.0.1`。临时 HTTP 服务绑定 `wg0`，只接受指定对端和临时凭据。工具自动停止中继、清理临时 nft 放行规则和暂存目录。US1 的导入与检查仍走 SSH。
- **逐端核验**。先查 containerd，同名镜像匹配则复用，漂移即停。缺失时传输，远端 SHA-256 一致后才执行 `k3s ctr images import --platform linux/amd64`。每端通过 `k3s crictl inspecti` 检查 `repoTags` 包含目标引用且 `status.id` 等于本地 `app.id`。两端必须一致。

### 串行顺序与验收门禁

**变更前**核对探针凭据、集群身份、双端 SSH 和目标 CRI 镜像。两份 Deployment 必须为单副本 `Recreate`、站点选择器正确、单容器且禁止拉取。确认两端应用已 Ready，发版要求当前引用和配置 ID 一致。记录 PG、Redis 的 UID 与各容器重启计数，执行下表的只读计费和监控检查。通过后登记一致的线上基线，首次发现的版本记为 `observed_baseline`。

**每次替换**只 PATCH 对应应用的 Pod 模板镜像和发布注解。等待旧 Pod 停止、新 UID 的 Pod 在指定节点 Running 且 Ready。核对镜像引用、配置 ID 与目标一致，Deployment 修订号恰好加一。应用容器须满足 `restartCount <= 1`。期间持续复核接管端的 UID、镜像和就绪状态，以及 PG、Redis 的 UID 不变、零新增重启。

**首次重启**期间，若新 Pod 未标记删除、未进入 `Failed` 或 `Succeeded` 阶段且重启策略为 `Always`（默认），应用容器首次退出（`terminated` 且 `restartCount == 0`）时会继续等待 kubelet 重启。此时 Pod 仍未就绪，不能接管流量。

**并存检查**每次采样每个应用最多计入一个 Pod。旧 Pod 对象可能在容器停止后短暂保留。仅当它有 `deletionTimestamp`、Pod 未就绪，且没有容器报告就绪或运行中时，才按以下任一条件确认停止并从计数中排除：Pod 阶段为 `Succeeded` 或 `Failed`，或 `containerStatuses` 非空且所有容器的当前状态均为 `terminated`。

| 顺序 | 接管与操作 | 通过条件 |
| --- | --- | --- |
| Stage 1 · US1 | US2 接管，先替换 `prod-app-a` | `us1.xiaohust.dpdns.org/readyz` 返回 HTTPS 200，US1 可用内存达到配置阈值（默认 ≥ 384 MiB），Prometheus `7/7 up=1`，告警及通知检查通过，PG/Redis 保持基线。全部通过才可进入 Stage 2 |
| Stage 2 · US2 | US1 跨 WG 接管，再替换 `prod-app-b` | 新 Pod Ready 后在 US2 执行 `host_runtime.py ready prom`，用 `nft` 核验 `localout` 的默认策略和新 Pod 的端口规则。随后要求 `us2.xiaohust.dpdns.org/readyz` 返回 HTTPS 200，再查 US1 同样为 200，复核 PG/Redis、计费、连接数、内存和全部监控指标 |

**US2 ACL** 要求 `localout` 声明 `policy accept`。TCP 8080 和 9091 各需一条直接匹配新 Pod IP 的 `meta skuid != { 0, <服务 UID> } reject` 规则，保留 root 和各自服务的访问权限。Pod IP 可单独出现，也可作为内联集合的精确成员。`ct original ip daddr` 匹配的服务地址不能替代 Pod 规则。

| 检查时点 | 判定标准 |
| --- | --- |
| 基线、Stage 1、Stage 2 | US1 有可用内存采样且达标。Prometheus 恰有 7 个活跃靶点且全部 up，0 条 firing 告警，最近 5 分钟通知失败增量为 0 |
| 基线与 Stage 2 | PG 只读事务检查行数 `usage_logs == usage_billing_dedup`，客户端 `connections < 55` |

两阶段通过后更新 `ledger.json` 中的 `deployed_verified`、`verified_at` 和 `previous_verified_ref`，再关闭双端 SSH、停止本次自建隧道并审计。核对摘要的 `target`、`config_id`、`distributed_nodes`、`baseline`、`stage1_us1`、`stage2_us2` 和 `audit.clean`。若仅退出审计失败，版本可能已写入账本，先查现场，避免重复发版。

## 9. 失败止损、一键回滚与 Headlamp 联动 SOP

### 在 Headlamp 实时观察发版或回滚

1. 获得相应授权后先运行 `deploy/k3s-ops/k3s-ops up --with-monitoring`。按第 4 节检查生产身份与两端就绪状态。打开 Headlamp 的 Workloads、Pods 和 Events，同时查看 Prometheus（`127.0.0.1:19090`）和 Alertmanager（`127.0.0.1:19093`）。
2. 在另一终端按本次操作选择 `deploy/k3s-ops/k3s-ops deploy` 或下方的回滚命令。观察 US1 的 `prod-app-a` 先按 `Recreate` 替换并恢复，确认门禁通过后 US2 的 `prod-app-b` 才开始替换。对照 Pod UID、镜像、Ready、重启数与日志，核对 US2 新 Pod IP 对应的 ACL 刷新结果。
3. `deploy` 和 `rollback` 默认保留复用的 Headlamp `us2-wireguard` 隧道，显式传入 `--respect-external-tunnel` 也保持此行为。实际复用时成功摘要显示 `tunnel_preserved: true`。退出审计允许该隧道及经核实未变化的查看会话资源继续存在，发版专用 SSH 进程和套接字仍须清零。
4. 操作结束或止损完成后，确认独占再运行 `deploy/k3s-ops/k3s-ops down`，随后运行 `deploy/k3s-ops/k3s-ops audit --json`。若外部隧道仍有其他使用者，按第 6 节用 `down --respect-external-tunnel`，待所属会话退出后再独立审计。最终须为 `dry_run: false`、`clean: true` 且所有残留项为空。

### 失败即停，按已验证版本回滚

**任一门禁失败立即停止后续变更，不自动回滚。** Stage 1 失败不动 US2 应用。Stage 2 失败时 US1 已更新，US2 也可能已经替换。保留错误码，核对两端实际镜像、UID、Ready 和接管状态，按第 7 节排查。若接管端不健康或基线检查不通过，停止写操作，交由值守人员处理。

**安全红线**。发版与回滚仅切换应用版本。禁止修改 PG/Redis 数据、数据库 schema 或 DNS，禁止修改或删除卷、PV/PVC，禁止修改 `deploy/k3s-prod/` 和 `deploy/k3s-dual/`。不得通过并行替换、跳过门禁或手改账本止损。

1. 运行 `deploy/k3s-ops/k3s-ops releases --verify`，查看本地历史。该命令复核每条 `built` 归档并在输出中标记 `archive_verified`。选择回滚目标还须确认 `deployed_verified` 为真。仅构建或分发成功不足以作为回滚依据。
2. 在阶段 4 授权范围内运行以下命令。默认排除两端当前一致的版本，选择其余版本中最近验证的一个。若两端已分裂，先核对历史，再用 `rollback --to-tag <TAG>` 明确指定故障前的已验证版本。

   ```sh
   deploy/k3s-ops/k3s-ops rollback
   ```

3. 工具先核验并复用两端 containerd 缓存，缺失时从匹配的已验证本地归档重新导入，可加 `--wg-relay`。仅有 `observed_baseline` 记录的版本没有本地归档，必须两端缓存均可用。目标不可用时立即停止。
4. 回滚仍须两端应用就绪，完整执行第 8 节的基线、US1 → US2 串行 `Recreate`、US2 ACL 刷新、全部门禁、记账与退出审计。确认两端恢复到目标版本，按上方流程关闭查看会话并独立审计。
