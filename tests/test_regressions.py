import asyncio
import os
from dataclasses import asdict
from unittest.mock import AsyncMock, Mock

import pytest

from tg_checkin.app import CheckinApp
from tg_checkin.models import AccountSettings, AppSettings
from tg_checkin.config import save_config, parse_jobs
from tg_checkin.control import ControlContext, ControlService, parse_control_command


def group(**kwargs):
    return dict({'name': 'G', 'chat_id': 42, 'message': 'hi'}, **kwargs)


@pytest.fixture
def app(tmp_path):
    instance = CheckinApp(AppSettings(config_path=str(tmp_path / 'config.yml')))
    instance.runtimes['a'] = Mock()
    return instance


def write(app, *groups):
    save_config(app.settings.config_path, {'accounts': [{'name': 'a', 'groups': list(groups)}]})


async def test_bad_reload_keeps_old_jobs_and_retries(app):
    write(app, group())
    await app.reload_config()
    old = app.scheduler.get_jobs()
    timestamp = os.stat(app.settings.config_path).st_mtime_ns
    write(app, group(name='new'), group(cron='99 99 * * *'))
    os.utime(app.settings.config_path, ns=(timestamp, timestamp))
    for _ in range(2):
        with pytest.raises(ValueError):
            await app.reload_config()
        assert app.scheduler.get_jobs() == old


@pytest.fixture
def control():
    config = {'groups': [group()]}
    service = ControlService(account_name='a', load_config=lambda: config, save_config=Mock(),
                             reload_scheduler=AsyncMock(), send_job=AsyncMock())

    async def run(text, ctx=ControlContext(42, 1, 'Example')):
        return await service.run(*parse_control_command(text), ctx)

    return config['groups'], run


async def test_username_delete(control):
    groups, run = control
    groups[0]['chat_id'] = '@Example_bot'
    assert await run('/del', ControlContext(42, 1, 'Example', 'example_bot')) == '已删除：G'
    assert not groups


@pytest.mark.parametrize('command', ['/del G', '/disable G', '/test G', '/set G message new'])
async def test_other_chat_is_out_of_scope(control, command):
    groups, run = control
    with pytest.raises(ValueError):
        await run(command, ControlContext(99, 1, 'Other'))
    assert groups == [group()]


async def test_enable_child_requires_active_parent(control):
    groups, run = control
    groups[0] = group(enabled=False, tasks=[dict(name='T', enabled=False)])
    assert '先启用' in await run('/enable T')
    assert groups[0]['tasks'][0]['enabled'] is False
    await run('/enable G')
    assert '已启用' in await run('/enable T')


async def test_append_to_flow(control):
    groups, run = control
    flow = {'steps': [{'send': 'hi'}]}
    groups[0] = dict(name='G', chat_id=42, flow=flow, delay_seconds=10)
    await run('/add T - new')
    old, new = parse_jobs({'accounts': [dict(name='a', groups=groups)]})
    assert old.flow and old.delay_seconds == 10
    assert new.message == 'new' and not new.flow and new.delay_seconds == 3


async def test_generated_names(control):
    groups, run = control
    groups[0] = dict(chat_id=42, tasks=[{'message': 'ok'}])
    assert 'group-1/task-1' in await run('/list')
    assert await run('/test group-1/task-1') == '已测试发送：a/group-1/task-1'
    assert '已删除' in await run('/del task-1')


async def test_quoted_name_preserves_message(control):
    groups, run = control
    groups[0]['name'] = 'My Bot'
    await run('/set "My Bot" message it\'s "ok"')
    assert groups[0]['message'] == 'it\'s "ok"'
    assert await run('/del "My Bot"') == '已删除：My Bot'


async def test_list_scope(control):
    groups, run = control
    groups[0] = group(chat_id=99, message='elsewhere')
    assert 'elsewhere' not in await run('/list')
    assert 'elsewhere' in await run('/list all')


async def test_group_delete_confirmation(control):
    groups, run = control
    groups[0] = group(tasks=[dict(name='one'), dict(name='two')])
    assert '--confirm' in await run('/del G')
    assert len(groups[0]['tasks']) == 2
    assert '已删除' in await run('/del G --confirm')
    assert not groups


