import asyncio
import base64
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.jobs import Jobs
from app.store import Store
from app.workspace import MAX_FILE_BYTES, Workspace, WorkspaceError


CHAT = -100123
TOPIC = 17
IMAGE_ID = 'sha256:' + 'a' * 64
ANCHOR = 42


def workflow(store, workflow_id, *, chat=CHAT, topic=TOPIC, state='completed'):
    store.open_workflow(chat_id=chat, topic_id=topic, first_sequence=0, last_sequence=0,
                        workflow_id=workflow_id)
    if state != 'running':
        store.close_workflow(workflow_id, state)


def start(jobs, job_id, origin, *, chat=CHAT, topic=TOPIC, kind='research', brief='Find sources'):
    return jobs.start(chat, topic, job_id=job_id, workflow_id=origin, anchor_message_id=ANCHOR,
                      kind=kind, brief=brief)


def results(store, chat=CHAT, topic=TOPIC):
    return [json.loads(row['payload_json']) for row in store.pending_observations(chat, topic)
            if row['kind'] == 'job_result']


def test_jobs_wait_for_completed_workflows_and_respect_allowed_chats(tmp_path):
    async def scenario():
        store = Store(tmp_path / 'state.db')
        calls = []

        async def research(brief):
            calls.append(brief)
            return {'ok': True, 'summary': 'A' * 20_000, 'authorization': 'raw token'}

        jobs = Jobs(store, research=research)
        try:
            workflow(store, 'active', state='running')
            workflow(store, 'deferred', topic=None, state='running')
            workflow(store, 'excluded', chat=CHAT - 1)
            workflow(store, 'second-scope', topic=TOPIC + 1)
            assert start(jobs, 'job-active', 'active')['status'] == 'pending'
            assert start(jobs, 'job-active', 'active')['status'] == 'pending'
            assert start(jobs, 'job-active', 'active', brief='Different')['error'] == 'job_conflict'
            assert start(jobs, 'job-disallowed', 'excluded', chat=CHAT - 1)['status'] == 'pending'
            assert start(jobs, 'job-deferred', 'deferred', topic=None)['status'] == 'pending'
            assert start(jobs, 'job-second', 'second-scope', topic=TOPIC + 1, brief='Second')['status'] == 'pending'
            assert jobs.cancel(CHAT, TOPIC + 1, 'job-active')['error'] == 'unknown_job'
            assert jobs.list(CHAT, None)['jobs'][0]['job_id'] == 'job-deferred'
            assert await jobs.tick(allowed_chat_ids={CHAT}) == set()
            assert calls == []
            await asyncio.sleep(0)
            assert calls == ['Second']
            assert not results(store)
            assert await jobs.tick(allowed_chat_ids={CHAT}) == {(CHAT, TOPIC + 1)}

            store.close_workflow('active', 'completed')
            store.close_workflow('deferred', 'deferred')
            await jobs.tick(allowed_chat_ids={CHAT})
            await asyncio.sleep(0)
            assert await jobs.tick(allowed_chat_ids={CHAT}) == {(CHAT, TOPIC)}
            assert await jobs.tick(allowed_chat_ids={CHAT}) == set()
            result, = results(store)
            assert result['origin'] == {'workflow_id': 'active', 'anchor_message_id': ANCHOR}
            assert result['status'] == 'completed'
            assert result['result']['summary'] == 'A' * 4_000
            assert 'authorization' not in result['result']
            assert calls == ['Second', 'Find sources']
            assert jobs.list(CHAT - 1, TOPIC)['jobs'][0]['status'] == 'pending'
            assert jobs.list(CHAT, None)['jobs'][0]['error'] == 'workflow_not_completed'
            assert results(store, chat=CHAT - 1) == results(store, topic=None) == []
        finally:
            await jobs.shutdown()
            store.close()

    asyncio.run(scenario())


