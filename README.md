# 游戏云控面板

这是一个面向 Linux + ADB 环境的手机游戏控制面板示例。Python 标准库提供 HTTP 服务和 SQLite 存储，Pillow 用于处理手机截图。网页用于查看设备状态、控制受配置的游戏和辅助脚本、查看实时画面、管理定时任务及展示《部落冲突》账号进度。

## 功能

- 查看 ADB 连接、前台应用、电量、屏幕状态和受管任务状态。
- 启动或停止配置的游戏及其辅助应用；切换任务前重新核对当前状态。
- 通过 ADB 查看手机画面，并进行点按、滑动和系统按键操作。
- 设置每日定时任务，支持跨午夜时段；排班时区固定为 `Asia/Shanghai`。
- 导入《部落冲突》账号快照、查看升级动态和账号项目等级。
- 可选适配外部穿云投屏服务。此仓库不包含该第三方服务端。
- 独立静态界面样稿 `share-preview.html` 使用虚构数据，不连接面板。

控制接口可用于执行设备操作。请只在可信主机上运行，并妥善保管面板令牌及账号快照。

## 环境要求

- Linux
- Python 3.10 或更高版本
- ADB，并已配置可用的 Android 设备连接和授权
- `python3-venv`、pip、系统时区数据库（`tzdata`）
- Python 依赖：`requirements.txt`（Pillow `>=10,<13`）

## 安装

将仓库放到例如 `/opt/gamepanel`，并确保运行服务的用户有权访问项目文件、ADB 和需要写入的目录。创建虚拟环境并安装依赖：

```sh
cd /opt/gamepanel
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
```

### 设置设备和监听地址

默认监听地址为 `127.0.0.1`，仅允许本机访问。需要远程访问时，请通过可信的反向代理或 VPN 提供访问，并在明确理解风险后配置监听地址；不要直接暴露在公网。

环境变量：

| 变量 | 默认值 | 用途 |
|---|---|---|
| `GAMEPANEL_HOST` | `127.0.0.1` | HTTP 服务监听地址 |
| `GAMEPANEL_PORT` | `5710` | HTTP 服务端口 |
| `GAMEPANEL_ADB` | `adb` | ADB 可执行文件 |
| `GAMEPANEL_SERIAL` | 空 | 传给 ADB 的设备序列号；空值沿用 ADB 默认设备选择 |
| `GAMEPANEL_SCREEN_SERIAL` | `GAMEPANEL_SERIAL` 的值 | 实体屏控制使用的设备序列号；可单独覆盖 |
| `GAMEPANEL_KIHAN_URI` | 空 | 火影启动用 URI；未设置时该游戏启动会返回错误，不会操作设备 |
| `GAMEPANEL_JPEG_W` | `720` | 预览 JPEG 最大宽度 |
| `GAMEPANEL_JPEG_Q` | `62` | 预览 JPEG 质量 |
| `GAMEPANEL_RUN_LOG_DB` | 项目目录下 `run-log.sqlite3` | 运行日志数据库路径 |
| `GAMEPANEL_SCHEDULE_DB` | 项目目录下 `game-schedule.sqlite3` | 排班数据库路径 |

火影游戏启动需要用户自行配置兼容且可信的启动 URI。不要把含个人信息或访问令牌的 URI 提交到仓库。空值默认安全拒绝启动。

### 可选投屏适配

按 `cp.example.json` 的字段创建本机私有 `cp.json`：`base`、`user`、`pass`、`device`。这些值由部署管理员从自己使用的投屏服务获取，不要公开配置文件。TLS 使用系统默认 CA 验证。

面板的 `/api/cloud` 和 `/api/cloud/refresh` 调用外部服务的登录、分享列表和分享创建接口，并返回本机设备对应的分享信息；具体外部接口由投屏服务方维护，本仓库不包含服务端实现，也不保证第三方服务持续可用。

### 账号同步认证

