# astrbot_plugin_boot_notice

在 AstrBot 启动 / 关闭时向指定会话发送通知。

- **启动通知**：平台就绪后主动推送并重试；也可等目标会话来消息后补发。
- **关闭通知**：插件停用 / 卸载，或 AstrBot 正常退出（`Ctrl+C`、`systemctl stop`）时发送。
- **多会话**：逐个发送，失败的目标单独保留。

## 配置

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `notify_on_boot` | bool | `false` | 启动后主动推送（先等平台就绪，再重试） |
| `notify_on_first_message` | bool | `true` | 主动推送失败或未开启时，目标会话来消息后补发 |
| `notify_on_shutdown` | bool | `true` | 停用 / 卸载 / 正常退出时发送关闭消息 |
| `boot_retry_count` | int | `3` | 主动推送最大尝试次数 |
| `boot_retry_interval` | int | `5` | 重试间隔（秒） |
| `platform_ready_timeout` | int | `60` | 等待平台就绪的最长秒数，`0` 表示不等待 |
| `sessions` | list | `[]` | 目标会话 UMO 列表 |
| `startup_msg` | string | `✅ AstrBot 已启动` | 启动消息 |
| `shutdown_msg` | string | `🛑 AstrBot 正在关闭` | 关闭消息 |

启动开关组合：

| `notify_on_boot` | `notify_on_first_message` | 行为 |
|---|---|---|
| ✅ | ❌ | 主动推送，最多 `boot_retry_count` 次；全失败记录 WARN |
| ❌ | ✅ | 不主动推送，目标会话来消息后补发 |
| ✅ | ✅ | 先主动推送，仍失败的会话转为等待补发 |

```json
{
  "notify_on_boot": true,
  "notify_on_first_message": false,
  "notify_on_shutdown": true,
  "boot_retry_count": 3,
  "boot_retry_interval": 5,
  "platform_ready_timeout": 60,
  "sessions": ["default:GroupMessage:群号或会话哈希"],
  "startup_msg": "✅ AstrBot 已启动",
  "shutdown_msg": "🛑 AstrBot 正在关闭"
}
```

## UMO

格式：`平台ID:消息类型:会话ID`。
可在目标会话发送 `/sid` 获取，或在 AstrBot 日志中查看 `unified_msg_origin`。

## 关闭流程

关闭消息在 `terminate()` 中发送。此时 AstrBot 尚未关闭平台适配器，连接可用。
进程收到 `SIGINT` / `SIGTERM` 时，插件会提前创建发送任务并立即放行原有退出逻辑，随后 `terminate()` 等待该任务完成（最多 3 秒）。

## 注意

- 只能拦截正常退出；`SIGKILL` / `docker kill` / 断电时不会发送。
- QQ 官方主动推送依赖适配器内部字段；AstrBot 升级后可能失效，失败会记录 WARN。
- QQ 群与频道子频道在 UMO 中都是 `GroupMessage`，频道目标可能发送失败。
- 插件重载同样会触发 `terminate()`，因此可能发送关闭消息。

## 常见问题

**启动后没收到消息？**
检查 `sessions` 是否为有效 UMO；只开 `notify_on_first_message` 时需要目标会话先发消息；查看日志中的 `[boot_notice]` 记录。

**`No cached msg_id for session ... skip send_by_session`？**
QQ 官方适配器缺少会话上下文时会跳过主动推送。插件发送时会临时补上群场景；若仍出现，说明目标可能不是 QQ 群或适配器实现已变更。

**关闭时没收到消息？**
先确认日志有 `[boot_notice] 收到退出信号` / `terminate 被调用` / `关闭通知已发送`，再看是否被平台频率限制或超时。

## 许可

AGPL-3.0
