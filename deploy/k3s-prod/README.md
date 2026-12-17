# Sub2API · US2 生产空库部署包

**Gmail 候选版 0.1.1，仅供离线复验。** 原 0.1.0 归档保留。 此版仅供后续空库隔离验证。US1 继续单独服务。生产应用 B 固定为零副本，无入口、定时任务、业务写入或公网出站。即使具备镜像和清单，也须先完成 1.5 人工授权，另行执行 1.6。

## 复核本次交付

源码在 `deploy/k3s-prod`。本机已准备独立 Python 3.12 环境，依赖为 Helm 4.3、PyYAML 6.0.4。下列命令在本目录离线执行，不需要集群。其他机器须事先按 `requirements.txt` 准备环境。解压交付包后，镜像目录可直接用 `.`。

```bash
set -eu
P="$HOME/.local/share/sub2api-prod/venv/bin/python"
B="$HOME/.local/share/sub2api-prod/175d491b92ea-r1"
"$P" -B check.py
"$P" -B -m unittest -v test_release
"$P" -B images.py verify "$B"
"$P" -B smoke.py
"$P" -B check.py --emit
```

- `check.py` 先核对 `SHA256SUMS`，再合并基础资源和 Helm 的本地渲染结果，核对资源关系、全部字段摘要及告警路由。只有验证通过才输出 YAML。可用 `check.py --validate rendered.yaml` 检查落盘文件。校验失败应重新审查变更，禁止直接刷新摘要放行。
- `smoke.py` 使用本机 Docker Desktop 的 `desktop-linux`、缓存的 AMD64 镜像、临时内存盘及断网容器，检查 PG 初始化、角色、空库归档和 Redis 就绪、AOF、内存策略。它只使用容器内一次性随机输入。另用锁定的 Alertmanager v0.28.1 在断网容器中通过标准输入检查合成的邮件配置。三种镜像须事先缓存。复验只使用合成输入，不读取本机私密目录、不发信。
- `package.py TRANSPORT_DIR NEW_TAR_GZ` 只收录已列明的文件、应用镜像和校验结果。接收方先对照单独交付的整包 SHA-256，再解压并重复上述检查。包内 `rendered.yaml` 仅供复核，不能与 Helm 重复安装。

## 独立发布清单

| 范围 | 拟变更与边界 |
|---|---|
| US2 宿主机 | 新建 `/srv/sub2api-prod/{pg,redis,app,backups}`，依次归属 70:70、999:1000、1000:1000、0:0，均 0700。父目录由 root 管理并允许遍历。首次必须为空、真实独立，核对真实路径、挂载源和设备与 inode，拒绝符号链接、绑定别名及既有数据。不得修改测试目录权限 |
| 基础对象 8 个 | `foundation.yaml` 单独管理命名空间 `sub2api-prod`、拒绝所有 Pod 进出站的策略及 3 对静态 PV/PVC。PV 为 `prod-us2-{pg,redis,app}`，PVC 为 `prod-{pg,redis,app}`，分别声明 12、2、2 Gi。固定 US2，Retain，不随 Helm 回退 |
| Helm 对象 6 个 | release 与命名空间均为 `sub2api-prod`。PG 初始化 ConfigMap、两套 StatefulSet 与两个无头内部 Service、零副本应用 Deployment。无额外 values，无应用 Service、Caddy、Ingress、hostPort、模拟上游或初始化管理员 |
| 数据与出站 | PG 18 使用 `sub2api_prod` 空库及 `sub2api_app` 非超级用户。Redis 8 使用新实例 DB 0、AOF、noeviction。应用禁用自动初始化、私网和明文 HTTP 例外。空库期网络全拒绝，后续须另审内部依赖、价格源与业务出站，不能直接扩容应用 |
| 告警 | `prod-oncall` 使用 Gmail SMTP，要求 STARTTLS、证书校验与恢复通知。空库期仅核验配置，不安装或启动通知服务，不放开网络。实际送达须另行核准 |
| 备份 | `host.py backup` 仅供 1.6 获准后单次导出空库。检查应用停用、PG 所用 PVC 与用户表数，按固定库名执行 pg_dump -Fc，直接通过 age 加密至生产 backups 目录，成功才生成摘要。不归档测试数据或 Secret，不安装定时器。正式生产备份、配置恢复与异机调度须另行验证 |

