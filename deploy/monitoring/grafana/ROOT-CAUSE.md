# Grafana V2 直方图校准与慢请求排障

## 历史缺陷复盘摘要（R1–R6）

| 缺陷 | 现场现象与根因 |
| --- | --- |
| R1 耗时封顶 | 经典耗时桶的最大有限上界为 60 s。分位落入 `+Inf` 时，`histogram_quantile` 返回 60 s。现场响应传输 P90、P95、P99 同为 60 s，Redis 单笔 P99 却达 148.6 s。 |
| R2 请求体宽桶 | 请求体桶边界逐档乘 4。大量 16–25 MB 请求落入 (16 MB, 64 MB]，桶内线性插值把 P95 推至约 60 MB，明细约为 20.4 MB。 |
| R3 4 MB 边界抖动 | P50 靠近 4 MB 桶界。刷新窗口时，少量样本进出就会让分位跨入相邻宽桶，估值从约 4.2 MB 跳到 9.5 MB。 |
| R4 TTFT 混用 | 看板、运维页与 PG 汇总曾用同一名称比较上游首字节、转发首 Token 和不同时间窗的计费分位。旧看板缺少入口到首内容 Token 的计时，响应流传输也未单列对照。 |
| R5 覆盖率失真 | `OpsCoverage` 只保留当前分钟和上一分钟。`Entry()` 已计分母，跨出两槽的 `Complete()` 却丢失分子，超过 120 s 的流必受影响。OpenAI Responses WS v2 绕过 HTTP 上游的 attempt 与字节埋点。SSE 收到终止事件后提前 `Close()`，因未读到 EOF 被标为 `partial`。旧逻辑要求四方向均完整，现场 request、bytes 覆盖率分别只有 0.667、0.333。 |
| R6 告警失真 | `chain.yml` 的首字节 P95 依赖封顶桶，告警缺少实测秒数。覆盖率只查 account，缺少请求与字节完整性、超长尾和桶数触顶的元告警。`Sub2apiDownstreamShortfall` 把低流量、协议重写或客户端断流造成的字节差也当成下游丢失。 |

## 三大数据源职责分工

| 问题 | 权威数据源与留存 | 核对字段 |
| --- | --- | --- |
| 哪个端点变慢，告警是否成立？ | Prometheus 低基数聚合，默认留存 90 天或 8 GB，先到者生效。校准后用 Native Histogram 算分位，用三组分钟 Max Gauge 取真实极值。 | 45 条 Max 序列分别覆盖相位 35 条、请求体 5 条、首内容 Token 5 条。按时间窗和 `endpoint_class` 聚合，单笔 ID 留在明细层。 |
| 一笔请求慢在哪里，哪一方向少了字节？ | 管理后台 `/admin/ops#realtime-requests` 读取 Redis List `sub2api:ops:realtime_requests`。默认截留最新 2000 条 `OpsSample` JSON，每批写入刷新列表键的 24 h TTL。 | `request_id`、六段毫秒耗时、`headers_end_ms`、校准新增的 `first_content_token_ms`，以及 `bytes_in_wire`、`bytes_up_req_total`、`bytes_resp_upstream`、`bytes_resp_downstream` 及各自状态。缺字段表示未观测。 |
| 如何复查历史用量与计费？ | PostgreSQL `usage_logs` 永久持久化计费明细，供审计与跨日汇总。旧 PG 表 `ops_request_transfer_samples` 已从代码库退役。 | `first_token_ms`、`body_bytes`、`gateway_latency_ms`。关联单笔时，计费 `request_id` 优先对应 `client:<client_request_id>`，回退为 `local:<request_id>`。 |

## TTFT 四口径与单笔对账

| 口径 | 指标 / 字段 | 起点 → 终点 |
| --- | --- | --- |
| 上游首字节 | `sub2api_request_phase_seconds{phase="headers_end"}`、`sub2api_upstream_ttft_seconds`（按账号观测），Redis `headers_end_ms` | `t_first − t_sendN`。从上游发送到读到**响应体首字节**。请求相位取最终 attempt，账号指标按有首字节的 attempt 观测。 |
| 端到端首内容 Token | `sub2api_first_content_token_seconds`、Redis `OpsSample.first_content_token_ms` | `t_first_content − t_entry`。从网关入口到解析出首个有效文本、工具或推理内容。跳过保活、纯 usage 帧与 `[DONE]`，非流式和空内容请求无此样本。 |
| 业务转发首 Token | PG `usage_logs.first_token_ms` | `t_first_content − t_forward_start`。从本次转发函数入口到首个有效内容块，包含该次上游等待和首内容生成。 |
| 响应流传输 | `sub2api_request_phase_seconds{phase="response"}`、Redis `response_ms` | `t_done − t_headers`。从最终上游响应头到流传输结束，中断取实际终止点。它覆盖响应头之后的首内容等待、后续生成和下行传输。 |

