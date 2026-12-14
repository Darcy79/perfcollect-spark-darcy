# PerfCollectHarmony

面向 HarmonyOS 的 **Windows 侧**性能采集项目。沿用 Android 版 PerfCollect 的平台无关设计思想，
但设备访问、指标采集与指标口径**独立实现**。

## 公共工作台与诊断入口

日常设备发现、采集、实时图和历史记录使用公共 PerfCollect 工作台。本仓库提供 Harmony 后端库与可复现诊断工具。
`start_perfcollect.bat`、`start_dashboard.bat` 和对应 `tools/serve_collector.py`、`tools/dashboard.py` 已退役；独立批处理入口已从合并目录移除，使用项目根目录公共启动器。
`start_probe.bat` 与探针、名称取证/离线诊断 CLI 保留；运行需 Python 3.10+ 或 uv，设备操作仍需显式 HDC 与相应授权。项目运行时仅使用 Python 标准库。

## 定位与边界

- 电脑侧通过 **HDC** 连接设备；**普通 HAP 不作为第三方应用性能采集器**——系统沙箱与进程信息受控，
  第三方上架应用读不到其他应用的帧率与资源数据（这与 Android 上非 root 应用同理）。
- 数据源以设备预置的 **`SP_daemon`** 为主，`hidumper` 与只读 `/proc` 信息为辅。
- **当前实现范围：只读能力探针、平台适配接口、准确PID有限逐轮采集与离线报告**。
  公共工作台承接用户操作；兼容库与历史测试仍保留。
  具体字段以目标设备的实际输出为准。
- Android 与 HarmonyOS 的同名字段（FPS / Jank / 内存 / 温度 / 网络）**分开标注来源与定义**；
  在完成同场景对拍前，两边的数字只并列展示，不做映射或互相换算。

## 运行探针

前提：安装 DevEco Studio 或 Command Line Tools 以获得 `hdc.exe`；程序会依次检查 PATH、SDK 环境变量、
DevEco Studio 安装目录和用户 SDK 目录，也可用 `--hdc` 指定路径。设备侧需开启开发者模式并完成调试授权。

```powershell
python tools/probe_harmony.py
python tools/probe_harmony.py --hdc "D:\path\to\hdc.exe" --connect-key DEVICE_KEY
```

探针只执行只读命令（设备枚举、系统参数读取、`SP_daemon --help`、`hidumper` 只读查询、
进程列表、`/proc/net/dev`），不安装 HAP、不改系统配置、不删除设备文件。

输出写入 `probe-output/<时间戳>/`：

- `probe.json`：结构化结果，含每条命令的 stdout / stderr 原文；
- `probe.md`：便于人工审阅的摘要。

未找到 hdc 或没有可用设备时，探针给出中文提示并以退出码 2 结束，**不产生输出目录**。
HDC 枚举出的 UART/COM/tty 目标会保留在报告中，但不参与默认自动选择；确需使用时可通过
`--connect-key` 显式指定。

## 最小采集端

```powershell
python tools/collect_harmony.py --package com.example.app --rounds 30
```

`--rounds` 默认为 30；`--output` 默认为当前目录下的 `collector/output`；可用 `--connect-key`
与 `--hdc` 指定设备及工具。输出为 `<output>/<时间戳>/capture.jsonl`：首行记录设备、命令与
完整 stdout，后续每行是一轮采样。每个指标保留原字段文本、来源、单位、范围及缺数原因；
`unknown` 表示尚无证据确认的单位或来源版本。`SP_daemon` 自身会覆写设备上的
`/data/local/tmp/data.csv`；采集端不读、删、改该文件。

仓库内 `tests/fixtures/real_capture_excerpt.jsonl` 保存 2026-09-24 在 `MODEL-B` /
`TestOS-1.0` 上采得的前 12 轮节选，`real_sp_daemon_last2.txt` 保存末尾两轮完整原文。
这两份夹具中的 `ttf` 为数值 `345`，采集器按原字段记录，不补零。

## 离线报告

```powershell
python tools/export_report.py --input collector/output/20260924_091500/capture.jsonl
python tools/export_report.py --input collector/output/20260924_091500/capture.jsonl --out report.html
python tools/export_report.py --input collector/output/20260924_091500/capture.jsonl --format csv --out report.csv
```

默认在输入文件旁生成 `capture.html`，已存在时不会覆盖。报告按采集时间绘制 FPS、刷新率、进程与整机
CPU、进程 PSS 和 SoC 温度；每项显示来源、范围、版本及有效点数，缺数另列原因。PSS 保持 kB，
网络字段单位尚未证实，因此不绘制网络速率。HTML 不包含 `raw_stdout`；完整原文仍在 JSONL 中。

## 会话型采集

```powershell
python tools/run_collector.py --package com.example.app --duration 30
python tools/run_collector.py --package com.example.app --duration 0
```