## 资源预算

| 组件 | CPU 请求 | 内存请求 | 内存上限 | 限制 |
|---|---:|---:|---:|---|
| PG | 50m | 256 MiB | 640 MiB | 100 连接，shared_buffers 128 MiB，work_mem 2 MiB |
| Redis | 50m | 96 MiB | 320 MiB | maxmemory 256 MiB |
| 应用 B（停用） | 100m | 384 MiB | 850 MiB | Go 650 MiB，请求体预算 256 MiB，连接池 30/8 |

1.3 基线中 US2 可用内存 2,526.73 MiB，根盘可用 39.58 GiB。空库期两库合计请求 100m / 352 MiB，上限 960 MiB。按两库均到上限粗算，剩余约 1,567 MiB，未扣除波动、备份或系统额外开销。三卷共声明 16 GiB，与其他目录共用根盘，声明量不保证配额。实施前重查内存、磁盘、卷与镜像缓存。资源不足或出现压力则停止。此预算不证明生产容量。

## 构建、传输与导入

1. 本次应用源码固定在 `175d491b92ea629406038f8db7532ab9328b0e44`。从仓库内用 `images.py build 新目录` 运行受控 Git 归档和本地 buildx，仅构建 linux/amd64，不推送。基础镜像与 pnpm 固定在 `chart/release.json`。构建依赖可使用网络，离线验收无需联网。已有同名镜像时拒绝覆盖，使用 `pack` 导出。重建可能改变时间戳和摘要，须独立升版复核，未经审核的新镜像无法通过本版 `transport.json`。
2. 本次 `local.invalid/sub2api-prod:175d491b92ea-r1` 已本地构建并执行断网版本核对。交付 `app.tar` 及摘要，分别校验 Docker 清单、配置和各层。PG 与 Redis 使用独立清单锁定的官方摘要，两个基础镜像不包含在传输包中。US2 须预先具备相同 linux/amd64 内容，缺失则停，禁止运行时拉取或替换标签。
3. 仅在 1.6 获准后，复核登记的 SSH 与集群身份，经既有管理通道用受控 SCP 将核准包传至 US2 私有暂存目录。核对整包摘要和文件清单后，使用固定的 K3s 工具路径。先核实基础资源绑定，再由 `host.py import APP_TAR` 对照 `transport.json` 校验传输摘要，在目标引用不存在时导入 containerd，并用 CRI 比对配置 ID。已存在且 ID 不符则停止。1.4 只在本地模拟该导入分支。

## 1.5 人工核准时的录入约定

本步骤不收集敏感值。核准人确认上述对象、资源预算、回退边界、生产接收人和备份公钥保管方式。后续在本机独立私密目录或密码管理器内以无回显方式录入。目录 0700、文件 0600，不放 Git、聊天、命令参数、Helm values 或日志。

| 私密对象 | 字段与用途 |
|---|---|
| `prod-pg`、`prod-db-client`、`prod-redis` | 分别使用 `POSTGRES_PASSWORD`、`DATABASE_PASSWORD`、`REDIS_PASSWORD`。每项独立随机，建议均为 64 位小写十六进制，Redis 强制此格式。前两项分别供 PG 管理员和应用角色使用 |
| `prod-identity` | `JWT_SECRET` 与 `TOTP_ENCRYPTION_KEY` 仅引用。空库期不需提取源站凭据，应用保持停用。另获授权核准真实身份配置后再注入，禁止拿测试值或临时生成的值替代 |
| 宿主机私密输入 | `/etc/sub2api-prod` 由 root 管理，0700，文件 0600。`cluster.uid` 来自核准的 kube-system UID，`namespace.uid` 于新建后独立核对并登记。`recipient` 为独立生产 age 公钥，恢复私钥留在 Mac 并另行离线保管 |

