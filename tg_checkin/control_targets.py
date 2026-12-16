from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .config_jobs import INHERITED_TASK_FIELDS
from .control_parse import CONFIG_FIELDS, DEFAULT_ALIASES, GROUP_TASK_FIELDS, TASK_FIELDS, display_cron, is_default_alias
from .models import DEFAULT_CRON, normalize_chat_id
from .scheduler import cron_trigger


@dataclass(frozen=True)
class ControlContext:
    chat_id: int
    sender_id: int | None
    chat_name: str
    username: str | None = None


@dataclass(frozen=True)
class ResolvedTarget:
    group_index: int
    task_index: int | None = None

    @property
    def is_task(self) -> bool:
        return self.task_index is not None


def same_chat(item: dict[str, Any], ctx: ControlContext) -> bool:
    chat_value = item.get("chat_id", item.get("chat"))
    if chat_value is None:
        return False
    value = normalize_chat_id(chat_value)
    if isinstance(value, int):
        return value == ctx.chat_id
    return bool(ctx.username) and value.casefold() == ctx.username.lstrip("@").casefold()


def unique_name(name: str, groups: list[dict[str, Any]]) -> str:
    existing_names = {str(item.get("name")) for item in groups}
    base_name = name
    suffix = 2
    while name in existing_names:
        name = f"{base_name}-{suffix}"
        suffix += 1
    return name


def unique_task_name(name: str, tasks: list[dict[str, Any]]) -> str:
    existing_names = {str(item.get("name")) for item in tasks}
    base_name = name
    suffix = 2
    while name in existing_names:
        name = f"{base_name}-{suffix}"
        suffix += 1
    return name


def build_task(name: str, cron_raw: str, message: str) -> dict[str, Any]:
    cron = DEFAULT_CRON if is_default_alias(cron_raw) else cron_raw.replace("_", " ")
    return {
        "name": name,
        "cron": "" if cron == DEFAULT_CRON and is_default_alias(cron_raw) else cron,
        "message": message,
        "run_on_start": False,
    }


def ensure_tasks_list(group: dict[str, Any]) -> list[dict[str, Any]]:
    tasks = group.setdefault("tasks", [])
    if not isinstance(tasks, list):
        raise ValueError(f"{group.get('name')}: tasks must be a list")
    return tasks


def ensure_task_group(groups: list[dict[str, Any]], ctx: ControlContext) -> dict[str, Any]:
    matches = [item for item in groups if same_chat(item, ctx)]
    if len(matches) > 1:
        raise ValueError("当前会话有多个任务组，无法确定追加位置，请用完整模式添加独立任务。")
    if matches:
        group = matches[0]
        if "tasks" not in group:
            task = {key: group.pop(key) for key in list(group) if key in INHERITED_TASK_FIELDS}
            task["name"] = "default"
            group["tasks"] = [task]
        ensure_tasks_list(group)
        return group
    group = {
        "name": unique_name(ctx.chat_name, groups),
        "enabled": True,
        "chat_id": ctx.chat_id,
        "parse_bot_command": True,
        "tasks": [],
    }
    groups.append(group)
    return group


