from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.platform.message_type import MessageType
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.provider.register import llm_tools

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
PKG_NAME = "astrbot_plugin_qqadmin_testpkg"


def _load_plugin_module():
    if f"{PKG_NAME}.main" in sys.modules:
        return sys.modules[f"{PKG_NAME}.main"], sys.modules[f"{PKG_NAME}.permission"]

    pkg_spec = importlib.util.spec_from_file_location(
        PKG_NAME,
        PLUGIN_ROOT / "__init__.py"
        if (PLUGIN_ROOT / "__init__.py").exists()
        else None,
        submodule_search_locations=[str(PLUGIN_ROOT)],
    )
    if pkg_spec is None:
        import types

        pkg = types.ModuleType(PKG_NAME)
        pkg.__path__ = [str(PLUGIN_ROOT)]
        sys.modules[PKG_NAME] = pkg
    else:
        pkg = importlib.util.module_from_spec(pkg_spec)
        sys.modules[PKG_NAME] = pkg

    main_spec = importlib.util.spec_from_file_location(
        f"{PKG_NAME}.main", PLUGIN_ROOT / "main.py"
    )
    assert main_spec and main_spec.loader
    main_mod = importlib.util.module_from_spec(main_spec)
    sys.modules[f"{PKG_NAME}.main"] = main_mod
    main_spec.loader.exec_module(main_mod)
    return main_mod, sys.modules[f"{PKG_NAME}.permission"]


def _make_plugin(main_mod):
    plugin = main_mod.QQAdminPlugin.__new__(main_mod.QQAdminPlugin)
    plugin.normal = SimpleNamespace(
        set_group_ban=AsyncMock(return_value="ban_ok"),
        set_group_whole_ban=AsyncMock(return_value="whole_ban_ok"),
        set_group_card=AsyncMock(return_value="card_ok"),
        set_group_special_title=AsyncMock(return_value="title_ok"),
        set_group_kick=AsyncMock(return_value="kick_ok"),
        set_group_block=AsyncMock(return_value="block_ok"),
        set_essence_msg=AsyncMock(return_value="essence_ok"),
        get_essence_msg_list=AsyncMock(return_value="essence_list_ok"),
        set_group_name=AsyncMock(return_value="group_name_ok"),
        set_group_portrait=AsyncMock(return_value="portrait_ok"),
    )
    plugin.notice = SimpleNamespace(
        send_group_notice=AsyncMock(return_value="send_notice_ok"),
        get_group_notice=AsyncMock(return_value="get_notice_ok"),
    )
    plugin.file = SimpleNamespace(
        upload_group_file=AsyncMock(return_value="upload_file_ok"),
        delete_group_file=AsyncMock(return_value="delete_file_ok"),
        view_group_file=AsyncMock(return_value="view_file_ok"),
    )
    return plugin


def _make_event(message_type: MessageType = MessageType.GROUP_MESSAGE):
    return SimpleNamespace(
        get_message_type=lambda: message_type,
        is_private_chat=lambda: message_type == MessageType.FRIEND_MESSAGE,
        get_group_id=lambda: "10001",
        get_sender_id=lambda: "20002",
        get_self_id=lambda: "90009",
        platform_meta=SimpleNamespace(name="aiocqhttp"),
        message_str="",
        get_messages=lambda: [],
    )


def test_registers_only_two_consolidated_llm_tools_with_valid_schemas():
    main_mod, _ = _load_plugin_module()
    registered = [
        tool
        for tool in llm_tools.func_list
        if tool.handler
        and getattr(tool.handler, "__module__", "") == main_mod.__name__
    ]
    names = sorted(tool.name for tool in registered)
    assert names == ["qq_group_assets", "qq_group_moderation"]

    ts = ToolSet(tools=registered)
    openai_tools = ts.openai_schema()
    anthropic_tools = ts.anthropic_schema()
    google_tools = ts.google_schema()

    assert len(openai_tools) == 2
    assert len(anthropic_tools) == 2
    assert len(google_tools["function_declarations"]) == 2

    mod_tool = ts.get_tool("qq_group_moderation")
    assets_tool = ts.get_tool("qq_group_assets")
    assert mod_tool is not None and assets_tool is not None
    assert set(mod_tool.parameters["properties"]) == {
        "action",
        "target_id",
        "duration",
        "target_card",
        "special_title",
        "enable",
        "need_auth",
    }
    assert set(assets_tool.parameters["properties"]) == {
        "action",
        "message_id",
        "enable",
        "group_name",
        "content",
        "image_url",
        "path",
        "need_auth",
    }