默认数据目录是本项目的 `collector/output/<时间戳>/`，内含 `capture.jsonl` 与自动生成的
`capture.html`；`--output` 可另选目录。`--duration 0` 用 Ctrl+C 请求停止。每批默认 10 轮，
可用 `--chunk-rounds 1` 至 `10` 调整；停止请求会等当前批次完成，不能逐帧即时中断。
每个完整批次的 stdout 作为 `raw_chunk` 留存，样本逐条 flush/fsync；失败批次只保留
原文与错误状态，不冒充完整样本。报告会标注失败/不完整会话。实时、历史看板与离线报告显示间隙数量和最大间隔；
相邻时间戳差超过当前视图间隔中位数两倍时断开曲线，不补点。
会话结束行另写入只读 `data_health` 摘要，统计采样间隔、缺口、指标缺数原因和目标进程变化；不会改写采样值。
健康摘要分两遍读取已落盘 JSONL，采集期间不保留全部样本；间隔分布及异常轮次仍占用内存，
历史接口和 HTML 导出读取全部样本的六个展示指标，不留存每轮原始字段；
展示点和 HTML 渲染仍随样本数增长。

## 逐轮交付与历史兼容

普通App有限接口在同一次SP/HDC命令中读取原文。每个完整原生轮次通过准确PID/名字/源时钟校验后立即同步回执，一个 `sample_batch` 仅含一个点，不攒十点再发布，也不每点重启命令。轮次由下一个 `order:0` 或最终完成标记封闭，实际到达节奏由原始观察记录。
`web.py`、历史页面/报告库及相应回归保留为兼容接口，不作为独立用户工作台启动入口；已有采集文件不改写。

正式录制的进程磁盘速率使用独立 HDC 长连接，名义采样周期为 2 秒。设备 uptime 不可用时，按设备墙钟换算速率，并用主机高分辨率单调时钟做两项校验。单窗首末分片的到达耗时、相邻两窗的设备时间差与主机到达间隔的偏差，各自上限均为名义周期的四分之一，当前均为 500 ms，包含边界。合包或分片超时的窗口不能用于墙钟配对，后续从新基线开始。独立、完整且通过身份校验的窗口若仅与上一窗时间差超限，可作为下一相邻窗的基线。磁盘缺测独立于 CPU 和 FPS。

## 本地验证

可选宿主采集接口 `hosted_target.collect_hosted` 使用同一设备、同一会话的明确宿主包名与新鲜进程快照绑定 PID，
拒绝混入其他 PID；进入、退出、返回宿主、切换小程序等调用方标记会请求停止并要求新会话。
这些标记只是人工场景说明，不能证明小程序身份、专属进程或渲染层归属；原指标范围不变，
`mini_program_attribution` 保持 `unknown`。该接口不自动识别微信或小程序，不增加设备查询。
首批返回其他进程时失败码为 `target_mismatch`，身份缺失为 `target_unresolved`；诊断与失败终态
保留 `target_resolution`，不据此认定所选进程已消失。PID候选探测工具仅生成计划并做离线门禁，不执行设备命令或发布正式样本。
Testing日志的可选解析与字节观察接口保持provisional；相同PID也不证明进程名字、实例或小程序归属。
可疑内存只附条件一致性标记，不修正原值或自动排除统计；默认正式采集仍为完整批次。
显式 `HarmonyAdapter.collect_stream` 提供原生SP独立轮次交付，配套 `probe_stream/stream_readiness`；
原始分段先回执，每轮PID/准确名字/源时钟通过后同步交付，后续失败保留已确认样本。
缺少当前目标/连接代次/预算匹配的探针证据时为 `probe_required`；探针成功不自动开始采集，远端取消仍有独立门禁。
`probe_stream` 在唯一的 `session_end.payload.probe_readiness` 中携带最终判定；终态回执成功后返回同一份判定，接收器拒绝或写入失败会向调用方报错。
`process_candidates` 复用完整进程快照列出宿主及相关PID/准确名字，CPU/PSS缺失显式为空；`probe_process_snapshot` 只在明确授权时执行一次所选PID快照（15秒、256KiB），原文回执后解析，不自动轮询候选。
`python tools/probe_harmony.py --wechat-pss-compare --connect-key <设备连接键>` 提供微信小游戏的三阶段 PSS 对照。在同一设备连接下按提示标记进入前、局内、退出后，每阶段仅执行一次有界候选快照。请在正式录制结束后运行。输出目录保存各阶段原文、观测时间和 `wechat-pss-comparison.json`。比较只接受同一次诊断中 PID、进程名和启动 ticks 一致的 PSS，每次读取前后复核启动 ticks。进入后的 PSS 增量只给出候选，退出后数据用于事后印证，小游戏归属仍未确认。
`select_user_process` / `prepare_user_stream` 将用户明确选择传入 `StreamRequest(pid, process_name)`，启动前刷新核对PID/名字及已有实例信息；选择和场景备注随记录保留，小游戏归属未自动确认，FPS仍需独立渲染证据。
`observe_process_candidates` 可由场景入口自动调用一次：默认总预算20秒、单PID最多5秒、最多8个候选，支持取消；每份原文先回执，未覆盖项明确缺数。它只按已观测范围内的正CPU活动度给出启发式建议，全零或并列不强推唯一进程，用户仍可选择任一候选。
候选观测遇到本地传输异常时，先回执异常证据，再返回已确认的部分结果和缺数原因，并停止后续查询；证据写入失败仍向调用方报错。
普通App可使用 `prepare_app_window` / `collect_app_window` 做独立有限CPU/PSS验证：准确绑定新鲜主进程快照，默认30点、45秒总超时，逐轮回执，停止/失败保留已确认点；须显式接受远端停止未知，不产生流式能力就绪证明或固定1Hz声明。
`plan_manual_recording` 提供显式常规录制计划，当前执行状态为 `probe_required` 且不发设备命令；本地 `RecordingLifecycle` 可监测本会话ACK、停止原因和安全限额，不代表远端采集器已退出，也不自动替换短测或放大N。
`prepare_app_owned` / `collect_app_owned` 提供显式受控普通App N60库接口，复用同一个owned执行器并产出公共适配事件；接收调用方的同步emit、stop_event和独占原文目录，停止/失败保留确认点。原文及索引落盘后解析，终态提供三文件spool归档和只读哈希校验；内存有限前缀不作为完整原文。它默认请求CPU/PSS及同流可见CPU/内存，也可显式开启与普通App有限窗口相同的指标选项。默认N30入口保持，设备资格仍为 `probe_required`。真实公共接收器的本机合成回放已覆盖35点主动停止、自然60点、源失败保留和身份变化拒绝动作；这些结果不证明零售手机的定向停止能力。
可选 `include_temperature=True` 仅显式请求 `-t`，默认关闭；要求完整help包含该参数，按原字段映射设备范围温度，缺数保持为空。该参数组合的设备行为保持unverified，CPU/PSS就绪证据不能跨组合复用。
`include_fps` / `include_network` / `include_gpu` 也默认关闭，供普通App有限组合验证：分别追加 `-f`、`-net`、`-g`，继续用准确主 PID 绑定目标，复用同一命令逐轮回执并核对help与参数族。FPS/帧间隔归属未知。显式请求FPS的普通App采集按每轮合法非空 fpsJitters 列表计数：Jank 统计 ≥100 ms，BigJank 统计 ≥300 ms，列表缺失或无效时两个计数均留空。网络按整机 bytes/s 原值映射，GPU 的 gpuLoad 为负载（%），gpuFrequency 为频率（Hz），gpu 为温度（°C）；`gpuPss`仍是进程GPU内存。已有整机/逐核CPU和系统内存随原字段映射输出，不额外查询。

