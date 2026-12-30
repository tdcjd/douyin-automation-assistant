# 抖音自动化助手（Douyin Auto Helper）

Windows 桌面端的抖音自动化工具（Tkinter 控制台 + Playwright 自动操作 Chrome），
支持多操作号、多目标账号，按任务完成 **推荐 / 点赞 / 收藏 / 评论**，并提供
**云端账号中心**（登录、改密全局生效、在线状态）与 **自建更新通道**（打包发布、检查更新）。

> ⚠️ 仅供学习与个人研究使用。请遵守抖音用户协议与当地法律法规，不要用于刷量、骚扰或任何违规用途。

## 功能

- 多**操作号**（每个号独立 Chrome 配置目录）并行、多**目标账号**轮流
- 推荐方式：进作者主页 → 点作品卡片（单标签导航）→ 按 P 推荐 → 点赞 → 收藏 → 评论
- 只做点赞/收藏/评论的模式；「只盯新作品」循环模式（按发布时间窗口筛选）
- 抖音风控处理：验证码等待与提醒（可点击控制台标识直接打开对应账号窗口）、
  点赞/收藏状态用 **e2e-state + 颜色 + 计数** 三重判据，**只点一次**避免误取消
- 窗口策略：平时只最小化、不抢焦点；只有验证码 / 登录 / 用户点任务栏 / 全局快捷键才显示
- 账号中心（可选自建）：服务器为准的登录校验、改密立即踢下线、在线状态与登录记录
- 自建更新通道：manifest + zip + sha256 校验，先 beta 后 stable

## 目录结构

```
app.py                 桌面控制台入口（含登录窗口）
main.py                命令行入口
douyin_auto/           核心包
  ├─ browser.py        浏览器/会话/单标签导航
  ├─ feed.py runner.py 任务流程
  ├─ video.py          作品页动作（推荐/点赞/收藏/评论）
  ├─ focus.py          窗口可见性白名单、沉底、不激活最小化、全局热键
  ├─ users.py          本地账号存储（可逆加密）
  ├─ accounts_api.py   账号中心 HTTP 客户端（可配置地址）
  ├─ updater.py        更新检查/下载/暂存/应用
  ├─ migrate_server.py 旧服务器地址自动迁移
  └─ agent/            内置智能体（工具调用）
server/                账号中心服务端（纯标准库，单文件）
tools/                 发布、部署、打包等脚本
requirements.txt       依赖
```

## 安装

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install paramiko pyinstaller   # 发布/打包需要
# 需要本机已安装 Google Chrome
.\.venv\Scripts\python.exe app.py --selftest        # 自检
.\.venv\Scripts\python.exe app.py                   # 启动控制台
```

## 配置

- 首次运行会在同目录生成 `config.yaml`（间隔、观看时长、验证码等待等）
- 账号中心地址：环境变量 `DOUYIN_ACCOUNT_SERVER`，或 `data/account_server.json` 的 `base_url`
- 更新通道地址：`config.yaml` 的 `update.channel_url`
- 发布/部署用的服务器密码：环境变量 `DSH_SERVER_PASSWORD`，或本地 `.deploy/publish_secret.txt`
  （**不要**把密码写进代码或提交到仓库）

## 发布更新（自建通道）

```powershell
# 1) 升版本：douyin_auto/version.py
#    VERSION（界面显示）/ CHANNEL_VERSION（必须单调递增）/ RELEASE_NO（+1）
# 2) 打包
powershell -NoProfile -ExecutionPolicy Bypass -File .\build_exe.ps1
# 3) 发布（先 beta 校验通过，再 stable）
.\.venv\Scripts\python.exe tools\publish_update.py beta  "说明"
.\.venv\Scripts\python.exe tools\publish_update.py stable "说明"
```

## 账号中心（可选）

```bash
python3 server/account_server.py --port 8790 --data-dir /srv/douyin-accounts
```

接口：`/api/login`、`/api/heartbeat`、`/api/admin/users` 等，详见 `server/README-deploy.txt`。

## 注意

- 本仓库**不包含**任何账号数据、浏览器登录态、日志、API Key 或服务器密码
- 使用前请自行准备：Chrome、Python 3.12、以及（可选）自建账号中心与更新通道
- 所有服务器地址在代码中均为占位符（`127.0.0.1`），请改成你自己的