def test_permission_schema_defaults_untouched():
    schema = json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    perms = schema["perms"]["items"]
    assert perms["delete_msg"]["default"] == "成员"
    assert perms["essence"]["default"] == "成员"
    assert perms["get_essence_msg_list"]["default"] == "成员"
    assert perms["get_group_notice"]["default"] == "成员"
    assert perms["upload_group_file"]["default"] == "成员"
    assert perms["view_group_file"]["default"] == "成员"
    assert perms["set_group_ban"]["default"] == "管理员"
    assert perms["set_group_kick"]["default"] == "管理员"
    assert perms["set_group_block"]["default"] == "管理员"


@pytest.mark.asyncio
async def test_moderation_all_actions_parity_and_permissions(monkeypatch):
    main_mod, perm_mod = _load_plugin_module()
    plugin = _make_plugin(main_mod)
    event = _make_event(MessageType.GROUP_MESSAGE)
    perm_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(perm_mod.perm_manager, "llm_perm_block", perm_mock)

    # 1. ban (with duration, unban=0, random=None, float coercion)
    assert await plugin.qq_group_moderation(
        event, action="ban", target_id=12345, duration=60, need_auth=True
    ) == "ban_ok"
    perm_mock.assert_awaited_with(
        event, perm_key="set_group_ban", bot_perm=perm_mod.PermLevel.ADMIN
    )
    plugin.normal.set_group_ban.assert_awaited_with(event, ban_time=60, target_id=12345)

    perm_mock.reset_mock()
    assert await plugin.qq_group_moderation(
        event, action="ban", target_id=12345.0, duration=0, need_auth=False
    ) == "ban_ok"
    perm_mock.assert_not_awaited()
    plugin.normal.set_group_ban.assert_awaited_with(event, ban_time=0, target_id=12345)

    assert await plugin.qq_group_moderation(
        event, action="ban", target_id="12345", duration=None, need_auth=False
    ) == "ban_ok"
    plugin.normal.set_group_ban.assert_awaited_with(event, ban_time=None, target_id=12345)

    # 2. whole_ban
    perm_mock.reset_mock()
    assert await plugin.qq_group_moderation(
        event, action="whole_ban", enable=False, need_auth=True
    ) == "whole_ban_ok"
    perm_mock.assert_awaited_with(
        event, perm_key="whole_ban", bot_perm=perm_mod.PermLevel.ADMIN
    )
    plugin.normal.set_group_whole_ban.assert_awaited_with(event, False)

    # 3. set_card (including empty string to clear)
    perm_mock.reset_mock()
    assert await plugin.qq_group_moderation(
        event, action="set_card", target_id=12345, target_card="新昵称", need_auth=True
    ) == "card_ok"
    perm_mock.assert_awaited_with(
        event, perm_key="set_group_card", bot_perm=perm_mod.PermLevel.ADMIN
    )
    plugin.normal.set_group_card.assert_awaited_with(
        event, target_id=12345, target_card="新昵称"
    )

    assert await plugin.qq_group_moderation(
        event, action="set_card", target_id=12345, target_card="", need_auth=False
    ) == "card_ok"
    plugin.normal.set_group_card.assert_awaited_with(
        event, target_id=12345, target_card=""
    )

    # 4. set_title (requires PermLevel.OWNER for bot_perm!)
    perm_mock.reset_mock()
    assert await plugin.qq_group_moderation(
        event, action="set_title", target_id=12345, special_title="大佬", need_auth=True
    ) == "title_ok"
    perm_mock.assert_awaited_with(
        event, perm_key="set_group_special_title", bot_perm=perm_mod.PermLevel.OWNER
    )
    plugin.normal.set_group_special_title.assert_awaited_with(
        event, target_id=12345, special_title="大佬"
    )

    # 5. kick (FORCED AUTH even when need_auth=False!)
    perm_mock.reset_mock()
    assert await plugin.qq_group_moderation(
        event, action="kick", target_id=12345, need_auth=False
    ) == "kick_ok"
    perm_mock.assert_awaited_with(
        event, perm_key="set_group_kick", bot_perm=perm_mod.PermLevel.ADMIN
    )
    plugin.normal.set_group_kick.assert_awaited_with(event, target_id=12345)

    # 6. block (FORCED AUTH even when need_auth=False!)
    perm_mock.reset_mock()
    assert await plugin.qq_group_moderation(
        event, action="block", target_id=12345, need_auth=False
    ) == "block_ok"
    perm_mock.assert_awaited_with(
        event, perm_key="set_group_block", bot_perm=perm_mod.PermLevel.ADMIN
    )
    plugin.normal.set_group_block.assert_awaited_with(event, target_id=12345)