公共适配器在正式采集的 `sample_batch.payload.samples[i].frame_intervals_ns` 提供可选数组。每个元素为 SmartPerf 同一原生轮次的正整数纳秒值，保持来源顺序。普通 App 单流模式需请求 FPS。列表缺失、为空或含非法值时省略整个数组，原样本和指标缺失信息仍保留。预检、诊断探针和离线回放不新增该字段。来源与范围见同一样本的 `metrics.frame_intervals_ns`，其中 `scope=unknown`、`scope_status=unverified`。

读取旧报告时沿用 `metrics.frame_intervals_ns.value`，原生格式对应 `native.frame_intervals_ns`（旧独立报告直接为 `frame_intervals_ns`）。旧值可能为空或包含非法项，使用时应核对整组数据。历史回读不需要改写报告；回放事件仍按其执行标记区分。

USB 连接的完整预检通过一次 `hidumper -s NetsysNative` 查询设备默认网络。仅当连接管理段的默认 NetId 与其自身 interface 列表明确匹配时返回 `target.metadata.network_state`（`wifi_associated` 或 `cellular`）。缺数由调用方显示未知。网络原文不进入准备结果。

`HarmonyAdapter.observe_wagame_surface(connect_key, *, layer_name=None, previous=None, stop_event=None)` 是一次性 RenderService 诊断入口。先枚举当前图层，可按完整名称确认本次观察，未指定时选择唯一明确可见的候选。返回 `layers`、所选 `layer`（含 `name`、`node_id`、`layer_id`、`visible_num` 和 `visible`）、`boundary` 及 `timestamp_pairs`。将同一设备上一份返回作为 `previous` 可区分同一观察身份、换层和观察中断。时间对按设备返回顺序整对去重，两列单位与含义标为未证实；诊断结果没有帧率。