def task_group_for_validation(group: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    ensure_tasks_list(group)
    task = dict(task)
    task["parse_bot_command"] = bool(task.get("parse_bot_command", group.get("parse_bot_command", True)))
    validation_group = {
        key: value for key, value in group.items() if key in {"name", "enabled", "chat_id", "chat", *GROUP_TASK_FIELDS}
    }
    validation_group["tasks"] = [task]
    return validation_group


def resolve_target(groups: list[dict[str, Any]], ctx: ControlContext, optional_name: str | None) -> ResolvedTarget:
    if optional_name:
        name = str(optional_name)
        scoped_matches: list[ResolvedTarget] = []
        for group_index, group in enumerate(groups):
            if not same_chat(group, ctx):
                continue
            group_name = str(group.get("name"))
            if group_name == name:
                target = ResolvedTarget(group_index)
                scoped_matches.append(target)
            tasks = group.get("tasks")
            if isinstance(tasks, list):
                for task_index, task in enumerate(tasks):
                    if not isinstance(task, dict):
                        continue
                    task_name = str(task.get("name"))
                    if name in {task_name, f"{group_name}/{task_name}"}:
                        target = ResolvedTarget(group_index, task_index)
                        scoped_matches.append(target)
        matches = scoped_matches
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            names = ", ".join(target_job_name(groups, target) for target in matches)
            raise ValueError(f"匹配到多个任务，请指定完整 name：{names}")
        raise ValueError(f"任务不存在：{optional_name}")

    matches: list[ResolvedTarget] = []
    for group_index, group in enumerate(groups):
        if not same_chat(group, ctx):
            continue
        tasks = group.get("tasks")
        if isinstance(tasks, list):
            for task_index, task in enumerate(tasks):
                if isinstance(task, dict):
                    matches.append(ResolvedTarget(group_index, task_index))
        else:
            matches.append(ResolvedTarget(group_index))
    if not matches:
        raise ValueError(f"当前群未配置任务：chat_id={ctx.chat_id}")
    if len(matches) > 1:
        names = ", ".join(target_job_name(groups, target) for target in matches)
        raise ValueError(f"当前群匹配到多个任务，请指定 name：{names}")
    return matches[0]


def target_job_name(groups: list[dict[str, Any]], target: ResolvedTarget) -> str:
    group = groups[target.group_index]
    group_name = str(group.get("name"))
    if target.task_index is None:
        return group_name
    tasks = ensure_tasks_list(group)
    task = tasks[target.task_index]
    return f"{group_name}/{task.get('name')}"


def set_enabled(groups: list[dict[str, Any]], target: ResolvedTarget, enabled: bool) -> str:
    if target.task_index is None:
        groups[target.group_index]["enabled"] = enabled
    else:
        ensure_tasks_list(groups[target.group_index])[target.task_index]["enabled"] = enabled
    return target_job_name(groups, target)


def set_field(groups: list[dict[str, Any]], target: ResolvedTarget, field: str, value: str, timezone: str) -> str:
    group = groups[target.group_index]
    if target.task_index is None:
        if field not in CONFIG_FIELDS:
            raise ValueError("字段只支持：cron、message、chat_id")
        holder = group
    else:
        if field == "chat_id":
            holder = group
        elif field in TASK_FIELDS:
            holder = ensure_tasks_list(group)[target.task_index]
        else:
            raise ValueError("字段只支持：cron、message、chat_id")

    if field == "cron":
        if is_default_alias(value) or value == "":
            value = ""
            effective_cron = DEFAULT_CRON
        else:
            value = value.replace("_", " ")
            effective_cron = value
        cron_trigger(effective_cron, timezone)
        holder["cron"] = value
    elif field == "message":
        holder["message"] = value
    elif field == "chat_id":
        group["chat_id"] = normalize_chat_id(value)
        group.pop("chat", None)
    else:
        raise ValueError("字段只支持：cron、message、chat_id")
    return target_job_name(groups, target)


def render_task_list(groups: list[dict[str, Any]], ctx: ControlContext, *, show_all: bool = False) -> str:
    if not groups:
        return "暂无任务。"
    show_groups = groups if show_all else [item for item in groups if same_chat(item, ctx)]
    if not show_groups:
        return "当前会话暂无任务。"
    header = "全部任务：" if show_all else "当前会话任务："
    lines = []
    for item in show_groups:
        state = "启用" if item.get("enabled", True) else "禁用"
        tasks = item.get("tasks")
        if isinstance(tasks, list):
            for task in tasks:
                if not isinstance(task, dict):
                    continue
                task_state = "启用" if item.get("enabled", True) and task.get("enabled", True) else "禁用"
                lines.append(
                    f"- {item.get('name')}/{task.get('name')}: {task_state}, "
                    f"chat_id={item.get('chat_id', item.get('chat'))}, "
                    f"cron={display_cron(str(task.get('cron') or item.get('cron') or ''))}, "
                    f"msg={task.get('message', item.get('message'))}"
                )
        else:
            lines.append(
                f"- {item.get('name')}: {state}, "
                f"chat_id={item.get('chat_id', item.get('chat'))}, "
                f"cron={display_cron(str(item.get('cron') or ''))}, "
                f"msg={item.get('message')}"
            )
    return header + "\n" + "\n".join(lines)
