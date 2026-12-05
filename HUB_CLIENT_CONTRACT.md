# PHH 中枢接口约定（iPhone 客户端 ↔ Mac mini 中枢）

**版本 hub-v1，2026-11-22。** 由后端负责维护，以本文件为准；iPhone 端照此实现。改动时更新版本号和末尾的变更记录。

依据：后端分支 `hub/phh-hub-20261122`，提交 `00c0020`（Mac mini 仓库 `~/workstation/repos/AI-Workspace`），文件 `backend/app/healthkit/raw.py`、`backend/app/main.py`。字段细节以该版本源码和测试为准。取代 `reports/healthkit/H8_3_T_CLIENT_HANDOFF_20261030.md` 中与本文不一致的部分（主要是每批上限 64 → 500）。

## 1. 环境

| 环境 | 地址 | 后端 | 数据 | 状态 |
|---|---|---|---|---|
| staging | `https://health-staging.example.com` | Mac mini `127.0.0.1:38432`，`00c0020` | 仅合成数据 | 可用；500 条公网端到端已通过 |
| 中枢（正式） | `https://health.example.com` | Mac mini `127.0.0.1:18500`，`00c0020` | 真实数据 | 服务已运行。**该域名已存在，有 Access（只允许服务令牌 `HealthKit-iPhone`），但 tunnel 目前仍转发到 18432 的旧开发副本**；改为 18500 需要用户批准（2026-11-22 经 Cloudflare 连接器只读核实） |

真实数据只能发往中枢，合成数据只能发往 staging。客户端里两个环境的地址、凭据和本地队列必须完全分开。

## 2. 认证

新增主观打卡：现有读令牌或已配置的 Cloudflare Access 用户 JWT 额外允许打卡接口写入，不改变其他接口的权限，也不授予 HealthKit 上传权限。`PUT /api/checkin/{date_local}` 的路径使用严格 YYYY-MM-DD（香港本地日期），请求体只接收 `feel`（整数 1–5）、可选 `note`（最多 500 字符）。同一天更新保留创建时间；省略 note 保留旧值，显式 null 清除。`GET /api/checkin?days=N`（1–365，默认 30）返回 `today` 及按日期升序排列的 `items`，范围包含香港今天。`GET /api/analytics/calibration?days=N`（1–365，默认 365）返回仅基于持久化 v2 分数的描述性对照，不代表当晚实时快照。键 `0` 对应打卡日分数，键 `1` 对应前一日分数；各指标及滞后分别至少有 21 对才能计算相关性。

所有公网请求都要过 Cloudflare Access，再过源站令牌：

| 请求头 | 用途 |
|---|---|
| `CF-Access-Client-Id`、`CF-Access-Client-Secret` | Cloudflare Access 服务令牌（每个环境各一个） |
| `X-HealthKit-Token` | 源站上传令牌，只能用于 `/api/v1/healthkit/*` |
| `Authorization: Bearer <读令牌>` | 读接口 `/api/status`、`/api/activities`、`/api/metrics/summary`、`/api/sync/status`。**iPhone 上传端不需要也不应持有。** 留给看板和 AI 教练 |

- 上传令牌和读令牌互不通用：拿上传令牌访问读接口返回 401，反过来也是 401。
- 服务端没有配置读令牌时，读接口返回 503（staging 目前就是这样）。
- 凭据只能存进 iOS Keychain，由用户本人通过安全输入界面填入；不得写进代码、仓库、Dropbox、日志、URL 或聊天。

## 3. 接口

| 方法和路径 | 认证 | 说明 |
|---|---|---|
| `GET /health` | 无（公网仍需 Access） | `{"status":"ok","database":"ok"}`，不含数据 |
| `POST /api/v1/healthkit/raw-batches` | 上传令牌 | 原始样本批次，见第 4 节 |
| `GET /api/v1/healthkit/status` | 上传令牌 | 旧接口的计数，不含样本值 |
| `POST /api/v1/healthkit/samples`、`/deletions` | 上传令牌 | 旧接口，新客户端不用 |

## 4. 原始批次 `POST /api/v1/healthkit/raw-batches`

### 请求

```json
{
  "schema_version": 1,
  "request_id": "<UUID，小写带连字符>",
  "payload_sha256": "<payload 字节的 SHA-256，小写十六进制>",
  "payload_base64": "<payload 字节的 base64>"
}
```

- 请求头 `X-Request-ID` 必须和 `request_id` 是同一个 UUID。两处都必须是 8-4-4-4-12 带连字符的格式，客户端统一发小写。
- payload 是 record 数组序列化后的**精确 UTF-8 字节**；哈希和 base64 都针对同一份字节。
- envelope 和 payload 里都**不能有重复的 JSON 键**，否则返回 422。
- record 字段见 `HealthKitBridge-v2-MacBook/RAW_SAMPLE_SCHEMA.md`。删除记录为 `deleted: true` 且 `part: -1`。

