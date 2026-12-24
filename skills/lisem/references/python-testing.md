# Python SDK 与 pytest

用 CLI/MCP 探索输入和观察点，再按需要把可重复的操作与判据写成 SDK 脚本或
pytest。用例设计、夹具、时钟、证据及结果分类沿用
[固件自动回归](firmware-regression.md)，这里仅说明 SDK 接入和文档选择。

## 读取匹配的文档

先用 `lisem --version` 核对当前版本，读取同一应用包里的 SDK 文档。
Windows 和 Linux 的文档目录是应用目录下的 `runtime/python-docs/`，
macOS 的文档目录是 `Lisem.app/Contents/Resources/runtime/python-docs/`。

- 先读 `README.md`，确认 Python 环境要求与 SDK 入口。
- 从 `docs/README.md` 按需查阅生命周期、输入、观测、错误处理和 pytest 接口。
- 编写固件脚本时，从 `examples/README.md` 查找示例。

同一版本号的候选包也可能不同。缺少所需能力或文档时，记录具体缺口，
按当前包实际提供的接口继续，避免依据其他版本猜测 API。

## 选择测试环境

Python 要求以匹配版本的 SDK README 为准。SDK 随完整应用包提供，测试依赖
装入用户 venv，不另装 SDK wheel。将示例脚本和用例路径换成测试工程中的文件：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install pytest hypothesis
lisem python --interpreter .venv/bin/python -- test_script.py
lisem python --interpreter .venv/bin/python -- -m pytest tests/test_device.py
```

Windows 使用已安装的 Python 创建环境，venv 解释器路径为
`.venv\Scripts\python.exe`。显式 `--interpreter` 选择测试环境；省略时使用当前
激活的虚拟环境或 PATH 中的解释器。工程有依赖清单时按清单安装测试依赖。
`lisem python --sdk-path` 查询同包 SDK 路径，可能是 zip 文件；IDE、Notebook
及已有启动流程的接入读 API 生命周期页。

## 落实为测试

先按回归指导列出前置状态、操作、观察点和通过判据，再组织 fixture 与断言。
从匹配文档读取所需接口，分别配置虚拟运行预算和宿主期限，不以工具调用成功
代替业务结果。按用例选择既有或临时实例，独立试验优先隔离设备库和可写
介质；保留用户指定的实例及跨轮持久化场景，核对 UID 和服务身份是否相互影响。

用上下文或 `finally` 清理测试拥有的运行与资源；失败先保存结构化状态、异常
及所需原始 UART、画面或音频，清理契约及未知交付处理见错误页，pytest 的
fixture 与失败留存见 pytest 页。[判定与交付](firmware-regression.md#判定与交付)
区分能力不支持、外部阻塞、执行错误和业务失败；视觉、语音与交互体验的 AI
或人工补充观察按回归指导记录依据和覆盖范围。
