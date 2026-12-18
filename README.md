# 自研 PerfCollect 采集器（FPS / CPU / 内存 / 网络 / 温度）

微信小游戏真机性能采集工具。Windows + USB / 无线ADB安卓真机采集，数据本地 JSONL 落盘，**不传云端**。

> 📖 **指标详解与使用说明**见同目录 `指标说明.md`（FPS/Jank/帧时间/CPU/PSS 与 PerfDog Memory 区别/网络/温度等逐项说明 + 异常排查 + 测试场景建议）。

## 源码目录

双击项目根目录的 `PerfCollect.exe` 启动工作台。配置和本机缓存保留在 `collector/`，历史数据从 `collector/output/` 读取。

| 功能 | 源码位置 |
|---|---|
| 桌面、命令行与独立历史服务 | `collector/desktop.py`、`collector/main.py`、`collector/history_service.py` |
| 中台 | `collector/perfcollect/` 下的工作台、平台适配、采集、指标、存储、历史、导出与设备信息模块 |
| Android | `platforms/android/src/perfcollectandroid/`，设备端探针在 `platforms/android/probes/` |
| iOS、HarmonyOS | `platforms/ios/src/perfcollectios/`、`platforms/harmonyos/src/perfcollectharmony/` |
| 公共页面与图表 | `web/index.html`、`web/report.html`、`web/assets/` |
| 开发与验证 | `tools/` 为工程工具，`tests/` 为跨端验收，各平台另有独立测试。用户分发包不含测试目录。 |

Android 的 `collector/android_*.py` 保留旧导入入口。iOS 使用显式配置的开发路径时，该路径优先。

设备别名可以保存在本机 `collector/device_models.local.json`（JSON 对象，型号代码映射到显示名）；设备返回的市场名优先，缺少别名时显示型号。真机录制用于本地回归。发布前可运行 `python tools/check_public_inputs.py --staged` 检查暂存内容，或用 `--zip` 检查分发包。本机隐私词表位于 `docs-local/privacy-review/private-terms.json`，格式为 JSON 字符串数组。

## 获取

Windows 10/11 x64 日常使用请双击 `PerfCollect.exe`：独立采集窗口不显示控制台。首次使用先选择被测系统或「仅工作台」，点击「一键准备环境」后才会联网准备缺少的 uv、专用 Python 3.12 环境及锁定版本的窗口/导出依赖；缺少 WebView2 时校验微软官方安装程序签名后准备运行时。运行环境保存在当前用户的 `%LOCALAPPDATA%\PerfCollect\runtimes`，准备完成后可离线复用，不修改系统 PATH 或已有 iOS/Android 环境。浏览器模式可从项目根目录运行 `python collector/main.py --web`。

