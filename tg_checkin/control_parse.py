from __future__ import annotations

import re
from typing import Any

from .models import DEFAULT_CRON, normalize_chat_id

CONTROL_COMMANDS = {"/help", "/id", "/list", "/add", "/del", "/enable", "/disable", "/set", "/test"}
DEFAULT_ALIASES = {"-", "default", "默认"}
CONFIG_FIELDS = {"cron", "message", "chat_id"}
TASK_FIELDS = {"cron", "message", "parse_bot_command", "delay_seconds", "run_on_start", "stagger_seconds", "stagger_mode"}
GROUP_TASK_FIELDS = {"message", "parse_bot_command", "delay_seconds", "run_on_start", "stagger_seconds", "stagger_mode"}


def parse_control_command(text: str) -> tuple[str, list[str]]:
    parts = text.strip().split()
    if not parts:
        return "", []
    cmd = parts[0].split("@", 1)[0].lower()
    # Only the leading name is quoted. Keep quotes in message text intact.
    if cmd in CONTROL_COMMANDS and len(parts) > 1:
        args = text.strip().split(maxsplit=1)[1]
        match = re.match(r'"([^"\n]+)"(?=\s|$)', args)
        if match:
            rest = args[match.end():].split()
            if cmd != "/add" or (
                len(rest) >= 2 and (looks_like_cron(rest[0]) or is_default_alias(rest[0]))
            ) or (len(rest) >= 3 and is_chat_id(rest[0]) and (looks_like_cron(rest[1]) or is_default_alias(rest[1]))):
                return cmd, [match[1], *rest]
    return cmd, parts[1:]


def help_text() -> str:
    return (
        "命令：\n"
        "/id - 显示当前 chat_id 和 user_id\n"
        "/list 仅列出当前会话，/list all 列出本账号全部任务\n"
        "/add <message...> - 在当前群添加单任务，默认每天 00:10，且自动错峰发送\n"
        "/add <cron|-> <message...> - 当前群添加单任务并指定 cron，cron 用 _ 代替空格\n"
        "/add <task> <cron|-> <message...> - 当前群添加子任务；用于不同时间发送不同内容\n"
        "/add <name> <chat_id> <cron|-> <message...> - 完整模式\n"
        "/del [name] 仅限当前会话，整组删除需指定组名并加 --confirm。含空格的名称用英文双引号包裹\n"
        "/enable [name] | /disable [name]\n"
        "/set [name] cron <expr|-> | message <text> | chat_id <id>\n"
        "/test [name] - 立即发送一次"
    )


def is_chat_id(value: Any) -> bool:
    try:
        normalize_chat_id(value)
    except ValueError:
        return False
    return True


def is_default_alias(value: str) -> bool:
    return value in DEFAULT_ALIASES


def looks_like_cron(value: str) -> bool:
    return len(value.replace("_", " ").split()) in {5, 6}


def display_cron(value: str) -> str:
    return value or DEFAULT_CRON