@pytest.mark.asyncio
async def test_moderation_forced_auth_blocks_kick_and_block_and_validates_params(
    monkeypatch,
):
    main_mod, perm_mod = _load_plugin_module()
    plugin = _make_plugin(main_mod)
    event = _make_event(MessageType.GROUP_MESSAGE)

    deny_mock = AsyncMock(return_value="你没管理员权限")
    monkeypatch.setattr(perm_mod.perm_manager, "llm_perm_block", deny_mock)

    assert (
        await plugin.qq_group_moderation(
            event, action="kick", target_id=12345, need_auth=False
        )
        == "你没管理员权限"
    )
    plugin.normal.set_group_kick.assert_not_awaited()

    assert (
        await plugin.qq_group_moderation(
            event, action="block", target_id=12345, need_auth=False
        )
        == "你没管理员权限"
    )
    plugin.normal.set_group_block.assert_not_awaited()

    allow_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(perm_mod.perm_manager, "llm_perm_block", allow_mock)

    assert (
        await plugin.qq_group_moderation(event, action="ban", target_id=None)
        == "未指定要禁言的用户"
    )
    assert (
        await plugin.qq_group_moderation(event, action="ban", target_id=True)
        == "参数 target_id 必须为整数"
    )
    assert (
        await plugin.qq_group_moderation(
            event, action="ban", target_id=12345, duration="abc"
        )
        == "参数 duration 必须为整数"
    )
    err = await plugin.qq_group_moderation(event, action="unknown_op")
    assert "不支持的操作" in err

    # Omitted target_card / special_title must NOT silently clear member data
    plugin.normal.set_group_card.reset_mock()
    assert "未指定要设置的群昵称" in await plugin.qq_group_moderation(
        event, action="set_card", target_id=12345
    )
    plugin.normal.set_group_card.assert_not_awaited()

    plugin.normal.set_group_special_title.reset_mock()
    assert "未指定要设置的专属头衔" in await plugin.qq_group_moderation(
        event, action="set_title", target_id=12345
    )
    plugin.normal.set_group_special_title.assert_not_awaited()

    # Explicit empty string still clears special_title
    assert (
        await plugin.qq_group_moderation(
            event, action="set_title", target_id=12345, special_title=""
        )
        == "title_ok"
    )
    plugin.normal.set_group_special_title.assert_awaited_with(
        event, target_id=12345, special_title=""
    )