分发包无需预装 uv、Python 或手机开发工具。首次选择 Android、鸿蒙或 iOS 后，工作台和所选系统共用一次确认。已有工具优先复用。选择「仅工作台」可直接进入工作台看历史，以后切换到缺少工具的系统时再点击「一键准备环境」。iOS 无线环境只在选择准备无线连接时按需安装。设备驱动、调试授权和信任操作仍需就绪。网络受限时可参见[新电脑首次连接](使用教程-保姆级.md#新电脑首次连接手机)。

已准备环境且依赖锁匹配时，EXE 直接启动窗口程序，跳过重复的 PowerShell 准备流程；`PerfCollect.exe --prepare` 可重新检查环境后启动。窗口在鼠标所在屏幕的可用区域居中，网页加载期间显示原生转圈动画，准备页就绪后自动撤掉。

未采集时关闭窗口会静默释放本地服务；正在采集或保存时等待收尾再退出。窗口内“历史报告”打开系统浏览器，由独立本地服务提供，采集窗口退出不影响历史浏览、改名和导出。最后一个历史页签关闭后约30秒释放历史服务；浏览器异常退出时，心跳超时约3分钟后释放。刷新或仍有其他历史页签时保持服务。启动日志位于 `%LOCALAPPDATA%\PerfCollect\desktop`。

`PerfCollect.exe` 与启动器源码一同入库，使用者无需 LLVM。重建需要同一 LLVM 目录中的 `clang.exe`、`lld-link.exe` 和 `llvm-rc.exe`；CI 实际重建并校验无控制台的原生 x64 PE。打包直接使用仓内 EXE 并包含启动依赖，不自动构建或发布。源码副本缺少 EXE 时，可用上述构建工具重建。

**方式 A：拿分发包（zip，推荐给不写代码的同事）**
1. 向维护者要最新分发包 `perfcollect-cn-<版本>-<日期>.zip`（由 `make_zip.bat` 生成）
2. 解压到任意路径（**建议英文路径**，例如 `D:\perfcollect`）→ 双击 `PerfCollect.exe`
3. 首次启动需要联网准备桌面运行环境；包内 `先读我-使用说明.md` 有 3 步上手

**方式 B：源码运行（开发者）**
```bash
git clone https://github.com/Darcy79/perfcollect-spark-darcy.git
cd perfcollect-spark-darcy
# 双击 PerfCollect.exe（自动准备桌面运行环境）；或：
cd collector && uv run --no-project python main.py --web
```

> 仓库为**公开**：可直接 `clone`，也可从 Releases 下载分发包。

> `PerfCollect.exe` 是原生 x64 窗口启动器，需与同目录的 Python 采集服务和网页资源配合使用。重建需要 LLVM 的 `clang.exe`、`lld-link.exe` 和 `llvm-rc.exe`，可执行 `powershell -NoProfile -ExecutionPolicy Bypass -File tools/build_desktop_launcher.ps1 -LlvmBin "LLVM的bin目录"`。运行 `PerfCollect.exe --diagnose` 可检查启动依赖，结果保存在本机 `docs-local/desktop-launcher-diagnostic.log`。
> 生成分发包：项目根目录双击 `make_zip.bat`（或 `python tools/make_zip.py`），输出在 `share/`。
> **分发包从 Releases 下载**：在 [最新发布](https://github.com/Darcy79/perfcollect-spark-darcy/releases/latest) 选择附件中的 `perfcollect-cn-*.zip`。发布由维护者手动触发，不是每次推 `main` 都发。

## iOS公共工作台启动（源码环境）

持续多指标采集通过 CoreProfile 系统图形事件计算 FPS、Jank、BigJank、Stutter，普通 App 和微信小游戏共用。选择微信即可直接开始，手机保持小游戏在前台；不需选择进程或小游戏场景。CPU、内存和进程网络归应用主进程。四项帧指标不声明小游戏独占或实际呈现归属，新报告可用有效系统图形间隔计算帧时间 P95、1% Low 和 5% Low。Sysmon 提供 CPU、物理占用等内存指标，Graphics 提供设备 GPU，Networking 提供进程网络计数；速率按同一进程的字节差除以实际间隔计算，起始点、计数回退和长缺口不计算速率。Jank/BigJank 汇总求和，FPS/Stutter 按设备窗口时长加权，Stutter 图表显示百分比、原始导出保留比值。旧 Activity 进程图形对象报告兼容读取。历史图表先读取报告，完整原始证据可点击“校验原始证据”单独检查，导出仍执行原有校验。设备实际返回的运行内存以 GiB 展示；iOS 未返回容量时可按精确硬件型号匹配公开规格，显示 GB（型号标称），不会写入实测容量字段。规格表仅收录有来源的型号，未知型号不推测；当前容量来源为 [iFixit 拆解](https://www.ifixit.com/News/100693/more-modular-than-ever-before-iphone-16-pro-and-pro-max-teardown)。

公共启动器优先使用显式指定的 `PERFCOLLECT_IOS_PYTHON`。使用默认源码时，也支持已准备的用户级环境 `%LOCALAPPDATA%\PerfCollect\runtimes\ios-py312`，其 `ready.sha256` 保存已安装且验证通过的依赖锁文件 SHA-256。没有该标记时使用仓内 `platforms/ios/.venv-ios`。指定 `PERFCOLLECT_IOS_SOURCE` 可切换后端源码。没有配置或准备 iOS 环境时，公共启动器使用 uv。工作台和采集 worker 使用同一解释器。

正式启动器默认使用手动停止模式，公共准备页选择应用后开始，在采集页点击停止并保存；设备断连、来源超时或达到存储保护上限时会结束并记录原因。指标范围与算法可在图卡“？”中查看。选择 iOS 后校验环境。单独执行 `powershell -NoProfile -ExecutionPolicy Bypass -File tools/start_ios_workspace.ps1 -CheckOnly` 可核对解释器和静态依赖，无需连接手机。

iOS 持续多指标录制默认逐点保存观测摘要、目标身份、指标、原生时间窗及确认记录。四个来源默认共用最多 4 MiB 的原文窗口，正常收尾时写入本机归档；进程被强制终止时可能没有这个窗口。交付记录引用已持久化的指标投影，避免重复保存完整点；历史读取兼容旧版完整点记录。历史曲线不依赖已淘汰的原文。需要完整原文诊断时，在启动公共工作台前将环境变量 `PERFCOLLECT_IOS_RECORDING_MODE` 设为 `diagnostic`；取消该变量即可恢复常规录制。此开关不改变采样频率。

## 鸿蒙小程序专项诊断（源码环境）

执行 `uv run --no-project python collector/harmony_scenario_probe.py`，使用仓内 `platforms/harmonyos` 源码或 `PERFCOLLECT_HARMONY_SOURCE` 配置及HDC。先停止其他性能采集，再按页面保存手机场景快照。此入口仅收集进程/窗口证据及显式PID单轮诊断，输出位于 `docs-local/harmony-scenario-*`，不生成正式小程序性能报告。

鸿蒙普通 App 默认手动开始、手动停止，不再固定60轮结束。安全上限为1小时、3600点、64 MiB原文、8192个原文片段或4 MiB索引，达到任一上限结束；连续10秒无数据会报告异常。单条 PID 命令请求 CPU、PSS/堆内存、FPS、帧间隔、温度、整机网络和 GPU；设置 `PERFCOLLECT_HARMONY_TEMPERATURE`、`PERFCOLLECT_HARMONY_FPS`、`PERFCOLLECT_HARMONY_NETWORK` 或 `PERFCOLLECT_HARMONY_GPU` 为 `0` 可关闭对应项。内存按源 kB ÷ 1024 显示 MB，原始数据保留源值和单位。Jank / BigJank 按有效帧间隔 ≥100ms / ≥300ms 计数，后者包含在前者中；不同系统算法不可直接等同。FPS 来源为 SmartPerf，不据此声明小游戏或图层独占归属。

鸿蒙应用列表合并设备本次返回的名称目录与运行列表，不仅限于当前运行应用。未运行项会明确标记；请先在手机打开应用，再点击「重新探测」，观察到主进程后才能开始。目录不可用时页面说明本次仅返回运行中应用；目录中的身份格式暂不支持采集的条目会标明并禁用选择，目录可见不代表已经具备采集条件。

## 5 分钟上手

| 步骤 | 操作 | 成功标志 |
|---|---|---|
| 1. 安装 | 拿分发包 zip 解压（或 clone 源码双击 `PerfCollect.exe`） | — |
| 2. 启动 | 双击 `PerfCollect.exe`，无需提前连接手机 | 独立窗口打开采集准备页面 |
| 3. 准备 | 按页面提示连USB并授权，选USB或一键转无线；选择App或微信小游戏实例，点开始采集 | 页面显示「采集中」 |
| 4. 看板 | 采集窗口看实时曲线；顶部下拉可热切换被测应用 | FPS/CPU/内存曲线在动，状态栏"采集中" |
| 4.1 场景打点 | 采集开始即进入 Label1；需要切换场景时点击一次 `＋ 分段` | 自动进入下一 Label 并换色；点击任意 Label 色块可改名 |
| 5. 停止 | 看板点「⏹ 停止采集」；关闭窗口也会先停止并保存 | 报告保存完成 |
| 6. 报告在哪 | 状态栏"数据:"一行有目录：`collector/output/android/<时间戳>/`（JSONL + HTML + CSV）；点击“历史报告”回看 | 双击 HTML 即看完整报告 |

> 报告顶部若出现**告警横幅**（如"疑似采错进程"），先读 `指标说明.md`「十、数据健全性自检」按指引处理，再决定数据是否可用。
> 换了一台新手机？按 `devices.md` 的「换机验收步骤」先跑 30 秒验证。

## 在看板中准备采集与无线连接

双击现有 `PerfCollect.exe`，即使没有连接手机也会先打开实时看板；历史报告可直接查看。

1. 用USB连接手机。首次使用打开开发者选项中的USB调试，并在手机上允许电脑调试；页面自动刷新设备状态。仅一台在线手机时自动选中，多台时明确选择。
2. 选择“USB 有线”并点击“继续选择应用”；或选择“Wi-Fi 无线”，未就绪时点击“准备无线连接”，已有无线连接可直接继续。工具自动获取地址、建立连接并核对设备身份；显示“无线已连接，可以拔掉USB线”后再拔线，无需输入IP、端口或配对码。
3. 在页面选择普通App或微信小游戏。微信仍需确认候选AppBrand实例；普通App自动解析主进程。点击“开始采集”后才创建采集记录。
4. 停止后等待保存完成，页面保留当前曲线；点击“准备下一次采集”才返回准备。准备目标时可以点击“更改连接”，采集中不切换连接。

USB引导的无线方式使用传统TCP ADB，**通信不加密，仅用于可信且可互通的局域网**；电脑可以有线接入同一路由器。手机系统或网络策略可能禁止连接；失败时保留USB线，按页面提示操作或继续用USB。开启的TCP调试可能持续到手机重启或显式关闭，停止采集不等于关闭手机的网络调试端口。

**无线ADB通信会计入整机网络流量，不能将曲线当作纯游戏流量。** 看板及新报告标注连接方式；旧报告不推断。断线时不自动切到其他连接，也不能补回断线数据。手机实际开销和稳定性按设备实测验收。

普通命令行自动采集可使用 `--web --auto --serial 完整设备标识`，保留原来的设备先决条件。已用外部ADB建立的无线连接也可在网页选择；本工具的无线入口统一为网页USB引导方式，不提供独立终端菜单。[Android官方无线连接说明](https://developer.android.com/tools/adb#connect-to-a-device-over-wi-fi)。

## 逐次采样数据

v112 在每份报告目录中额外生成同主干的 `*.samples.jsonl`。它保存五类指标的每次
采样结果，以及 SurfaceFlinger 通道可获得的原始呈现时间戳和帧间隔；主 JSONL、
CSV 和 HTML 继续使用原有统计口径。历史看板不会将旁车列成报告，下载报告 ZIP 会包含它。

旁车独立使用 schema v1，纳秒字段为十进制字符串；主机查询时间与设备帧时间属于
不同时间域，`device_to_host_anchor=null` 表示尚无时钟校准。`buffer_no_overlap`
表示前后缓冲无交集，不能据此推算丢帧数；`omitted_frames` 仅统计批次容量截断。
停止记录中的 `unfinished_workers` 非空表示有查询未在停止等待预算内完成。
分析程序可用 `collector/perfcollect/storage/sample_recording.py` 的 `iter_samples()` 逐条读取。

当前回归基线：Python 636 项、JS 320 断言，前端资源 v116。

FPS保持2Hz SurfaceFlinger查询，默认优先使用内置C FPS设备探针；设备不支持、部署失败或流异常时自动回退优化后的专用ADB shell，长连接协议标记使用内置echo；长连接异常再回退逐次查询。`--fps-query-mode persistent`可强制使用长连接，`--fps-query-mode oneshot`可使用原查询方式。CPU默认C探针2Hz，主报告和实时绘图默认约2Hz。

`--fps-query-mode probe`为默认模式，按设备ABI选择内置C FPS设备探针（API26+ ARM64/ARMv7），`--fps-probe PATH`指定自研ARM ELF。它在设备端按FPS配置周期查询原SurfaceFlinger接口，以可逆增量响应减少重复传输；FPS/Jank/帧时间算法不变。不可用或流异常时回退长连接查询，样本的`query_transport`与`query_transport_reason`记录实际方式及原因；CPU与绘图配置独立。探针旁车保存设备查询时间及握手锚点，不能据此将SF时钟与CPU精确对齐。

实时看板保留最近600个报告点（默认2Hz时约5分钟），按序号去重；服务端每0.5秒合并推送，
页面直接绘制新批次，避免二次等待。采样周期与绘图周期互相独立。缺数区间断线显示，
主动暂停会单独注明，仍如实计入无值点，且不作为设备断连触发退避。原始CPU/逐帧数据仍保存在旁车中，实时图使用原有报告点口径。

CPU默认按设备ABI启用内置C探针（2Hz），支持API26+的ARM64/ARMv7；
C探针无需启动ART。`--probe-interval`控制CPU周期，其他指标和报告周期独立。
显式关闭探针或探针失败时使用查询后端。

## 独立采样周期

`--interval` 控制主循环报告汇总周期。各指标线程周期可另用只读 JSON 文件设置，
例如 `sampling.json` 内容为 `{"cpu": 0.5}`，在 collector 目录运行：

```powershell
uv run --no-project python main.py --web --sampling-config sampling.json
```

未指定的指标沿用默认值：FPS 0.5s、CPU/网络 1s、内存/温度 2s。查询后端允许
CPU 0.5–60s、FPS 0.5–60s、网络 1–60s、内存/温度 2–60s；配置不写回本机目标文件。
低于 1s 的 CPU 查询属于实验性设置，实际周期和采集开销需要按设备测量。
生效设置保存在两个 JSONL 的 meta；`/api/status` 的 `sampling_runtime` 和旁车
`capture_end` 保存实际周期/耗时累计值及最大值、样本数、发布数和执行超预算次数。
`period_total_s / period_count` 可计算平均实际周期；执行超预算次数不等同于丢样本数。

## CPU设备端探针

普通命令和 `PerfCollect.exe` 默认按手机ABI选择内置C探针，周期0.5秒（2Hz）。
支持Android API26+的ARM64/ARMv7；不支持的设备、缺失产物或部署/读取失败自动使用CPU查询，默认周期1秒。
FPS仍每0.5秒查询，网络每1秒、内存/温度每2秒；主报告和实时看板默认约0.5秒产生新点。显式`--interval`或配置中的周期仍优先生效。
CPU全部2Hz原始记录保存在采样旁车，不会因看板低频更新而丢弃。

```powershell
# 在collector目录运行；默认C探针2Hz
uv run --no-project python main.py --web
# 显式关闭探针，使用原CPU查询方式
uv run --no-project python main.py --web --no-cpu-probe
# 改为C探针1Hz
uv run --no-project python main.py --web --probe-interval 1
# 显式选择本项目构建的DEX或ARM ELF
uv run --no-project python main.py --web --cpu-probe <产物路径>
```

自研源码为 `platforms/android/probes/src/perfcollect_cpu_probe.c`，内置正式产物位于
`platforms/android/probes/bin/`，随源码/zip提供。使用官方NDK r30构建，运行端不需要NDK或JDK：

```powershell
# 在项目根运行，两个ABI分别构建；正式构建不要传--test-root
uv run --no-project python platforms/android/probes/build_native_cpu_probe.py --ndk "<NDK目录>" --abi arm64-v8a --output platforms/android/probes/bin/perfcollect_cpu_arm64-v8a.elf
uv run --no-project python platforms/android/probes/build_native_cpu_probe.py --ndk "<NDK目录>" --abi armeabi-v7a --output platforms/android/probes/bin/perfcollect_cpu_armeabi-v7a.elf
```

Java对照源码和构建脚本仍保留，需JDK及Android SDK Build Tools，不默认提供DEX。
C探针以ADB shell身份执行，Java探针通过app_process运行；不安装APK、不注入被测应用。
仅CPU通道使用探针。`/api/status` 的 `cpu_backend.active` 显示实际后端，`reason` 显示回退原因；
两个JSONL的meta记录请求配置。请求配置不代表探针已成功运行。

部署目录为 `/data/local/tmp/perfcollect_cpu_<随机标识>`，仅清理自身产物和目录。
正常退出或主机输入关闭时停止，心跳失联5秒自退；断连时无法立即确认清理结果。
设备单调时间、原始计数器和粗略锚点保存在旁车，锚点不代表与帧时间精确同步。
此前主力机同场景短测旧版C4Hz探针自身约0.41%单核CPU、0.58MiB PSS；这些不包含其他指标和ADB开销，
不代表所有机型或长时间运行的成本。

## 一键启动（不用记命令）

| 文件 | 作用 |
|---|---|
| `PerfCollect.exe` | **统一入口**：先打开准备页，可连接手机采集，也可直接新标签查看历史报告；无需提前连接手机，8080占用时自动换端口 |

> 首次使用在准备页确认后联网安装，之后复用本机缓存。

## 输出结构（每次采集一个独立文件夹）

**新 Android 采集在 `output/android/` 下自动新建按采集时间命名的文件夹**；在历史看板改名后，目录变为
`<名称>_<采集时间戳>`。目录内部文件名保持不变：

```
collector/output/
├── android/
│   └── 20261014_120000/               ← 新 Android 采集目录
│       ├── perfcollect_20261014_120000.jsonl
│       ├── perfcollect_20261014_120000.samples.jsonl
│       ├── perfcollect_20261014_120000.csv
│       ├── perfcollect_20261014_120000.html
│       └── ...                      ← 可选日志、诊断、Label 旁车
└── 20260812_164653/                  ← 旧报告原位保留，历史页兼容读取
```

输出目录由公共存储模块按平台分区，当前采集入口使用 `android`；新主 JSONL 的 meta 包含 `platform="android"`。`--output` 指定的是共同根目录，旧报告不搬迁，改名保留所在平台目录。

- **HTML 报告**：采集结束**自动生成**，ECharts 已内联，双击即看，可任意拷贝分享
- **CSV 表格**：采集结束默认自动生成，复用手工导出的列定义；`--no-csv` 关闭自动生成，仍可事后手工导出
- **看板历史**：实时看板的历史报告页按采集时间戳排序；改名移动目录并保留内部文件名，采集中不可改名
- **报告定位与下载**：历史详情及列表 📄 打开的新页签均可定位本机目录或下载单份报告 ZIP；旧 HTML 在看板中打开时也会显示这些操作且原文件不变，单独拷走后仍能离线看图
- **场景 Label**：独立保存在 `*.annotations.json`，不进入指标统计；每次点击自动结束上一段、开始下一颜色，实时、历史与自包含报告以独立紧凑时间条同步显示，不遮挡性能曲线；历史页时间条会随全局拖动窗口裁剪和重排
- **崩溃诊断**：所有被测应用都会监听明确的 Java/Native 崩溃、ANR 与系统低内存回收证据；结构化事件写入 `*.events.jsonl`，出现诊断事件时另存易读的 `*.crash.log`。单纯进程消失只记为“原因待日志确认”，不会直接误判为闪退
- 想找某次数据：按采集时间找到对应文件夹即可，不会丢

## 环境要求

| 项 | 要求 |
|---|---|
| 系统 | Windows |
| 手机 | 安卓真机，开启 **USB 调试**（设置 → 开发者选项 → USB 调试），USB 数据线连接 |
| Python | 装了 Python 3.8+ 用 `python main.py`；**没装 Python 也能跑**（用 `uv`，见下） |
| adb | Android SDK Platform-Tools，需让命令行能认到 `adb` |

### 让命令行认到 adb（选一种，做一次就行）

**方法 A（最省事）：把 adb 三个文件复制到系统目录**
1. 打开文件夹 `C:\platform-tools`（资源管理器地址栏输入 `C:\platform-tools` 回车）
2. 选中 `adb.exe`、`AdbWinApi.dll`、`AdbWinUsbApi.dll` 三个文件 → 复制
3. 粘贴到 `C:\Windows\System32`（地址栏输入 `C:\Windows\System32` 回车；弹"需要管理员权限"点"继续"）
4. 验证：新开命令行输入 `adb version`，有版本号即成功

> 没有 `C:\platform-tools` 的话：下载 https://dl.google.com/android/repository/platform-tools-latest-windows.zip 解压后得到该文件夹，再按上面做。

**方法 B（标准做法）：配置 PATH 环境变量**
1. Win 键搜索"环境变量" → 编辑系统环境变量 → 右下角"环境变量"
2. 用户变量 Path → 编辑 → 新建 → 填 `C:\platform-tools` → 一路确定
3. 重开命令行，`adb version` 验证

### 没有 Python？用 uv 零安装运行

命令行输入 `uv --version`，有版本号就说明可以用 uv 直接跑（uv 会自动下载 Python，无需安装）：

```bash
uv run --no-project python main.py
```

第一次运行会显示 Downloading cpython…（下载约 1 分钟），之后就正常了。

## 快速开始（保姆级）

1. **手机连接电脑**：USB 数据线连上，手机解锁后弹窗选"允许 USB 调试"并勾选"始终允许"。命令行验证：`adb devices` → 应看到 `XXXXXXX  device`（结尾是 `device` 才成功）。
2. **手机打开游戏**：微信 → 进入被测小游戏 → 停在游戏主界面。⚠️ 保持前台，别退回桌面、别锁屏。
3. **运行采集器**：打开 `collector` 文件夹，在**地址栏**输入 `cmd` 回车（会直接弹出定位到该目录的命令行），然后：
   - 装了 Python：`python main.py`
   - 没装 Python：`uv run --no-project python main.py`
   
   看到类似下面就是成功了（让它跑 1~2 分钟，游戏里做点操作）：
   ```
   [+] 已连接设备: [设备序列号已省略]
   [+] 目标进程: com.tencent.mm（匹配 appbrand） pid=xxxx
   [*] 开始采集...
   [12:00:01] FPS=60 Jank%=0 CPU总%=12.3 CPU进程%=8.5 PSS=234567kB
   ```
   使用 `PerfCollect.exe` 的实时看板时：微信小游戏仍需在启动向导中确认具体
   `appbrand` 进程；测普通 APK 时直接在“被测应用”下拉选择对应应用，确认应用后即可
   点击“开始采集”，工具会按包名自动解析其主进程。
4. **停止**：按 **Ctrl + C** 一次（或在看板点「⏹ 停止采集」）。
5. **结果文件**：`collector\output\android\<时间戳>\` 文件夹——内含 jsonl 原始数据与自动生成的自包含 HTML 报告；若发生崩溃、ANR、系统回收或进程退出，还会留下 `*.events.jsonl` / `*.crash.log` 诊断旁车；看板历史报告页也可直接打开。

- 默认每 **0.5 秒**落盘一个报告点；CPU C探针原始采样2Hz，FPS C探针2Hz，回退与独立指标周期见上文。jsonl首行为meta事件（核数/进程名/设备信息），事件行不参与统计。

## 导出报告（JSONL → HTML / Excel / CSV）

采集数据可导出为多种格式，**HTML 为自包含单文件**（ECharts 已内联，双击即看，可任意拷贝分享）：

```bash
# 在 collector 目录下
uv run --no-project python export_report.py --input output/20260812_164653/perfcollect_20260812_164653.jsonl --format html   # 自包含 HTML 报告
uv run --no-project python export_report.py --input output/20260812_164653/perfcollect_20260812_164653.jsonl --format csv    # CSV（Excel 直接打开）
uv run --with openpyxl python export_report.py --input output/20260812_164653/perfcollect_20260812_164653.jsonl --format xlsx # Excel
```

> xlsx 需要 openpyxl，用 `uv run --with openpyxl` 即可（零安装）。导出列：时间/FPS/Jank/帧时间P50·P95·Max/刷新率/CPU整机·进程/PSS·RSS/上下行速率/电池温度；v76 新数据另含短窗聚合列，v79 为每类指标追加采样时刻、年龄、序号和复用标记。

## 常用参数

```bash
python main.py --interval 0.5     # 采样间隔 0.5 秒
python main.py --duration 120     # 只采 120 秒自动停
python main.py --output ../test1  # 输出到其他目录
python main.py --serial 完整设备标识  # 多设备或USB/无线并存时指定
python main.py --web              # 打开准备页；可采集或不连手机查看历史，默认8080占用时自动换端口
python main.py --web --port 9000  # 固定端口；占用时明确提示，不自动换端口
python main.py --no-csv          # 本次采集结束不自动生成 CSV
python main.py --web --port 9000 --no-browser  # 固定端口、无头启动工作台
```

## Web 看板（实时曲线 + 历史报告）

加 `--web` 参数即可获得 PerfDog 式实时看板（浏览器打开，数据全在本地、不传云端）：

```bash
python main.py --web
```

无需提前连接手机或确认采集配置；历史查看、改名和导出可直接使用。选择手机连接后才校验采集配置；配置错误会返回准备页提示，不影响历史报告。启动后按提示用浏览器打开以下页面（表中以默认8080为例，端口占用时以启动输出的实际地址为准）：

| 地址 | 内容 |
|---|---|
| `http://localhost:8080` | **实时看板**：FPS / CPU / 内存 / 帧时间 / 网络 / 温度实时曲线 |
| `http://localhost:8080/report.html` | **历史报告**：递归列出 `output/` 下的报告，点开看完整曲线 + 均值/最高/最低/P95 统计 |

- **实时性**：实时看板走 **SSE 推送**，服务端每0.5秒合并新报告点，页面收到批次绘制；浏览器断线自动降级为1s轮询。该节奏不等于每类指标都按2Hz取样，也不保证设备到页面的毫秒级延迟
- 采集过程中：看板实时更新；停止采集（Ctrl+C）后 Web 服务**继续运行**，可继续查看本次与历史报告
- 实时打点：采集首点默认进入 `Label1`；需要标记场景切换时点击一次紧凑的 `＋ 分段`，系统按当前最新采样点闭合当前段并进入下一颜色。点击任意 Label 色块即可改名，编辑时当前段仍随采样继续增长
- 历史交互：拉伸、缩短或整体平移全局拖动条时，Label 时间条同步显示当前数据窗口；Label、Pin 与图表绘图区使用同一类目坐标，缩放前后归属不漂移；Pin 暂时移出窗口只隐藏图内线条，顶部快照不增减内容，页面不会抖动；鼠标停在图表上也可直接滚轮翻页
- 再按一次 Ctrl+C 彻底退出（关闭 Web 服务）
- 手机不在也能看历史报告（数据来自本地 jsonl）
- 离线历史看板会在服务真正可访问后再打开浏览器；默认 8080 被占用时自动改用后续空闲端口，显式 `--port` 冲突则直接报错

## 配置（config.json）

```jsonc
{
  "package": "com.tencent.mm",        // 微信包名，一般不用改
  "process_pattern": "appbrand",      // 匹配小游戏子进程（微信:appbrandN）
  "serial": "",                       // 指定设备序列号，留空仅在一个在线连接时自动选择
  "interval_ms": 500,                 // 报告汇总间隔（毫秒），独立指标周期不变
  "duration_s": 0                     // 采集时长（秒），0 = 直到手动停止
}
```

> `process_pattern` 决定采哪个进程：小游戏逻辑跑在微信的 `com.tencent.mm:appbrandN` 子进程，默认按 `appbrand` 匹配；找不到时回退微信主进程。
>
> `config.json` 只保存可公开的项目默认值。网页向导或热切换最近选择的应用会写入同目录
> `config.local.json`，启动时自动覆盖默认目标；该本机文件已被 Git 与分发包排除，不会把常测
> 应用的包名提交或分享给其他使用者。命令行 `--package/--process-pattern` 的优先级仍然最高。

## 测任意 App（通用扩展）

采集器支持**任意安卓应用/游戏**——不限于微信小游戏（2026-08-13 扩展：层匹配支持普通 View 应用的窗口层）。两种选应用方式：

```bash
# 方式 A：先看当前前台是哪个 App（把目标 App 切到前台后运行）
python main.py --show-foreground
# → 输出形如  mCurrentFocus=Window{... u0 com.example.game/com.example.game.MainActivity}

# 方式 B：直接指定包名采集（不用改配置）
python main.py --package com.example.game --process-pattern "" --web
#   --package <包名>        目标应用包名（从 --show-foreground 的输出里拿）
#   --process-pattern ""    原生 App 直接采主进程（微信小游戏才用 appbrand）
```

也可以复制 `config.app.json` 改 `package` 后用 `--config config.app.json`。

**原生 App 与微信小游戏的差异**：
- FPS：SurfaceFlinger 采集对普通 View 应用同样适用（走应用窗口层），**无 profileable 限制**
- CPU / 内存 / 网络 / 温度：完全兼容，无差异
- 微信小游戏锁 60Hz 是平台行为（未调 `wx.setPreferredFramesPerSecond`）；测原生 App 可验证高帧率（若该 App 支持高刷）

## 埋点 SDK（小游戏引擎级指标，骨架）

`..\sdk\perfcollect-sdk.js` 为小游戏内嵌埋点 SDK 骨架（Laya 版）：
- 挂钩 `Laya.Stat` 读引擎级指标：DrawCall / 三角面 / GPU 内存 / 节点数（多级降级读取）
- rAF 包裹采样：帧间隔分布、JS 主线程忙占比、卡顿帧计数
- `scene()` / `mark()` 场景与关键节点打点，时间戳 `t_ms` 与采集器对齐
- 数据写本地文件（`wx.env.USER_DATA_PATH/perfcollect_sdk.jsonl`）

接入与数据回传方式见 `..\sdk\perfcollect-sdk.js` 文件头注释与架构文档 §5。

## 输出文件

采集数据位于 `output/android/<时间戳>/perfcollect_<时间戳>.jsonl`，每行一个采样点（JSON）：

```json
{"ts": 1723412345.678, "t_ms": 1234.5, "fps": {"total_frames": 126, "fps": 59.86, "jank_rate": 0.0, "frame_p50_ms": 16.7, "frame_p95_ms": 16.8, "frame_max_ms": 17.0, "refresh_hz": 60.0}, "cpu": {"pid": 12345, "cpu_total_pct": 12.3, "cpu_proc_pct": 8.5}, "mem": {"pid": 12345, "pss_kb": 234567, "vmrss_kb": 345678}, "net": {"rx_kbps": 7.8, "tx_kbps": 1.7}, "therm": {"temp_c": 36.0}}
```

| 键 | 含义 |
|---|---|
| `ts` / `t_ms` | Unix 秒 / 相对启动毫秒（对齐埋点时间轴） |
| `fps.fps` | 帧率；`jank_rate` = 卡顿帧占比；`frame_p50/p95/max_ms` = 帧时间分布（卡顿定位关键）；`refresh_hz` = 屏幕刷新率 |
| `cpu.cpu_total_pct` | 整机 CPU 占用%；`cpu_proc_pct` = 目标进程 CPU（**单核折算，多核满载可 >100%**） |
| `mem.pss_kb` / `vmrss_kb` | PSS 内存（与 PerfDog 同口径）/ RSS 驻留内存（同源解析，恒满足 RSS ≥ PSS） |
| `net.rx_kbps` / `tx_kbps` | **整机网络流量（除 lo）**，非进程级（免 root 免 profileable 方案的固有口径，PerfDog 官方免 root 同理） |
| `therm.temp_c` | 电池温度（**温度是电池温度 ≠ SoC 温度**；机型无权限时为 null） |

> 完整指标口径详解见 `指标说明.md`。

## 容错行为（采集器内置）

| 情况 | 表现 | 自动处理 |
|---|---|---|
| 小游戏不在前台 / 没跑起来（无渲染层） | FPS 显示「无渲染层(游戏请在微信前台)」 | 每 5 秒重试匹配一次渲染层（不空转刷屏），回前台自动恢复 |
| 渲染层失效（读帧失败） | FPS 显示「渲染层失效,重匹配中」 | 立即标记失效并重匹配 |
| 渲染层存在但连续 3 轮无帧提交（僵尸层） | FPS=0 | 自动放弃该层重新匹配，防止一直报 0 |
| 内存采样节流 | PSS 显示「(节流)」 | `dumpsys meminfo` 较慢（~0.5s），每 2 秒真采一次避免拖慢采样间隔 |
| CPU 时钟频率差异 | 无感 | 自动 `getconf CLK_TCK` 校准（个别机型不是 100Hz），避免进程 CPU% 算错 |

## 常见问题

- **`未检测到已连接的设备`**：换 USB 口 / 换数据线 / 确认手机弹出"允许 USB 调试"并勾选始终允许。
- **`未找到 com.tencent.mm 的进程`**：确认小游戏已打开且在**前台**（回到桌面或锁屏会掉）。
- **FPS 显示"无渲染层(游戏请在微信前台)"**：小游戏没在前台。微信小游戏的 WebGL 渲染层（SurfaceView）在退后台时会被系统销毁，回游戏前台即自动恢复。
- **FPS 一直为 `-`/0**：微信小游戏的 WebGL 渲染走 SurfaceView，`dumpsys gfxinfo` 采不到帧（已实测确认），采集器改用 **SurfaceFlinger 帧统计**（`--latency` 按渲染层读取，PerfDog 同思路）。**静止画面 FPS=0 是正常的**（画面没变化就不提交新帧）；游戏操作/战斗时才有帧率。若一直 0，确认游戏真的在渲染画面。
- **FPS 上限 / 高刷新率**：采集器支持 90/120/144Hz；为防极少帧样本算出非物理高值，会按“有效刷新率×1.5”做保护性钳制（刷新率异常时兜底 240FPS），并落盘 `fps_clamped=true`。正常游戏上屏帧率上限 = 手机当前屏幕刷新率；看板 FPS 图会自动放缩。
- **Jank 率口径**：帧间隔超过 **2×实际呈现节奏×1.1** 算卡顿帧（节奏 = 帧间隔中位数吸附标准档 60/90/120/144Hz；游戏锁 60fps → 阈值 36.7ms）。旧版按面板刷新周期判定，高刷面板 + 锁帧游戏会误报 70~100% 假 Jank，已修复（详见 `指标说明.md`「一、2」）。
- **温度显示为空**：设备的电池温度节点和备用来源 `dumpsys battery` 均未返回有效温度时，看板隐藏温度图。
- **CPU 进程占用为 0**：首次采样为基准点（差值算法需两个点），下一轮即有值。
- **命令行 `adb` 报"找不到 adbwinapi.dll"**：多半是 adb 文件被复制进 `C:\Windows\System32` 后无法加载（System32 为 64 位目录，DLL 加载不匹配）。**采集器已自动绕过**（优先用 `C:\platform-tools\adb.exe`），不影响使用；想彻底修好可手动清掉 System32 里的坏文件（以管理员身份开命令提示符）：
  ```bat
  del C:\Windows\System32\adb.exe C:\Windows\System32\AdbWinApi.dll C:\Windows\System32\AdbWinUsbApi.dll
  ```

## 真机验收清单

- [ ] 连接真机后 `python main.py` 能启动并打印设备信息、目标 pid
- [ ] 小游戏前台运行时，每间隔稳定输出一行采样，FPS 接近游戏帧率（如 30/60）
- [ ] CPU 整机% + 进程% 有数值，且随场景负载变化
- [ ] PSS 内存有数值，且随游戏内操作波动
- [ ] Ctrl+C 停止后生成 JSONL 文件与自包含 HTML 报告，内容可读、时间戳连续
- [ ] 切后台（小游戏退到微信主页）后 FPS 归零/无输出，切回恢复 —— 验证进程识别正确

> 换新机型时：按 `devices.md`「换机验收步骤」执行（--show-foreground → 30 秒试采 → 排查顺序）。

## 文档索引

| 文档 | 状态 | 说明 |
|---|---|---|
| `README.md` | ✅ 现行 | 本文件：获取/上手/参数/FAQ |
| `CHANGELOG.md` | ✅ 现行 | 变更日志 + 当前状态快照（接手先读最新 1~2 条） |
| `使用教程-保姆级.md` | ✅ 现行（教程向） | 面向零基础同事的分步图文教程，与本 README 互补 |
| `指标说明.md` | ✅ 现行 V0.9 | 指标口径权威文档：SF/gfxinfo、PSS/Swap/RSS、采集节奏、Jank局限与统计口径 |
| `devices.md` | ✅ 现行 | 真机适配矩阵、机型行为差异、换机验收步骤 |

同目录的 `.samples.jsonl` 保存独立指标的原始采样，用于离线分析。CPU使用主机接收/查询结束时间；长帧只定位到读取窗口结束，SurfaceFlinger时间尚未与主机对齐，不能据此认定CPU峰值与某帧同时发生。原始采样独立于报告统计，历史看板集中展示主报告曲线及顶部锁定快照。

CPU探针因进程退出而回退查询后，检测到新的PID或进程名会重新启动探针并建立差分基线；同一进程身份的失败保持查询回退。`/api/status` 的 `cpu_backend.active` 表示实际后端：`device_cpu_probe` 为探针，`adb_query` 为回退查询，原因在 `reason` 字段。启用了探针参数不代表设备上已经成功使用探针。


### Harmony 实验性公共接入

历史看板可组合筛选系统、报告备注或文件名、采集日期和收藏。点日历选择起止日期，再点“应用”，范围包括两端当天。点“已收藏☆”只看加星的报告。公共工作台可选择 Android 或 HarmonyOS，依次连接设备、选择应用、开始、停止并打开历史报告。Harmony 按完整批次更新样本数量、数据等待状态和可选择指标的最近120点趋势；完整指标记录在历史报告查看。适配事件报告保留原始指标口径，不参与 Android KPI 对比；支持证据 ZIP 下载，未提供该格式的自包含 HTML/CSV。

在项目根目录回放随附的真实原文映射事件（不连接设备）：

```powershell
python collector/platform_cli.py --replay tests/fixtures/harmony_adapter_real.jsonl --output docs-local/harmony-replay
python collector/main.py --web --output docs-local/harmony-replay
```

网页 Harmony 入口需要可导入的 `perfcollectharmony` 后端，或通过 `PERFCOLLECT_HARMONY_SOURCE` 指定源码目录；默认使用仓内 `platforms/harmonyos`。HDC 可通过 `PERFCOLLECT_HDC` 指定。仅列出运行中的应用，也允许手动输入包名；当前使用已有 HDC 连接，不提供 ADB 无线准备。缺少后端或枚举失败会显示实际错误。

打开工作台中的历史报告，选择 HarmonyOS 筛选。回放报告明确标记离线回放，不能视为新真机证据。

实验采集可用 `--harmony-source <Harmony源码目录> --device <HDC连接标识> --package <包名> --hdc <hdc程序路径> --duration 30 --output <输出根目录>` 替换回放参数。需要单独的 Harmony 后端源码与 HDC；不存在时不影响 Android。Ctrl+C 请求停止，但同步 HDC 命令可能等待超时；此入口不承诺立即取消或远端资源清理。当前平台接收器遇到源时钟回退或目标改变会拒绝当前批次，应结束后新开会话。

## 开发者回归检查

在源码根目录执行 `python -B tools/checks/run_regression.py`。完整回归使用已安装的 Python 3.10、3.12、3.14、uv、Bun、Node.js 和按锁文件准备的 iOS Python 3.12 环境。脚本通过 uv 离线查找其他 Python 版本，复用工作台选取的 iOS 解释器，也可用 `PERFCOLLECT_IOS_PYTHON` 指定。每次结果单独保存在 `docs-local/regression/`。任一组失败即停止并保留原始输出。

单独复查时可在命令末尾指定 CI 的组名，使用当前解释器。`core` 在 Python 3.12 下依次检查公共测试、Android 独立测试和项目元数据，`web` 执行三组前端测试，`harmony` 执行鸿蒙严格校验，`ios` 校验源码和离线采集协议。构建与发布由工作流单独管理。

## 内部客户端更新

首次安装需分发含更新功能的 ZIP。启动解压后的工作台，有新版本时点左上角 **New**，更新完成后自动重启。请在本机可写目录解压使用。

**GitHub Releases 分发。** 推 `main` 只跑三端测试，**不自动发布**。需要发版时，维护者在 Actions 里手动运行 `Tests`（可填 tag；留空则用 `build-<run号>`），发布任务用 GitHub 自动提供的令牌把 ZIP 和 latest.json 建成 Release 并设为最新。下载请打开 [PerfCollect 最新发布](https://github.com/Darcy79/perfcollect-spark-darcy/releases/latest)，选择附件中的 perfcollect-cn ZIP。此后启动客户端即可检查更新。

**内网分发。** 为内部共享目录授予同事读取权限、发布账号写入权限。GitHub Actions 仓库变量 `PERFCOLLECT_UPDATE_SHARE` 填写该目录的 UNC 路径，并配置带 `perfcollect-release` 标签、安装 Python 和 PowerShell 7 的 Windows 自托管 runner。若同一目录通过内网 HTTPS 提供下载，可将 `PERFCOLLECT_UPDATE_SOURCE` 仓库变量设为其 HTTPS 目录地址。手动运行发布任务后，先上传 ZIP，再切换 latest.json。

手工打包也可使用 `python tools/make_zip.py --build 1 --update-source "<同事可读的完整共享路径或 HTTPS 目录>" --out "<本地输出目录>"`。发布编号递增，每次发布先复制 ZIP 再替换 latest.json。更新源的写入权限等同于发布新版程序的权限。
