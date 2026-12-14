# HTTP API

默认服务地址由部署配置决定；默认只监听本机回环地址。除账号同步专用入口外，所有面板路由均须通过面板令牌认证。参数通过 URL 查询字符串传递，除明确说明外，接口没有请求体。

## 认证

面板路由支持以下任一方式：

- 请求头 `X-Token: <面板令牌>`。
- 查询参数 `?k=<面板令牌>`。

令牌首次启动时生成并写入项目目录 `.token`。无效令牌返回 HTTP `403`。网页打开要求 URL 中包含 `?k=`，网页之后的请求会由页面带上令牌。API 客户端建议使用 `X-Token`，避免令牌进入 URL 日志。

响应通常为 UTF-8 JSON；`GET /api/screen.jpg` 返回 `image/jpeg`。`ok: false` 可能仍使用 HTTP 200，调用方必须同时检查 HTTP 状态和 JSON 业务字段。

## GET 路由

| 路径 | 参数 | 说明 |
|---|---|---|
| `/`、`/index.html` | 必须含 `k` | 返回管理页。页面模板中的 `__GAMES__` 和 `__TOKEN__` 由 Python 在运行时注入；单独打开源模板不能正常工作。 |
| `/api/state` | 可选 `fresh=1` | 返回设备、游戏任务、定时任务和画面状态。普通结果有约 2 秒缓存。 |
| `/api/run-log` | 无 | 返回最近最多 35 条操作与状态事件。 |
| `/api/schedule` | 无 | 返回排班设置及当前执行状态。 |
| `/api/screen.jpg` | 无 | 返回当前手机画面 JPEG；没有可用画面时返回 HTTP 503。 |
| `/api/cloud` | 无 | 查询外部穿云投屏分享状态；未配置或外部服务失败时返回 `ok: false`。 |
| `/api/coc/accounts` | 无 | 返回已保存的账号快照摘要和进度。 |
| `/api/list` | 无 | 返回受管游戏配置。 |

`/api/state` 主要字段：

```json
{
  "adb": true,
  "foreground": null,
  "game": null,
  "game_name": null,
  "battery": {"level": "78", "charging": false},
  "screen_on": true,
  "physical_screen_on": true,
  "tasks": {},
  "schedule": {},
  "screen": [1080, 1920],
  "shot_age": 1.2,
  "grab_error": "",
  "ts": 0
}
```

任务状态按 `kihan` 和 `coc` 为键，含 `running`、`phase`（`idle`、`starting`、`running` 或 `unknown`）、`label`、`detail`、`since` 和 `source`。状态未知时不要推断设备已停止。

## POST 路由

这些请求的参数仍通过查询字符串传递。

| 路径 | 参数 | 说明 |
|---|---|---|
| `/api/launch` | `id` 必须为 `kihan` 或 `coc`；可选 `switch_from` | 启动游戏。若另一受管游戏正在运行，页面先让操作者确认并发送已确认的游戏 ID 列表；服务端重新核对状态，不一致时拒绝操作。 |
| `/api/stop` | `id`：`kihan` 或 `coc` | 停止指定游戏及其对应辅助应用。 |
| `/api/tap` | `x`、`y`：整数 | 在手机屏幕坐标执行点按。 |
| `/api/swipe` | `x1`、`y1`、`x2`、`y2`：整数；`ms` 可选，默认 `300` | 执行滑动，`ms` 为持续毫秒数。 |
| `/api/key` | `name`：见下文，默认 `back` | 发送系统按键或控制实体屏。 |
| `/api/cloud/refresh` | 无 | 强制刷新外部投屏分享信息；失败时仍可能 HTTP 200，返回 `ok: false`。 |
| `/api/reconnect` | 无 | 请求 ADB 重连并等待设备，响应 `ok` 表示随后检查到的连接状态。 |
| `/api/clean-lock` | 无 | 二次确认后对应的面板动作：停止所有受管游戏及脚本、关闭常亮并锁屏。只处理面板管理的应用。 |
| `/api/schedule` | JSON 请求体 | 保存排班设置。请求体最大 8192 字节。 |

### 启动确认参数 `switch_from`

`switch_from` 是由页面在用户确认切换时提交的当前受管任务 ID 列表，逗号分隔，例如 `kihan` 或 `kihan,coc`。服务端启动前重新检测活动任务，并要求实际的其他活动任务集合与该参数完全一致；不一致时以 HTTP 200 返回 `ok: false`，页面应刷新状态后重新确认。不要将此参数理解为允许停止列表外的任意应用。

即使确认切换成功，也只有面板配置的游戏和对应辅助应用会被停止。启动火影还依赖部署管理员配置 `GAMEPANEL_KIHAN_URI`；未配置时返回 `ok: false`，且不会执行设备操作。

### `/api/key` 可用名称

- `back`、`home`、`power`、`enter`：Android 系统按键。
- `wake`：亮起 OnePlus 5 实体屏。
- `panel_off`：关闭 OnePlus 5 实体屏，不锁屏、不停止任务。

