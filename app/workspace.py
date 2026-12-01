"""Topic-local Python file processing through a constrained Docker container."""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import os
import re
import shutil
import stat
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar
from weakref import WeakValueDictionary

MAX_CODE_CHARS = 16_000
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 4 * 1024 * 1024
MAX_FILES = 24
MAX_OUTPUT_CHARS = 4_000
_EXECUTION_SECONDS = 10
_DOCKER_TIMEOUT = 8
_ATTACH_TIMEOUT = 22
_PROTOCOL_BYTES = 4 * (MAX_TOTAL_BYTES // 3 + MAX_FILES + 1) + 512 * 1024
_FILENAME = r'[A-Za-z0-9][A-Za-z0-9._-]{0,95}'
_WINDOWS_NAMES = frozenset({'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)),
                            *(f'LPT{i}' for i in range(1, 10))})
_IMAGE = re.compile(r'[A-Za-z0-9][A-Za-z0-9./:_@-]{0,254}')
_IMAGE_INSPECTION = re.compile(rb'(sha256:[0-9a-f]{64}) ([0-9]+)')
_DOCKER_ENVIRONMENT = frozenset({'path', 'pathext', 'systemroot', 'windir'})

# The driver is PID 1. Its own timer bounds the container's lifetime even if the
# bot or attached Docker client disappears. User code runs as a child and never
# receives the driver's input or result streams.
_DRIVER = f'''
import base64, ctypes, json, os, re, resource, signal, stat, subprocess, sys, tempfile

MAX_FILES = {MAX_FILES}
MAX_FILE_BYTES = {MAX_FILE_BYTES}
MAX_TOTAL_BYTES = {MAX_TOTAL_BYTES}
MAX_OUTPUT_CHARS = {MAX_OUTPUT_CHARS}
PROTOCOL_BYTES = {_PROTOCOL_BYTES}
EXECUTION_SECONDS = {_EXECUTION_SECONDS}
FILENAME = {_FILENAME!r}
WINDOWS_NAMES = {_WINDOWS_NAMES!r}
''' + r'''


def stop(_signum, _frame):
    os._exit(124)


def safe_name(name):
    return (re.fullmatch(FILENAME, name) and not name.endswith('.')
            and name.split('.', 1)[0].upper() not in WINDOWS_NAMES)


def export_files():
    result = {}
    names = set()
    total = 0
    directory = os.open('.', os.O_RDONLY | os.O_DIRECTORY)
    try:
        device = os.fstat(directory).st_dev
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name
                if len(result) >= MAX_FILES or not safe_name(name) or name.casefold() in names:
                    raise ValueError
                names.add(name.casefold())
                # Open without following a symlink. NONBLOCK also makes FIFOs safe
                # if the entry is replaced between stat and open.
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, 'rb') as file:
                    info = os.fstat(file.fileno())
                    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_dev != device
                            or info.st_size > MAX_FILE_BYTES):
                        raise ValueError
                    data = file.read(min(MAX_FILE_BYTES, MAX_TOTAL_BYTES - total) + 1)
                total += len(data)
                if len(data) > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
                    raise ValueError
                result[name] = base64.b64encode(data).decode('ascii')
    finally:
        os.close(directory)
    return result


def output(file):
    file.seek(0)
    return file.read(MAX_OUTPUT_CHARS * 4).decode('utf-8', 'replace')[:MAX_OUTPUT_CHARS]


def execute():
    signal.signal(signal.SIGALRM, stop)
    signal.alarm(EXECUTION_SECONDS + 5)
    # Prevent the child from reopening the driver's descriptors via /proc/1/fd.
    if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
        raise OSError
    payload = json.loads(sys.stdin.buffer.readline(PROTOCOL_BYTES + 1))
    os.chdir('/workspace')
    for name, encoded in payload['files'].items():
        if not safe_name(name):
            raise ValueError
        with open(name, 'xb') as file:
            file.write(base64.b64decode(encoded, validate=True))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_FILE_BYTES, MAX_FILE_BYTES))
    with tempfile.TemporaryFile(dir='/tmp') as stdout, tempfile.TemporaryFile(dir='/tmp') as stderr:
        try:
            completed = subprocess.run(
                [sys.executable, '-I', '-B', '-c', payload['code']],
                stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                env={'HOME': '/tmp', 'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8'},
                timeout=EXECUTION_SECONDS,
            )
        except subprocess.TimeoutExpired:
            return {'error': 'workspace_timeout'}
        result = {'exit_code': completed.returncode, 'stdout': output(stdout), 'stderr': output(stderr)}
    if completed.returncode != 0:
        return {**result, 'error': 'workspace_code_failed'}
    try:
        return {**result, 'files': export_files()}
    except (OSError, ValueError):
        return {**result, 'error': 'workspace_invalid_output_files'}


try:
    result = execute()
except (OSError, ValueError, KeyError):
    result = {'error': 'workspace_protocol_failed'}
print(json.dumps(result, ensure_ascii=True))
'''

_DRIVER_ERRORS = frozenset({
    'workspace_timeout', 'workspace_code_failed', 'workspace_invalid_output_files', 'workspace_protocol_failed',
})
_T = TypeVar('_T')


class WorkspaceError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _error(code: str) -> dict[str, Any]:
    return {'ok': False, 'error': code}


def _valid_name(name: Any) -> bool:
    return bool(
        isinstance(name, str) and re.fullmatch(_FILENAME, name) and not name.endswith('.')
        and name.split('.', 1)[0].upper() not in _WINDOWS_NAMES
    )


def _regular(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not _reparse_point(info)


def _reparse_point(info: os.stat_result) -> bool:
    return bool(getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _decode_files(raw: Any) -> dict[str, bytes]:
    if not isinstance(raw, dict) or len(raw) > MAX_FILES:
        raise WorkspaceError('workspace_invalid_output_files')
    files = {}
    names = set()
    total = 0
    for name, encoded in raw.items():
        if (not _valid_name(name) or name.casefold() in names or not isinstance(encoded, str)
                or len(encoded) > 4 * ((MAX_FILE_BYTES + 2) // 3)):
            raise WorkspaceError('workspace_invalid_output_files')
        names.add(name.casefold())
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise WorkspaceError('workspace_invalid_output_files') from None
        total += len(data)
        if len(data) > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
            raise WorkspaceError('workspace_invalid_output_files')
        files[name] = data
    return files


def _encode_files(files: dict[str, bytes]) -> dict[str, str]:
    return {name: base64.b64encode(data).decode('ascii') for name, data in files.items()}


async def _complete(task: asyncio.Task[_T]) -> _T:
    """Keep the relevant lock or container ownership until cleanup/write finishes."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
        raise


class Workspace:
    def __init__(self, root: str | Path, image: str) -> None:
        self.root = Path(root).absolute()
        self.image = image
        self._locks: WeakValueDictionary[tuple[int, int | None], asyncio.Lock] = WeakValueDictionary()

    async def preflight(self) -> dict:
        try:
            await self._io(self._ensure_root)
            result = await self._run_container('pass', {})
            if result.get('error') is not None:
                return _error('workspace_preflight_failed')
            _decode_files(result.get('files'))
        except WorkspaceError as exc:
            return _error(exc.code)
        return {'ok': True}

    async def run(self, chat_id: int, topic_id: int | None, code: str) -> dict:
        if not isinstance(code, str) or not code.strip() or len(code) > MAX_CODE_CHARS:
            return _error('invalid_workspace_code')
        try:
            code.encode('utf-8')
            path = self._scope_path(chat_id, topic_id)
            async with self._lock(chat_id, topic_id):
                files = await self._io(self._load, path)
                result = await self._run_container(code, files)
                output = {key: result[key] for key in ('stdout', 'stderr', 'exit_code') if key in result}
                if (error := result.get('error')) is not None:
                    return {**_error(error), **output}
                updated = _decode_files(result.get('files'))
                if updated != files:
                    await self._io(self._save, path, updated)
                return {'ok': True, **output, 'files': [
                    {'name': name, 'size_bytes': len(data)} for name, data in sorted(updated.items())
                ]}
        except UnicodeEncodeError:
            return _error('invalid_workspace_code')
        except WorkspaceError as exc:
            return _error(exc.code)

    async def put_file(self, chat_id: int, topic_id: int | None, name: str, data: bytes) -> dict:
        if not _valid_name(name):
            return _error('invalid_workspace_filename')
        if not isinstance(data, bytes):
            return _error('invalid_workspace_file')
        if len(data) > MAX_FILE_BYTES:
            return _error('workspace_file_too_large')
        try:
            path = self._scope_path(chat_id, topic_id)
            async with self._lock(chat_id, topic_id):
                files = await self._io(self._load, path)
                if any(other != name and other.casefold() == name.casefold() for other in files):
                    return _error('workspace_filename_conflict')
                files[name] = data
                if len(files) > MAX_FILES or sum(map(len, files.values())) > MAX_TOTAL_BYTES:
                    return _error('workspace_file_limit')
                await self._io(self._save, path, files)
        except WorkspaceError as exc:
            return _error(exc.code)
        return {'ok': True, 'name': name, 'size_bytes': len(data)}

    async def read_file(self, chat_id: int, topic_id: int | None, name: str, max_bytes: int) -> bytes:
        if not _valid_name(name):
            raise WorkspaceError('invalid_workspace_filename')
        if type(max_bytes) is not int or max_bytes <= 0:
            raise WorkspaceError('invalid_workspace_file_limit')
        path = self._scope_path(chat_id, topic_id)
        async with self._lock(chat_id, topic_id):
            files = await self._io(self._load, path)
            data = files.get(name)
        if data is None:
            raise WorkspaceError('workspace_file_not_found')
        if len(data) > max_bytes:
            raise WorkspaceError('workspace_file_too_large')
        return data

    async def reset(self, chat_id: int, topic_id: int | None) -> dict:
        try:
            path = self._scope_path(chat_id, topic_id)
            async with self._lock(chat_id, topic_id):
                await self._io(self._reset, path)
        except WorkspaceError as exc:
            return _error(exc.code)
        return {'ok': True}

    def _scope_path(self, chat_id: int, topic_id: int | None) -> Path:
        if type(chat_id) is not int or not -(2**63) <= chat_id < 2**63 or (
            topic_id is not None and (type(topic_id) is not int or not -(2**63) <= topic_id < 2**63)
        ):
            raise WorkspaceError('invalid_workspace_scope')
        topic = 'none' if topic_id is None else str(topic_id)
        return self.root / f'chat-{chat_id}-topic-{topic}.json'

    def _lock(self, chat_id: int, topic_id: int | None) -> asyncio.Lock:
        scope = (chat_id, topic_id)
        lock = self._locks.get(scope)
        if lock is None:
            lock = self._locks[scope] = asyncio.Lock()
        return lock

    @staticmethod
    async def _io(fn: Callable[..., _T], *args: Any) -> _T:
        try:
            return await _complete(asyncio.create_task(asyncio.to_thread(fn, *args)))
        except OSError:
            raise WorkspaceError('workspace_storage_failed') from None

    def _ensure_root(self) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.root.lstat()
        if not stat.S_ISDIR(info.st_mode) or _reparse_point(info):
            raise WorkspaceError('workspace_unsafe_storage')

    def _load(self, path: Path) -> dict[str, bytes]:
        self._ensure_root()
        try:
            info = path.lstat()
        except FileNotFoundError:
            return {}
        if not _regular(info):
            raise WorkspaceError('workspace_unsafe_storage')
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
        with os.fdopen(os.open(path, flags), 'rb') as file:
            opened = os.fstat(file.fileno())
            if not _regular(opened) or not os.path.samestat(info, opened):
                raise WorkspaceError('workspace_unsafe_storage')
            data = file.read(_PROTOCOL_BYTES + 1)
        try:
            if len(data) > _PROTOCOL_BYTES:
                raise ValueError
            return _decode_files(json.loads(data))
        except (ValueError, RecursionError, WorkspaceError):
            raise WorkspaceError('workspace_invalid_snapshot') from None

    def _save(self, path: Path, files: dict[str, bytes]) -> None:
        self._ensure_root()
        fd, temp_name = tempfile.mkstemp(dir=self.root, prefix='.workspace-')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as file:
                json.dump(_encode_files(files), file, separators=(',', ':'))
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_name, path)
        finally:
            Path(temp_name).unlink(missing_ok=True)

    def _reset(self, path: Path) -> None:
        self._ensure_root()
        path.unlink(missing_ok=True)

    async def _run_container(self, code: str, files: dict[str, bytes]) -> dict:
        if not isinstance(self.image, str) or not _IMAGE.fullmatch(self.image):
            raise WorkspaceError('invalid_workspace_image')
        docker = shutil.which('docker')
        if docker is None:
            raise WorkspaceError('workspace_docker_unavailable')
        payload = json.dumps({'code': code, 'files': _encode_files(files)}, ensure_ascii=True).encode('ascii') + b'\n'
        name = f'nervipulsa-workspace-{uuid.uuid4().hex}'
        with tempfile.TemporaryDirectory(prefix='nervipulsa-docker-') as config:
            image = await self._inspect_image(docker, config)
            create = asyncio.create_task(self._docker(
                docker, config, 'create', *self._container_options(name), image, '-I', '-B', '-c', _DRIVER,
            ))
            attached = False
            try:
                await _complete(create)
                raw = await self._docker(docker, config, 'start', '--attach', '--interactive', name,
                                         payload=payload, output_limit=_PROTOCOL_BYTES, timeout=_ATTACH_TIMEOUT)
                attached = True  # Docker auto-removes a container that exits.
            finally:
                if not attached:
                    await _complete(asyncio.create_task(self._remove_container(docker, config, name)))
        try:
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError
            output = {}
            for key in ('stdout', 'stderr'):
                if key in result:
                    if not isinstance(result[key], str):
                        raise ValueError
                    output[key] = result[key][:MAX_OUTPUT_CHARS].encode('utf-8', 'replace').decode('utf-8')
            if 'exit_code' in result:
                if type(result['exit_code']) is not int or not -255 <= result['exit_code'] <= 255:
                    raise ValueError
                output['exit_code'] = result['exit_code']
            if 'error' in result:
                if not isinstance(result['error'], str) or result['error'] not in _DRIVER_ERRORS:
                    raise ValueError
                return {**output, 'error': result['error']}
            if result.get('exit_code') != 0 or 'files' not in result:
                raise ValueError
            return {**output, 'files': result['files']}
        except (ValueError, RecursionError):
            raise WorkspaceError('workspace_protocol_failed') from None

    async def _inspect_image(self, docker: str, config: str) -> str:
        # A Dockerfile VOLUME would otherwise create an implicit writable host mount.
        metadata = await self._docker(
            docker, config, 'image', 'inspect', '--format', '{{.Id}} {{len .Config.Volumes}}', self.image,
        )
        inspected = _IMAGE_INSPECTION.fullmatch(metadata.strip())
        if inspected is None or inspected[2] != b'0':
            raise WorkspaceError('workspace_unsafe_image')
        return inspected[1].decode('ascii')

    @staticmethod
    def _container_options(name: str) -> tuple[str, ...]:
        return (
            '--name', name, '--rm', '--interactive', '--pull=never', '--entrypoint=python',
            '--no-healthcheck',
            '--network=none', '--ipc=none', '--read-only', '--cap-drop=ALL',
            '--security-opt=no-new-privileges', '--user=65534:65534', '--workdir=/workspace',
            '--pids-limit=64', '--memory=256m', '--memory-swap=256m', '--cpus=0.5',
            '--ulimit=core=0:0', '--ulimit=nofile=128:128', '--log-driver=none',
            '--tmpfs=/workspace:rw,nosuid,nodev,noexec,size=8m,mode=1777',
            '--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=8m,mode=1777',
        )

    async def _remove_container(self, docker: str, config: str, name: str) -> None:
        try:
            await self._docker(docker, config, 'rm', '--force', '--volumes', name)
        except WorkspaceError:
            # The daemon may already have auto-removed the stopped container.
            # The driver's own deadline still bounds a disconnected execution.
            pass

    @staticmethod
    async def _docker(
        docker: str, config: str, *args: str, payload: bytes = b'', output_limit: int = 4_096,
        timeout: int = _DOCKER_TIMEOUT,
    ) -> bytes:
        default_host = 'npipe:////./pipe/docker_engine' if os.name == 'nt' else 'unix:///var/run/docker.sock'
        host = os.environ.get('DOCKER_HOST') or default_host
        if not host.startswith(('unix:///', 'npipe:////./pipe/')):
            raise WorkspaceError('workspace_requires_local_docker_socket')
        env = {key: value for key, value in os.environ.items() if key.lower() in _DOCKER_ENVIRONMENT}
        try:
            process = await asyncio.create_subprocess_exec(
                docker, '--config', config, '--host', host, *args, cwd=config, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
        except OSError:
            raise WorkspaceError('workspace_docker_unavailable') from None

        async def feed() -> None:
            try:
                for offset in range(0, len(payload), 65_536):
                    process.stdin.write(payload[offset:offset + 65_536])
                    await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()

        async def read(stream: asyncio.StreamReader, limit: int, *, truncate: bool = False) -> bytes:
            data = bytearray()
            while chunk := await stream.read(65_536):
                if len(data) + len(chunk) > limit and not truncate:
                    raise WorkspaceError('workspace_output_limit')
                if not truncate:
                    data.extend(chunk)
            return bytes(data)

        tasks = [asyncio.create_task(coro) for coro in (
            feed(), read(process.stdout, output_limit), read(process.stderr, 0, truncate=True), process.wait(),
        )]
        try:
            async with asyncio.timeout(timeout):
                _, stdout, _, returncode = await asyncio.gather(*tasks)
            if returncode != 0:
                raise WorkspaceError('workspace_timeout' if returncode == 124 else 'workspace_docker_failed')
            return stdout
        except TimeoutError:
            raise WorkspaceError('workspace_timeout') from None
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # A cancelled or capped reader can leave a paused subprocess pipe.
            await asyncio.gather(
                read(process.stdout, 0, truncate=True), read(process.stderr, 0, truncate=True), process.wait(),
            )
