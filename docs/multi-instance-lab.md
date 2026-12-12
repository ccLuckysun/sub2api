# Sub2API 本地双实例实验手册

配置与容量见[配置对照和状态盘点](multi-instance-config.md)，周期任务见[后台任务审计](multi-instance-jobs.md)。

本实验在 Mac 上验证两份相同后端能否安全共享 PostgreSQL 和 Redis。全量验收和独立复验都通过后，才可以考虑进入隔离双机测试。这里不涉及线上切流、Cloudflare、WireGuard、K3s、真实上游、支付或邮件服务。本文是操作手册，验收结果以各轮实际证据为准。

## 1. 运行前检查

所有命令从仓库根目录执行。以下示例使用同一个 Bash 或 Zsh 会话，按小节分步运行。每步都要检查退出码。失败时先保存现场，执行第 6 节的停止与检查流程，不要继续下一阶段。

```sh
cd /Users/cc/Desktop/sub2api
lab=./deploy/multi-instance/lab.sh
umask 077
git rev-parse --show-toplevel
git status --short --branch
git rev-parse HEAD
python3 --version
(cd backend && GOENV=off GOWORK=off GOPROXY=off go version)
env -i PATH="$PATH" HOME="$HOME" COMPOSE_DISABLE_ENV_FILE=1 docker compose version
env -i PATH="$PATH" HOME="$HOME" docker context show
env -i PATH="$PATH" HOME="$HOME" docker context inspect --format '{{.Endpoints.docker.Host}}' desktop-linux
```

- 使用本机 Docker Desktop、支持 Compose V2 接口的 CLI、Git、Python 3.12 或更高版本和满足 `backend/go.mod` 的 Go 工具链。macOS 的 `TMPDIR` 必须已设置，且各步保持一致。使用可信的本机终端，不加载业务环境脚本。
- 核实当前 Docker 上下文为 `desktop-linux`，端点为 `unix://$HOME/.docker/run/docker.sock`，套接字属于当前用户。若指向远程、资源归属不明、存在未确认的重叠代码改动或生产环境变量可能被载入，立即停止。
- 检查 `127.0.0.1` 的 18080、18081 和 18082 端口是否空闲。只允许一个实验运行。冲突时查明占用者，不终止无关服务。
- 实验从空业务数据库开始，但需要本机已有 Go 模块、匹配的工具链和固定摘要的基础镜像。初次使用时先在独立的构建准备阶段备齐这些依赖。下列命令只用于已核实为本地 Docker 且允许获取构建依赖的环境。有离线镜像和模块缓存时可跳过。禁止在运行中的实验网络开放外联。

```sh
(
  set -eu
  cd backend
  env -i PATH="$PATH" HOME="$HOME" TMPDIR="$TMPDIR" GOENV=off GOWORK=off go mod download
  cd ../deploy/multi-instance
  for ref in $(grep -Eh -o '[a-z]+@sha256:[a-f0-9]{64}' Dockerfile.lab compose.yaml | sort -u)
  do
    env -i PATH="$PATH" HOME="$HOME" TMPDIR="$TMPDIR" docker --context desktop-linux pull "$ref"
  done
)
```

不要运行生产 Compose 或发布脚本。不要导入备份、真实用户、API Key、连接串或仓库的 `.env`。禁止修改宿主机防火墙、使用 host 网络、向容器挂载 Docker socket、执行全局清理或推送镜像。

## 2. 每轮如何隔离

```sh
new_lab_run() {
  RUN_ID=$("$lab" new) || return 1
  export RUN_ID
  run_dir="${TMPDIR%/}/sub2api-lab/$RUN_ID"
  printf 'RUN_ID=%s\nrun_dir=%s\n' "$RUN_ID" "$run_dir"
}
```

每次调用 `new_lab_run` 都会生成一个新标识。记下标识和目录。预检会创建私有目录及 `lab.env`，在本地交叉编译 Linux 后端，把二进制、定价文件和 `Dockerfile.lab` 放进独立构建目录，构建单个应用镜像。实验脚本使用离线 Go 构建，Docker 构建禁用构建步骤联网。A、B 使用同一镜像，单独挂载各自的 `/app/data`。

预检会校验 Compose 文件摘要、渲染配置、镜像身份、资源归属及端口。在 `g0.json` 中复核 Git 版本与改动、工具版本、Docker 端点、探针、镜像、挂载、网络和预期依赖。若预检失败或任何隔离项存疑，按 `BLOCKED` 处理，不启动服务。不要篡改校验值绕过保护。

