# 抖音自动化助手 · Douyin Automation Assistant

**以本地控制台与 AI 智能体管理浏览器工作流、账号、任务和数据。**

Windows 桌面端 · Python 3.12 · Tkinter · Playwright · DeepSeek（可选）

这是一个面向自有账号和获得授权场景的抖音网页版操作辅助工具。它把账号管理、任务配置、状态检查、人工确认、运行记录与统计汇总集中在一个应用中，既可以通过图形界面操作，也可以在配置 AI 服务后使用自然语言交互。

> 本仓库提供公开源码，目前没有 GitHub Releases 安装包。请按下文从源码运行或自行构建 Windows 程序。

[核心功能](#核心功能) · [快速开始](#快速开始) · [使用方式](#使用方式) · [配置与数据](#配置与数据) · [项目结构](#项目结构) · [开发与打包](#开发与打包)

## 项目定位

| 你想做什么 | 使用哪个入口 |
| --- | --- |
| 管理自己的抖音账号、检查登录状态、查看历史运行结果 | 账号库 / 数据面板 |
| 配置需要人工监督的浏览或互动任务 | 控制台 |
| 保存可复用的任务配置、区分不同账号的工作 | 分组 / 任务预设 |
| 用自然语言查询账号、任务状态或辅助配置 | 对话式智能体 |
| 在本地浏览器中使用轻量控制界面 | 网页控制台 |

如果你的需求是视频制作、作品发布、选品和审核，请查看配套项目：[抖音自动发布台](https://github.com/tdcjd/douyin-auto-publisher)。

## 核心功能

### 01. 账号与任务管理

| 模块 | 能力 |
| --- | --- |
| 操作账号库 | 登录状态检查、昵称及头像管理、独立浏览器资料目录、重新登录 |
| 目标账号库 | 将获授权的目标主页单独保存，与用于登录和操作的账号区分 |
| 分组 | 将账号、目标及工作设置组织为可独立管理的配置 |
| 任务预设 | 保存任务条件，加载和复用配置，减少重复填写 |
| 任务控制 | 查看运行状态、实时日志、单独或全局停止任务；避免同一个操作号同时被冲突任务使用 |
| 定时计划 | 通过 Windows 任务计划程序设置预设的开始、结束时间、星期及开机自启；要求系统允许注册任务 |

### 02. 浏览与状态处理

- 支持关注流、目标主页、搜索结果等作品来源。
- 提供浏览模式、近期新作品检测，以及推荐、点赞、收藏、评论等可选操作项；使用者应逐项确认权限与用途。
- 记录已处理作品，并结合页面状态检查，降低重复操作、误操作的概率。
- 支持 TXT、CSV、JSON、Excel 等评论素材格式。素材应由使用者合法提供，并经人工审核。
- 提供可配置的每日工作量限制及停止条件。限制并非平台许可或安全保证。
- 浏览器会话相互隔离，支持窗口状态管理、登录失效提示、人工验证码处理与故障日志。项目不应被用来绕过平台安全措施。

### 03. AI 对话助手

使用 DeepSeek 的工具调用能力，将自然语言需求转换为应用内的账号查询、预设管理、任务状态查询与工作流操作。

可尝试：

- “查看已登录账号及当前运行状态。”
- “列出我的任务预设。”
- “检查今天的统计数据。”
- “停止当前运行的任务。”

AI 功能需要使用者自己的 API Key；普通手动控制台不依赖 DeepSeek。AI 可能理解错误，执行外部操作前请核对账号、目标、选项和范围。

### 04. 数据与维护

| 能力 | 说明 |
| --- | --- |
| 数据面板 | 按操作号、目标号汇总操作记录，支持近 1 / 7 / 30 天等统计范围 |
| Excel 导出 | 将本地统计结果导出为 Excel 报表 |
| 本地运行记录 | 保存运行日志和错误诊断，便于回溯问题 |
| 账号中心（可选） | 自建软件用户身份服务、权限分级、在线心跳、登录校验和离线缓存 |
| 客户端更新（可选） | 自建 stable / beta 更新通道，检查版本、校验下载包并保留运行数据 |

统计依据是本项目记录的数据，并非平台官方流量分析数据；未记录的历史不能自动补全。

## 使用方式

```mermaid
flowchart LR
    A["桌面控制台 / 网页控制台"] --> B["账号、分组与任务设置"]
    C["AI 对话（可选）"] --> B
    B --> D["人工核对"]
    D --> E["浏览器任务"]
    E --> F["状态检查与运行日志"]
    F --> G["数据面板 / Excel"]
```

### 三种入口

| 入口 | 适合 | 启动方式 |
| --- | --- | --- |
| 桌面应用 | 日常使用；覆盖分组、预设、数据面板和 AI 界面 | `app.py` |
| 本地网页 | 浏览器内的轻量控制台 | `main.py --web` |
| 命令行 | 环境自检、只读检查与开发调试 | `main.py --doctor`、`main.py --dry-run` |

完整功能以桌面应用为主，网页端和命令行入口不一定提供与桌面完全相同的所有模块。

## 快速开始

### 环境要求

- Windows 10 / 11，推荐 64 位。
- 推荐使用 Python 3.12，并选择安装带 Tkinter 的 Python。
- Google Chrome 或 Playwright Chromium 浏览器。
- Git（通过克隆获取源码时需要）；也可以从 GitHub 下载源码 ZIP。
- 可选：DeepSeek API Key（用于智能体）。

### 1. 获取源码并安装依赖

在 PowerShell 中执行：

```powershell
git clone https://github.com/tdcjd/douyin-automation-assistant.git
cd douyin-automation-assistant

py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
```

### 2. 环境检查与启动

```powershell
# 检查环境
.\.venv\Scripts\python.exe main.py --doctor

# 启动桌面控制台
.\.venv\Scripts\python.exe app.py
```

也可以双击 `start_gui.bat`（已安装虚拟环境时），或启动本地网页控制台：

```powershell
.\.venv\Scripts\python.exe main.py --web
```

网页端默认端口为 8765，如被占用会自动尝试其他端口。

### 3. 第一次使用

1. 打开桌面应用，在软件登录界面使用本机初始化的软件用户，或连接自己部署的账号中心。
2. 软件用户和抖音操作账号是两套独立身份。初始化用户规则见 [users.py](douyin_auto/users.py)，首次登录后请立即修改默认密码。
3. 在账号库中添加自己持有或被授权使用的抖音账号，并按平台提示扫码登录。
4. 先检查登录状态、账号配置与日志；如需测试命令行行为，优先使用只读模式：

```powershell
.\.venv\Scripts\python.exe main.py --dry-run
```

5. 如果出现登录过期、验证码、权限限制或页面改版，停止当前任务并由人工处理。

## 配置与数据

### 常用配置

本项目在未提供 `config.yaml` 时使用内置默认配置，界面设置可以写入本地配置文件。具体配置项见 [config.py](douyin_auto/config.py)。

| 配置 | 用途 |
| --- | --- |
| `browser` | 浏览器内核、窗口及会话设置 |
| `target` / `actions` | 作品来源、任务范围、动作开关和工作量限制 |
| `comments` | 本地素材文件和 AI 文案设置 |
| `deepseek` | API 地址、模型、工具调用与生成参数 |
| `logging` | 日志级别、目录及诊断文件 |
| `update.channel_url` | 自建更新通道地址 |
| `DOUYIN_ACCOUNT_SERVER` | 可选账号中心地址 |
| `DEEPSEEK_API_KEY` | 可选智能体 API Key |

API Key 还可以通过本地设置写入 `data/deepseek.json`。**不要将 API Key、账号密码或私有配置提交到 GitHub。**

### 数据目录

```
accounts/               独立抖音账号资料、浏览器会话及处理记录
data/                   本地用户、目标库、预设、分组、统计和 AI 配置
logs/                   运行日志
debug/                  调试文件（视设置及运行情况产生）
config.yaml             本机配置（公开仓库不包含）
.deploy/                可选本地部署凭据（禁止提交）
```

这些是运行时目录，不随公开源码发布。浏览器资料含有效登录态，备份应加密保管，不要分享或上传；恢复后是否仍登录由平台决定。

## 项目结构

```text
douyin-automation-assistant/
├── app.py                    Tkinter 桌面应用
├── main.py                   命令行与网页入口
├── requirements.txt          运行依赖
├── build_exe.ps1             Windows 打包脚本
├── douyin_auto/
│   ├── agent/                DeepSeek 客户端与工具调用
│   ├── accounts_store.py     抖音操作账号库
│   ├── targets_store.py      目标账号库
│   ├── groups_store.py       分组配置
│   ├── presets_store.py      任务预设
│   ├── scheduler.py          定时任务
│   ├── control.py            任务控制与停止
│   ├── browser.py            浏览器会话管理
│   ├── new_works.py          近期作品检测
│   ├── stats.py              统计与 Excel 导出
│   ├── selectors.py          网页选择器与状态判断
│   ├── updater.py            更新客户端
│   └── web/                  本地网页服务与前端
├── server/                   可选账号中心服务及自检
└── tools/                    构建、部署、更新维护工具
```

## 开发与打包

### 自检

```powershell
.\.venv\Scripts\python.exe main.py --doctor
.\.venv\Scripts\python.exe app.py --selftest
```

### 自行构建 Windows 发布包

```powershell
.\.venv\Scripts\python.exe -m pip install pyinstaller paramiko
powershell -NoProfile -File .\build_exe.ps1
```

脚本设计的输出位置是 `dist/抖音自动化助手.zip`。构建后请先在干净的 Windows 环境测试，再提取确认分发包没有账号、登录态、密码、日志或个人数据。

### 可选：本地账号中心

仅本机测试时，可启动服务端：

```powershell
.\.venv\Scripts\python.exe server/account_server.py --host 127.0.0.1 --port 8790
```

部署说明见 [账号中心部署文档](server/README-deploy.txt) 和 [安全说明](SECURITY-NOTES.txt)。

**安全提醒：**当前软件用户系统有初始默认密码及可逆凭据存储，不能视为生产级身份管理。不要直接暴露服务端到公网；正式部署前应更换默认凭据、使用 HTTPS、限制访问并完成安全审计。更新服务器默认是占位配置，自建通道需要单独配置。

## 使用限制与责任

- 本工具依赖抖音网页版的页面结构，平台改版、账号状态或浏览器环境变化可能让部分功能不可用。
- 只操作自己拥有或获得明确授权的账号，遵守相关平台的用户协议、社区规范和适用法规。
- 不用于虚假互动、刷量、垃圾评论、骚扰、批量滥用或规避平台安全限制。
- 不存在“永不掉登录”“绝不封号”或“任务百分百成功”的保证。应明确开启必要选项、人工核对并保留停止权限。
- 公开仓库提供源码，目前未附带独立许可证文件；公开可见不代表获得任意再分发或商用授权。

如遇问题，可在 [Issues](https://github.com/tdcjd/douyin-automation-assistant/issues) 提交脱敏后的复现步骤、系统环境、版本及错误信息。
