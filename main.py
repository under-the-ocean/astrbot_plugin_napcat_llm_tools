from __future__ import annotations

import json
import base64
from pathlib import Path
from typing import Any, Dict, Optional

from astrbot.api import logger
from astrbot.api.event import filter
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.core.platform import AstrMessageEvent
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent
from astrbot.core.star.register import register_llm_tool


@register(
    "astrbot_plugin_napcat_llm_tools",
    "under-the-ocean",
    "为 LLM 提供 NapCat/OneBot 群聊查询与低风险操作工具",
    "0.2.0",
    "https://github.com/under-the-ocean/astrbot_plugin_napcat_llm_tools",
)
class NapCatLLMToolsPlugin(Star):
    def __init__(self, context: Context, config: Optional[Dict[str, Any]] = None):
        super().__init__(context)
        self.config = config or {}
        self.enable_readonly_tools = bool(self.config.get("enable_readonly_tools", True))
        self.enable_low_risk_tools = bool(self.config.get("enable_low_risk_tools", True))
        self.enable_dangerous_tools = bool(self.config.get("enable_dangerous_tools", False))
        self.allowed_user_ids = {str(x) for x in self.config.get("allowed_user_ids", [])}
        self.allowed_group_ids = {str(x) for x in self.config.get("allowed_group_ids", [])}
        self.history_default_count = int(self.config.get("history_default_count", 20))
        self.history_max_count = int(self.config.get("history_max_count", 50))
        self.max_ban_duration = int(self.config.get("max_ban_duration", 3600))
        self.enable_extended_tools = bool(self.config.get("enable_extended_tools", True))
        self.enable_send_message_tools = bool(self.config.get("enable_send_message_tools", False))
        self.data_dir = Path(StarTools.get_data_dir("astrbot_plugin_napcat_llm_tools"))
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.user_settings_file = self.data_dir / "user_settings.json"
        self.user_history_max_counts: Dict[str, int] = self._load_user_settings()

    async def initialize(self):
        self.register_llm_tools()
        logger.info("[NapCatLLMTools] LLM 工具已注册")

    async def terminate(self):
        logger.info("[NapCatLLMTools] 已停止")

    # ================= helpers =================

    def _is_aiocqhttp(self, event: AstrMessageEvent) -> bool:
        """判断当前事件是否可调用 OneBot/NapCat API。

        原实现只接受 AiocqhttpMessageEvent。某些 LLM 工具执行上下文会包装事件，
        导致 isinstance 失败，但 event.bot 仍然暴露 call_action/api.call_action。
        因此这里增加能力检测兜底。
        """
        if isinstance(event, AiocqhttpMessageEvent):
            return True
        bot = getattr(event, "bot", None)
        if hasattr(bot, "call_action"):
            return True
        if hasattr(bot, "api") and hasattr(bot.api, "call_action"):
            return True
        return False

    def _check_platform(self, event: AstrMessageEvent) -> Optional[str]:
        if not self._is_aiocqhttp(event):
            return "当前会话未暴露 OneBot/NapCat call_action 接口，无法调用 NapCat 接口"
        return None

    def _check_group_allowed(self, event: AstrMessageEvent, group_id: Optional[int | str] = None) -> Optional[str]:
        gid = str(group_id or event.get_group_id() or "")
        if self.allowed_group_ids and gid and gid not in self.allowed_group_ids:
            return f"群 {gid} 不在 NapCat 工具允许列表中"
        return None

    def _current_group_id(self, event: AstrMessageEvent) -> str:
        return str(event.get_group_id() or "")

    def _is_current_group_scope(self, event: AstrMessageEvent, group_id: Optional[int | str] = None) -> bool:
        """是否只访问当前群。群聊中不传 group_id 也视为当前群。"""
        current_gid = self._current_group_id(event)
        if not current_gid:
            return False
        if group_id in (None, 0, "", "0"):
            return True
        return str(group_id) == current_gid

    def _check_external_query_allowed(self, event: AstrMessageEvent, group_id: Optional[int | str] = None) -> Optional[str]:
        """非管理员只能查询当前群；查询当前群以外的信息必须是 AstrBot 管理员。"""
        if self._is_current_group_scope(event, group_id):
            return None
        if self._is_astrbot_admin(event):
            return None
        return "只有管理员可查询当前群聊以外的信息"

    def _is_astrbot_admin(self, event: AstrMessageEvent) -> bool:
        """检查当前用户是否在 AstrBot 全局管理员列表中。

        LLM 工具上下文中 event.is_admin() 偶尔可能拿不到真实平台身份，
        因此增加读取 AstrBot 主配置 admins_id 的兜底判断。
        """
        try:
            if event.is_admin():
                return True
        except Exception:
            pass
        try:
            uid = str(event.get_sender_id())
        except Exception:
            uid = ""
        if not uid:
            return False
        try:
            cfg_path = Path("/AstrBot/data/cmd_config.json")
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            admins = {str(x) for x in data.get("admins_id", [])}
            return uid in admins
        except Exception as e:
            logger.warning(f"[NapCatLLMTools] 管理员兜底检查失败: {e}")
            return False

    def _check_danger_allowed(self, event: AstrMessageEvent) -> Optional[str]:
        if not self.enable_dangerous_tools:
            return "高风险 NapCat 工具未启用"
        uid = str(event.get_sender_id())
        # 同时支持 AstrBot 全局管理员 和 插件自定义白名单
        if self._is_astrbot_admin(event):
            return None
        if self.allowed_user_ids and uid in self.allowed_user_ids:
            return None
        return "你不在高风险 NapCat 工具白名单或 AstrBot 管理员列表中"

    async def _call_action(self, event: AstrMessageEvent, action: str, **params) -> Any:
        err = self._check_platform(event)
        if err:
            raise RuntimeError(err)
        bot = event.bot
        if hasattr(bot, "call_action"):
            return await bot.call_action(action, **params)
        if hasattr(bot, "api") and hasattr(bot.api, "call_action"):
            return await bot.api.call_action(action, **params)
        raise RuntimeError("当前 bot 对象未暴露 call_action/api.call_action")

    def _json(self, data: Any) -> str:
        try:
            return json.dumps(data, ensure_ascii=False, indent=2, default=str)
        except Exception:
            return str(data)

    def _load_user_settings(self) -> Dict[str, int]:
        try:
            if not self.user_settings_file.exists():
                return {}
            data = json.loads(self.user_settings_file.read_text(encoding="utf-8"))
            # v0.1.1: history_max_counts 表示“用户允许 LLM 最多读取几条”
            # 兼容旧字段 history_counts。
            counts = data.get("history_max_counts") or data.get("history_counts", {}) if isinstance(data, dict) else {}
            return {str(k): self._limit_count(int(v)) for k, v in counts.items()}
        except Exception as e:
            logger.warning(f"[NapCatLLMTools] 读取用户设置失败: {e}")
            return {}

    def _save_user_settings(self):
        try:
            data = {"history_max_counts": self.user_history_max_counts}
            self.user_settings_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            logger.warning(f"[NapCatLLMTools] 保存用户设置失败: {e}")

    def _session_key(self, event: AstrMessageEvent) -> str:
        try:
            return str(event.message_obj.session_id)
        except Exception:
            gid = event.get_group_id()
            return f"group:{gid}" if gid else f"user:{event.get_sender_id()}"

    def _limit_count(self, count: Optional[int]) -> int:
        if not count or count <= 0:
            count = self.history_default_count
        return max(1, min(int(count), self.history_max_count))

    def _history_count_for_event(self, event: AstrMessageEvent, count: Optional[int]) -> int:
        """计算本次实际读取条数：LLM 决定请求条数，用户决定当前会话上限，全局配置兜底上限。"""
        requested = int(count) if count and int(count) > 0 else self.history_default_count
        global_limited = self._limit_count(requested)
        user_max = self.user_history_max_counts.get(self._session_key(event), self.history_max_count)
        user_max = self._limit_count(user_max)
        return max(1, min(global_limited, user_max))

    # ================= commands =================

    @filter.command("napcat历史上限")
    async def set_napcat_history_max_count(self, event: AstrMessageEvent, count: int = 0):
        """设置当前会话允许 LLM 最多读取几条群历史消息。"""
        if not count:
            current = self.user_history_max_counts.get(self._session_key(event), self.history_max_count)
            yield event.plain_result(f"当前会话允许 LLM 最多读取 {current} 条消息；全局硬上限 {self.history_max_count} 条。用法：/napcat历史上限 30")
            return
        count = self._limit_count(count)
        self.user_history_max_counts[self._session_key(event)] = count
        self._save_user_settings()
        yield event.plain_result(f"已设置当前会话允许 LLM 最多读取 {count} 条历史消息。LLM 仍可自行决定本次读取更少条数。")

    @filter.command("napcat历史上限重置")
    async def reset_napcat_history_max_count(self, event: AstrMessageEvent):
        """重置当前会话允许 LLM 读取群历史消息的最大条数。"""
        key = self._session_key(event)
        if key in self.user_history_max_counts:
            del self.user_history_max_counts[key]
            self._save_user_settings()
        yield event.plain_result(f"已重置当前会话历史消息上限，恢复全局上限 {self.history_max_count} 条。")

    @filter.command("napcat历史条数")
    async def compat_set_napcat_history_count(self, event: AstrMessageEvent, count: int = 0):
        """兼容旧命令：设置当前会话允许 LLM 最多读取几条群历史消息。"""
        async for result in self.set_napcat_history_max_count(event, count):
            yield result

    @filter.command("napcat历史条数重置")
    async def compat_reset_napcat_history_count(self, event: AstrMessageEvent):
        """兼容旧命令：重置当前会话历史消息上限。"""
        async for result in self.reset_napcat_history_max_count(event):
            yield result

    # ================= tools =================

    def register_llm_tools(self):
        # Single-dispatch mode: 为避免 LLM 工具过多导致卡顿，只注册一个总入口工具。
        # 其他 NapCat/OneBot 接口通过 action + params_json 参数调用。
        self._register_single_dispatch_tool()

    def _single_dispatch_policy(self, action: str) -> Dict[str, Any]:
        """统一入口的权限策略。

        目标：只暴露一个 LLM 工具，但尽量保持旧版多工具时的权限边界。
        未列出的接口默认按 readonly + require_admin 处理，避免统一入口意外放大权限。
        """
        readonly_admin = {
            "get_group_list", "get_friend_list", "get_friend_msg_history", "get_group_system_msg",
            "get_group_ignore_add_request", "get_group_ignored_notifies", "get_friends_with_category",
            "get_unidirectional_friend_list", "get_stranger_info", "get_profile_like",
            "get_private_file_url", "get_doubt_friends_add_request", "nc_get_user_status",
            "get_collection_list", "get_recent_contact", "get_online_clients", "get_status",
            "get_version_info",
        }
        readonly_public = {
            "get_login_info", "get_msg", "get_image", "get_record", "can_send_image",
            "can_send_record", "get_file", "get_emoji_likes", "ocr_image", "get_ai_characters",
            "get_ai_record",
        }
        group_scoped_readonly = {
            "get_group_info", "get_group_member_info", "get_group_member_list", "get_group_msg_history",
            "get_group_root_files", "get_group_file_url", "get_group_file_system_info",
            "get_group_files_by_folder", "get_essence_msg_list", "_get_group_notice",
            "get_qun_album_list", "get_group_album_media_list", "get_group_honor_info",
            "get_group_at_all_remain", "get_group_shut_list", "get_ai_characters",
        }
        low_public = {
            "send_poke", "group_poke", "friend_poke", "set_msg_emoji_like", "mark_msg_as_read",
            "mark_group_msg_as_read", "mark_private_msg_as_read", "send_like", "download_file",
            "upload_group_file", "upload_private_file", "send_group_ai_record", "receive_online_file",
            "refuse_online_file", "cancel_online_file", "send_online_file", "send_online_folder",
            "set_essence_msg", "delete_essence_msg", "set_group_todo", "complete_group_todo",
            "cancel_group_todo", "_send_group_notice", "upload_image_to_qun_album",
            "do_group_album_comment", "set_group_album_media_like",
        }
        send_message_actions = {
            "send_group_msg", "send_private_msg", "send_msg", "send_forward_msg",
            "send_group_forward_msg", "send_private_forward_msg", "send_flash_msg",
        }
        dangerous = {
            "delete_msg", "set_group_ban", "set_group_kick", "set_group_card", "set_group_whole_ban",
            "set_group_kick_members", "set_group_admin", "set_group_name", "set_group_leave",
            "set_group_special_title", "set_group_portrait", "set_group_remark", "set_group_search",
            "set_group_add_request", "set_group_add_option", "set_group_robot_add_option",
            "delete_friend", "set_friend_remark", "set_friend_add_request",
            "set_doubt_friends_add_request", "create_group_file_folder", "delete_group_file",
            "delete_group_folder", "rename_group_file", "move_group_file", "trans_group_file",
            "_del_group_notice", "del_group_album_media",
        }
        require_admin_low = {
            "send_private_msg", "send_msg", "send_forward_msg", "send_private_forward_msg",
            "send_flash_msg", "upload_private_file", "send_online_file", "send_online_folder",
            "download_file", "send_like",
        }
        group_scoped_low_or_danger = {
            "send_group_msg", "send_group_forward_msg", "send_flash_msg", "send_poke", "group_poke",
            "upload_group_file", "send_group_ai_record", "set_group_todo", "complete_group_todo",
            "cancel_group_todo", "_send_group_notice", "upload_image_to_qun_album",
            "do_group_album_comment", "set_group_album_media_like", "set_group_ban",
            "set_group_kick", "set_group_card", "set_group_whole_ban", "set_group_kick_members",
            "set_group_admin", "set_group_name", "set_group_leave", "set_group_special_title",
            "set_group_portrait", "set_group_remark", "set_group_search", "create_group_file_folder",
            "delete_group_file", "delete_group_folder", "rename_group_file", "move_group_file",
            "trans_group_file", "_del_group_notice", "del_group_album_media",
        }

        if action in dangerous:
            risk = "dangerous"
        elif action in send_message_actions or action in low_public:
            risk = "low"
        else:
            risk = "readonly"

        return {
            "risk": risk,
            "require_admin": action in readonly_admin or action in require_admin_low or action not in (readonly_public | group_scoped_readonly | low_public | send_message_actions | dangerous),
            "group_scoped": action in group_scoped_readonly or action in group_scoped_low_or_danger,
            "send_message": action in send_message_actions,
        }

    def _check_single_dispatch_allowed(self, event: AstrMessageEvent, action: str, params: Dict[str, Any]) -> Optional[str]:
        policy = self._single_dispatch_policy(action)
        risk = policy.get("risk", "readonly")

        if risk == "readonly" and not self.enable_readonly_tools:
            return "只读 NapCat 工具未启用"
        if risk == "low" and not self.enable_low_risk_tools:
            return "低风险 NapCat 工具未启用"
        if risk == "dangerous":
            err = self._check_danger_allowed(event)
            if err:
                return err

        if policy.get("send_message") and not self.enable_send_message_tools:
            return "发送消息类 NapCat 工具未启用"

        if policy.get("require_admin") and not self._is_astrbot_admin(event):
            return "只有管理员可查询当前群聊以外的信息"

        if policy.get("group_scoped"):
            err = self._resolve_group_scope_params(event, params, require_group=True)
            if err:
                return err

        # 对显式传入 group_id 的未知/非群策略接口，也做群白名单与跨群权限检查。
        elif "group_id" in params:
            err = self._resolve_group_scope_params(event, params, require_group=False)
            if err:
                return err

        if action == "set_group_ban" and "duration" in params:
            try:
                params["duration"] = min(int(params["duration"]), int(self.max_ban_duration))
            except Exception:
                pass

        if action == "get_group_msg_history":
            count = params.get("count")
            params["count"] = self._history_count_for_event(event, int(count) if count else 0)

        return None

    def _prepare_ocr_image_param(self, params: Dict[str, Any]) -> None:
        """NapCat ocr_image 兼容处理。

        QQ/NapCat OCR 对本地路径支持不稳定，这里将可读本地文件自动转为
        OneBot 常用的 base64:// 前缀格式；如果传入的是裸 base64，也自动补前缀。
        URL、file_id、base64:// 原样保留。
        """
        image = params.get("image")
        if not isinstance(image, str) or not image.strip():
            return
        image = image.strip()
        lower = image.lower()
        if lower.startswith(("http://", "https://", "base64://")):
            params["image"] = image
            return

        # 本地文件路径 -> base64://...
        try:
            path = Path(image)
            if path.exists() and path.is_file():
                params["image"] = "base64://" + base64.b64encode(path.read_bytes()).decode("ascii")
                return
        except Exception as e:
            logger.warning(f"[NapCatLLMTools] OCR 图片路径转 base64 失败: {e}")

        # 裸 base64 -> base64://...，尽量保守判断，避免误伤 file_id
        compact = image.replace("\n", "").replace("\r", "").strip()
        if len(compact) > 128:
            try:
                base64.b64decode(compact, validate=True)
                params["image"] = "base64://" + compact
                return
            except Exception:
                pass

        params["image"] = image

    def _register_single_dispatch_tool(self):
        @register_llm_tool(name="napcat_call")
        async def napcat_call(event: AstrMessageEvent, action: str, params_json: str = "{}"):
            """调用 NapCat/OneBot 接口的统一入口。

            Args:
                action(string): OneBot/NapCat action 名称，例如 get_login_info、get_group_list、ocr_image、set_group_ban。
                params_json(string): JSON 对象字符串，作为 action 参数；无参数时填 {}。
            """
            try:
                action = str(action).strip()
                if not action:
                    return "请提供 action"

                try:
                    params = json.loads(params_json or "{}")
                except Exception as e:
                    return f"params_json 不是合法 JSON 对象: {e}"
                if params is None:
                    params = {}
                if not isinstance(params, dict):
                    return 'params_json 必须是 JSON 对象字符串，例如 {"image":"图片链接/本地base64/文件路径"}'

                if action == "ocr_image":
                    self._prepare_ocr_image_param(params)

                err = self._check_single_dispatch_allowed(event, action, params)
                if err:
                    return err

                return self._json(await self._call_action(event, action, **params))
            except Exception as e:
                return f"调用 {action} 失败: {e}"

    def _register_readonly_tools(self):
        @register_llm_tool(name="napcat_get_login_info")
        async def napcat_get_login_info(event: AstrMessageEvent):
            """获取当前登录 QQ 账号信息。

            Args:
            """
            try:
                return self._json(await self._call_action(event, "get_login_info"))
            except Exception as e:
                return f"获取登录信息失败: {e}"

        @register_llm_tool(name="napcat_get_group_list")
        async def napcat_get_group_list(event: AstrMessageEvent):
            """获取机器人加入的群列表。

            Args:
            """
            try:
                if not self._is_astrbot_admin(event):
                    return "只有管理员可查询当前群聊以外的信息"
                return self._json(await self._call_action(event, "get_group_list"))
            except Exception as e:
                return f"获取群列表失败: {e}"

        @register_llm_tool(name="napcat_get_group_info")
        async def napcat_get_group_info(event: AstrMessageEvent, group_id: int = 0):
            """获取群信息。不传 group_id 时默认当前群；非管理员只能查询当前群。

            Args:
                group_id(number): 群号。群聊内可不传；私聊或查询其他群时必须传，且仅管理员可查询当前群以外的信息。
            """
            try:
                gid = group_id or event.get_group_id()
                if not gid:
                    return "请提供 group_id，当前会话也不是群聊"
                err = self._check_external_query_allowed(event, group_id)
                if err:
                    return err
                err = self._check_group_allowed(event, gid)
                if err:
                    return err
                return self._json(await self._call_action(event, "get_group_info", group_id=int(gid)))
            except Exception as e:
                return f"获取群信息失败: {e}"

        @register_llm_tool(name="napcat_get_group_member_info")
        async def napcat_get_group_member_info(event: AstrMessageEvent, user_id: int, group_id: int = 0, no_cache: bool = False):
            """获取群成员信息。不传 group_id 时默认当前群；非管理员只能查询当前群。

            Args:
                user_id(number): QQ 号。
                group_id(number): 群号。群聊内可不传；私聊或查询其他群时必须传，且仅管理员可查询当前群以外的信息。
                no_cache(boolean): 是否不使用缓存。
            """
            try:
                gid = group_id or event.get_group_id()
                if not gid:
                    return "请提供 group_id，当前会话也不是群聊"
                err = self._check_external_query_allowed(event, group_id)
                if err:
                    return err
                err = self._check_group_allowed(event, gid)
                if err:
                    return err
                return self._json(await self._call_action(event, "get_group_member_info", group_id=int(gid), user_id=int(user_id), no_cache=bool(no_cache)))
            except Exception as e:
                return f"获取群成员信息失败: {e}"

        @register_llm_tool(name="napcat_get_group_member_list")
        async def napcat_get_group_member_list(event: AstrMessageEvent, group_id: int = 0):
            """获取群成员列表。不传 group_id 时默认当前群；非管理员只能查询当前群。

            Args:
                group_id(number): 群号。群聊内可不传；私聊或查询其他群时必须传，且仅管理员可查询当前群以外的信息。
            """
            try:
                gid = group_id or event.get_group_id()
                if not gid:
                    return "请提供 group_id，当前会话也不是群聊"
                err = self._check_external_query_allowed(event, group_id)
                if err:
                    return err
                err = self._check_group_allowed(event, gid)
                if err:
                    return err
                return self._json(await self._call_action(event, "get_group_member_list", group_id=int(gid)))
            except Exception as e:
                return f"获取群成员列表失败: {e}"

        @register_llm_tool(name="napcat_get_msg")
        async def napcat_get_msg(event: AstrMessageEvent, message_id: int):
            """根据 message_id 获取消息详情。

            Args:
                message_id(number): 消息 ID。
            """
            try:
                return self._json(await self._call_action(event, "get_msg", message_id=int(message_id)))
            except Exception as e:
                return f"获取消息失败: {e}"

        @register_llm_tool(name="napcat_get_group_msg_history")
        async def napcat_get_group_msg_history(event: AstrMessageEvent, group_id: int = 0, count: int = 0, message_seq: int = 0):
            """获取群历史消息。不传 group_id 时默认当前群；非管理员只能查询当前群。count 由 LLM 决定本次想读取几条，最终会被用户设置的当前会话上限和全局上限限制。

            Args:
                group_id(number): 群号。群聊内可不传；私聊或查询其他群时必须传，且仅管理员可查询当前群以外的信息。
                count(number): 本次想读取的消息数量。
                message_seq(number): 起始消息序号，可不传。
            """
            try:
                gid = group_id or event.get_group_id()
                if not gid:
                    return "请提供 group_id，当前会话也不是群聊"
                err = self._check_external_query_allowed(event, group_id)
                if err:
                    return err
                err = self._check_group_allowed(event, gid)
                if err:
                    return err
                payload = {"group_id": int(gid), "count": self._history_count_for_event(event, count)}
                if message_seq:
                    payload["message_seq"] = int(message_seq)
                return self._json(await self._call_action(event, "get_group_msg_history", **payload))
            except Exception as e:
                return f"获取群历史消息失败: {e}"

        @register_llm_tool(name="napcat_get_friend_list")
        async def napcat_get_friend_list(event: AstrMessageEvent):
            """获取好友列表。

            Args:
            """
            try:
                if not self._is_astrbot_admin(event):
                    return "只有管理员可查询当前群聊以外的信息"
                return self._json(await self._call_action(event, "get_friend_list"))
            except Exception as e:
                return f"获取好友列表失败: {e}"

        @register_llm_tool(name="napcat_get_group_root_files")
        async def napcat_get_group_root_files(event: AstrMessageEvent, group_id: int = 0):
            """获取群根目录文件列表。不传 group_id 时默认当前群；非管理员只能查询当前群。

            Args:
                group_id(number): 群号。群聊内可不传；私聊或查询其他群时必须传，且仅管理员可查询当前群以外的信息。
            """
            try:
                gid = group_id or event.get_group_id()
                if not gid:
                    return "请提供 group_id，当前会话也不是群聊"
                err = self._check_external_query_allowed(event, group_id)
                if err:
                    return err
                err = self._check_group_allowed(event, gid)
                if err:
                    return err
                return self._json(await self._call_action(event, "get_group_root_files", group_id=int(gid)))
            except Exception as e:
                return f"获取群文件列表失败: {e}"

        @register_llm_tool(name="napcat_get_group_file_url")
        async def napcat_get_group_file_url(event: AstrMessageEvent, group_id: int, file_id: str, busid: int):
            """获取群文件下载链接；非管理员只能查询当前群。

            Args:
                group_id(number): 群号。查询当前群以外的信息仅管理员可用。
                file_id(string): 群文件 ID。
                busid(number): 群文件 busid。
            """
            try:
                err = self._check_external_query_allowed(event, group_id)
                if err:
                    return err
                err = self._check_group_allowed(event, group_id)
                if err:
                    return err
                return self._json(await self._call_action(event, "get_group_file_url", group_id=int(group_id), file_id=str(file_id), busid=int(busid)))
            except Exception as e:
                return f"获取群文件链接失败: {e}"

    def _register_low_risk_tools(self):
        @register_llm_tool(name="napcat_send_poke")
        async def napcat_send_poke(event: AstrMessageEvent, user_id: int, group_id: int = 0):
            """戳一戳用户。群聊内默认戳当前群成员；非管理员不能指定当前群以外的群。

            Args:
                user_id(number): 要戳一戳的 QQ 号。
                group_id(number): 群号。群聊内可不传；指定当前群以外群仅管理员可用。
            """
            try:
                gid = group_id or event.get_group_id()
                if gid:
                    err = self._check_external_query_allowed(event, group_id)
                    if err:
                        return err
                    err = self._check_group_allowed(event, gid)
                    if err:
                        return err
                    try:
                        return self._json(await self._call_action(event, "send_poke", group_id=int(gid), user_id=int(user_id)))
                    except Exception:
                        return self._json(await self._call_action(event, "group_poke", group_id=int(gid), user_id=int(user_id)))
                return self._json(await self._call_action(event, "friend_poke", user_id=int(user_id)))
            except Exception as e:
                return f"戳一戳失败: {e}"

        @register_llm_tool(name="napcat_set_msg_emoji_like")
        async def napcat_set_msg_emoji_like(event: AstrMessageEvent, message_id: int, emoji_id: str, set: bool = True):
            """给消息贴/取消表情回应。

            Args:
                message_id(number): 消息 ID。
                emoji_id(string): 表情 ID。
                set(boolean): true 表示贴表情，false 表示取消。
            """
            try:
                return self._json(await self._call_action(event, "set_msg_emoji_like", message_id=int(message_id), emoji_id=str(emoji_id), set=bool(set)))
            except Exception as e:
                return f"设置消息表情回应失败: {e}"

        @register_llm_tool(name="napcat_mark_msg_as_read")
        async def napcat_mark_msg_as_read(event: AstrMessageEvent, message_id: int):
            """标记指定消息为已读。

            Args:
                message_id(number): 消息 ID。
            """
            try:
                return self._json(await self._call_action(event, "mark_msg_as_read", message_id=int(message_id)))
            except Exception as e:
                return f"标记消息已读失败: {e}"

    def _register_dangerous_tools(self):
        @register_llm_tool(name="napcat_delete_msg")
        async def napcat_delete_msg(event: AstrMessageEvent, message_id: int):
            """撤回消息。高风险工具，默认关闭，需要白名单。

            Args:
                message_id(number): 消息 ID。
            """
            try:
                err = self._check_danger_allowed(event)
                if err:
                    return err
                return self._json(await self._call_action(event, "delete_msg", message_id=int(message_id)))
            except Exception as e:
                return f"撤回消息失败: {e}"

        @register_llm_tool(name="napcat_set_group_ban")
        async def napcat_set_group_ban(event: AstrMessageEvent, user_id: int, duration: int, group_id: int = 0):
            """禁言群成员。高风险工具，默认关闭，需要白名单。duration 单位秒，受配置上限限制。

            Args:
                user_id(number): 要禁言的 QQ 号。
                duration(number): 禁言时长，单位秒。
                group_id(number): 群号。群聊内可不传。
            """
            try:
                err = self._check_danger_allowed(event)
                if err:
                    return err
                gid = group_id or event.get_group_id()
                if not gid:
                    return "请提供 group_id，当前会话也不是群聊"
                err = self._check_external_query_allowed(event, group_id)
                if err:
                    return err
                err = self._check_group_allowed(event, gid)
                if err:
                    return err
                duration = max(0, min(int(duration), self.max_ban_duration))
                return self._json(await self._call_action(event, "set_group_ban", group_id=int(gid), user_id=int(user_id), duration=duration))
            except Exception as e:
                return f"禁言失败: {e}"

        @register_llm_tool(name="napcat_set_group_kick")
        async def napcat_set_group_kick(event: AstrMessageEvent, user_id: int, group_id: int = 0, reject_add_request: bool = False):
            """踢出群成员。高风险工具，默认关闭，需要白名单。

            Args:
                user_id(number): 要踢出的 QQ 号。
                group_id(number): 群号。群聊内可不传。
                reject_add_request(boolean): 是否拒绝后续加群请求。
            """
            try:
                err = self._check_danger_allowed(event)
                if err:
                    return err
                gid = group_id or event.get_group_id()
                if not gid:
                    return "请提供 group_id，当前会话也不是群聊"
                err = self._check_external_query_allowed(event, group_id)
                if err:
                    return err
                err = self._check_group_allowed(event, gid)
                if err:
                    return err
                return self._json(await self._call_action(event, "set_group_kick", group_id=int(gid), user_id=int(user_id), reject_add_request=bool(reject_add_request)))
            except Exception as e:
                return f"踢人失败: {e}"

        @register_llm_tool(name="napcat_set_group_card")
        async def napcat_set_group_card(event: AstrMessageEvent, user_id: int, card: str, group_id: int = 0):
            """设置群名片。高风险工具，默认关闭，需要白名单。

            Args:
                user_id(number): 要设置名片的 QQ 号。
                card(string): 群名片。
                group_id(number): 群号。群聊内可不传。
            """
            try:
                err = self._check_danger_allowed(event)
                if err:
                    return err
                gid = group_id or event.get_group_id()
                if not gid:
                    return "请提供 group_id，当前会话也不是群聊"
                err = self._check_external_query_allowed(event, group_id)
                if err:
                    return err
                err = self._check_group_allowed(event, gid)
                if err:
                    return err
                return self._json(await self._call_action(event, "set_group_card", group_id=int(gid), user_id=int(user_id), card=str(card)))
            except Exception as e:
                return f"设置群名片失败: {e}"

    # ================= extended generic tools =================

    def _arg(self, name: str, type_: str, description: str) -> Dict[str, str]:
        return {"type": type_, "name": name, "description": description}

    def _normalize_param_value(self, value: Any, type_: str) -> Any:
        if value is None:
            return None
        try:
            if type_ == "number":
                if isinstance(value, bool):
                    return int(value)
                if isinstance(value, (int, float)):
                    return int(value)
                if isinstance(value, str) and value.strip() != "":
                    return int(value)
            if type_ == "boolean":
                if isinstance(value, bool):
                    return value
                if isinstance(value, str):
                    return value.strip().lower() in {"1", "true", "yes", "on", "是", "启用"}
                return bool(value)
            if type_ == "array":
                if isinstance(value, list):
                    return value
                if isinstance(value, str):
                    try:
                        parsed = json.loads(value)
                        return parsed if isinstance(parsed, list) else [parsed]
                    except Exception:
                        return [x.strip() for x in value.split(",") if x.strip()]
                return [value]
            if type_ == "object":
                if isinstance(value, dict):
                    return value
                if isinstance(value, str) and value.strip():
                    try:
                        parsed = json.loads(value)
                        if isinstance(parsed, dict):
                            return parsed
                    except Exception:
                        pass
                return value
            return str(value)
        except Exception:
            return value

    def _resolve_group_scope_params(self, event: AstrMessageEvent, params: Dict[str, Any], require_group: bool = False) -> Optional[str]:
        if "group_id" not in params and require_group:
            gid = event.get_group_id()
            if gid:
                params["group_id"] = int(gid)
        if "group_id" in params:
            gid = params.get("group_id") or event.get_group_id()
            if not gid:
                return "请提供 group_id，当前会话也不是群聊"
            err = self._check_external_query_allowed(event, params.get("group_id"))
            if err:
                return err
            err = self._check_group_allowed(event, gid)
            if err:
                return err
            params["group_id"] = int(gid)
        elif require_group:
            return "请提供 group_id，当前会话也不是群聊"
        return None

    def _make_generic_tool(self, action: str, spec: Dict[str, Any]):
        arg_specs = spec.get("args", [])
        risk = spec.get("risk", "readonly")
        require_admin = bool(spec.get("require_admin", False))
        require_group = bool(spec.get("require_group", False))
        group_scoped = bool(spec.get("group_scoped", False)) or any(a.get("name") == "group_id" for a in arg_specs)
        defaults = spec.get("defaults", {})
        max_fields = spec.get("max", {})

        async def generic_tool(event: AstrMessageEvent, *args, **kwargs):
            try:
                if risk == "dangerous":
                    err = self._check_danger_allowed(event)
                    if err:
                        return err
                if require_admin and not self._is_astrbot_admin(event):
                    return "只有管理员可查询当前群聊以外的信息"

                params: Dict[str, Any] = dict(defaults)
                for arg in arg_specs:
                    name = arg["name"]
                    if name in kwargs and kwargs[name] is not None:
                        value = kwargs[name]
                    else:
                        continue
                    value = self._normalize_param_value(value, arg.get("type", "string"))
                    if value in ("", None) and not arg.get("required", False):
                        continue
                    if name in max_fields and value is not None:
                        try:
                            value = min(int(value), int(max_fields[name]))
                        except Exception:
                            pass
                    params[name] = value

                if action in {"send_group_msg", "send_private_msg"} and not self.enable_send_message_tools:
                    return "发送消息类 NapCat 工具未启用"

                if action == "get_group_msg_history":
                    count = params.get("count")
                    params["count"] = self._history_count_for_event(event, int(count) if count else 0)

                if group_scoped or require_group:
                    err = self._resolve_group_scope_params(event, params, require_group=require_group)
                    if err:
                        return err

                return self._json(await self._call_action(event, action, **params))
            except Exception as e:
                return f"调用 {action} 失败: {e}"

        generic_tool.__name__ = f"napcat_{action}"
        return generic_tool

    def _register_extended_tool_specs(self, specs: Dict[str, Dict[str, Any]]):
        existing = {
            "get_login_info", "get_group_list", "get_group_info", "get_group_member_info", "get_group_member_list",
            "get_msg", "get_group_msg_history", "get_friend_list", "get_group_root_files", "get_group_file_url",
            "send_poke", "group_poke", "friend_poke", "set_msg_emoji_like", "mark_msg_as_read",
            "delete_msg", "set_group_ban", "set_group_kick", "set_group_card",
        }
        for action, spec in specs.items():
            if action in existing:
                continue
            func_args = []
            for a in spec.get("args", []):
                arg = {"type": a["type"], "name": a["name"], "description": a.get("description", "")}
                if a["type"] == "array":
                    arg["items"] = {"type": "object"}
                func_args.append(arg)
            desc = spec.get("desc", f"调用 NapCat/OneBot 接口 {action}")
            StarTools.register_llm_tool(
                f"napcat_{action}",
                func_args,
                desc,
                self._make_generic_tool(action, spec),
            )

    def _register_extended_tools(self):
        N = "number"; S = "string"; B = "boolean"; O = "object"; A = "array"
        gid = self._arg("group_id", N, "群号。群聊内可不传；指定当前群以外群仅管理员可用。")
        uid = self._arg("user_id", N, "QQ 号。")
        mid = self._arg("message_id", N, "消息 ID。")
        count = self._arg("count", N, "读取数量，会受到插件上限限制。")
        msg = self._arg("message", S, "消息内容，建议传纯文本或 OneBot 消息段 JSON 字符串。")

        specs: Dict[str, Dict[str, Any]] = {
            # 消息 / 历史
            "get_forward_msg": {"risk": "readonly", "desc": "获取合并转发消息内容。", "args": [self._arg("message_id", S, "合并转发消息 ID。")]},
            "mark_group_msg_as_read": {"risk": "low", "desc": "标记群消息已读。", "group_scoped": True, "args": [gid, mid]},
            "mark_private_msg_as_read": {"risk": "low", "desc": "标记私聊消息已读。", "args": [uid, mid]},
            "get_friend_msg_history": {"risk": "readonly", "require_admin": True, "desc": "获取好友历史消息。仅管理员可用。", "args": [uid, count, self._arg("message_seq", N, "起始消息序号，可不传。")]},
            "send_group_msg": {"risk": "low", "desc": "发送群消息。默认关闭，需要 enable_send_message_tools。", "group_scoped": True, "args": [gid, msg]},
            "send_private_msg": {"risk": "low", "require_admin": True, "desc": "发送私聊消息。默认关闭且仅管理员可用。", "args": [uid, msg]},
            "send_msg": {"risk": "low", "require_admin": True, "desc": "发送消息。默认关闭且仅管理员可用。", "args": [self._arg("message_type", S, "private 或 group。"), uid, gid, msg]},
            "send_forward_msg": {"risk": "low", "require_admin": True, "desc": "发送合并转发消息。仅管理员可用。", "args": [self._arg("messages", A, "转发节点数组。"), uid, gid]},
            "send_group_forward_msg": {"risk": "low", "desc": "发送群合并转发消息。", "group_scoped": True, "args": [gid, self._arg("messages", A, "转发节点数组。")]},
            "send_private_forward_msg": {"risk": "low", "require_admin": True, "desc": "发送私聊合并转发消息。仅管理员可用。", "args": [uid, self._arg("messages", A, "转发节点数组.")]},
            "send_flash_msg": {"risk": "low", "require_admin": True, "desc": "发送闪照/闪消息。仅管理员可用。", "args": [self._arg("message_type", S, "private 或 group。"), uid, gid, msg]},

            # 群只读
            "get_group_info_ex": {"risk": "readonly", "desc": "获取扩展群信息。", "group_scoped": True, "args": [gid]},
            "get_group_detail_info": {"risk": "readonly", "desc": "获取群详细信息。", "group_scoped": True, "args": [gid]},
            "get_group_honor_info": {"risk": "readonly", "desc": "获取群荣誉信息。", "group_scoped": True, "args": [gid, self._arg("type", S, "荣誉类型，如 all/talkative/performer 等。默认 all。")], "defaults": {"type": "all"}},
            "get_group_at_all_remain": {"risk": "readonly", "desc": "获取群 @全体成员 剩余次数。", "group_scoped": True, "args": [gid]},
            "get_group_shut_list": {"risk": "readonly", "desc": "获取群禁言列表。", "group_scoped": True, "args": [gid]},
            "get_group_system_msg": {"risk": "readonly", "require_admin": True, "desc": "获取群系统消息。仅管理员可用。", "args": []},
            "get_group_ignore_add_request": {"risk": "readonly", "require_admin": True, "desc": "获取已忽略加群请求。仅管理员可用。", "args": []},
            "get_group_ignored_notifies": {"risk": "readonly", "require_admin": True, "desc": "获取已忽略群通知。仅管理员可用。", "args": []},

            # 群管理危险
            "set_group_whole_ban": {"risk": "dangerous", "desc": "设置全群禁言。", "group_scoped": True, "args": [gid, self._arg("enable", B, "是否开启全群禁言。")]},
            "set_group_kick_members": {"risk": "dangerous", "desc": "批量踢出群成员。", "group_scoped": True, "args": [gid, self._arg("user_ids", A, "要踢出的 QQ 号数组。"), self._arg("reject_add_request", B, "是否拒绝后续加群。")]},
            "set_group_admin": {"risk": "dangerous", "desc": "设置/取消群管理员。", "group_scoped": True, "args": [gid, uid, self._arg("enable", B, "是否设为管理员。")]},
            "set_group_name": {"risk": "dangerous", "desc": "设置群名。", "group_scoped": True, "args": [gid, self._arg("group_name", S, "新群名。")]},
            "set_group_leave": {"risk": "dangerous", "desc": "退出群。", "group_scoped": True, "args": [gid, self._arg("is_dismiss", B, "是否解散群。仅群主可能有效。")]},
            "set_group_special_title": {"risk": "dangerous", "desc": "设置群成员专属头衔。", "group_scoped": True, "args": [gid, uid, self._arg("special_title", S, "专属头衔。"), self._arg("duration", N, "持续时间，通常填 -1 或 0。")]},
            "set_group_portrait": {"risk": "dangerous", "desc": "设置群头像。", "group_scoped": True, "args": [gid, self._arg("file", S, "图片文件路径或 URL。") ]},
            "set_group_remark": {"risk": "dangerous", "desc": "设置群备注。", "group_scoped": True, "args": [gid, self._arg("remark", S, "群备注。") ]},
            "set_group_search": {"risk": "dangerous", "desc": "设置群搜索相关配置。", "group_scoped": True, "args": [gid, self._arg("enable", B, "是否允许被搜索。") ]},
            "set_group_add_request": {"risk": "dangerous", "require_admin": True, "desc": "处理加群请求。", "args": [self._arg("flag", S, "请求 flag。"), self._arg("sub_type", S, "请求子类型。"), self._arg("approve", B, "是否同意。"), self._arg("reason", S, "拒绝理由。") ]},
            "set_group_add_option": {"risk": "dangerous", "group_scoped": True, "desc": "设置加群选项。", "args": [gid, self._arg("option", O, "加群选项对象。") ]},
            "set_group_robot_add_option": {"risk": "dangerous", "group_scoped": True, "desc": "设置机器人加群选项。", "args": [gid, self._arg("option", O, "机器人加群选项对象。") ]},

            # 好友 / 用户
            "get_friends_with_category": {"risk": "readonly", "require_admin": True, "desc": "获取带分组的好友列表。仅管理员可用。", "args": []},
            "get_unidirectional_friend_list": {"risk": "readonly", "require_admin": True, "desc": "获取单向好友列表。仅管理员可用。", "args": []},
            "get_stranger_info": {"risk": "readonly", "require_admin": True, "desc": "获取陌生人信息。仅管理员可用。", "args": [uid, self._arg("no_cache", B, "是否不使用缓存。") ]},
            "get_profile_like": {"risk": "readonly", "require_admin": True, "desc": "获取资料卡点赞信息。仅管理员可用。", "args": [uid]},
            "send_like": {"risk": "low", "require_admin": True, "desc": "给用户点赞。仅管理员可用。", "args": [uid, self._arg("times", N, "点赞次数。")], "max": {"times": 10}},
            "delete_friend": {"risk": "dangerous", "require_admin": True, "desc": "删除好友。", "args": [uid]},
            "set_friend_remark": {"risk": "dangerous", "require_admin": True, "desc": "设置好友备注。", "args": [uid, self._arg("remark", S, "好友备注。") ]},
            "set_friend_add_request": {"risk": "dangerous", "require_admin": True, "desc": "处理好友添加请求。", "args": [self._arg("flag", S, "请求 flag。"), self._arg("approve", B, "是否同意。"), self._arg("remark", S, "好友备注。") ]},
            "get_doubt_friends_add_request": {"risk": "readonly", "require_admin": True, "desc": "获取可疑好友请求。仅管理员可用。", "args": []},
            "set_doubt_friends_add_request": {"risk": "dangerous", "require_admin": True, "desc": "处理可疑好友请求。", "args": [self._arg("flag", S, "请求 flag。"), self._arg("approve", B, "是否同意。") ]},

            # 文件 / 群文件
            "get_file": {"risk": "readonly", "desc": "获取文件信息。", "args": [self._arg("file_id", S, "文件 ID。") ]},
            "get_image": {"risk": "readonly", "desc": "获取图片信息。", "args": [self._arg("file", S, "图片文件 ID 或路径。") ]},
            "get_record": {"risk": "readonly", "desc": "获取语音信息。", "args": [self._arg("file", S, "语音文件 ID 或路径。"), self._arg("out_format", S, "输出格式。") ]},
            "get_private_file_url": {"risk": "readonly", "require_admin": True, "desc": "获取私聊文件链接。仅管理员可用。", "args": [self._arg("file_id", S, "文件 ID。") ]},
            "download_file": {"risk": "low", "require_admin": True, "desc": "下载文件到本地。仅管理员可用。", "args": [self._arg("url", S, "下载 URL。"), self._arg("thread_count", N, "线程数。"), self._arg("headers", O, "请求头对象。") ]},
            "upload_group_file": {"risk": "low", "group_scoped": True, "desc": "上传群文件。", "args": [gid, self._arg("file", S, "本地文件路径。"), self._arg("name", S, "群文件名。"), self._arg("folder", S, "目标文件夹 ID，可空。") ]},
            "upload_private_file": {"risk": "low", "require_admin": True, "desc": "上传私聊文件。仅管理员可用。", "args": [uid, self._arg("file", S, "本地文件路径。"), self._arg("name", S, "文件名。") ]},
            "get_group_file_system_info": {"risk": "readonly", "group_scoped": True, "desc": "获取群文件系统信息。", "args": [gid]},
            "get_group_files_by_folder": {"risk": "readonly", "group_scoped": True, "desc": "获取群文件夹文件列表。", "args": [gid, self._arg("folder_id", S, "文件夹 ID。") ]},
            "create_group_file_folder": {"risk": "low", "group_scoped": True, "desc": "创建群文件夹。", "args": [gid, self._arg("name", S, "文件夹名称。"), self._arg("parent_id", S, "父文件夹 ID。") ]},
            "delete_group_file": {"risk": "dangerous", "group_scoped": True, "desc": "删除群文件。", "args": [gid, self._arg("file_id", S, "文件 ID。"), self._arg("busid", N, "busid。") ]},
            "delete_group_folder": {"risk": "dangerous", "group_scoped": True, "desc": "删除群文件夹。", "args": [gid, self._arg("folder_id", S, "文件夹 ID。") ]},
            "rename_group_file": {"risk": "dangerous", "group_scoped": True, "desc": "重命名群文件。", "args": [gid, self._arg("file_id", S, "文件 ID。"), self._arg("busid", N, "busid。"), self._arg("new_name", S, "新文件名。") ]},
            "move_group_file": {"risk": "dangerous", "group_scoped": True, "desc": "移动群文件。", "args": [gid, self._arg("file_id", S, "文件 ID。"), self._arg("busid", N, "busid。"), self._arg("parent_directory", S, "当前父目录。"), self._arg("target_directory", S, "目标目录。") ]},
            "trans_group_file": {"risk": "low", "group_scoped": True, "desc": "转存群文件。", "args": [gid, self._arg("file_id", S, "文件 ID。"), self._arg("busid", N, "busid。") ]},

            # 在线文件 / 精华 / 待办 / 公告 / 相册
            "send_online_file": {"risk": "low", "require_admin": True, "desc": "发送在线文件。仅管理员可用。", "args": [uid, self._arg("file", S, "文件路径。") ]},
            "send_online_folder": {"risk": "low", "require_admin": True, "desc": "发送在线文件夹。仅管理员可用。", "args": [uid, self._arg("folder", S, "文件夹路径。") ]},
            "get_online_file_msg": {"risk": "readonly", "require_admin": True, "desc": "获取在线文件消息。仅管理员可用。", "args": [self._arg("file_id", S, "文件 ID。") ]},
            "receive_online_file": {"risk": "low", "require_admin": True, "desc": "接收在线文件。仅管理员可用。", "args": [self._arg("file_id", S, "文件 ID。") ]},
            "refuse_online_file": {"risk": "low", "require_admin": True, "desc": "拒绝在线文件。仅管理员可用。", "args": [self._arg("file_id", S, "文件 ID。") ]},
            "cancel_online_file": {"risk": "low", "require_admin": True, "desc": "取消在线文件。仅管理员可用。", "args": [self._arg("file_id", S, "文件 ID。") ]},
            "set_essence_msg": {"risk": "low", "desc": "设置精华消息。", "args": [mid]},
            "delete_essence_msg": {"risk": "dangerous", "desc": "取消精华消息。", "args": [mid]},
            "get_essence_msg_list": {"risk": "readonly", "group_scoped": True, "desc": "获取群精华消息列表。", "args": [gid]},
            "set_group_todo": {"risk": "low", "desc": "设置群待办。", "args": [mid]},
            "complete_group_todo": {"risk": "low", "desc": "完成群待办。", "args": [mid]},
            "cancel_group_todo": {"risk": "low", "desc": "取消群待办。", "args": [mid]},
            "_get_group_notice": {"risk": "readonly", "group_scoped": True, "desc": "获取群公告。", "args": [gid]},
            "_send_group_notice": {"risk": "low", "group_scoped": True, "desc": "发送群公告。", "args": [gid, self._arg("content", S, "公告内容。"), self._arg("image", S, "公告图片，可空。") ]},
            "_del_group_notice": {"risk": "dangerous", "group_scoped": True, "desc": "删除群公告。", "args": [gid, self._arg("notice_id", S, "公告 ID。") ]},
            "get_qun_album_list": {"risk": "readonly", "group_scoped": True, "desc": "获取群相册列表。", "args": [gid]},
            "get_group_album_media_list": {"risk": "readonly", "group_scoped": True, "desc": "获取群相册媒体列表。", "args": [gid, self._arg("album_id", S, "相册 ID。") ]},
            "upload_image_to_qun_album": {"risk": "low", "group_scoped": True, "desc": "上传图片到群相册。", "args": [gid, self._arg("album_id", S, "相册 ID。"), self._arg("file", S, "图片路径。") ]},
            "del_group_album_media": {"risk": "dangerous", "group_scoped": True, "desc": "删除群相册媒体。", "args": [gid, self._arg("album_id", S, "相册 ID。"), self._arg("media_id", S, "媒体 ID。") ]},
            "do_group_album_comment": {"risk": "low", "group_scoped": True, "desc": "评论群相册媒体。", "args": [gid, self._arg("album_id", S, "相册 ID。"), self._arg("media_id", S, "媒体 ID。"), self._arg("content", S, "评论内容。") ]},
            "set_group_album_media_like": {"risk": "low", "group_scoped": True, "desc": "群相册媒体点赞。", "args": [gid, self._arg("album_id", S, "相册 ID。"), self._arg("media_id", S, "媒体 ID。"), self._arg("set", B, "true 点赞，false 取消。") ]},

            # 表情 / OCR / AI 语音 / 状态 / 其他安全查询
            "get_emoji_likes": {"risk": "readonly", "desc": "获取消息表情回应列表。", "args": [mid, self._arg("emoji_id", S, "表情 ID，可空。") ]},
            "ocr_image": {"risk": "readonly", "desc": "OCR 识别图片。", "args": [self._arg("image", S, "图片路径、URL 或 file_id。") ]},
            "get_ai_characters": {"risk": "readonly", "desc": "获取 AI 语音角色列表。", "args": [gid, self._arg("chat_type", N, "聊天类型。") ], "group_scoped": True},
            "get_ai_record": {"risk": "low", "desc": "获取 AI 语音。", "args": [self._arg("character", S, "角色。"), self._arg("text", S, "文本。") ]},
            "send_group_ai_record": {"risk": "low", "group_scoped": True, "desc": "发送群 AI 语音。", "args": [gid, self._arg("character", S, "角色。"), self._arg("text", S, "文本。") ]},
            "nc_get_user_status": {"risk": "readonly", "require_admin": True, "desc": "获取用户状态。仅管理员可用。", "args": [uid]},
            "get_collection_list": {"risk": "readonly", "require_admin": True, "desc": "获取收藏列表。仅管理员可用。", "args": [count]},
            "get_recent_contact": {"risk": "readonly", "require_admin": True, "desc": "获取最近联系人。仅管理员可用。", "args": []},
            "get_online_clients": {"risk": "readonly", "require_admin": True, "desc": "获取在线客户端。仅管理员可用。", "args": []},
            "get_status": {"risk": "readonly", "require_admin": True, "desc": "获取 NapCat 状态。仅管理员可用。", "args": []},
            "get_version_info": {"risk": "readonly", "require_admin": True, "desc": "获取版本信息。仅管理员可用。", "args": []},
            "can_send_image": {"risk": "readonly", "desc": "检查是否能发送图片。", "args": []},
            "can_send_record": {"risk": "readonly", "desc": "检查是否能发送语音。", "args": []},
        }
        self._register_extended_tool_specs(specs)