def test_job_cancellation_wakes_once_and_retains_pending_work_on_shutdown(tmp_path):
    async def scenario():
        store = Store(tmp_path / 'state.db')
        executing = asyncio.Event()
        cleaned = asyncio.Event()

        async def research(brief):
            assert brief == 'Find sources'
            executing.set()
            try:
                await asyncio.Future()
            finally:
                cleaned.set()

        jobs = Jobs(store, research=research)
        try:
            workflow(store, 'active')
            for job_id in ('running', 'cancel-queued', 'remain-queued'):
                assert start(jobs, job_id, 'active')['status'] == 'pending'
            assert await jobs.tick() == set()
            await asyncio.wait_for(executing.wait(), 1)
            assert jobs.cancel(CHAT, TOPIC, 'cancel-queued')['status'] == 'cancelled'
            assert jobs.cancel(CHAT, TOPIC, 'running')['status'] == 'cancelling'
            assert jobs.cancel(CHAT, TOPIC, 'running')['status'] == 'cancelling'
            await asyncio.wait_for(cleaned.wait(), 1)

            by_id = {entry['job_id']: entry for entry in results(store)}
            assert by_id['running']['error'] == 'cancelled_during_execution'
            assert by_id['cancel-queued']['error'] == 'cancelled_before_execution'
            assert await jobs.tick() == {(CHAT, TOPIC)}
            await jobs.shutdown()  # The newly scheduled job has not entered the provider.
            statuses = {entry['job_id']: entry['status'] for entry in jobs.list(CHAT, TOPIC)['jobs']}
            assert statuses == {'running': 'cancelled', 'cancel-queued': 'cancelled', 'remain-queued': 'pending'}
            assert len(results(store)) == 2
        finally:
            await jobs.shutdown()
            store.close()

    asyncio.run(scenario())


def test_pending_cancellation_is_published_after_origin_commits(tmp_path):
    async def scenario():
        store = Store(tmp_path / 'state.db')
        research = AsyncMock()
        jobs = Jobs(store, research=research)
        try:
            workflow(store, 'origin', state='running')
            assert start(jobs, 'job', 'origin')['status'] == 'pending'
            assert jobs.cancel(CHAT, TOPIC, 'job')['status'] == 'cancelled'
            assert await jobs.tick() == set()
            assert results(store) == []
            store.close_workflow('origin', 'completed')
            assert await jobs.tick() == {(CHAT, TOPIC)}
            assert await jobs.tick() == set()
            cancelled, = results(store)
            assert cancelled['error'] == 'cancelled_before_execution'
            research.assert_not_awaited()
        finally:
            await jobs.shutdown()
            store.close()

    asyncio.run(scenario())


def test_restart_records_ambiguous_workspace_without_replaying_it(tmp_path):
    async def scenario():
        path = tmp_path / 'state.db'
        store = Store(path)
        workspace = Workspace(tmp_path / 'files', 'python:3.11-slim')
        workspace.run = AsyncMock(return_value={'ok': True, 'files': []})
        jobs = Jobs(store, workspace=workspace)
        try:
            workflow(store, 'origin')
            assert start(jobs, 'interrupted', 'origin', kind='workspace', brief='first()')['ok']
            assert start(jobs, 'pending', 'origin', kind='workspace', brief='second()')['ok']
            with store._write() as conn:
                conn.execute("UPDATE background_jobs SET status = 'running' WHERE job_id = 'interrupted'")
        finally:
            store.close()

        reopened = Store(path)
        recovered = Jobs(reopened, workspace=workspace)
        try:
            assert await recovered.tick() == {(CHAT, TOPIC)}
            interrupted, = results(reopened)
            assert interrupted['status'] == 'interrupted'
            assert interrupted['error'] == 'execution_outcome_unconfirmed'
            assert interrupted['note']
            await asyncio.sleep(0)
            assert await recovered.tick() == {(CHAT, TOPIC)}
            workspace.run.assert_awaited_once_with(CHAT, TOPIC, 'second()')
            assert [result['status'] for result in results(reopened)] == ['interrupted', 'completed']
            assert await recovered.tick() == set()
        finally:
            await recovered.shutdown()
            reopened.close()

    asyncio.run(scenario())