如需《部落冲突》助手上传同步数据，复制 `coc-auth.example.json` 为 `.coc-auth.json`，并由部署管理员设置自己的邮箱和强密码。页面只提示管理员如何配置，不应显示或回显同步密码。该认证仅用于向本面板同步账号快照，不是游戏登录凭据。

手动导入也可以使用面板页面的 JSON 文件导入功能。账号快照包含游戏账号资料，数据库应视为私密数据。

## 启动

可以直接在虚拟环境中运行：

```sh
.venv/bin/python gamepanel.py
```

首次启动会在程序目录生成权限为 `0600` 的 `.token`。公开版不会在日志中打印令牌。仅从本机安全读取该文件，并通过 `X-Token` 请求头访问 API；打开网页时可使用查询参数 `?k=<令牌>`。避免把带令牌的 URL 放进浏览器历史共享、截图、代理日志或公开聊天。

服务单元示例见 `gamepanel.service.example`。示例使用 `/opt/gamepanel`、`gamepanel` 用户和虚拟环境；部署前应确认这些路径与运行用户，并为私密配置和数据库设置合适权限。不要复制含本机用户名或绝对路径的个人服务配置。

## 实体屏控制组件

`phone_display.py` 为 OnePlus 5（设备型号 `ONEPLUS A5000`）提供实体屏亮灭控制。仓库不包含二进制 JAR。需要该功能时，从 [scrcpy 官方 v2.4 发布页](https://github.com/Genymobile/scrcpy/releases/tag/v2.4) 获取对应的 `scrcpy-server-v2.4.jar`，放在 `phone_display.py` 同目录。程序会校验 SHA-256：

```text
93c272b7438605c055e127f7444064ed78fa9ca49f81156777fd201e79ce7ba3
```

该组件只用于 OnePlus 5 实体屏控制，不是一般屏幕镜像服务。型号、系统节点或权限不匹配时，相关控制可能不可用。

## 项目文件

- `gamepanel.py`：HTTP 服务、令牌校验、设备状态和 API 路由。
- `page.html`：管理页面模板；运行时由 Python 注入游戏配置和令牌，不是可直接双击打开的独立网页。
- `game_tasks.py`：受管游戏及辅助应用的状态、启动、停止和锁屏操作。
- `game_schedule.py`：上海时区定时规则和执行状态。
- `coc_progress.py`：账号快照存储及进度汇总。
- `coc-item-names.json`：游戏数据编号的本地中文名称映射，来源说明见下文。
- `phone_display.py`：OnePlus 5 实体屏控制。
- `run_log.py`：操作和状态变化记录。
- `share-preview.html`：独立离线静态样稿，不含脚本和外部连接。
- `docs/API.md`：HTTP API 参数、认证和响应说明。

名称映射数据参考 [CocTool 公共名称表](https://github.com/sqggde/coctimer/blob/main/js/names.js)，用于将游戏数据编号映射为中文名称。该文件来自第三方项目，应尊重其上游许可和署名要求；更新映射时请重新核对上游许可及来源。

## GitHub 发布前隐私检查

仓库应只包含源码、示例配置和虚构演示数据。不要提交以下内容：

- `.token`、`.coc-auth.json`、`cp.json`，或任何真实邮箱、密码、访问令牌、API 密钥。
- `coc-progress.sqlite3`、`game-schedule.sqlite3`、`run-log.sqlite3` 等数据库、备份和日志。
- 真实设备截图、账号导出 JSON、玩家标签、个人账号名称或设备序列号。
- 含内网/公网地址、域名、SSH 用户、私钥路径或个人绝对路径的配置。
- `__pycache__`、虚拟环境、临时文件和未经确认来源的二进制文件。

`.gitignore` 只能阻止未跟踪文件进入后续提交，不能清除已提交到 Git 历史中的凭据或个人数据。若敏感内容曾经进入历史，应立即撤销/轮换凭据，并按 GitHub 指引重写仓库历史；仅删除当前文件不足以移除泄漏。

## API 文档

见 [docs/API.md](docs/API.md)。