正式微信小游戏录制通过 `prepare_app_recording(..., wechat_game=True)` 选择，随后按原调用方式将准备结果传给 `collect_app_recording`。仅接受鸿蒙微信主包 `com.tencent.wechat`。单条 SmartPerf 流提供资源指标，进程范围随本次提交者证据记录。每个资源样本的 `metrics.fps` 描述游戏图层观测帧率，来源 `RenderService.wagame_buffer`、范围 `game_render_layer`。只有连续两次读取同一唯一可见图层，且当前缓冲保留上次缓冲的有序前缀时，才用新增记录对数除以实际的主机单调读间隔。开启 `include_fps` 时请求节奏约 1 Hz，最长有效窗口 8 秒，每个窗口最多交付一次，未交付超过 2 秒后作缺数。窗口原始分母与新增计数保存在 `metrics.fps.native_window`，独立读时钟见 `metric_timing.fps`。失去图层或连续性时留空。关闭 `include_fps` 时只采集宿主资源，跳过 RenderService 查询。公开样本只提供派生计数、时窗和范围，不保存图层名或时间对；Jank、帧间隔和帧尾保持缺数。

正式准备优先消费本适配器内同设备的单次提交者证据，否则只读查询可见图层。只有同一 BufferQueue 块的原始 `uniqueId` 与明确 `producerPid`，或当前独占短跟踪的精确队列事务链，才能与微信进程实例绑定。缺证据时选择唯一微信主进程并标记 `wechat_host_process_unattributed`，主进程歧义要求显式选择。样本的 `target.render_target` 提供 PID、进程名、来源和验证状态，`target.render_target_reason` 说明缺数原因。`target.recording_process_instance` 是会话内固定的启动实例标识。图层证据失效时撤销归属，进程实例待复核时进程值留空，确认实例变化时结束本次录制。

`HarmonyAdapter.bind_wechat_render_submitter(connect_key, *, stop_event=None, trace_capture=None)` 可显式准备一次可消费的证据。`trace_capture` 是本机可信调用方持有系统跟踪独占权后使用的可选同步采集回调，接收设备标识、`timeout_s`、`max_bytes` 和 `stop_event`，返回调用期间取得的完整 `CommandResult`。适配器门禁为 4 秒、12 MiB、最多 4 个微信候选实例，入场证据期限 30 秒。直接提交者字段可在采集中复核续期，单次跟踪证明到期后撤销绑定归属。默认正式入口只读 RenderService，系统跟踪由显式调用方管理。

项目运行时没有第三方 Python 依赖（仅标准库）：

```powershell
python -m unittest discover -s tests -p "test_*.py"
python -m compileall -q src tests tools
python tools/check_consistency.py
```

## 目录结构