def test_workspace_persists_only_bounded_safe_files_in_the_current_scope(tmp_path, monkeypatch):
    async def scenario():
        workspace = Workspace(tmp_path / 'files', 'python:3.11-slim')
        other_scope = TOPIC + 1
        commands = []
        monkeypatch.setattr('app.workspace.shutil.which', lambda _name: 'fake-docker')

        async def docker(_docker, _config, command, *args, payload=b'', **_limits):
            commands.append((command, args))
            if command == 'image':
                return (IMAGE_ID + ' 0').encode()
            if command == 'create':
                return b'id'
            request = json.loads(payload)
            assert set(request['files']) == {'input.txt'}
            assert base64.b64decode(request['files']['input.txt']) == b'this topic only'
            if request['code'] == 'unsafe()':
                files = {'../escape.txt': 'eA=='}
            else:
                files = {**request['files'], 'result.txt': 'cmVzdWx0'}
            return json.dumps({'exit_code': 0, 'stdout': 'done', 'files': files}).encode()

        monkeypatch.setattr(workspace, '_docker', docker)
        for invalid in ('../escape.txt', r'a\b', 'C:drive.txt', 'NUL.txt', '.hidden', 'trailing.'):
            assert (await workspace.put_file(CHAT, TOPIC, invalid, b'x'))['error'] == 'invalid_workspace_filename'
        assert (await workspace.put_file(CHAT, TOPIC, 'oversize.txt', b'x' * (MAX_FILE_BYTES + 1)))['error'] == (
            'workspace_file_too_large'
        )
        assert (await workspace.put_file(CHAT, TOPIC, 'input.txt', b'this topic only'))['ok']
        assert (await workspace.put_file(CHAT, other_scope, 'private.txt', b'private'))['ok']
        assert (await workspace.put_file(CHAT, TOPIC, 'INPUT.txt', b'case collision'))['error'] == (
            'workspace_filename_conflict'
        )
        with pytest.raises(WorkspaceError, match='workspace_file_not_found'):
            await workspace.read_file(CHAT, TOPIC, 'private.txt', 100)
        assert (await workspace.run(CHAT, TOPIC, 'unsafe()'))['error'] == 'workspace_invalid_output_files'
        assert (await workspace.run(CHAT, TOPIC, 'process()'))['ok']
        assert (await Workspace(workspace.root, workspace.image).read_file(CHAT, TOPIC, 'result.txt', 10)) == b'result'
        with pytest.raises(WorkspaceError, match='workspace_file_too_large'):
            await workspace.read_file(CHAT, TOPIC, 'result.txt', 1)
        assert await workspace.reset(CHAT, TOPIC) == {'ok': True}
        with pytest.raises(WorkspaceError, match='workspace_file_not_found'):
            await workspace.read_file(CHAT, TOPIC, 'result.txt', 10)
        assert await workspace.read_file(CHAT, other_scope, 'private.txt', 100) == b'private'

        create_flags = commands[1][1]
        assert IMAGE_ID in create_flags
        assert {'--network=none', '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges',
                '--user=65534:65534', '--memory=256m', '--cpus=0.5', '--pids-limit=64', '--rm',
                '--pull=never'} <= set(create_flags)
        assert sum(flag.startswith('--tmpfs=') for flag in create_flags) == 2
        assert not any(flag.startswith(('--mount', '--volume', '--env')) or flag in {'-v', '-e'}
                       or str(tmp_path) in flag for flag in create_flags)

    asyncio.run(scenario())


def test_workspace_refuses_linked_host_snapshot(tmp_path):
    async def scenario():
        workspace = Workspace(tmp_path / 'files', 'python:3.11-slim')
        workspace.root.mkdir()
        host_file = tmp_path / 'host.json'
        snapshot_data = json.dumps({'secret.txt': base64.b64encode(b'host-only').decode('ascii')})
        host_file.write_text(snapshot_data, encoding='utf-8')
        snapshot = workspace.root / f'chat-{CHAT}-topic-{TOPIC}.json'
        os.link(host_file, snapshot)
        with pytest.raises(WorkspaceError, match='workspace_unsafe_storage'):
            await workspace.read_file(CHAT, TOPIC, 'secret.txt', 100)
        assert (await workspace.put_file(CHAT, TOPIC, 'input.txt', b'x'))['error'] == 'workspace_unsafe_storage'
        assert host_file.read_text(encoding='utf-8') == snapshot_data

    asyncio.run(scenario())