### 上限（同时生效）

| 项 | 上限 | 超出时 |
|---|---|---|
| 每批 record 数 | **1–500**（hub-v1 从 64 提高） | 422 |
| payload 原文 | 1,000,000 字节 | 422 |
| `payload_base64` | 1,400,000 字符 | 422 |
| 整个 HTTP 请求体 | 1,500,000 字节 | 413 |

**客户端必须同时按条数和字节数打包**：每批不超过 500 条，并且原文不超过约 900,000 字节（留出余量）。普通血糖或心率 record 约 500 字节，500 条约 25 万字节，没有问题；但带 `points` 的序列型 record（每条最多 256 个点）可能达到几 KB，只按条数打包会超过 1 MB。

### 响应

- **200**：`{"request_id","payload_sha256","received","committed":true}`。只在 SQLite 事务提交后返回。客户端必须核对 request ID、哈希、`received`（等于本批条数）和 `committed`，全部一致后才能把本批从本地待发送队列中确认移除。
- ACK 只表示整批已经写入，不代表每条 record 都组成了完整快照（多分片的 record 要等所有分片到齐）。

### 错误与重试

| 状态 | 含义 | 客户端处理 |
|---|---|---|
| 401 | 源站令牌无效 | 暂停上传，提示用户检查凭据；不要自动重试 |
| 403 | Cloudflare Access 拒绝 | 同上 |
| 409 `request_id_reused` | 同一 request ID 的内容和之前不同 | 停止并报告；不要改写原批次冒充重放 |
| 409 `snapshot_part_conflict` / `snapshot_manifest_conflict` | 同一快照的分片内容或分片数不一致 | 停止并报告，需要诊断 |
| 413 | 请求体超限 | 拆小批次，用新的 request ID |
| 422 `invalid_raw_batch` | 格式、条数、哈希、类型或单位不合法 | 修正后用新的 request ID；不要原样重试 |
| 429 | 边缘限流 | 遵守 `Retry-After`，退避后原样重发 |
| 5xx、超时、断网 | 服务或网络故障 | 指数退避；**原样重发**同一 request ID 和同一份字节 |

- 重放（相同 request ID + 相同字节）返回第一次的 ACK，不会重复写入。这是断网或 ACK 丢失后安全重试的基础。
- 每个 request ID 及其 payload 字节必须在发送前就落盘到本地队列，重试时从队列里取，不能重新生成。

## 5. 上线顺序（500 条）

1. ✅ 服务端先接受 500 条（中枢和 staging 都已部署 `00c0020`，64 条的旧客户端继续可用）。
2. iPhone 客户端改为按“≤500 条且 ≤900,000 字节”打包，先对 staging 用合成数据验证。
3. 真实上传闸门（`RawNetworkGate.realUploadsEnabled`）打开前，需要用户单独批准，并且中枢的公网域名、Access 服务令牌和读接口认证都已就位（读接口认证已在 `31f897e` 完成）。

## 6. 中枢侧其他数据来源（供客户端去重参考）

- Garmin：Mac mini 每小时从 GarminTraining 同步目录导入 FIT（`source_system=garmin_fit`，`source_record_id` 为 Garmin 活动 ID），骑行以 FIT 为权威来源。Apple 健康里由 Garmin Connect 写入的运动和心率是副本，日后在中枢按来源和时间去重，**客户端不用做去重，照常上传即可**。
- GPS：中枢不保存 GPS。客户端 record 必须保持 `privateLocation: false`，不带经纬度（服务端会拒绝）。

## 变更记录

- hub-v1（2026-11-22）：每批上限 64 → 500；request ID 改为严格带连字符的 UUID；拒绝重复 JSON 键（`ae3ff8e`）；新增读接口 Bearer 认证，与上传令牌分开（`31f897e`）；新增中枢环境。

## 7. 网页读写接口：补给、预警、功率、周报、睡眠、课表（2026-11-25，未上线）

