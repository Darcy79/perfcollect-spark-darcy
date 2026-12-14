# PerfCollect iOS 适配器

iOS 适配器提供设备准备、进程探测、采集和原文验证。正式采集通过项目根目录的公共启动器进行。指标归属、单位和质量随数据一起交付，渲染由公共工作台负责。诊断脚本和本机录制分别用于离线验证与故障定位。

## 公共工作台运行

根目录的 `PerfCollect.exe` 是公共入口。公共启动器默认使用 `platforms/ios` 的源文件和 `.venv-ios/Scripts/python.exe`。在本目录使用 Python 3.12 创建虚拟环境，通过 `python -m pip install --require-hashes -r deployment/requirements-windows-ios-py312.lock` 将锁定依赖安装到该环境中。根目录 `tools/start_ios_workspace.ps1 -CheckOnly` 校验环境。

公共 CI 验证源码指纹、合成采集、目标准备、网络、GPU 和 DTX 分片消息边界。涉及真实设备录制和旧诊断脚本的完整历史回放依赖本机证据。这些资料与开发会话交接记忆保存在本地，不包含在分发包中。

## 开发工具

- [诊断](tools/diagnostics/)包含设备与采集源探针。
- [验证](tools/validation/)包含 SDK、分发包和离线回放检查，以及合成夹具生成器。
- [研究](tools/research/)包含帧归属、帧时间和呈现证据分析。
- [性能基准](tools/benchmarks/)包含解码、元数据与诊断开销测量。

已有 `python tools/<脚本名>.py` 命令继续可用。被其他脚本或测试直接导入的工具仍位于 `tools/`。