对齐同一请求、同一有效内容事件并统一为毫秒后，可作以下核对。

- `端到端首内容 − 业务转发首 Token = t_forward_start − t_entry`，即读体、排队、前置鉴权与路由，以及进入本次转发前已发生的失败重试耗时。
- `端到端首内容 − body_read − wait − upstream = gateway + (t_first_content − t_headers)`。网关前处理很小时，余量近似首包缓冲、模型首内容等待与解析耗时。这里的 `upstream` 是首次发送到最终响应头，包含期间的重试。
- 六个互斥段之和为 `body_read + wait + gateway + upstream + response + finish ≈ total`（毫秒取整）。`headers_end` 和 `first_content_token` 跨段计时，重复相加会虚增总耗时。分位数仅用于定位，差值要回到同一笔样本计算。

## 一线排障 4 步判定树

1. **先判数据可信度。** 在 `01-overview` 查有流量实例的 `request / bytes / body_bytes`，三项均应 ≥ 95%，`-1` 表示无样本。再看 `02-nodes-chain` 各相位 >300 s 占比（目标 < 1%）及 `Sub2apiNativeHistogramBucketLimitHit`。覆盖率低时先查 Redis 字段完整性。桶限告警触发时，检查告警所指 Prometheus 实例的抓取目标和桶数限制。若两者正常但长尾升高，结合真实 Max 追查慢请求。
2. **锁定端点。** 固定实例和异常时间窗，在顶部选择 `$endpoint`，分别查看 `responses`、`chat`、`embeddings`、`images`、`other`。先拆开大请求体 chat 和小请求体 responses，再比较 P95。
3. **并排看三条指标与六段 P95。** 将上游首字节、端到端首内容 Token、响应流传输与六段耗时放在同一端点和时间窗，按下表定位。

   | 观测 | 下一步 |
   | --- | --- |
   | `body_read` 高且请求体大 | 核对上传字节与读体耗时，检查大上下文或客户端上传慢。 |
   | `wait` 高 | 查 `nc_capacity`、`hs_queue` 的账号并发槽位与排队情况。 |
   | `headers_end` 高 | 查 `nc_accounts` 定位账号，再核对代理、网络连接及上游响应。 |
   | `headers_end` 正常、`first_content_token` 高 | 先查前置耗时和重试，若也正常，再查模型生成首内容及首包缓冲。 |
   | 首内容正常，`response` 和总耗时高 | 核对输出量、响应上下行字节及客户端中断，区分长输出与下行慢读。 |

4. **回到 Redis 单笔定性。** 在「实时请求流」选择对应模型，按异常时段、`endpoint_class` 和慢请求特征选出样本。沿同一 `request_id` 对照六段耗时、首字节与首内容、重试次数、上下游字节及完整状态，再结合请求结果判断是排队、上游慢、长输出还是客户端断流。

## 验收对账与退场预案

### 上线后的一小时对账

校准版本积累至少 1 小时自然流量，再从可访问 Prometheus 的位置执行。Compose 默认仅在容器网内提供 `http://prometheus:9090`，下例的本地地址适用于已配置端口转发的环境。固定查询结束时刻，使各项使用同一窗口。

```bash
PROM=${PROM:-http://127.0.0.1:9090}
END=$(date +%s)
query() {
  curl -fsSG "$PROM/api/v1/query" --data-urlencode "time=$END" --data-urlencode "query=$1"
  echo
}

for q in 0.50 0.90 0.95 0.99; do
  query "histogram_quantile($q, sum by (endpoint_class)(rate(sub2api_request_phase_seconds{phase=\"response\"}[1h])))"
done
query 'histogram_quantile(0.95, sum by (endpoint_class)(rate(sub2api_request_body_bytes[1h])))'
for metric in 'sub2api_request_phase_seconds{phase="headers_end"}' sub2api_first_content_token_seconds sub2api_gateway_request_duration_seconds; do
  query "histogram_quantile(0.95, sum by (endpoint_class)(rate($metric[1h])))"
done
query 'histogram_fraction(300, +Inf, sum by (phase)(rate(sub2api_request_phase_seconds{phase!="headers_end"}[1h])))'
query 'max by (phase, endpoint_class)(max_over_time(sub2api_request_phase_max_seconds[1h]))'
query 'sub2api_metric_coverage_ratio{kind=~"request|bytes|body_bytes"}'
query 'process_resident_memory_bytes{job="prometheus"} / 1024^2'
query 'prometheus_tsdb_head_series'
query 'max_over_time(ALERTS{alertname="Sub2apiNativeHistogramBucketLimitHit",alertstate="firing"}[1h])'
```