@pytest.mark.asyncio
async def test_assets_all_actions_parity_and_permissions(monkeypatch):
    main_mod, perm_mod = _load_plugin_module()
    plugin = _make_plugin(main_mod)
    event = _make_event(MessageType.GROUP_MESSAGE)
    perm_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(perm_mod.perm_manager, "llm_perm_block", perm_mock)

    cases = [
        (
            {"action": "set_essence", "message_id": 888, "enable": False},
            ("essence", perm_mod.PermLevel.ADMIN),
            "essence_ok",
            lambda: plugin.normal.set_essence_msg.assert_awaited_with(
                event, enable=False, message_id=888
            ),
        ),
        (
            {"action": "list_essence"},
            ("get_essence_msg_list", perm_mod.PermLevel.ADMIN),
            "essence_list_ok",
            lambda: plugin.normal.get_essence_msg_list.assert_awaited_with(event),
        ),
        (
            {"action": "set_group_name", "group_name": "测试群"},
            ("set_group_name", perm_mod.PermLevel.ADMIN),
            "group_name_ok",
            lambda: plugin.normal.set_group_name.assert_awaited_with(event, "测试群"),
        ),
        (
            {"action": "set_group_portrait", "image_url": "https://img/a.png"},
            ("set_group_portrait", perm_mod.PermLevel.ADMIN),
            "portrait_ok",
            lambda: plugin.normal.set_group_portrait.assert_awaited_with(
                event, image_url="https://img/a.png"
            ),
        ),
        (
            {
                "action": "send_notice",
                "content": "公告内容",
                "image_url": "https://img/n.png",
            },
            ("send_group_notice", perm_mod.PermLevel.ADMIN),
            "send_notice_ok",
            lambda: plugin.notice.send_group_notice.assert_awaited_with(
                event, content="公告内容", image_url="https://img/n.png"
            ),
        ),
        (
            {"action": "get_notice"},
            ("get_group_notice", perm_mod.PermLevel.MEMBER),
            "get_notice_ok",
            lambda: plugin.notice.get_group_notice.assert_awaited_with(event),
        ),
        (
            {"action": "upload_file", "path": "docs/a.pdf"},
            ("upload_group_file", perm_mod.PermLevel.MEMBER),
            "upload_file_ok",
            lambda: plugin.file.upload_group_file.assert_awaited_with(
                event, "docs/a.pdf"
            ),
        ),
        (
            {"action": "delete_file", "path": "docs/a.pdf"},
            ("delete_group_file", perm_mod.PermLevel.ADMIN),
            "delete_file_ok",
            lambda: plugin.file.delete_group_file.assert_awaited_with(
                event, "docs/a.pdf"
            ),
        ),
        (
            {"action": "view_file", "path": ""},
            ("view_group_file", perm_mod.PermLevel.MEMBER),
            "view_file_ok",
            lambda: plugin.file.view_group_file.assert_awaited_with(event, ""),
        ),
    ]

    for kwargs, (expected_key, expected_bot_perm), expected_ret, verify in cases:
        perm_mock.reset_mock()
        ret = await plugin.qq_group_assets(event, need_auth=True, **kwargs)
        assert ret == expected_ret
        perm_mock.assert_awaited_with(
            event, perm_key=expected_key, bot_perm=expected_bot_perm
        )
        verify()

    # need_auth=False skips llm_perm_block
    perm_mock.reset_mock()
    assert (
        await plugin.qq_group_assets(event, action="get_notice", need_auth=False)
        == "get_notice_ok"
    )
    perm_mock.assert_not_awaited()

    # Validation edge cases
    assert (
        await plugin.qq_group_assets(event, action="send_notice", content="")
        == "未指定群公告内容"
    )
    assert (
        await plugin.qq_group_assets(event, action="upload_file", path="")
        == "路径未包含文件名，无法上传"
    )
    assert (
        await plugin.qq_group_assets(event, action="delete_file", path="")
        == "请指定要删除的文件夹或文件"
    )
    assert (
        await plugin.qq_group_assets(event, action="set_essence", message_id="bad")
        == "参数 message_id 必须为整数"
    )
    assert "不支持的操作" in await plugin.qq_group_assets(event, action="nope")


