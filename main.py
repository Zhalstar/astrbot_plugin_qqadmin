import asyncio
import copy
import re
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star
from astrbot.core import AstrBotConfig
from astrbot.core.agent.tool import ToolSet
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.star.filter.event_message_type import EventMessageType

from .config import PluginConfig
from .core import (
    BanproHandle,
    CurfewHandle,
    FileHandle,
    JoinHandle,
    MemberHandle,
    NormalHandle,
    NoticeHandle,
    RecallHandle,
)
from .data import QQAdminDB
from .group_info_cache import QQGroupInfoCache
from .permission import (
    PermLevel,
    perm_manager,
    perm_required,
)
from .utils import parse_bool
from .web import QQAdminWebController

_QQ_GROUP_LLM_TOOL_NAMES = frozenset({"qq_group_moderation", "qq_group_assets"})

_MODERATION_ACTION_SPECS: dict[str, tuple[str, PermLevel, bool]] = {
    # action: (perm_key, bot_perm, force_auth)
    "ban": ("set_group_ban", PermLevel.ADMIN, False),
    "whole_ban": ("whole_ban", PermLevel.ADMIN, False),
    "set_card": ("set_group_card", PermLevel.ADMIN, False),
    "set_title": ("set_group_special_title", PermLevel.OWNER, False),
    "kick": ("set_group_kick", PermLevel.ADMIN, True),
    "block": ("set_group_block", PermLevel.ADMIN, True),
}

_ASSETS_ACTION_SPECS: dict[str, tuple[str, PermLevel]] = {
    # action: (perm_key, bot_perm)
    "set_essence": ("essence", PermLevel.ADMIN),
    "list_essence": ("get_essence_msg_list", PermLevel.ADMIN),
    "set_group_name": ("set_group_name", PermLevel.ADMIN),
    "set_group_portrait": ("set_group_portrait", PermLevel.ADMIN),
    "send_notice": ("send_group_notice", PermLevel.ADMIN),
    "get_notice": ("get_group_notice", PermLevel.MEMBER),
    "upload_file": ("upload_group_file", PermLevel.MEMBER),
    "delete_file": ("delete_group_file", PermLevel.ADMIN),
    "view_file": ("view_group_file", PermLevel.MEMBER),
}


def _parse_int_param(
    value: Any,
    param_name: str,
    *,
    required: bool,
    missing_message: str = "",
) -> tuple[int | None, str | None]:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            return None, missing_message or f"缺少必要参数 {param_name}"
        return None, None
    if isinstance(value, bool):
        return None, f"参数 {param_name} 必须为整数"
    if isinstance(value, int):
        return value, None
    if isinstance(value, float):
        if value.is_integer():
            return int(value), None
        return None, f"参数 {param_name} 必须为整数"
    if isinstance(value, str):
        raw = value.strip()
        if raw.lstrip("-").isdigit() and raw != "-":
            return int(raw), None
        return None, f"参数 {param_name} 必须为整数"
    return None, f"参数 {param_name} 必须为整数"