```
src/perfcollectharmony/hdc.py     # HDC 唯一设备命令出口：工具发现、设备枚举与选择、文本级失败识别
src/perfcollectharmony/__init__.py # 包版本
src/perfcollectharmony/probe.py   # 只读能力探针与报告渲染
src/perfcollectharmony/sampling.py # SP_daemon 有界采集与原始 stdout
src/perfcollectharmony/parser.py   # 逐轮解析
src/perfcollectharmony/metrics.py  # 指标映射、单位与缺数原因
src/perfcollectharmony/data_health.py # 只读数据健康统计
src/perfcollectharmony/jsonl_writer.py # JSONL 原子落盘
src/perfcollectharmony/session.py # 短批次会话、停止与持续落盘
src/perfcollectharmony/report.py # Harmony JSONL 离线 HTML 报告适配
src/perfcollectharmony/controller.py # Web 共享的会话控制与状态
src/perfcollectharmony/catalog.py # 运行目录与报告只读索引
src/perfcollectharmony/web.py # 本机 Web API 与页面
src/perfcollectharmony/dashboard.py # 看板页面
tools/probe_harmony.py            # 仓库内入口
tools/collect_harmony.py          # 最小采集端入口
tools/export_report.py            # 离线报告入口
tools/run_collector.py             # 会话型采集入口
tools/serve_collector.py           # 已退役的独立采集页面入口，仅迁移提示
tools/dashboard.py                 # 已退役的独立历史页面入口，仅迁移提示
tools/check_consistency.py         # 版本、测试数与文档一致性检查
tools/build_contract_fixtures.py   # 可重复的离线 JSON 联调夹具（真实回放与模拟分离）
tools/build_bridge_fixtures.py     # 准备/失败/停止顺序的 synthetic 桥接夹具
tools/build_monitor_fixtures.py    # 中文名/TCP与芯片功耗关闭状态的离线夹具
tools/build_reliability_fixtures.py # 有界客户端契约、停止边界与现行联验夹具
tools/diagnostics/inspect_app_labels.py # 离线解析已保存的名称查询证据及资源引用原因
tools/analyze_batch_timing.py     # 离线分开分析源时间与主机命令间隙
tools/build_platform_fixtures.py  # 名称证据和批次时钟联验夹具，无UI依赖
tools/benchmarks/compare_batch_profiles.py # 离线比较N=10/5完整批次，拒绝覆盖
tools/build_hosted_fixtures.py    # 离线宿主绑定与小程序场景边界夹具，不执行HDC
tools/verify_hosted_history.py    # 只读导入公共接收器/历史HTTP，同步宿主采集离线联验
tools/diagnostics/analyze_target_failure.py # 只读分析已保存首批目标与源/主机时钟证据
tools/diagnostics/plan_pid_probe.py # 由已存真机help/ps生成PID专项计划，无设备执行选项
tools/research/analyze_testing_log.py # Testing已有产物的有界只读快照与转换日志分析
tools/native_stream.py          # 独立原生SP精确PID探针/有限增量采集，默认计划模式
tools/exercise_native_stream.py # 原生格式生产者经实际stream API与公共接收器离线联验
tools/capture_app_labels.py       # 默认计划模式；显式授权后单次保存bm原文
tools/replay_cadence.py            # 1/4/10Hz混合与突发回放、耗时/内存记录
src/perfcollectharmony/page_index.py # 历史分页稀疏索引与容量预算
src/perfcollectharmony/app_discovery.py # 运行中应用与前台状态解析
tools/verify.py                    # 本地与 CI 统一检查入口
tools/acceptance_harmony.py        # 准入记录模板、显式准备的批次验收及只读复评
tools/research/preview_incremental.py # 既有原文的离线分块设计验证
tools/validation/replay_harmony.py # 真实 raw 原文的 N0 批次事件离线回放
src/perfcollectharmony/core.py     # 不依赖文件、HTML、Web 的同步完整批次核心
src/perfcollectharmony/adapter.py  # 草案 v0.1 的显式平台事件薄映射
src/perfcollectharmony/failures.py # 机器可读失败分类与停止等待状态
src/perfcollectharmony/device_info.py # 可选型号/系统信息与显式展示缓存
src/perfcollectharmony/app_labels.py # 可选批量应用显示名与连接/语言/用户缓存
src/perfcollectharmony/app_catalog.py # 显式可见标签目录与运行身份并集及范围说明
src/perfcollectharmony/label_evidence.py # 版本化名称查询证据、耗时与前缀摘要
src/perfcollectharmony/batch_profiles.py # 默认十轮与显式可选五轮有限批次请求
src/perfcollectharmony/hosted_target.py # 明确选择宿主PID及调用方场景标记；小程序归属unknown
src/perfcollectharmony/target_response.py # 区分响应目标不匹配与身份缺失，不据此认定进程消失
src/perfcollectharmony/pid_probe.py # 显式PID探测计划/离线响应门禁，不发布正式样本
src/perfcollectharmony/testing_stream.py # Testing稀疏帧增量解析、PID/超时/停止预览门禁
src/perfcollectharmony/stream_capture.py # 原生SP逐轮校验/同步回执/失败保留已确认轮次
src/perfcollectharmony/process_selection.py # 手选准确PID/单次CPU-PSS快照/启动前刷新核验
src/perfcollectharmony/app_window.py # 普通App主进程有限CPU/PSS验证窗口
src/perfcollectharmony/recording_lifecycle.py # 本地ACK/停止/安全限额基础件及常规录制计划门禁
src/perfcollectharmony/raw_spool.py # 独占磁盘原文、分段校验及完整性清单
src/perfcollectharmony/owned_probe.py # 显式N60实验驱动与身份控制帧，独立于普通短测
src/perfcollectharmony/app_owned.py # Adapter受控普通App N60接线，公共事件及原文引用
src/perfcollectharmony/render_surface.py # RenderService 小游戏图层与原始时间对诊断
src/perfcollectharmony/wechat_game_fps.py # 微信小游戏录制的同图层缓冲窗口观测
src/perfcollectharmony/wechat_submitter.py # 微信小游戏提交者绑定与进程实例复核
tools/probe_owned_n60.py # N60实验入口与本机合成演练；无参数不访问设备
tools/replay_owned_library.py # 本机假管道到真实公共接收器的离线回放和可移植证据验证
src/perfcollectharmony/metric_assurance.py # 六类指标映射、归属证明与验证边界
src/perfcollectharmony/battery_power.py # 芯片功耗关闭声明，不采集或估算
src/perfcollectharmony/sampling_rates.py # 每指标报告间隔与未知探针频率分离
src/perfcollectharmony/observability.py # 每次调用隔离的停止/命令/finally 观察
src/perfcollectharmony/wireless.py # 纯 TCP 配置与发现快照评估，不建立连接
src/perfcollectharmony/replay.py   # 不访问设备的原文回放
src/perfcollectharmony/provenance.py # 本次来源证据与身份/时间契约
src/perfcollectharmony/diagnostics.py # 与采集历史隔离的有限首批响应诊断
src/perfcollectharmony/incremental.py # 不接入正式采集的离线增量原型
src/perfcollectharmony/acceptance.py # 定量证据复评，不自动认证支持范围
tools/build_distribution.py        # 白名单源码 ZIP 与 SHA-256 清单
start_probe.bat                   # 双击运行（优先用 uv，回退系统 Python）
tests/                            # 离线单元测试
tests/fixtures/                   # 真机样本节选与来源说明
docs-local/                       # 本地设计、复核与计划类文档（不入库）
```

## 参考事实（官方文档 + 真机帮助文本；与真机输出冲突时以真机为准）