async def test_reload_failure_restores_account(app):
    from tg_checkin.runtime import AccountRuntime

    write(app, group())
    await app.reload_config()
    runtime = AccountRuntime.__new__(AccountRuntime)
    runtime.app = app
    runtime.account = AccountSettings("a", 1, "", "")
    reloads = AsyncMock(side_effect=[RuntimeError('failed'), None])
    service = ControlService(account_name='a', load_config=runtime.load_account_config,
                             save_config=runtime.save_account_config, reload_scheduler=reloads,
                             send_job=AsyncMock())
    with pytest.raises(RuntimeError, match='failed'):
        await service.run('/del', [], ControlContext(42, 1, 'Example'))
    assert runtime.load_account_config()['groups'] == [group()]
    assert reloads.await_count == 2


async def test_incremental_reload(app):
    app.scheduler.start(paused=True)
    try:
        write(app, group(), group(name='other'))
        await app.reload_config()
        old = app.scheduler.get_job('a/G')
        next_run = old.next_run_time
        write(app, group(), group(name='other', message='changed'))
        await app.reload_config()
        assert app.scheduler.get_job('a/G') is old
        assert old.next_run_time == next_run
        assert app.scheduler.get_job('a/other').args[0].message == 'changed'
        write(app, group(enabled=False))
        await app.reload_config()
        assert not app.scheduler.get_jobs()
    finally:
        app.scheduler.shutdown()


@pytest.mark.parametrize('started', [True, False])
async def test_partial_registration_rollback(app, monkeypatch, started):
    if started:
        app.scheduler.start(paused=True)
    try:
        write(app, group())
        await app.reload_config()
        original = app.scheduler.add_job

        def fail_second(*args, **kwargs):
            if kwargs['id'] == 'a/new':
                raise RuntimeError('registration failed')
            return original(*args, **kwargs)

        monkeypatch.setattr(app.scheduler, 'add_job', fail_second)
        write(app, group(message='changed'), group(name='new'))
        with pytest.raises(RuntimeError, match='registration failed'):
            await app.reload_config()
        restored, = app.scheduler.get_jobs()
        assert restored.args[0].message == 'hi'
    finally:
        if started:
            app.scheduler.shutdown()


@pytest.mark.parametrize('value', [42, '42', '@EXAMPLE_bot', 'example_bot'])
async def test_same_chat_ambiguity(control, value):
    groups, run = control
    ctx = ControlContext(42, 1, 'Display', 'example_bot')
    groups.append(group(name='another', chat_id=value))
    with pytest.raises(ValueError, match='多个任务'):
        await run('/del', ctx)
    assert await run('/del another', ctx) == '已删除：another'
    assert groups == [group()]


async def test_local_name_starting_with_account_cannot_redirect_test(control):
    groups, run = control
    groups[0]['name'] = 'a/G'
    groups.append(group(chat_id=99))
    assert await run('/test a/G') == '已测试发送：a/a/G'


async def test_quoted_add_message(control):
    groups, run = control
    await run('/add "hello world"')
    assert groups[-1]['message'] == '"hello world"'


async def test_runtime_username_delete_and_reload(app, monkeypatch):
    from tg_checkin.runtime import AccountRuntime

    monkeypatch.setattr(AccountRuntime, '_create_client', lambda self: Mock())
    monkeypatch.setattr(AccountRuntime, '_bind_client', lambda self, client: None)
    runtime = AccountRuntime(app, AccountSettings('a', 1, '', ''))
    write(app, group(chat_id='@Example_bot'), group(name='Other', chat_id=99))
    await app.reload_config()
    reply = AsyncMock()
    monkeypatch.setattr(runtime, 'reply_control', reply)
    event = Mock(raw_text='/del', chat_id=42, sender_id=1, out=True)
    event.get_chat = AsyncMock(return_value=Mock(title='Display', username='example_bot'))
    await runtime.handle_control_message(event)
    reply.assert_awaited_once_with(event, '已删除：G')
    assert runtime.load_account_config()['groups'] == [group(name='Other', chat_id=99)]
    assert [job.id for job in app.scheduler.get_jobs()] == ['a/Other']