def test_workspace_cancel_removes_running_container_and_keeps_files(tmp_path, monkeypatch):
    async def scenario():
        workspace = Workspace(tmp_path / 'files', 'python:3.11-slim')
        attached = asyncio.Event()
        commands = []
        monkeypatch.setattr('app.workspace.shutil.which', lambda _name: 'fake-docker')

        async def docker(_docker, config, command, *args, **_options):
            commands.append((Path(config), command, args))
            if command == 'image':
                return (IMAGE_ID + ' 0').encode()
            if command == 'start':
                attached.set()
                await asyncio.Future()
            return b'id'

        monkeypatch.setattr(workspace, '_docker', docker)
        assert (await workspace.put_file(CHAT, TOPIC, 'input.txt', b'unchanged'))['ok']
        task = asyncio.create_task(workspace.run(CHAT, TOPIC, 'change_files()'))
        await asyncio.wait_for(attached.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        config, command, args = commands[-1]
        assert [command for _, command, _ in commands] == ['image', 'create', 'start', 'rm']
        assert command == 'rm' and args == ('--force', '--volumes', commands[2][2][-1])
        assert not config.exists()
        assert await workspace.read_file(CHAT, TOPIC, 'input.txt', 20) == b'unchanged'

    asyncio.run(scenario())


def test_workspace_refuses_an_image_with_declared_volumes(tmp_path, monkeypatch):
    workspace = Workspace(tmp_path / 'files', 'python:3.11-slim')
    monkeypatch.setattr('app.workspace.shutil.which', lambda _name: 'fake-docker')
    docker = AsyncMock(return_value=(IMAGE_ID + ' 1').encode())
    monkeypatch.setattr(workspace, '_docker', docker)
    assert asyncio.run(workspace.preflight()) == {'ok': False, 'error': 'workspace_unsafe_image'}
    docker.assert_awaited_once()
    assert docker.await_args.args[2:4] == ('image', 'inspect')


def test_docker_subprocess_ignores_host_credentials_and_caps_output(tmp_path, monkeypatch):
    async def scenario():
        for key in ('DOCKER_CONTEXT', 'DOCKER_CONFIG', 'HTTPS_PROXY', 'OPENAI_API_KEY'):
            monkeypatch.setenv(key, 'untrusted-value')
        observed = []

        class Process:
            returncode = 0

            def __init__(self):
                self.stdout = asyncio.StreamReader()
                self.stdout.feed_data(b'12345')
                self.stdout.feed_eof()
                self.stderr = asyncio.StreamReader()
                self.stderr.feed_data(b'ignored provider diagnostics')
                self.stderr.feed_eof()
                self.stdin = self

            def close(self):
                pass

            async def wait(self):
                return self.returncode

        async def subprocess(*args, **kwargs):
            observed.append((args, kwargs))
            return Process()

        monkeypatch.setattr('app.workspace.asyncio.create_subprocess_exec', subprocess)
        monkeypatch.setenv('DOCKER_HOST', 'tcp://example.invalid:2375')
        with pytest.raises(WorkspaceError, match='workspace_requires_local_docker_socket'):
            await Workspace._docker('fake-docker', str(tmp_path), 'test')
        assert not observed
        monkeypatch.setenv('DOCKER_HOST', 'unix:///operator/docker.sock')
        with pytest.raises(WorkspaceError, match='workspace_output_limit'):
            await Workspace._docker('fake-docker', str(tmp_path), 'test', output_limit=4)
        args, kwargs = observed[0]
        assert args[:4] == ('fake-docker', '--config', str(tmp_path), '--host')
        assert args[4] == 'unix:///operator/docker.sock'
        assert set(key.lower() for key in kwargs['env']) <= {'path', 'pathext', 'systemroot', 'windir'}
        assert kwargs['cwd'] == str(tmp_path)

    asyncio.run(scenario())