| 入口 | 目的地 |
| --- | --- |
| `127.0.0.1:18080` | Caddy 轮询转发，响应头 `X-Lab-Instance` 标识命中实例 |
| `127.0.0.1:18081` | 直连 A，负责首次建库初始化，访问 PG、Redis 时经过故障代理 |
| `127.0.0.1:18082` | 直连 B，跳过首次初始化，直接访问共享 PG、Redis |

Compose 项目名为 `sub2lab-$RUN_ID`。所有容器只加入本轮内部网络，Compose 不发布任何端口。宿主机上的 `relay.py` 仅绑定上述三个回环地址，通过本轮 mock 容器的 Docker exec 通道将字节流转到三个固定目的地。内部网络中的服务可互访，没有逐服务防火墙。数据库、缓存、模拟上游与故障控制接口都不提供宿主机监听端口。

`fixtures.py` 每次创建独立的虚构用户、分组、密钥和一个固定上游账号。请求只发往本地模拟上游。模拟上游独立记录请求进入、结束、取消和并发峰值。故障测试只切断 A 的指定依赖通路，B 继续直连共享服务。

## 3. 旧版双实例冒烟与缺陷复现

**必须在修改业务代码之前执行。** `--legacy` 只指定旧版可用的 `/health` 探针，不会切换代码或检出历史版本。预检构建的是当前工作区。复跑旧版时，必须事先确认后端是已冻结的原始版本，并核对 Git 提交、差异和镜像摘要。不要在有未保存改动的工作区强制还原代码。

先验证实验环境。以下命令会直连 A、B，并经 Caddy 发送业务请求，核实双端命中和模拟上游事件。

```sh
new_lab_run
"$lab" preflight --legacy
"$lab" up
"$lab" status
cat "$run_dir/smoke.json"
"$lab" down
"$lab" status
```

另起全新一轮复现。此轮由 `baseline` 负责启动，不要提前执行 `up`，因为 B 必须在 A 的请求和等待者都已就位后首次启动。

```sh
new_lab_run
"$lab" preflight --legacy
"$lab" baseline
"$lab" status
cat "$run_dir/baseline-result.json"
"$lab" down
"$lab" status
```

核对 `baseline-*.jsonl` 的时间线。用户并发上限为 1，模拟上游阻塞 R1，Redis 槽位和索引均已存在，等待者已入队，随后启动 B 并发送 R2。核实旧槽位及等待计数的变化、R1 尚未释放时 R2 的上游进入记录和峰值，并检查恢复请求。这里的成功表示抓到了旧版缺陷。

若端到端未能复现，先检查竞争时序、路由、重试、限额维度与索引。定向 Redis 集成测试可以补充组件层证据，必须独立标注层级。两者均未复现时停止并发改造。

## 4. 候选版逐项测试与全量验收

候选版使用默认预检和 `/readyz`。引入该探针之前的中间版本使用 `preflight --legacy` 和 `up`，不执行旧版缺陷复现命令。按组入口为 `test concurrency`、`test drain` 和 `test business`。

逐项运行示例。可将 `A03` 换成 `A01` 至 `A11` 中的任意一个编号。每次单项或全量调用都必须使用新一轮资源。

```sh
new_lab_run
"$lab" preflight
"$lab" up
"$lab" test A03
"$lab" down
"$lab" status
```

| 阶段 | 用例 | 需核对的关键证据 |
| --- | --- | --- |
| 3.1 | A03、A04、A05 | 用户和账号各三轮，等待取消、抢占、续期、强杀回收、迟到操作 |
| 3.2 | A06、A07、A08 | 单独切断 A 到 Redis、PG 的连接，摘除与恢复，SSE 完整性、结算、退出时限及 WS 重连 |
| 3.3 | A01、A02、A09、A10、A11 | 双路分流，登录互认、密钥吊销及有效对照，结算重放，周期任务竞争和接管，单实例兼容、缺密钥拒启或拒就绪 |

### 独立运行 Go 回归

下列命令在仓库根目录使用第 2 节的函数，新建一个专用项目。不得把本轮资源和下方验收项目混用。每个套件在同一标识下只能运行一次。可以先添加正则参数做定向测试，但不以定向测试替代完整回归。

```sh
new_lab_run
"$lab" preflight
"$lab" up
python3 -B -s -E deploy/multi-instance/regression.py unit
python3 -B -s -E deploy/multi-instance/regression.py integration
"$lab" down
"$lab" status
```