在同一 shell 中连接应用所用 Redis 库。以下示例按端点输出 Redis 的响应 P99（秒）与请求体 P95（字节），并给出各自样本数。`observed_at` 是入口时间，分别加上总耗时或读体耗时来近似指标观测时刻。

```bash
redis-cli --raw LRANGE sub2api:ops:realtime_requests 0 1999 | python3 -c '
import json, math, sys
from collections import defaultdict
from datetime import datetime
end = int(sys.argv[1])
groups = defaultdict(list)
for row in sys.stdin:
    s = json.loads(row)
    entry = datetime.fromisoformat(s["observed_at"].replace("Z", "+00:00")).timestamp()
    for field, offset, scale in [("response_ms", "total_ms", 1000), ("bytes_in_wire", "body_read_ms", 1)]:
        if s.get(field) is None or s.get(offset) is None:
            continue
        if end - 3600 < entry + s[offset] / 1000 <= end:
            groups[s.get("endpoint_class", "other"), field].append(s[field] / scale)
for (ep, field), values in sorted(groups.items()):
    q = 0.99 if field == "response_ms" else 0.95
    print(ep, field, "n=", len(values), "q=", q, "value=", sorted(values)[math.ceil(q * len(values)) - 1])
' "$END"
```

- **分位与字节。** 抓取配置省略 `native_histogram_min_bucket_factor`，保留客户端的 schema 3（相邻桶边界比约 1.0905）。若设为 1.1，Prometheus 会降至 schema 2（约 1.1892）。有分布跨度的响应样本应呈 P50 < P90 < P95 < P99，高分位不再齐平于 60 s 或 300 s。按同端点对比响应 P99、请求体 P95，正值的相对误差 `|Prom − Redis| / Redis` 均应 < 10%。重复刷新时请求体分位应无跨倍跳变。若一小时超过 2000 笔、缓冲丢样或边界有长流，先缩至双方都覆盖的窗口并核对样本数，再判误差。
- **时延与完整性。** 同一有内容流式请求应满足 `上游首字节 ≤ 端到端首内容 ≤ 网关总耗时`。同端点同分位若出现倒挂，先核对非流式、空内容与失败请求造成的样本差异。各段 >300 s 占比应 < 1%，Max 可见，有流量时三个覆盖率均 ≥ 95%。
- **资源。** Prometheus RSS < 220 MiB（容器上限 288m），全库 head 序列 < 8000，单族 < 2000。确认桶限规则已加载且窗口内没有 firing 记录。

### 经典桶退场与紧急回滚

1. **双轨至少 14 天。** 保留原指标名，同时抓取 Native 和经典桶。上述精度、覆盖率、告警与内存判据连续 14 天达标后，再提交退场变更。
2. **同批切换抓取和告警。** 在 `deploy/monitoring/prometheus.yml.tmpl` 的 `sub2api` job 保持 `scrape_native_histograms: true`，设置 `always_scrape_classic_histograms: false`。在 `Sub2apiInstrumentationStalled` 的 HTTP 和 WS 两个分支中，都将 `unless on (instance)` 右侧的 `sum by (instance) (increase(sub2api_request_phase_seconds_count[3m])) > 0` 替换为 `sum by (instance) (histogram_count(increase(sub2api_request_phase_seconds[3m]))) > 0`。HTTP 分支保留左侧入口计数 `sub2api_ops_eligible_requests_total` 及右侧的 `and on (instance) (sum by (instance) (increase(sub2api_ops_recorded_requests_total{transport="http"}[3m])) > 0)`。WS 分支同样保留 `sub2api_ops_ws_eligible_turns_total` 及 `and on (instance) (sum by (instance) (increase(sub2api_ops_recorded_requests_total{transport="ws"}[3m])) > 0)`。同步更新规则测试，渲染、校验并重载配置，观察 head 序列回落，连续 7 天复核告警与看板。确认旧消费者已退出后再清理 Go 经典 `Buckets`，V1 HTTP 指标单独评估。
3. **内存告警或 OOM。** 在同一 job 临时设 `native_histogram_bucket_limit: 100`，最小桶因子设为 1.2（完整配置键为 `native_histogram_min_bucket_factor: 1.2`），渲染并重载，复查 RSS、桶限告警和分位误差。仍有内存压力可提前关闭经典桶，同时执行上一步的告警迁移。回滚到旧版 sub2api 应用镜像时，必须同时恢复对应的部署配置备份 `sub2api-deploy-config-*.tar.gz`，使 Prometheus 规则、抓取配置和 Grafana 看板随镜像一同回退。双轨期可直接使用原指标名和经典桶。已提前关闭经典抓取时，先恢复双轨配置及经典桶输出，再确认旧查询有新样本。
