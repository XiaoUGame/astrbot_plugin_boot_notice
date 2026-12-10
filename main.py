import asyncio
import contextlib
import signal
import time

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register

BOOT_DELAY_SECONDS = 2.0
READY_POLL_INTERVAL_SECONDS = 0.5
# AstrBot 停止流程整体约 5 秒，这里预留其它插件/管理器的时间
SHUTDOWN_SEND_TIMEOUT_SECONDS = 3.0
_MISSING = object()


@register("astrbot_plugin_boot_notice", "Deepseek,XiaoU", "开关机通知", "1.3.2")
class BootNotice(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        cfg = config or {}

        self.notify_on_boot = cfg.get("notify_on_boot", False)
        self.notify_on_first_message = cfg.get("notify_on_first_message", True)
        self.notify_on_shutdown = cfg.get("notify_on_shutdown", True)
        self.platform_ready_timeout = self._num(
            cfg.get("platform_ready_timeout", 60), 60
        )
        self.boot_retry_count = max(
            1, int(self._num(cfg.get("boot_retry_count", 3), 3))
        )
        self.boot_retry_interval = self._num(cfg.get("boot_retry_interval", 5), 5)
        self.startup_msg = cfg.get("startup_msg") or "✅ AstrBot 已启动"
        self.shutdown_msg = cfg.get("shutdown_msg") or "🛑 AstrBot 正在关闭"

        self.sessions = [s for s in (cfg.get("sessions") or []) if s]
        if not self.sessions:
            logger.error("[boot_notice] 未配置有效 UMO，插件不会发送任何通知")

        self._pending_sessions: set[str] = set()
        self._lock = asyncio.Lock()
        self._boot_task: asyncio.Task | None = None
        self._shutdown_task: asyncio.Task | None = None
        self._shutdown_started = False
        self._signal_installed = False

    @staticmethod
    def _num(value, default: float) -> float:
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            return float(default)

    # ---------- 生命周期 ----------

    @filter.on_astrbot_loaded()
    async def on_loaded(self):
        if not self.sessions:
            return
        if self.notify_on_shutdown:
            self._install_signal_handlers()
        if self.notify_on_boot:
            self._boot_task = asyncio.create_task(self._run_boot_notice())
        elif self.notify_on_first_message:
            # 纯补发模式：先进入待补发，避免漏掉首条消息
            self._pending_sessions.update(self.sessions)
            logger.info("[boot_notice] 已进入待补发状态")

    async def _run_boot_notice(self) -> None:
        try:
            await asyncio.sleep(BOOT_DELAY_SECONDS)
            await self._wait_for_platforms_ready()
            if self._shutdown_started:
                logger.info("[boot_notice] 进程已退出，跳过启动通知")
                return

            remaining = list(self.sessions)
            for attempt in range(1, self.boot_retry_count + 1):
                remaining = await self._send_many(remaining, self.startup_msg)
                if not remaining:
                    return
                if attempt < self.boot_retry_count:
                    logger.warning(
                        f"[boot_notice] 启动通知第 {attempt} 次失败，"
                        f"{self.boot_retry_interval:g} 秒后重试: {', '.join(remaining)}"
                    )
                    await asyncio.sleep(self.boot_retry_interval)

            if self.notify_on_first_message:
                self._pending_sessions.update(remaining)
                logger.warning(f"[boot_notice] 转为等待补发: {', '.join(remaining)}")
            else:
                logger.warning(f"[boot_notice] 启动通知失败: {', '.join(remaining)}")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error(f"[boot_notice] 启动通知流程异常: {e}")

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_any_message(self, event: AstrMessageEvent):
        if event.unified_msg_origin not in self.sessions:
            return
        async with self._lock:
            if not self._pending_sessions:
                return
            pending = list(self._pending_sessions)
            # 先摘除再发送，避免并发消息重复补发
            self._pending_sessions.clear()

        failed = await self._send_many(pending, self.startup_msg)
        if failed:
            async with self._lock:
                self._pending_sessions.update(failed)
            logger.warning(f"[boot_notice] 补发未成功，继续等待: {', '.join(failed)}")

    # ---------- 发送 ----------

    async def _send_many(self, sessions: list[str], text: str) -> list[str]:
        """向多个会话发送，返回发送失败的会话列表。"""
        failed: list[str] = []
        for session in sessions:
            if not await self._send_one(session, text):
                failed.append(session)
        return failed

    async def _send_one(self, session: str, text: str) -> bool:
        inst = None
        session_id = None
        previous_msg_id = _MISSING
        restore = None
        try:
            parts = session.split(":", 2)
            if len(parts) == 3:
                inst = self._get_platform_inst(parts[0])
                if (
                    inst is not None
                    and parts[1] == "GroupMessage"
                    and self._is_qq_official(inst)
                ):
                    session_id = parts[2].rsplit("_", 1)[-1]
                    msg_ids = getattr(inst, "_session_last_message_id", None)
                    if isinstance(msg_ids, dict):
                        previous_msg_id = msg_ids.get(session_id)
                    restore = self._force_qq_group_scene(inst, session_id)

            sent = await self.context.send_message(
                session, MessageChain().message(text)
            )
            ok = sent is not False
        except Exception as e:  # noqa: BLE001
            logger.error(f"[boot_notice] 发送失败 {session}: {e}")
            ok = False
        finally:
            if restore is not None:
                restore()

        if ok and previous_msg_id is not _MISSING:
            msg_ids = getattr(inst, "_session_last_message_id", None)
            current = msg_ids.get(session_id) if isinstance(msg_ids, dict) else None
            # 适配器成功发送后会缓存新 msg_id；没变化说明被跳过或请求失败
            if not current or current == previous_msg_id:
                logger.debug(f"[boot_notice] {session} 未返回新消息 ID，视为未发送")
                ok = False
        return ok

    def _force_qq_group_scene(self, inst, session_id: str):
        """发送期间标记为 group，强制走 QQ 群主动推送接口。

        已有缓存 msg_id 时也必须标记，否则适配器会走频道接口并报“频道不存在”。
        """
        scenes = getattr(inst, "_session_scene", None)
        if not isinstance(scenes, dict):
            return None

        old_scene = scenes.get(session_id, _MISSING)
        scenes[session_id] = "group"

        old_allow = getattr(inst, "_allow_group_proactive_send", _MISSING)
        with contextlib.suppress(Exception):
            inst._allow_group_proactive_send = True
        if old_scene == "group" and old_allow is True:
            return None

        def restore() -> None:
            if old_scene is _MISSING:
                scenes.pop(session_id, None)
            else:
                scenes[session_id] = old_scene
            with contextlib.suppress(Exception):
                if old_allow is _MISSING:
                    delattr(inst, "_allow_group_proactive_send")
                else:
                    inst._allow_group_proactive_send = old_allow

        return restore

    # ---------- 平台就绪检测 ----------

    def _target_platform_ids(self) -> list[str]:
        ids: list[str] = []
        for session in self.sessions:
            platform_id = session.split(":", 1)[0].strip()
            if platform_id and platform_id not in ids:
                ids.append(platform_id)
        return ids

    def _get_platform_inst(self, platform_id: str):
        getter = getattr(self.context, "get_platform_inst", None)
        if not callable(getter):
            return None
        try:
            return getter(platform_id)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[boot_notice] 获取平台实例 {platform_id} 失败: {e}")
            return None

    @staticmethod
    def _is_qq_official(inst) -> bool:
        try:
            return str(getattr(inst.meta(), "name", "")) == "qq_official"
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _qq_official_websocket_state(inst) -> bool | None:
        """True/False 表示 WebSocket 是否 READY，None 表示无法判断。

        botpy 收到网关 READY 后才会给 websocket 对象设置 user。
        """
        sockets = getattr(getattr(inst, "client", None), "_active_websockets", None)
        if sockets is None:
            return None
        for ws in list(sockets):
            session = getattr(ws, "_session", None)
            if getattr(ws, "user", None) or (
                isinstance(session, dict) and session.get("session_id")
            ):
                return True
        return False

    @staticmethod
    def _platform_status_name(inst) -> str:
        status = getattr(inst, "status", None)
        return str(getattr(status, "name", None) or status or "").upper()

    def _is_platform_ready(self, platform_id: str) -> bool:
        inst = self._get_platform_inst(platform_id)
        if inst is None:
            return False
        if self._is_qq_official(inst):
            connected = self._qq_official_websocket_state(inst)
            if connected is not None:
                return connected
        # 其他平台没有统一的连接信号，退化为运行状态判断
        return self._platform_status_name(inst) in ("", "RUNNING")

    async def _wait_for_platforms_ready(self) -> None:
        timeout = self.platform_ready_timeout
        platform_ids = self._target_platform_ids()
        if timeout <= 0 or not platform_ids:
            return
        if not callable(getattr(self.context, "get_platform_inst", None)):
            logger.debug("[boot_notice] 当前版本不支持查询平台实例，跳过就绪等待")
            return

        manager = getattr(self.context, "platform_manager", None)
        configs = getattr(manager, "platforms_config", None)
        enabled = {
            str(c.get("id", "")): c.get("enable", True)
            for c in (configs or [])
            if isinstance(c, dict)
        }
        pending: list[str] = []
        for platform_id in platform_ids:
            if configs is not None and platform_id not in enabled:
                logger.warning(
                    f"[boot_notice] 平台配置中不存在 {platform_id}，跳过等待"
                )
                continue
            if not enabled.get(platform_id, True):
                logger.warning(f"[boot_notice] 平台 {platform_id} 未启用，跳过等待")
                continue
            if not self._is_platform_ready(platform_id):
                pending.append(platform_id)

        if not pending:
            return
        start = time.monotonic()
        waited = ", ".join(pending)
        logger.info(f"[boot_notice] 等待平台就绪: {waited}（最多 {timeout:g} 秒）")
        while pending:
            left = timeout - (time.monotonic() - start)
            if left <= 0:
                logger.warning(
                    f"[boot_notice] 等待平台就绪超时（{timeout:g} 秒），"
                    f"继续发送: {', '.join(pending)}"
                )
                return
            await asyncio.sleep(min(READY_POLL_INTERVAL_SECONDS, left))

            still_pending: list[str] = []
            for platform_id in pending:
                if self._is_platform_ready(platform_id):
                    continue
                if (
                    self._platform_status_name(self._get_platform_inst(platform_id))
                    == "ERROR"
                ):
                    logger.error(f"[boot_notice] 平台 {platform_id} 启动失败，停止等待")
                else:
                    still_pending.append(platform_id)
            pending = still_pending

        logger.info(
            f"[boot_notice] 平台已就绪: {waited}（{time.monotonic() - start:.1f} 秒）"
        )

    # ---------- 关闭通知 ----------

    def _install_signal_handlers(self):
        if self._signal_installed:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.warning("[boot_notice] 无法获取事件循环，跳过信号监听")
            return
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(
                    sig, self._make_signal_handler(sig, signal.getsignal(sig), loop)
                )
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[boot_notice] 挂载信号 {sig} 失败: {e}")
        self._signal_installed = True
        logger.info("[boot_notice] 已挂载进程退出信号监听")

    def _make_signal_handler(self, sig, old_handler, loop):
        # 插件重载后新实例接管信号，避免再串联旧实例的处理器造成重复发送
        if getattr(old_handler, "_boot_notice_handler", False):
            old_handler = getattr(old_handler, "_boot_notice_previous", old_handler)

        def handler(signum, frame):
            logger.info(f"[boot_notice] 收到退出信号 {sig.name}，准备发送关闭通知")
            # 只提前创建任务；terminate() 会等待发送完成
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._start_shutdown_notice)
            # 继续执行框架原有退出逻辑，避免阻断优雅退出
            if callable(old_handler):
                with contextlib.suppress(Exception):
                    old_handler(signum, frame)

        handler._boot_notice_handler = True
        handler._boot_notice_previous = old_handler
        return handler

    def _start_shutdown_notice(self) -> None:
        """在当前事件循环中创建关闭通知任务，进程内只尝试一次。"""
        if self._shutdown_started:
            return
        self._shutdown_started = True
        if self.notify_on_shutdown and self.sessions:
            self._shutdown_task = asyncio.create_task(self._send_shutdown_notice())

    async def _send_shutdown_notice(self) -> None:
        logger.info("[boot_notice] 正在发送关闭通知")
        failed = await self._send_many(self.sessions, self.shutdown_msg)
        if failed:
            logger.warning(f"[boot_notice] 关闭通知未送达: {', '.join(failed)}")
        else:
            logger.info(f"[boot_notice] 关闭通知已发送: {len(self.sessions)} 个会话")

    async def terminate(self):
        """插件被停用/卸载时的兜底触发点"""
        if self._boot_task is not None and not self._boot_task.done():
            self._boot_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._boot_task

        logger.info("[boot_notice] terminate 被调用")
        self._start_shutdown_notice()
        if self._shutdown_task is None:
            return
        try:
            # 平台适配器在插件 terminate 之后才关闭，这里等发送完成再返回
            await asyncio.wait_for(
                self._shutdown_task, timeout=SHUTDOWN_SEND_TIMEOUT_SECONDS
            )
        except TimeoutError:
            logger.warning(
                f"[boot_notice] 关闭通知发送超时"
                f"（{SHUTDOWN_SEND_TIMEOUT_SECONDS:g} 秒），后续会话可能未收到消息"
            )
        except Exception as e:  # noqa: BLE001
            logger.error(f"[boot_notice] 关闭通知发送失败: {e}")