这两个入口调用仓库的 `make -C backend test-unit` 和 `make -C backend test-integration`，设置 `-count=1`，只记录测试名称、状态、耗时和源代码位置。单测在 Mac 本机的进程沙箱内运行，允许回环测试，不改变防火墙。集成测试使用本机编译的 Linux 测试程序，逐包在本轮 B 容器运行。唯一例外是必须调用本地 Go 工具链的 Ent schema 包，在相同标签下通过 Mac 进程沙箱运行。实验模式使用专用 PostgreSQL 测试库、Redis 13 至 15 号逻辑库，无需挂载 Docker socket。组件验收使用 12 号逻辑库。明确排除需要公网目标的三个指纹测试，其他内置跳过项按事件文件逐条核对。测试退出码、编译、用例数和失败数都要核实。

`unit/summary.json` 与 `integration/summary.json` 的 `sources_unchanged`、`expected_test_seen` 必须为真，`exit` 为零，`tests.pass` 大于零，`failures` 为空。核对 `backend`、`image` 和 `scripts` 与验收项目 `freeze.json` 完全一致。若有差异，新建项目重新执行。

### 全量执行与复验

全量验收开始前冻结普通槽位有效期、续期和清理间隔、回收上限及推导、吊销和落库上限、固定单价、探针与排空预算。检查后端回归测试的数据库、容器和网络目标。只在确认隔离的测试环境中执行适用的定向测试及 `make -C backend test-unit`、`make -C backend test-integration`，记录实际执行数和跳过原因。禁止把开发机的已有业务数据库作为测试目标。

```sh
new_lab_run
"$lab" preflight
"$lab" up
"$lab" test all
"$lab" down
"$lab" status
```

独立复验方应在不改变实现、测试脚本和阈值的前提下，用新的 `RUN_ID` 完整重跑以上全量命令，逐项比对原始证据。

## 5. 查阅与保护证据

每轮目录为 `$TMPDIR/sub2api-lab/$RUN_ID/`。保留失败轮次，不能覆盖原始现场。

| 文件 | 用途 |
| --- | --- |
| `g0.json`、`started.json` | 隔离核查、镜像与脚本摘要、启动时刻 |
| `empty.json`、`routes.json` | 初始化前 PG 公共表和 Redis 键数量、数据库连接上限、启动时各服务网络及 IPv4 默认路由检查 |
| `smoke.json` | 直连和代理业务请求、模拟上游事件 |
| `baseline-*.jsonl`、`baseline-result.json` | 旧版复现时间线和成功复现时的结论 |
| `cases/Axx/`、`results.json` | 逐项观测、失败位置、结构化结果 |
| `freeze.json`、`summary.md` | 测试前冻结的版本、参数、复跑命令和实测记录 |
| `posted.jsonl`、`cases/Axx/settle-*.jsonl` | 仅保存成功测试请求的关联标识与实测落库数量，不含密钥或正文 |
| `lab.env`、`build/`、`relay.*` | 私有运行材料，不作为共享证据 |

`lab.env.example` 只列出字段，不需要填写。每轮的管理员口令、JWT、TOTP 和数据库口令由脚本生成。禁止打印私有环境文件、完整渲染配置、原始请求、响应正文、认证头、数据库转储或未脱敏容器日志。交付前只挑选并复核脱敏证据文件，不要打包整个运行目录。

命令返回零不能单独证明通过。检查 A01～A11 编号完整且各必测子项均有证据，核对失败、超时、缺项和零测试。所有主项须通过，适用回归通过，独立复验一致，故障开关恢复，实验停止并列出残留资源，才能给出进入隔离双机测试的放行结论。

## 6. 中断、停止与清理

若换了终端，先回到同一仓库，恢复原来的 `TMPDIR`，将下方占位文字替换为该轮记录的真实标识。不要在恢复现场时重新生成标识。

```sh
cd /Users/cc/Desktop/sub2api
lab=./deploy/multi-instance/lab.sh
export RUN_ID='替换为已有轮次标识'
"$lab" status
"$lab" down
"$lab" status
```

`down` 负责恢复可用的故障代理开关，停止回环转发和本轮容器。确认 `running` 为空，并记录保留的卷、网络、容器与证据目录。若资源归属或状态核验失败，保留错误记录并核实原因，禁止扩大清理范围。

**删除卷需要明确授权。** 逐项确认本轮项目及资源标签，复核停止状态和待删除卷名。仅在获准后对该轮执行以下命令。

```sh
"$lab" clean --confirm-delete "$RUN_ID"
"$lab" status
```

`clean` 会移除本轮 Compose 容器、网络和卷。私有运行目录、脱敏证据与本地应用镜像仍保留。复跑请重新生成标识。