- `SP_daemon` 由 **SmartPerf** 提供，**3.2 系统版本后预置**；参数包含
  `-N`（采集次数）/`-PKG`/`-PID`/`-OUT`/`-c`(CPU)/`-g`(GPU)/`-f`(FPS)/`-t`(温度)/`-p`(电流)/`-r`(ram, pss)/`-snapshot`。
  真机 `TestOS-1.0` 的帮助另有 `-net`（上行/下行流量）、`-nav`（页面导航）、
  `-threads`、`-start`/`-stop` 等；可用项以目标设备的实际帮助文本为准。
- `SP_daemon` 帮助中的 `-PKG … must add` 不表示必须同时填写 `-PKG` 和 `-PID`；指定目标时两者可二选一。具体采集项的参数要求仍以目标设备的实际帮助与输出为准。
- 官方 master 参数表**没有网络项**；但真机 `TestOS-1.0`（机型 `MODEL-B`）的
  `SP_daemon --help` 含 **`-net`**（上行/下行流量），且 `hidumper -h` 含 **`--net [pid]`**
  （指定 pid 时输出该进程流量）。两者均已在该真机上实测出数据。
- `SP_daemon` 的 CSV 默认写 `/data/local/tmp/data.csv`，**每次执行覆盖写入**。
- **真机实测（2026-09-24，`MODEL-B` / `TestOS-1.0` / `SP_daemon 1.1.0`）**：
  - 历史 `-PKG` 采集实测得到 `fps=45`。当前普通 App 有限采集使用 `-PID ... -f`，两种目标参数不能同时传入。
    `fpsJitters` 为逐帧间隔列表（单位 ns，实测约 22.19 ms 与 45 fps 自洽）。
  - `refreshrate` **随显示状态变化**（实测设备空闲 120、应用前台 60），不能当常量。
  - 网络量纲不同：`SP_daemon -net` 的 `networkUp`/`networkDown` 按 SmartPerf 文档为**整机速率（bytes/s）**，
    `hidumper --net <pid>` 的 `Received Bytes`/`Sent Bytes` 是**累计总量**，两者不可互相换算。
  - 值为 `NA` 表示**该指标在本次采集下不适用**（例如目标无子进程时全部 `child*` 字段为 NA），
    这与"设备不支持该能力"不是同一件事，解析时也不得当作 0。
  - 采样间隔实测**稳态 1.0 秒/轮**（`-N 30` 轮内 `timestamp` 差分均值 1000 ms，min 606、max 1396）；
    整轮另含启停开销（`-N 30` 共 31.8 秒、`-N 5` 共 6.9 秒；只采 `-f` 时 2.7 秒）。
  - 输出结构：每轮从 `order:0` 重新编号、逐行 `key=value`，**轮与轮之间只有一个空行**，
    末尾一行 `command exec finished!`，没有 START/END 标记（`-f -c -r -t -net` 组合每轮 196 行）。
  - 进程退出码不可信：`hidumper --help` 与 `hidumper: No such process: <pid>` 均返回退出码 0，
    失败必须靠文本识别（见 `src/perfcollectharmony/hdc.py` 的 `FAILURE_MARKERS`）。
- **HDC** 由 client / server / daemon 三部分组成，PC 侧服务端默认监听 **8710** 端口
  （环境变量 `OHOS_HDC_SERVER_PORT` 可改）；hdc 默认位于
  `DevEco Studio/sdk/default/openharmony/toolchains`。

历史看板每页加载 500 个样本，可用上一页/下一页浏览；范围和统计仅针对当前页，时间轴沿用整段起点。
分页接口首次读取校验整份记录，最多返回 1000 点；后续使用稀疏字节索引，文件变化后重新校验。
服务最多缓存 8 份分页索引、合计 4096 个定位点，每 500 个样本记录一次位置；超出预算的单份记录仍使用流式分页。
索引不缓存原始样本，报告状态独立刷新；完整 HTML 报告仍包含全部展示点。

采集结果与报告生成结果分别展示；报告失败时，新运行目录保留 `report_error.json`，
JSONL 的结束状态仍代表采集结果。重新导出成功后，历史页按已有 HTML 显示报告完成。
若磁盘也无法保存错误记录，实时状态和 CLI 提示该限制；CLI 遇报告失败仍返回退出码 2。
每批全部轮次通过时间戳和目标身份校验后才接纳样本；磁盘写入中断仍只保留已成功落盘的数据。

实时看板可选择每批 1–10 轮；状态显示本次轮数，停止后提示等待当前批次收口。
停止请求在设备信息准备期间到达时，不再启动首批采集；批次已经执行时会等待该批完成。

本机服务为最新 128 份历史记录缓存列表摘要，不缓存原始采集内容。
采集文件、HTML 或报告错误记录变化后重新读取；超过缓存容量的记录仍可查看。