def _coerce_bool_param(value: Any, *, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        parsed = parse_bool(value, default=default)
        return default if parsed is None else parsed
    return bool(value)


class QQAdminPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.context = context
        self.cfg = PluginConfig(config, context)
        self.db = QQAdminDB(self.cfg)
        self.db.default_cfg = self.cfg.build_group_default_config()
        self.group_cache = QQGroupInfoCache(context, self.db)
        self.normal = NormalHandle(self.cfg, self.db)
        self.recall = RecallHandle(self.cfg, self.db)
        self.notice = NoticeHandle(self, self.cfg)
        self.banpro = BanproHandle(self.cfg, self.db)
        self.join = JoinHandle(self.cfg, self.db)
        self.member = MemberHandle(self)
        self.file = FileHandle(self.cfg)
        self.curfew = CurfewHandle(self.context, self.cfg)
        self.web = QQAdminWebController(context, self.cfg, self.db, self.group_cache)
        self.web.register_routes()

    async def initialize(self):
        await self.db.init()
        asyncio.create_task(self.curfew.initialize())
        perm_manager.lazy_init(self.cfg, self.db)

    async def terminate(self):
        await self.curfew.stop_all_tasks()
        await self.db.close()

    @filter.on_platform_loaded()
    async def on_platform_loaded(self):
        """平台加载完成时"""
        if not self.curfew.curfew_managers:
            asyncio.create_task(self.curfew.initialize())

    @filter.command("群管配置", alias={"群管设置"})
    @perm_required(PermLevel.MEMBER, check_at=False)
    async def set_config(self, event: AiocqhttpMessageEvent):
        """群管配置 <群号 | 留空> <配置串>"""
        raw: str = event.message_str.partition(" ")[2].strip()
        if not raw:
            gid = event.get_group_id()
            config_str = await self.db.export_cn_lines(gid)
            yield event.plain_result(f"【群管配置】\n{config_str}")
            return
        m = re.match(r"(\d+)\s+(.+)", raw)
        if m:
            gid = str(m.group(1))
            arg = m.group(2)
        else:
            gid = event.get_group_id()
            arg = raw
        await self.db.import_cn_lines(gid, arg)
        config_str = await self.db.export_cn_lines(gid)
        yield event.plain_result(f"【群管配置】更新:\n{config_str}")

    @filter.command("群管重置")
    @perm_required(PermLevel.MEMBER, check_at=False)
    async def reset_config(
        self, event: AiocqhttpMessageEvent, group_id: str | int | None = None
    ):
        """群管重置 <群号 | all>"""
        gid = group_id or event.get_group_id()
        if gid == "all" and event.is_admin():
            await self.db.reset_to_default()
            yield event.plain_result("已重置所有群的群管配置")
        else:
            await self.db.reset_to_default(str(gid))
            yield event.plain_result("已重置本群的群管配置")

    @filter.command("禁言")
    @perm_required(PermLevel.ADMIN, perm_key="set_group_ban")
    async def set_group_ban(self, event: AiocqhttpMessageEvent, ban_time=None):
        """禁言 <秒数> @群友"""
        if result := await self.normal.set_group_ban(event, ban_time):
            event.stop_event()
            yield event.plain_result(result)

    @filter.command("解禁")
    @perm_required(PermLevel.ADMIN, perm_key="cancel_group_ban")
    async def cancel_group_ban(self, event: AiocqhttpMessageEvent):
        """解禁 @群友"""
        if result := await self.normal.set_group_ban(event, ban_time=0):
            event.stop_event()
            yield event.plain_result(result)

    @filter.command("全禁", alias={"全员禁言", "全员禁言"})
    @perm_required(PermLevel.ADMIN, perm_key="whole_ban")
    async def set_group_whole_ban(
        self, event: AiocqhttpMessageEvent, enable: str | bool | None = None
    ):
        """全禁 开/关, 开启或关闭群全员禁言"""
        enable = parse_bool(enable, default=True)
        if result := await self.normal.set_group_whole_ban(event, enable):
            yield event.plain_result(result)

    @filter.command("改名")
    @perm_required(PermLevel.ADMIN, perm_key="set_group_card")
    async def set_group_card(
        self, event: AiocqhttpMessageEvent, target_card: str | int = ""
    ):
        """改名 <新昵称> @user"""
        if result := await self.normal.set_group_card(event, target_card=target_card):
            yield event.plain_result(result)

    @filter.command("改头衔", alias={"头衔"})
    @perm_required(PermLevel.OWNER, perm_key="set_group_special_title")
    async def set_group_special_title(
        self, event: AiocqhttpMessageEvent, special_title: str | int = ""
    ):
        """改头衔 <新头衔> @群友"""
        if result := await self.normal.set_group_special_title(
            event, special_title=special_title
        ):
            yield event.plain_result(result)

    @filter.command("申请头衔", alias={"我要头衔"})
    @perm_required(PermLevel.OWNER, perm_key="set_group_special_title_me")
    async def set_group_special_title_me(
        self, event: AiocqhttpMessageEvent, special_title: str | int = ""
    ):
        """申请头衔 <新头衔>"""
        if result := await self.normal.set_group_special_title(
            event, special_title=special_title
        ):
            yield event.plain_result(result)

    @filter.command("踢了")
    @perm_required(PermLevel.ADMIN, perm_key="set_group_kick")
    async def set_group_kick(self, event: AiocqhttpMessageEvent):
        """踢了@群友"""
        if result := await self.normal.set_group_kick(event):
            yield event.plain_result(result)

    @filter.command("群拉黑")
    @perm_required(PermLevel.ADMIN, perm_key="set_group_block")
    async def set_group_block(self, event: AiocqhttpMessageEvent):
        """群拉黑@群友"""
        if result := await self.normal.set_group_block(event):
            yield event.plain_result(result)

    @filter.command("上管", alias={"设置管理员"})
    @perm_required(PermLevel.OWNER, perm_key="admin", check_at=False)
    async def set_group_admin(self, event: AiocqhttpMessageEvent):
        """上管@群友，将群友设为管理员"""
        if result := await self.normal.set_group_admin(event, enable=True):
            yield event.plain_result(result)

    @filter.command("下管", alias={"取消管理员"})
    @perm_required(PermLevel.OWNER, perm_key="admin", check_at=False)
    async def cancel_group_admin(self, event: AiocqhttpMessageEvent):
        """下管@群友，取消群友的管理员身份"""
        if result := await self.normal.set_group_admin(event, enable=False):
            yield event.plain_result(result)

    @filter.command("设精", alias={"设为精华"})
    @perm_required(PermLevel.ADMIN, perm_key="essence")
    async def set_essence_msg(self, event: AiocqhttpMessageEvent):
        """(引用消息)设精, 将消息设为群精华"""
        if result := await self.normal.set_essence_msg(event, enable=True):
            yield event.plain_result(result)

    @filter.command("移精", alias={"移除精华"})
    @perm_required(PermLevel.ADMIN, perm_key="essence")
    async def delete_essence_msg(self, event: AiocqhttpMessageEvent):
        """(引用消息)移精，将消息移除群精华"""
        if result := await self.normal.set_essence_msg(event, enable=False):
            yield event.plain_result(result)

    @filter.command("群精华", alias={"查看群精华"})
    @perm_required(PermLevel.ADMIN, perm_key="get_essence_msg_list")
    async def get_essence_msg_list(self, event: AiocqhttpMessageEvent):
        """查看群精华"""
        if result := await self.normal.get_essence_msg_list(event):
            yield event.plain_result(result)

    @filter.command("设置群头像")
    @perm_required(PermLevel.ADMIN, perm_key="set_group_portrait")
    async def set_group_portrait(self, event: AiocqhttpMessageEvent):
        """(引用图片)设置群头像"""
        if result := await self.normal.set_group_portrait(event):
            yield event.plain_result(result)

    @filter.command("设置群名")
    @perm_required(PermLevel.ADMIN, perm_key="set_group_name")
    async def set_group_name(
        self, event: AiocqhttpMessageEvent, group_name: str | int | None = None
    ):
        """设置群名 <新群名>"""
        if result := await self.normal.set_group_name(event, group_name):
            yield event.plain_result(result)

    @filter.command("撤回")
    @perm_required(PermLevel.MEMBER, perm_key="delete_msg")
    async def delete_msg(self, event: AiocqhttpMessageEvent):
        """(引用消息)撤回 | 撤回 <@群友> <消息数量>"""
        await self.recall.delete_msg(event)

    @filter.command("发布群公告")
    @perm_required(PermLevel.ADMIN, perm_key="send_group_notice")
    async def send_group_notice(self, event: AiocqhttpMessageEvent):
        """(引用图片)发布群公告 <文字内容>"""
        if result := await self.notice.send_group_notice(event):
            yield event.plain_result(result)

    @filter.command("群公告", alias={"查看群公告"})
    @perm_required(PermLevel.MEMBER, perm_key="get_group_notice")
    async def get_group_notice(self, event: AiocqhttpMessageEvent):
        """查看群公告"""
        if result := await self.notice.get_group_notice(event):
            yield event.plain_result(result)

    @filter.command("禁词禁言")
    @perm_required(PermLevel.ADMIN, perm_key="word_ban")
    async def handle_word_ban_time(
        self, event: AiocqhttpMessageEvent, time: int | None = None
    ):
        """禁词禁言 <秒数>, 设为 0 表示关闭禁词检测"""
        await self.banpro.handle_word_ban_time(event, time)

    @filter.command("设置禁词", alias={"禁词", "违禁词"})
    @perm_required(PermLevel.ADMIN, perm_key="word_ban")
    async def handle_builtin_ban_words(self, event: AiocqhttpMessageEvent):
        """禁词 +词1 -词2, 带+-则增删, 不带则覆写"""
        await self.banpro.handle_ban_words(event)

    @filter.command("内置禁词")
    @perm_required(PermLevel.ADMIN, perm_key="word_ban")
    async def handle_ban_words(
        self, event: AiocqhttpMessageEvent, mode: str | bool | None = None
    ):
        """内置禁词 开/关"""
        await self.banpro.handle_builtin_ban_words(event, mode)

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.event_message_type(EventMessageType.GROUP_MESSAGE)
    async def on_ban_words(self, event: AiocqhttpMessageEvent):
        """自动检测违禁词，撤回并禁言"""
        if not event.is_admin():
            await self.banpro.on_ban_words(event)

    @filter.command("刷屏禁言")
    @perm_required(PermLevel.ADMIN, perm_key="spamming")
    async def handle_spamming_ban_time(
        self, event: AiocqhttpMessageEvent, time: int | None = None
    ):
        """刷屏禁言 <秒数>, 设为 0 表示关闭禁词检测"""
        await self.banpro.handle_spamming_ban_time(event, time)

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def spamming_ban(self, event: AiocqhttpMessageEvent):
        """刷屏检测与禁言"""
        await self.banpro.spamming_ban(event)

    @filter.command("投票禁言")
    @perm_required(PermLevel.ADMIN, perm_key="vote")
    async def start_vote_mute(
        self, event: AiocqhttpMessageEvent, ban_time: int | None = None
    ):
        "投票禁言 <秒数> @群友"
        await self.banpro.start_vote_mute(event, ban_time)

    @filter.command("赞同禁言")
    @perm_required(PermLevel.ADMIN, perm_key="vote")
    async def agree_vote_mute(self, event: AiocqhttpMessageEvent):
        """同意执行当前禁言投票"""
        await self.banpro.vote_mute(event, agree=True)

    @filter.command("反对禁言")
    @perm_required(PermLevel.ADMIN, perm_key="vote")
    async def disagree_vote_mute(self, event: AiocqhttpMessageEvent):
        """反对执行当前禁言投票"""
        await self.banpro.vote_mute(event, agree=False)

    @filter.command("开启宵禁")
    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    @perm_required(PermLevel.ADMIN, perm_key="curfew")
    async def start_curfew(
        self,
        event: AiocqhttpMessageEvent,
        start_time: str | None = None,
        end_time: str | None = None,
    ):
        """开启宵禁 HH:MM HH:MM"""
        if result := await self.curfew.start_curfew(event, start_time, end_time):
            yield event.plain_result(result)

    @filter.command("关闭宵禁")
    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    @perm_required(PermLevel.ADMIN, perm_key="curfew")
    async def stop_curfew(self, event: AiocqhttpMessageEvent):
        """关闭本群的宵禁任务"""
        if result := await self.curfew.stop_curfew(event):
            yield event.plain_result(result)

    @filter.command("进群审核")
    @perm_required(PermLevel.ADMIN, perm_key="join")
    async def handle_join_review(
        self, event: AiocqhttpMessageEvent, mode: str | bool | None = None
    ):
        "进群审核 开/关，所有进群审核功能的总开关"
        await self.join.handle_join_review(event, mode)

    @filter.command("进群白词")
    @perm_required(PermLevel.ADMIN, perm_key="join")
    async def handle_accept_words(self, event: AiocqhttpMessageEvent):
        "设置/查看自动批准进群的关键词（空格隔开，无参数表示查看）"
        await self.join.handle_accept_words(event)

    @filter.command("进群黑词")
    @perm_required(PermLevel.ADMIN, perm_key="join")
    async def handle_reject_words(self, event: AiocqhttpMessageEvent):
        "设置/查看进群黑名单关键词（空格隔开，无参数表示查看）"
        await self.join.handle_reject_words(event)

    @filter.command("未命中驳回")
    @perm_required(PermLevel.ADMIN, perm_key="join")
    async def handle_no_match_reject(
        self, event: AiocqhttpMessageEvent, mode: str | bool | None = None
    ):
        "设置/查看是否拒绝无关键词的进群申请（无参数表示查看）"
        await self.join.handle_no_match_reject(event, mode)

    @filter.command("进群等级")
    @perm_required(PermLevel.ADMIN, perm_key="join")
    async def handle_join_min_level(
        self, event: AiocqhttpMessageEvent, level: int | None = None
    ):
        "设置/查看本群进群等级门槛，（0表示不限制，无参数表示查看）"
        await self.join.handle_join_min_level(event, level)

    @filter.command("进群次数")
    @perm_required(PermLevel.ADMIN, perm_key="join")
    async def handle_join_max_time(
        self, event: AiocqhttpMessageEvent, time: int | None = None
    ):
        "设置/查看未命中进群关键词多少次后拉黑（0表示不限制，无参数表示查看）"
        await self.join.handle_join_max_time(event, time)

    @filter.command("进群黑名单")
    @perm_required(PermLevel.ADMIN, perm_key="join")
    async def handle_reject_ids(self, event: AiocqhttpMessageEvent):
        "进群黑名单 +QQ -QQ, 带+-则增删, 不带则覆写"
        await self.join.handle_block_ids(event)

    @filter.command("批准", alias={"同意进群"})
    @perm_required(PermLevel.ADMIN, perm_key="approve")
    async def agree_add_group(self, event: AiocqhttpMessageEvent, extra: str = ""):
        "批准进群申请"
        await self.join.agree_add_group(event, extra)

    @filter.command("驳回", alias={"拒绝进群", "不批准"})
    @perm_required(PermLevel.ADMIN, perm_key="approve")
    async def refuse_add_group(self, event: AiocqhttpMessageEvent, extra: str = ""):
        "驳回进群申请"
        await self.join.refuse_add_group(event, extra)

    @filter.command("进群禁言")
    @perm_required(PermLevel.ADMIN, perm_key="welcome")
    async def handle_join_ban(
        self, event: AiocqhttpMessageEvent, time: int | None = None
    ):
        "进群禁言 <秒数>，设为 0 表示本群不启用该功能"
        await self.join.handle_join_ban(event, time)

    @filter.command("进群欢迎")
    @perm_required(PermLevel.MEMBER, perm_key="welcome")
    async def handle_join_welcome(self, event: AiocqhttpMessageEvent):
        "进群欢迎 <欢迎语>"
        await self.join.handle_join_welcome(event)

    @filter.command("退群通知")
    @perm_required(PermLevel.MEMBER, perm_key="leave")
    async def handle_leave_notify(
        self, event: AiocqhttpMessageEvent, mode: str | bool | None = None
    ):
        """退群通知 开/关"""
        await self.join.handle_leave_notify(event, mode)

    @filter.command("退群拉黑")
    @perm_required(PermLevel.ADMIN, perm_key="leave")
    async def handle_leave_block(
        self, event: AiocqhttpMessageEvent, mode: str | bool | None = None
    ):
        "退群拉黑 开/关, 拉黑后下次进群直接自动拒绝"
        await self.join.handle_leave_block(event, mode)

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def event_monitoring(self, event: AiocqhttpMessageEvent):
        """监听进群/退群事件"""
        await self.join.event_monitoring(event)

    @filter.command("群友信息")
    @perm_required(PermLevel.MEMBER, perm_key="get_group_member_list")
    async def get_group_member_list(self, event: AiocqhttpMessageEvent):
        "查看群友信息"
        await self.member.get_group_member_list(event)

    @filter.command("清理群友")
    @perm_required(PermLevel.MEMBER, perm_key="clear_group_member")
    async def clear_group_member(
        self,
        event: AiocqhttpMessageEvent,
        inactive_days: int = 30,
        under_level: int = 10,
    ):
        "清理群友 <未发言天数> <群等级>"
        await self.member.clear_group_member(event, inactive_days, under_level)

    @filter.command("上传群文件")
    @perm_required(PermLevel.MEMBER, perm_key="upload_group_file")
    async def upload_group_file(
        self,
        event: AiocqhttpMessageEvent,
        path: str | int | None = None,
    ):
        "上传群文件 <文件夹名/文件名 | 文件名>"
        if result := await self.file.upload_group_file(event, str(path)):
            yield event.plain_result(result)

    @filter.command("删除群文件")
    @perm_required(PermLevel.ADMIN, perm_key="delete_group_file")
    async def delete_group_file(
        self,
        event: AiocqhttpMessageEvent,
        path: str | int | None = None,
    ):
        "删除群文件 <文件夹名/序号> <文件名/序号>"
        if result := await self.file.delete_group_file(event, str(path)):
            yield event.plain_result(result)

    @filter.command("查看群文件")
    @perm_required(PermLevel.MEMBER, perm_key="view_group_file")
    async def view_group_file(
        self,
        event: AiocqhttpMessageEvent,
        path: str | int | None = None,
    ):
        "查看群文件 <文件夹名/序号> <文件名/序号>"
        if result := await self.file.view_group_file(event, path):
            yield event.plain_result(result)

    @staticmethod
    def _is_private_chat_event(event: AstrMessageEvent) -> bool:
        detection_failed = False
        get_message_type = getattr(event, "get_message_type", None)
        if callable(get_message_type):
            try:
                msg_type = get_message_type()
                if msg_type == MessageType.FRIEND_MESSAGE:
                    return True
                if msg_type == MessageType.GROUP_MESSAGE:
                    return False
            except Exception as exc:
                detection_failed = True
                logger.warning("检测消息类型失败: %s", exc)
        is_private_chat = getattr(event, "is_private_chat", None)
        if callable(is_private_chat):
            try:
                return bool(is_private_chat())
            except Exception as exc:
                detection_failed = True
                logger.warning("检测私聊状态失败: %s", exc)
        message_obj = getattr(event, "message_obj", None)
        if getattr(message_obj, "group_id", None):
            return False
        if detection_failed:
            logger.warning("无法确认事件是否为群聊，按非群聊处理以隐藏群管 LLM 工具")
            return True
        return False

    @filter.on_llm_request()
    async def hide_group_tools_in_private_chat(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """在私聊窗口静态隐藏群管 LLM 工具，且不修改全局共享工具注册表。"""
        if not self._is_private_chat_event(event):
            return
        func_tool = getattr(req, "func_tool", None)
        if func_tool is None:
            return
        if isinstance(func_tool, ToolSet):
            filtered = [
                tool
                for tool in func_tool.tools
                if getattr(tool, "name", None) not in _QQ_GROUP_LLM_TOOL_NAMES
            ]
            if len(filtered) != len(func_tool.tools):
                req.func_tool = ToolSet(tools=filtered)
            return
        tools = getattr(func_tool, "tools", None)
        if isinstance(tools, list):
            filtered = [
                tool
                for tool in tools
                if getattr(tool, "name", None) not in _QQ_GROUP_LLM_TOOL_NAMES
            ]
            if len(filtered) != len(tools):
                cloned = copy.copy(func_tool)
                cloned.tools = filtered
                req.func_tool = cloned
            return
        func_list = getattr(func_tool, "func_list", None)
        if isinstance(func_list, list):
            filtered = [
                tool
                for tool in func_list
                if getattr(tool, "name", None) not in _QQ_GROUP_LLM_TOOL_NAMES
            ]
            if len(filtered) != len(func_list):
                cloned = copy.copy(func_tool)
                cloned.func_list = filtered
                req.func_tool = cloned

    @filter.llm_tool()
    async def qq_group_moderation(
        self,
        event: AiocqhttpMessageEvent,
        action: str,
        target_id: int | None = None,
        duration: int | None = None,
        target_card: str | None = None,
        special_title: str | None = None,
        enable: bool = True,
        need_auth: bool = True,
    ):
        """
        QQ群成员管理与禁言工具。仅适用于QQ群聊，支持禁言/解禁、全员禁言、修改群昵称、设置专属头衔、踢人、拉黑。
        其中 kick 和 block 为危险操作，无论 need_auth 取值如何都会强制鉴权。
        Args:
            action(string): 操作类型，可选值：ban（禁言/解禁，需 target_id，可选 duration）、whole_ban（开启/关闭全员禁言，用 enable）、set_card（修改群昵称，需 target_id 与 target_card）、set_title（设置专属头衔，需 target_id 与 special_title）、kick（踢出群聊，需 target_id，强制鉴权）、block（踢出并拉黑，需 target_id，强制鉴权）。
            target_id(number): 目标用户QQ号（ban、set_card、set_title、kick、block 必填）。
            duration(number): 禁言持续时间（秒），仅 ban 使用；不填则使用群配置的随机禁言时长，填0表示取消禁言，范围0~86400。
            target_card(string): 要设置的群昵称，仅 set_card 使用；显式传入空字符串 "" 表示清除群昵称。
            special_title(string): 要设置的专属头衔，仅 set_title 使用；显式传入空字符串 "" 表示清除头衔。
            enable(boolean): 是否开启，仅 whole_ban 使用，默认 True。
            need_auth(boolean): 是否进行鉴权，机器人自行发起操作填 False，当前用户发起操作填 True（kick/block 始终强制鉴权）。
        """
        normalized_action = (action or "").strip().lower()
        spec = _MODERATION_ACTION_SPECS.get(normalized_action)
        if spec is None:
            supported = ", ".join(_MODERATION_ACTION_SPECS)
            return f"不支持的操作 action: {action!r}，可选值：{supported}"

        perm_key, bot_perm, force_auth = spec
        should_auth = force_auth or _coerce_bool_param(need_auth, default=True)
        if should_auth:
            if error := await perm_manager.llm_perm_block(
                event,
                perm_key=perm_key,
                bot_perm=bot_perm,
            ):
                return error

        if normalized_action == "whole_ban":
            return await self.normal.set_group_whole_ban(
                event, _coerce_bool_param(enable, default=True)
            )

        missing_target_msgs = {
            "ban": "未指定要禁言的用户",
            "set_card": "未指定要设置群昵称的用户",
            "set_title": "未指定要设置头衔的用户",
            "kick": "未指定要踢出的用户",
            "block": "未指定要拉黑的用户",
        }
        parsed_target_id, err = _parse_int_param(
            target_id,
            "target_id",
            required=True,
            missing_message=missing_target_msgs[normalized_action],
        )
        if err:
            return err

        if normalized_action == "ban":
            parsed_duration, err = _parse_int_param(
                duration,
                "duration",
                required=False,
            )
            if err:
                return err
            return await self.normal.set_group_ban(
                event, ban_time=parsed_duration, target_id=parsed_target_id
            )
        if normalized_action == "set_card":
            if target_card is None:
                return '未指定要设置的群昵称（如需清除请显式传入空字符串 ""）'
            return await self.normal.set_group_card(
                event, target_id=parsed_target_id, target_card=target_card
            )
        if normalized_action == "set_title":
            if special_title is None:
                return '未指定要设置的专属头衔（如需清除请显式传入空字符串 ""）'
            return await self.normal.set_group_special_title(
                event, target_id=parsed_target_id, special_title=special_title
            )
        if normalized_action == "kick":
            return await self.normal.set_group_kick(event, target_id=parsed_target_id)
        return await self.normal.set_group_block(event, target_id=parsed_target_id)

    @filter.llm_tool()
    async def qq_group_assets(
        self,
        event: AiocqhttpMessageEvent,
        action: str,
        message_id: int | None = None,
        enable: bool = True,
        group_name: str = "",
        content: str = "",
        image_url: str = "",
        path: str = "",
        need_auth: bool = True,
    ):
        """
        QQ群资料、精华消息、群公告与群文件管理工具。仅适用于QQ群聊。
        Args:
            action(string): 操作类型，可选值：set_essence（设精/取消精华，需 message_id 与 enable）、list_essence（查看群精华列表）、set_group_name（修改群名，需 group_name）、set_group_portrait（修改群头像，需 image_url）、send_notice（发布群公告，需 content，可选 image_url）、get_notice（查看群公告）、upload_file（上传群文件，需 path）、delete_file（删除群文件或文件夹，需 path）、view_file（查看群文件或目录，可选 path，留空查根目录）。
            message_id(number): 要操作的消息ID，仅 set_essence 使用。
            enable(boolean): 是否设为群精华，仅 set_essence 使用，False 表示取消群精华，默认 True。
            group_name(string): 要设置的新群名称，仅 set_group_name 使用。
            content(string): 群公告正文，仅 send_notice 使用。
            image_url(string): 图片URL或本地图片路径，用于 set_group_portrait（必填）或 send_notice（可选）。
            path(string): 文件/文件夹路径，用于 upload_file（必填）、delete_file（必填）或 view_file（可选，留空查根目录）。
            need_auth(boolean): 是否进行鉴权，机器人自行发起操作填 False，当前用户发起操作填 True。
        """
        normalized_action = (action or "").strip().lower()
        spec = _ASSETS_ACTION_SPECS.get(normalized_action)
        if spec is None:
            supported = ", ".join(_ASSETS_ACTION_SPECS)
            return f"不支持的操作 action: {action!r}，可选值：{supported}"

        perm_key, bot_perm = spec
        if _coerce_bool_param(need_auth, default=True):
            if error := await perm_manager.llm_perm_block(
                event,
                perm_key=perm_key,
                bot_perm=bot_perm,
            ):
                return error

        if normalized_action == "set_essence":
            parsed_message_id, err = _parse_int_param(
                message_id,
                "message_id",
                required=True,
                missing_message="未指定要设为精华的消息ID",
            )
            if err:
                return err
            return await self.normal.set_essence_msg(
                event,
                enable=_coerce_bool_param(enable, default=True),
                message_id=parsed_message_id,
            )
        if normalized_action == "list_essence":
            return await self.normal.get_essence_msg_list(event)
        if normalized_action == "set_group_name":
            return await self.normal.set_group_name(event, group_name)
        if normalized_action == "set_group_portrait":
            return await self.normal.set_group_portrait(event, image_url=image_url)
        if normalized_action == "send_notice":
            if not content:
                return "未指定群公告内容"
            return await self.notice.send_group_notice(
                event, content=content, image_url=image_url
            )
        if normalized_action == "get_notice":
            return await self.notice.get_group_notice(event)
        if normalized_action == "upload_file":
            if not path:
                return "路径未包含文件名，无法上传"
            return await self.file.upload_group_file(event, path)
        if normalized_action == "delete_file":
            if not path:
                return "请指定要删除的文件夹或文件"
            return await self.file.delete_group_file(event, path)
        return await self.file.view_group_file(event, path)