无效名称返回 HTTP 400。实体屏控制要求兼容的 OnePlus 5，并要求本机已按 README 获取并验证官方 scrcpy v2.4 服务端文件。

### 排班请求体

```json
{
  "enabled": true,
  "rules": [
    {"game": "coc", "start": "22:00", "end": "01:00"}
  ]
}
```

`enabled` 必须是布尔值；`rules` 是数组，最多 32 条。每条 `game` 为 `kihan` 或 `coc`，`start` 和 `end` 使用 24 小时制 `HH:MM`。开始和结束不能相同，时段不能相互重叠，支持跨午夜。时区固定为 `Asia/Shanghai`。运行期间只会管理排班启动并由其持有的任务；不会定时打断其他手动启动的游戏。无效格式返回 HTTP 400，保存失败返回 HTTP 503。

## 独立账号同步接口

`POST /api/coc` 是助手上传账号数据的独立入口，不使用面板令牌。它要求以下请求头：

```text
X-Auth-Email: <管理员配置的同步邮箱>
X-Auth-Password: <管理员配置的同步密码>
Content-Type: application/json
```

请求体使用 JSON 对象。检查凭据：

```json
{"op":"check"}
```

凭据正确返回 HTTP 200 和 `{"success":true,"message":"验证成功"}`；错误也返回 HTTP 200，但 `success` 为 `false`。

导入快照：

```json
{"op":"import","account":{"tag":"#EXAMPLE","buildings":[],"heroes":[]}}
```

`account` 应为游戏导出的单账号 JSON 对象。总请求体大小必须大于 0 且不超过 8 MiB（8 × 1024 × 1024 字节）；请求必须携带正确的 `Content-Length`，不支持 `Transfer-Encoding`。导入存储也会检查序列化后的单账号对象大小。面板手动导入入口另外要求至少包含一个受支持类别数组；同步入口本身只要求 `account` 是对象。进度汇总支持以下类别：

| 类别 | JSON 字段 |
|---|---|
| 主世界建筑 | `buildings` |
| 夜世界建筑 | `buildings2` |
| 主世界英雄 | `heroes` |
| 夜世界英雄 | `heroes2` |
| 主世界兵种 | `units` |
| 夜世界兵种 | `units2` |
| 法术 | `spells` |
| 攻城机器 | `siege_machines` |
| 战宠 | `pets` |
| 主世界陷阱 | `traps` |
| 夜世界陷阱 | `traps2` |
| 守护者 | `guardians` |
| 英雄装备 | `equipment` |
| 助手 | `helpers` |

成功返回 HTTP 200，JSON 中包含 `success: true`；旧快照可能返回 `stale: true`，重复快照可能返回 `duplicate: true`。认证失败的导入返回 HTTP 401；格式或大小错误返回 HTTP 400；数据库故障返回 HTTP 503。

同步邮箱和密码从部署主机私有 `.coc-auth.json` 读取；请根据 `coc-auth.example.json` 自行配置，切勿放入 Git。不要把真实游戏账号导出数据用于公开示例。

`POST /api/coc/import` 是管理页面内部的导入入口，须使用面板令牌认证，不要求 `X-Auth-*` 请求头。它也接收 JSON 对象 `{ "account": { ... } }`，检查是否含支持的类别数据并执行相同的大小与存储校验。

## 投屏服务端接口适配

可选的 `/api/cloud` 与 `/api/cloud/refresh` 使用本机 `cp.json` 中的投屏适配配置。当前客户端逻辑会向第三方服务执行：

- `POST /api/login`，JSON 登录字段为 `username`、`password`，并从响应读取 bearer token。
- `GET /api/share/list?device_id=...`，带 `Authorization: Bearer <token>`。
- 若未找到设备分享，调用 `POST /api/share/create`，JSON 为 `{"device_id":"..."}`，同样带 bearer token。

这是本仓库中的客户端适配协议说明，不代表第三方服务由本项目提供或维护。具体响应格式和服务可用性以用户自己的第三方服务为准。不得在 issue、示例或请求截图中贴出真实 `cp.json`、令牌或分享链接。

## 状态码摘要

| HTTP 状态 | 常见含义 |
|---|---|
| 200 | 请求已处理；仍须检查 JSON 的 `ok` 或 `success`，因为业务失败也可能返回 200。 |
| 400 | 参数、JSON、排班规则或账号导入数据格式错误。 |
| 401 | `/api/coc` 导入凭据无效。 |
| 403 | 面板令牌无效或页面打开时未提供 `?k=`。 |
| 404 | 未知路由。 |
| 503 | 画面、数据库或排班状态暂不可用。 |

对会改变手机状态的请求，应由可信页面/客户端发起，限制网络访问并保护认证信息。该 HTTP 服务不提供 TLS；如确需远程访问，应在可信网络中通过受保护的 HTTPS 反向代理等方式接入。