认证与其他读接口相同。派生表由 `scripts/refresh_extras.py` 在每日分析之后生成；未生成时返回 503。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/rides/{activity_id}/glucose` | 单次骑行血糖、功率、补给建议（不由血糖驱动） |
| GET | `/api/analytics/fueling?days=` | 分组汇总 |
| GET | `/api/analytics/alerts?days=` | 身体偏离提醒，`active` 供教练和推送共用 |
| GET | `/api/analytics/power-curve?days=&compare=last_year` | 功率曲线、eFTP、建议或偏低提示 |
| POST | `/api/power/ftp-confirm` `{watts}` | 仅当等于当前上调建议时写 `ftp_w` |
| GET | `/api/reviews/weekly?limit=` | 周报历史 |
| GET / PUT | `/api/sleep/bedtime` / `/api/sleep/bedtime-settings` `{enabled,time}` | 睡觉时间建议和开关 |
| GET | `/api/route-temperature/{route_id}` | 原始与温度修正心率（系数为假设值） |
| GET | `/api/training-plan` | 草稿和当天生成摘要 |
| POST | `/api/training-plan/generate` / `push` `{date,content_hash}` / `withdraw` `{date}` | 真实日历写入需 `PERSONAL_HEALTH_HUB_INTERVALS_PUSH=yes`，否则 503 |

| GET | `/api/analytics/load-status`、`banister`、`heart-zones/confirmed` | 负荷口径状态、个人模型、已确认区间 |
| GET | `/api/analytics/durability`、`body-mass`、`consistency`、`multisport`、`heart-zones/candidate`、`running-threshold` | 仅开启算法候选时存在 |
| POST | `/api/power/ftp-set` `{watts, effective_from?}`、`/api/analytics/heart-zones/confirm` | 用户确认 |

写操作（`ftp-set`、`ftp-confirm`、`heart-zones/confirm`、`training-plan/push`、`withdraw`）要求 Cloudflare Access
登录用户（`Cf-Access-Jwt-Assertion`），读令牌单独使用返回 403 `confirmation_requires_signed_in_user`。

| GET | `/api/analytics/tension?date=` | 当日压力（内部名 tension；显示名由 `PERSONAL_HEALTH_HUB_TENSION_NAME` 配置，默认“压力”）；随电量一起重算 |

电量算法 `custom-energy-v5`（5 分钟步长，稀疏日按小时；压力 5 分钟一格、0–100 连续，响应多出 `average`、`peak`）。旧 `custom-energy-v4`（模型 `stress-recovery-epoc-v2`，系数在 `hubanalytics/energy_model.py`）：清醒时按强度×时长扣减和回升，睡眠按时长、效率和心率回充，运动按心率累积负荷扣减并在恢复期续扣。响应含 `breakdown`、`drain_note`、`tension`；`events[]` 多出 `load`、`load_basis`。升级后需重算要显示的日期。`app.cli.calibrate_energy` 只给建议。

### 高德底图

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/maps/config` | 是否可用高德底图；可用时向已登录页面返回 Web 端 Key 和安全密钥（no-store） |
| GET | `/map-frame` | 固定的隔离地图页（需登录；无数据；响应头与 iframe 都限定 `sandbox allow-scripts`） |
| GET | `/api/activities/{id}/track?display=amap` | 整条轨迹在中国范围内（含港澳台）时多一个 `display_segments`（全部转 GCJ-02）；境外轨迹没有，页面不用高德 |

密钥文件 `hub/secrets/amap.env`（600）：`AMAP_JS_KEY`、`AMAP_SECURITY_JS_CODE`；路径可用 `PERSONAL_HEALTH_HUB_AMAP_ENV` 覆盖。
高德脚本只在无同源的隔离框里执行（明文 securityJsCode 方式，无代理），父页面只发送遮罩后的折线、颜色、Key 和安全密钥；地图瓦片请求让高德知道查看的区域。

### 血糖统一序列

所有用血糖的接口读同一序列（HealthKit 与 Nightscout 合并；相差 ≤150 秒且 ≤3 mg/dL 记一次、保留来源；默认读数多的来源为主，
`PERSONAL_HEALTH_HUB_CGM_PRIORITY` 可指定）。`glucose/readings` 多出 `items[].sources`、`stale_sources`（超过 6 小时无新数据）；
骑行血糖多出 `gaps`、活动曲线多出 `glucose_gaps`：`interpolated`（≤20 分钟，只用于画虚线）或 `missing`，两者都不参与计算。
新读数触发当天血糖日指标和已有周报重算（`cgm_refresh_jobs`）。

### 逐拍心跳（HKHeartbeatSeriesSample）

App 已支持上传（类型 `HKDataTypeIdentifierHeartbeatSeries`，`kind: heartbeat`，`pointTimeBasis: secondsSinceSampleStart`，
每点 `time` 与 `gap`＝precededByGap，每分片 ≤256 点），默认未选中，需在 App 里打开并授权。中枢无需改接收协议。
`GET /api/analytics/hrv-beats?days=`：逐夜 RMSSD / ln RMSSD / SDNN 与 Apple SDNN 的一致性。恢复分、预警优先用夜间 ln RMSSD，压力（电量随之）优先用清醒安静段，各自 28 天基线，基线不足时用 Apple SDNN；分数分量与指标带 `source`。

环境变量：`PERSONAL_HEALTH_HUB_ENABLE_ANALYTICS_CANDIDATES`、`PERSONAL_HEALTH_HUB_MEALS`（饮食日志 meals.jsonl）。天气查询未接线，保持关闭。