历史页提供「下载 CSV」，导出整份记录而不是当前分页；服务使用临时文件，不改写采集目录。
CSV 为 UTF-8 BOM 长表，每个样本/指标一行，包含时间、目标、采集状态、数值、单位、来源、范围、版本、缺数原因和原字段。
数组值为 JSON 文本；缺数值为空，数值 0 保持为 0，未知单位仍写 unknown。类似公式的文本单元格加单引号，原文仍以 JSONL 为准。
CLI 的 CSV 默认文件名为 capture.csv；先完整生成再发布，已存在时拒绝覆盖，导出期间源文件变化则拒绝发布。

本地完整检查：`python tools/verify.py --require-js`（需要 Node 执行看板回归，跳过测试会失败）。
不带 `--require-js` 时允许缺少 Node 的离线 Python 检查，输出明确列出跳过数量。
Windows CI 配置复用该入口，在 Python 3.10/3.12/3.14 与 Node 22 下检查编译、测试和元数据；工作流不执行设备采集或打包发布。

程序接入使用 `HarmonyAdapter.describe/discover/preflight/apps/collect`；发现、预检和应用列表与采集分开，设备必须显式选择。
`describe()` 不访问设备，返回指标来源/单位/范围、失败分类、批次上限、刷新方式与停止边界；无法证明的能力或时限为 unknown/null。
`HarmonyAdapter.bounded(hdc_path, output_budget_bytes=2097152)` 显式选择有界传输：stdout/stderr 合计保留至字节预算，超预算或不完整原文不接纳为有效批次。
该入口使用非阻塞读取、无后台读取线程，超时终止并等待本地子进程；原文前缀哈希、实际观察字节数及不完整原因分别记录，未读原文总长度/完整哈希为 unknown。
普通 `HdcClient(hdc_path)` 保留旧传输方式；`describe().transport_limits.bounded_transport_enabled` 区分实际选择。
单事件编码 JSON 上限为 8 MiB，超过即失败，不裁剪样本或证据。同步 emit 负责背压，emit 拒绝或异常向上传播，finally 清理完成前不发成功终态。
停止仍在同步命令和完整批次之间协作，采集命令超时为 `max(60, rounds*2+30)` 秒；本地进程回收不证明远端资源已清理。
离线夹具生成器覆盖完整事件原样重传；仅相同序号且事件内容完全一致属于 duplicate，新序号复用批次 ID、同序号内容冲突及源时间倒退均为拒绝输入。

准备接口的 `evidence` 为命令名到 CommandResult 的映射，保留原始返回；无返回结果时保留失败与缺失原因。
`preflight(..., include_metadata=True)` 可额外读取型号/系统，只用于显式选择的设备；transport 仅使用 HDC 列表明报值，物理设备身份保持 unknown。
`DeviceInfoCache` 是调用方显式持有的限量展示缓存，要求连接 scope；每次预检仍重新枚举，失联使对应缓存失效，采集版本/进程实例不复用它。
`collect(..., observation=CaptureObservation())` 可记录停止请求、后端观察、命令完成、finally 及即将返回的时刻；emit 失败时外部记录对象仍可读，平台自己的返回/持久化时间单独记录。
纯内存 TCP 端点与快照评估只检查已提供的发现结果，不扫描网络、不建立连接或配对，不证明 Wi-Fi 或零售机无线能力。

`apps(..., include_labels=True, connection_scope=..., language_scope=..., user_scope=...)` 显式选择一次批量 label 查询；默认关闭，包名始终保留，缺名显示包名并附原因，不逐应用发重命令。
名称返回使用独立的只读身份校验，支持设备实际返回的数字开头包名段；不复用或放宽采集命令的包名规则。已保存的318条真实标签响应离线复核全部解析，微信名称为“微信”；资源引用/ID仍保留缺数原因，不猜名称。
显式 `include_installed=True`（要求 `include_labels=True`）可复用同次完整bm标签目录与运行列表合并，包含未命名资源项；新增项无PID且 `running=False`，运行项保留原PID/前后台状态。`listing_scope`、目录/运行数量及降级原因明确返回；这仅代表设备可见目录。默认False保持内部运行列表流程，采集身份不支持项可显示但不因此放宽命令校验。
每个样本的 `metric_timing` 区分请求间隔、实际报告间隔和未知的底层探针间隔；十点整批发布不等于连续实时，默认/最高实时Hz没有设备证据时为 null。
新增芯片功耗项已关闭：没有普通调试权限下的直接芯片计数器证据，不采集或估算功耗，不申请特权。已有 `power_battery_pct` 仅为电量百分比，温度、电量与历史兼容功能保留。
`TcpConnector` 默认关闭；显式启用后使用有界 client 连接指定端点并核对已列目标，不切换设备模式、不配对/扫描/自动重连、不回退 USB；取消/超时后连接状态可未知，新采集使用新会话。