### Gmail 本机准备与后续交接

本版沿用 Mac 先前生成的 Gmail 文件格式。发件人为个人 Gmail 主地址，收件人为一个经核准的邮箱，允许自发自收。在源码仓库根目录执行 `python3 -I -B deploy/prepare-us2-mac.py --gmail --check` 可由本人只读复核已有文件。仅在首次准备时省略 `--check`。旧 Webhook 参数已停用，无需生成 URL 或重新录入已通过的 Gmail 配置。

- 私密目录为 `~/.local/share/sub2api-prod/private/gmail/`。其中 `smtp.from` 是发件地址兼认证用户名，`smtp.to` 是收件地址，`smtp.auth` 仅存应用专用密码，`alertmanager.yml` 是含邮箱地址的私密配置。四个文件都不进入交付包。包内 `alertmanager.yml.tmpl` 含未替换的地址变量，不得直接加载。
- 后续仅在 1.6 获准后，通过已核验的私密管理通道将上述四个文件按原名放入 US2 的 `/etc/sub2api-prod/`。目录由 root 持有、权限 0700，文件由 root 持有、权限 0600，拒绝链接和覆盖。不要复制整个 Mac 私密目录，尤其不得上传 age 恢复私钥。
- `host.py check` 对照模板与私密发收件地址逐字节复核配置，校验授权文件格式，发现旧 Webhook 文件、测试收件人或配置不一致即停。邮件配置只引用 `/etc/sub2api-prod/smtp.auth`，不含密码。禁止把私密配置传给 `check.py --validate` 或当作 Helm 参数。
- 邮件目标固定为 `smtp.gmail.com:587`。本包不连接该目标。将来启用告警前，须另行核准服务运行方式、只读挂载、网络出口、收件人及触发与恢复通知的送达测试。仅通过本地检查不能证明账号可登录或邮件可送达。

## 后续实施顺序与回退

以下为 **1.6 获准后的操作边界**。本包没有自动远程发布入口。

1. 核实唯一目标、当前资源及目录。检查无同名命名空间、PV、Helm release 或其他占用。先核对包摘要、运行离线校验和目标服务端干跑。命名空间不存在时须先单独建好再对命名空间内对象干跑。只对新对象使用创建语义，部署 `foundation.yaml`，确认拒绝策略生效和三卷绑定。任何已存在对象须先核验归属，不接管。
2. 在私密管理通道中将三项数据 Secret 通过标准输入分别创建为不可变对象，限定生产命名空间，已存在则停，不覆盖。核准后将宿主机私密输入单独安全录入。安装独立的 Linux amd64 age 1.4.0 到 `/usr/local/lib/sub2api-prod/age`，复核二进制 SHA-256 为 `6626cb0c408c915ed7a0142e07a372407b7026acc851ae9850bdfed17f5707af`。运行宿主机 `host.py check`，再执行获准的镜像导入。
3. 只安装核准的 `chart/`，不附加修改参数。先做目标端校验，核实 PG 与 Redis 就绪、配置和实际目录正确、业务表数和 Redis 键数为零。复核应用仍为零、未开放入口、无外部任务、US1 保持服务。不得使用旧测试命令或连接生产上游。
4. 单次空库导出后，在核准的 Mac 私密目录校验密文摘要，经管道解密给锁定 PG18 的 `pg_restore`，分次核对 TOC 中的库名和完整数据流可读性，启用管道失败传播。无成功摘要、归档不可读或发现测试引用时均停止。勿把本次空库核验当作真实数据恢复演练。
5. 失败时保持零入口、零应用副本，停止后续动作。仅在核准范围内回退本次新增的无状态工作负载和服务，首次安装没有旧版本可回滚。保留数据库、全部卷、目录、Secret、备份及证据，禁止自动卸载命名空间、清空或回滚数据。不得操作原测试资源、US1 或 DNS。出现新业务写入立即停止并另行核准对账方案。