@pytest.mark.asyncio
async def test_private_chat_hides_tools_without_mutating_global_registry_and_group_retains():
    main_mod, _ = _load_plugin_module()
    plugin = _make_plugin(main_mod)

    keep_tool = FunctionTool(name="web_search", parameters={}, description="search")
    mod_tool = FunctionTool(
        name="qq_group_moderation", parameters={}, description="mod"
    )
    assets_tool = FunctionTool(
        name="qq_group_assets", parameters={}, description="assets"
    )
    shared_global_toolset = ToolSet(tools=[keep_tool, mod_tool, assets_tool])

    # Private chat: clones req.func_tool and hides both qqadmin tools
    private_event = _make_event(MessageType.FRIEND_MESSAGE)
    private_req = ProviderRequest(
        prompt="hi",
        system_prompt="static-system",
        func_tool=shared_global_toolset,
    )
    await plugin.hide_group_tools_in_private_chat(private_event, private_req)

    assert private_req.func_tool is not shared_global_toolset
    assert private_req.func_tool.names() == ["web_search"]
    assert private_req.system_prompt == "static-system"
    # Shared global registry MUST NOT be mutated!
    assert shared_global_toolset.names() == [
        "web_search",
        "qq_group_moderation",
        "qq_group_assets",
    ]

    # Group chat: both tools remain statically present
    group_event = _make_event(MessageType.GROUP_MESSAGE)
    group_req = ProviderRequest(
        prompt="hi group",
        system_prompt="static-system",
        func_tool=shared_global_toolset,
    )
    await plugin.hide_group_tools_in_private_chat(group_event, group_req)

    assert group_req.func_tool is shared_global_toolset
    assert group_req.func_tool.names() == [
        "web_search",
        "qq_group_moderation",
        "qq_group_assets",
    ]
    assert group_req.system_prompt == "static-system"

    # None func_tool is safely ignored
    empty_req = ProviderRequest(prompt="hi", func_tool=None)
    await plugin.hide_group_tools_in_private_chat(private_event, empty_req)
    assert empty_req.func_tool is None

    # Duck-typed tool container (both .tools and legacy .func_list) is cloned, never mutated
    duck_tools = [keep_tool, mod_tool, assets_tool]
    duck_container = SimpleNamespace(tools=duck_tools)
    duck_req = SimpleNamespace(func_tool=duck_container)
    await plugin.hide_group_tools_in_private_chat(private_event, duck_req)
    assert duck_req.func_tool is not duck_container
    assert [t.name for t in duck_req.func_tool.tools] == ["web_search"]
    assert [t.name for t in duck_container.tools] == [
        "web_search",
        "qq_group_moderation",
        "qq_group_assets",
    ]

    legacy_container = SimpleNamespace(func_list=[keep_tool, mod_tool])
    legacy_req = SimpleNamespace(func_tool=legacy_container)
    await plugin.hide_group_tools_in_private_chat(private_event, legacy_req)
    assert legacy_req.func_tool is not legacy_container
    assert [t.name for t in legacy_req.func_tool.func_list] == ["web_search"]
    assert [t.name for t in legacy_container.func_list] == [
        "web_search",
        "qq_group_moderation",
    ]

    # When both private-chat detection methods raise, fail closed (hide group tools) instead of leaking
    def _boom():
        raise RuntimeError("broken event")

    broken_event = SimpleNamespace(get_message_type=_boom, is_private_chat=_boom)
    broken_req = ProviderRequest(
        prompt="hi",
        system_prompt="static-system",
        func_tool=shared_global_toolset,
    )
    await plugin.hide_group_tools_in_private_chat(broken_event, broken_req)
    assert broken_req.func_tool is not shared_global_toolset
    assert broken_req.func_tool.names() == ["web_search"]


@pytest.mark.asyncio
async def test_assets_permission_denial_and_missing_essence_message_id_rejected(monkeypatch):
    main_mod, perm_mod = _load_plugin_module()
    plugin = _make_plugin(main_mod)
    event = _make_event(MessageType.GROUP_MESSAGE)

    deny_mock = AsyncMock(return_value="该工具仅支持在 QQ 群聊中调用")
    monkeypatch.setattr(perm_mod.perm_manager, "llm_perm_block", deny_mock)
    assert (
        await plugin.qq_group_assets(event, action="set_group_name", group_name="X")
        == "该工具仅支持在 QQ 群聊中调用"
    )
    plugin.normal.set_group_name.assert_not_awaited()

    allow_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(perm_mod.perm_manager, "llm_perm_block", allow_mock)
    plugin.normal.set_essence_msg.reset_mock()
    assert (
        await plugin.qq_group_assets(event, action="set_essence", message_id=None)
        == "未指定要设为精华的消息ID"
    )
    plugin.normal.set_essence_msg.assert_not_awaited()