实时看板提供「读取设备与运行中应用」：列出 HDC 设备、点分隔包名的运行中进程及 PID。
单个可自动选择设备可填入设备标识；多个设备需要选择。前台识别使用页面 ability 状态，无法识别时明确提示。
仅在包名为空且恰有一个前台应用时自动填写；保留手工包名，子进程名不作为包名目标。
列表不是已安装应用清单，查询失败可继续手工输入；历史模式不访问设备。


源码 ZIP：`python tools/build_distribution.py --out PerfCollectHarmony.zip`。
ZIP 包含源码、启动脚本、公开文档、离线测试与指定夹具，附逐文件 SHA-256 清单；不包含采集数据、本地设计文档、Git 或机器配置。
解压后的 `PerfCollectHarmony` 目录保留探针与诊断 CLI、后端库及退役入口提示；日常界面使用公共工作台。诊断运行仍需 Python 3.10+ 或 uv，设备操作另需 HDC。
输出文件已存在时拒绝覆盖；相同输入生成相同 ZIP。该工具生成当前文件内容，不执行提交、推送或发布。


本服务当前采集记录的列表摘要复用控制器已同步落盘的进度，不反复扫描活动 JSONL。
活动摘要不写入文件校验缓存；结束后重新读取文件。其他服务的数据目录仍按文件读取。


2026-10-08 同一 MODEL-B / TestOS-1.0、目标应用大厅静置长测：1520 点、样本跨度 30 分 26.7 秒、正常停止和报告完成。
每批 10 轮，间隔中位数 1002 ms，151 个超两倍中位数的间隙均为批次边界，最大 3565 ms；整体不是无间隙 1 Hz。
6 个展示指标均有 1520 个有效值；原始重解析、历史分页、HTML 下载和 293360 行 CSV 内容核对一致。
本服务活动列表改进另经 20 点真机短采集通过；以上是单设备单场景证据。

会话型入口 `run_collector.py` / Web 的新记录使用 `harmony-raw-v2` 语义契约：本次 HDC 版本、
SP_daemon `--version` 与帮助原文保存在 meta，指标使用本次可识别版本；失败或格式不明时保留 unknown 和原因。
帮助项仅作能力线索，不能证明零售机增量刷出或设备端清理。旧 JSONL 保持原样，不补写来源版本。
FPS/帧间隔和网络归属为 unknown；CPU 百分比分母为 unknown；温度仅保留原值并标明独立校验缺失。
CSV 原列名和原单位保持不变，语义与置信边界以同份 JSONL 的 metric_contract 为准。

新会话在每批结束后尝试读取 boot_id 与 `/proc/<pid>/stat` 启动 tick，记录可得性与原文。
已知实例发生变化或标识读取失效时拒绝当前整批并停止；初始读不到时明确仅有 PID/包名保护。
批内实例复用、图层归属均无保证。样本 timestamp 仍来自设备；主机接收时间是完整命令返回时刻，不能当逐点到达或采样时刻。
发布时刻仅在 fsync 后的进度回调中观测，JSONL 对应字段为 null；未建立设备/主机时钟映射。

首批响应在解析前保存到输出目录的同级 `<输出目录名>-diagnostics`，默认 `collector/output-diagnostics`。
正常历史不扫描此目录。响应保留每个流最多 128 KiB，文件上限 2 MiB；超预算明确标截断并记录完整文本 SHA-256。
每次尝试另有 accepted/failed 校验结果；accepted 只代表首批校验，不表示采集完成。诊断不含伪有效样本，磁盘保存失败时不接纳首批。

`python tools/acceptance_harmony.py plan --out plan.json` 生成两个设备/系统组合、每组三次长测和人工故障/准确性案例模板。
`review --capture <capture.jsonl> --out review.json` 只读复评，缺少呈现/时钟映射/清理证据时保持 unknown，整体不自动判定 D1。
`run` 需要显式 `--device-ready`、设备、包名、场景和一个全新输出目录，执行有限批次验收，不安装、重启应用或主动断连。
离线 `tools/research/preview_incremental.py` 仅重放既有原文，输出暂定轮次和 accepted_samples=0，不启用设备持续采集。

程序化采集使用 `core.collect_core(client, CaptureRequest(...), emit, stop_event)`；核心不创建输出目录，
通过同步事件交给调用方，完整批次全部校验后才发出 sample_batch。emit 抛异常或返回 False 时终止，调用方负责持久化与背压。
`adapter.HarmonyAdapter.describe()` 不访问设备，`collect()` 显式映射草案事件，标明 harmonyos、未知语义和批次时间。
旧会话型 CLI/Web 和定轮数 CLI 复用同一个核心；各自保留原 JSONL/报告包装。同步 HDC 调用中的停止仍可能等待超时，不保证远端立即清理。
本地回放示例（包名使用占位值）：`python tools/replay_harmony.py --input tests/fixtures/real_sp_daemon_last2.txt --package com.example.game --session-id replay-1 --out replay.jsonl`。
该回放无手机操作，也不把回放接收时间或生成的校验轮数冒充原始采集事实；完整映射预期在 `tests/fixtures/real_adapter_last2_expected.json`。