async def test_adding_child_never_picks_arbitrary_group(control):
    groups, run = control
    groups.append(group(name='Other'))
    with pytest.raises(ValueError, match='多个'):
        await run('/add T - hi')
    assert groups == [group(), group(name='Other')]


async def test_quoted_name_add_child(control):
    groups, run = control
    await run('/add "My Task" - hello world')
    assert groups[0]['tasks'][1]['name'] == 'My Task'
    assert groups[0]['tasks'][1]['message'] == 'hello world'


async def test_testing_parent_group_never_sends_to_other_chat():
    config = {'groups': [group(tasks=[dict(name='T', message='local')]),
                         group(chat_id=99, message='remote')]}
    send = AsyncMock()
    service = ControlService(account_name='a', load_config=lambda: config, save_config=Mock(),
                             reload_scheduler=AsyncMock(), send_job=send)
    ctx = ControlContext(42, 1, 'Example')
    with pytest.raises(ValueError, match='子任务'):
        await service.run('/test', ['G'], ctx)
    send.assert_not_awaited()
    await service.run('/test', ['G/T'], ctx)
    send.assert_awaited_once()
    assert send.await_args_list[0].args[0].chat_id == 42


@pytest.mark.parametrize('payload', [{'flow': {'steps': [{'send': 'old'}]}}, {'message': 'old'}])
async def test_converting_started_job_waits_for_app_restart(app, control, payload):
    groups, run = control
    groups[0] = dict(name='G', chat_id=42, run_on_start=True, **payload)
    write(app, *groups)
    send = AsyncMock()
    app.runtimes['a'] = Mock(send_job=send)
    await app.reload_config()
    await asyncio.sleep(0)
    send.assert_awaited_once()
    original = send.await_args_list[0].args[0]
    assert original.name == 'a/G' and bool(original.flow) == ('flow' in payload)

    await run('/add T - new')
    write(app, *groups)
    await app.force_reload_after_write()
    await asyncio.sleep(0)
    send.assert_awaited_once()
    preserved = app.scheduler.get_job('a/G/default').args[0]
    assert asdict(preserved) == dict(asdict(original), name='a/G/default')
    assert not app.scheduler.get_job('a/G/T').args[0].run_on_start

    restarted = CheckinApp(app.settings)
    restart_send = AsyncMock()
    restarted.runtimes['a'] = Mock(send_job=restart_send)
    await restarted.reload_config()
    await asyncio.sleep(0)
    restart_send.assert_awaited_once()
    assert asdict(restart_send.await_args_list[0].args[0]) == asdict(preserved)


async def test_new_message_task_overrides_group_flow(app, control, monkeypatch):
    from tg_checkin.runtime import AccountRuntime

    groups, run = control
    groups[0] = dict(name='G', chat_id=42, delay_seconds=0,
                     flow={'steps': [{'send': 'old'}]}, tasks=[{'name': 'old'}])
    config = {'accounts': [dict(name='a', groups=groups)]}
    original, = parse_jobs(config)
    await run('/add T - new')
    old, new = parse_jobs(config)
    assert asdict(old) == asdict(original)

    client = Mock(is_connected=Mock(return_value=True), is_user_authorized=AsyncMock(return_value=True),
                  get_input_entity=AsyncMock(return_value=42), send_message=AsyncMock())
    monkeypatch.setattr(AccountRuntime, '_create_client', lambda self: client)
    runtime = AccountRuntime(app, AccountSettings('a', 1, '', ''))
    runtime.flow_runner.run = AsyncMock()
    await runtime.send_job(old)
    await runtime.send_job(new)
    runtime.flow_runner.run.assert_awaited_once_with(old, 42)
    client.send_message.assert_awaited_once_with(42, 'new', formatting_entities=None)
    assert new.task_type == 'message' and not new.flow


@pytest.mark.parametrize('schedule', ['default', '默认', '0_10_9_*_*_*'])
async def test_add_child_with_multiword_message(control, schedule):
    groups, run = control
    await run(f'/add "My Task" {schedule} hello world')
    assert len(groups) == 1
    assert groups[0]['tasks'][-1]['message'] == 'hello world'
