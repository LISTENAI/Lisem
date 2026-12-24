# Lisem

**在电脑上运行聆思设备固件。**

Lisem 是聆思芯片平台的设备模拟器，内置 Arcs-Mini2、Arcs-Mini3、
Arcs-EVB 和 VenusA RD EVB 板型。导入匹配的 LPK 固件包后，你可以
查看设备画面、操作按键，并按需接入电脑的麦克风、扬声器、摄像头和网络。

[下载最新版][latest] · [历史版本][releases] ·
[安装 Lisem skill](#安装-lisem-skill)

## 下载与安装

在[最新版本页面][latest]查看系统要求，展开 **Assets**，按操作系统和
处理器架构选择应用包。Intel 或 AMD 的 64 位电脑选 `x86_64`，Apple 芯片
Mac 和其他 ARM64 电脑选 `aarch64`。同名的 `.sha256` 文件可用于校验下载。

### Windows

下载并解压 `Lisem-windows-*.zip`，保留完整目录，双击 `lisem-desktop.exe`。

### Linux

下载并解压 `Lisem-linux-*.tar.gz`，在解压后的 `Lisem` 目录中运行
`./lisem-desktop`。如需添加应用菜单入口，在同一目录运行
`./install-desktop.sh`。

### macOS

下载并解压 `Lisem-darwin-*.tar.gz`，将 `Lisem.app` 拖入「应用程序」。
也可以使用 Homebrew 安装。

```sh
brew install --cask listenai/tap/lisem
```

## 首次运行

1. 自行准备与目标板型匹配的 LPK 固件包。
2. 打开 Lisem，点击实例库右上角的添加按钮，选择「新建实例…」。
3. 选择板型，导入 LPK 并创建实例。
4. 双击实例打开设备并上电。若固件需要长按开机，按住对应的功能键。

关闭窗口后设备仍会在后台运行。要停止设备，请点击下电按钮。

## 安装 Lisem skill

[Lisem skill](skills/lisem/SKILL.md) 帮助 AI 助手操作模拟器，例如长按
功能键、查看串口日志、截取设备画面。请先安装 Lisem 应用，再在装有
Node.js 和 npm 的环境中运行以下命令，按提示选择你的 AI 助手。

```sh
npx skills add LISTENAI/Lisem
```

安装后，让 AI 助手检查能否找到 `lisem` 命令或连接 Lisem MCP 服务。
命令行工具和 MCP 的配置步骤见[安装与连接][setup]。

[latest]: https://github.com/LISTENAI/Lisem/releases/latest
[releases]: https://github.com/LISTENAI/Lisem/releases
[setup]: skills/lisem/references/installation.md
