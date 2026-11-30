"""HomeScout local web application, HTTP API and run lifecycle."""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager, closing, suppress
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from rent_agent.agent import answer
from rent_agent.assistant.config import RentalPluginConfig
from rent_agent.assistant.import_adapter import MAX_IMAGE_BYTES, verify_image
from rent_agent.assistant.run_context import RunBinding
from rent_agent.assistant.service import RentalService
from rent_agent.assistant.state import RentalScope, RentalStore
from rent_agent.assistant.tools import build_tools
from rent_agent.chat_store import ChatStore
from rent_agent.config import Settings
from rent_agent.provider import ModelUnavailable, configured_providers
from rent_agent.scraper.scheduling import SchedulingPolicy


COOKIE = 'homescout_owner'
OWNER_TOKEN = re.compile(r'[A-Za-z0-9_-]{43}\Z')
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_REQUEST_BYTES = 28 * 1024 * 1024
STATIC = Path(__file__).with_name('static')
LOG = logging.getLogger(__name__)
STOPPED = '本轮已停止。已完成的核验仍会显示在结果区。'


@dataclass
class ActiveRun:
    binding: RunBinding
    message_id: str
    task: asyncio.Task


async def read_turn(request):
    if request.headers.get('content-type', '').split(';', 1)[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 发送消息。')
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_REQUEST_BYTES:
            raise HTTPException(413, '上传内容过大。')
        raw.extend(chunk)
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise HTTPException(400, '消息格式无效。') from None
    if not isinstance(body, dict):
        raise HTTPException(400, '消息格式无效。')
    text = body.get('text', '')
    files = body.get('files', [])
    if not isinstance(text, str) or len(text) > 20000:
        raise HTTPException(422, '一条消息最多 20,000 个字符。')
    if not isinstance(files, list) or len(files) > 10:
        raise HTTPException(422, '一轮最多上传 10 张截图。')
    images = {}
    total = 0
    for file in files:
        if not isinstance(file, dict):
            raise HTTPException(422, '截图格式无效。')
        name, data = file.get('name'), file.get('data')
        if (not isinstance(name, str) or not name.strip() or len(name) > 140
                or re.search(r'[\x00-\x1f/\\:*?"<>|]', name) or name.endswith((' ', '.'))
                or PureWindowsPath(name).is_reserved()
                or name.casefold() in {seen.casefold() for seen in images}):
            raise HTTPException(422, '截图文件名无效或有重复。')
        if not isinstance(data, str) or len(data) > 4 * ((MAX_IMAGE_BYTES + 2) // 3):
            raise HTTPException(413, '单张截图最多 8 MB。')
        try:
            content = base64.b64decode(data, validate=True)
            await asyncio.to_thread(verify_image, content)
        except (ValueError, binascii.Error, OSError):
            raise HTTPException(422, '请上传有效的 PNG、JPEG 或 WebP 截图，单张最多 8 MB。') from None
        total += len(content)
        if total > MAX_UPLOAD_BYTES:
            raise HTTPException(413, '一轮截图合计最多 20 MB。')
        images[name] = content
    if not text.strip() and not images:
        raise HTTPException(422, '请输入租房需求或上传截图。')
    return text.strip(), images


def create_app(data_dir=None, *, model=None, extraction_factory=None,
               task_service_factory=None, rental_service_factory=None):
    directory = Path(data_dir or os.getenv('HOMESCOUT_DATA_DIR') or (Path.home() / '.homescout')).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    storage = RentalStore(directory / 'rental.sqlite3')
    chat = ChatStore(directory / 'messages.sqlite3')
    settings = Settings(sources=os.getenv('HOMESCOUT_SOURCES') or 'lianjia,58,5i5j')
    raw_timeout = os.getenv('HOMESCOUT_TURN_TIMEOUT') or '360'
    try:
        run_timeout = int(raw_timeout)
    except ValueError:
        raise ValueError('HOMESCOUT_TURN_TIMEOUT 必须是 60 至 1200 秒的整数。') from None
    if not 60 <= run_timeout <= 1200:
        raise ValueError('HOMESCOUT_TURN_TIMEOUT 必须是 60 至 1200 秒的整数。')
    config = RentalPluginConfig(enabled=True, storage_path=storage.path, sources=settings.sources)
    service = (rental_service_factory(storage, settings) if rental_service_factory
               else RentalService(storage, settings, scheduling_policy=SchedulingPolicy(config.source_scheduling)))
    task_service = task_service_factory(storage, settings) if task_service_factory else None
    provider, extractor = configured_providers()
    complete = model or provider.complete
    tools = {tool.name: tool for tool in build_tools(
        service, config, task_service=task_service, extraction_factory=extraction_factory or extractor
    )}
    active: dict[str, ActiveRun] = {}

    def uploads(thread_id):
        return directory / 'uploads' / thread_id

    def retryable(messages):
        turn = next((m for m in reversed(messages) if m['role'] == 'user'), None)
        return turn if turn and turn['status'] in ('failed', 'cancelled') else None

    def get_thread(request, thread_id):
        thread = chat.get(request.state.owner, thread_id)
        if thread is None:
            raise HTTPException(404, '这个会话不存在。')
        return thread

    def view(owner, thread):
        thread_id = thread['id']
        messages = chat.messages(thread_id)
        snapshot = storage.load(RentalScope(owner, thread_id))
        results = service._result(snapshot)
        compared = chat.comparison(thread_id, snapshot.revision)
        if compared and not results.get('items'):
            results['comparison'] = compared
        return {**thread, 'messages': messages, 'results': results,
                'running': thread_id in active, 'can_retry': bool(retryable(messages) and thread_id not in active)}

    async def run(binding, message_id, messages):
        thread_id = binding.scope.thread_id
        try:
            async with asyncio.timeout(run_timeout):
                result = await answer(service, complete, tools, config, binding, messages, uploads(thread_id),
                                      lambda comparison: chat.save_comparison(thread_id, comparison))
            chat.finish(thread_id, message_id, 'completed', result)
        except asyncio.CancelledError:
            binding.cancel()
            chat.finish(thread_id, message_id, 'cancelled', STOPPED)
        except TimeoutError:
            binding.cancel()
            chat.finish(thread_id, message_id, 'failed', '本轮处理超时。已完成的结果已保留，可重试。')
        except ModelUnavailable as exc:
            chat.finish(thread_id, message_id, 'failed', str(exc))
        except Exception as exc:
            LOG.error('HomeScout turn failed (%s)', type(exc).__name__)
            chat.finish(thread_id, message_id, 'failed', '本轮处理失败。已保存的结果可在右侧查看，请重试。')
        finally:
            active.pop(thread_id, None)

    async def start(owner, thread, message_id):
        thread_id = thread['id']
        messages = chat.messages(thread_id, limit=30)
        # Retry may follow a persisted error reply; the retried user message is the active input.
        if messages[-1]['id'] != message_id:
            messages = [message for message in messages
                        if message['role'] == 'user' or message['status'] == 'completed']
        binding = RunBinding(
            uuid4().hex, RentalScope(owner, thread_id), max_tool_calls=config.max_tool_calls,
            max_searches=config.max_searches, max_map_requests=config.max_map_requests,
            max_detail_requests=config.max_detail_requests, max_source_queries=config.max_source_queries,
            max_extraction_requests=config.max_extraction_requests,
            deadline=time.monotonic() + run_timeout,
        )
        task = asyncio.create_task(run(binding, message_id, messages))
        active[thread_id] = ActiveRun(binding, message_id, task)
        await asyncio.shield(task)
        return view(owner, chat.get(owner, thread_id))

    @asynccontextmanager
    async def lifespan(_app):
        with closing(sqlite3.connect(directory / 'server-lock.sqlite3', timeout=0)) as lease:
            try:
                lease.execute('BEGIN IMMEDIATE')
            except sqlite3.OperationalError as exc:
                raise RuntimeError('HomeScout 数据目录正在使用或不可写。请关闭已有服务或配置另一个目录。') from exc
            chat.recover()
            try:
                yield
            finally:
                pending = tuple(active.values())
                for item in pending:
                    item.binding.cancel()
                    item.task.cancel()
                await asyncio.gather(*(item.task for item in pending), return_exceptions=True)

    app = FastAPI(title='HomeScout', lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1', 'localhost'], www_redirect=False)
    app.mount('/static', StaticFiles(directory=STATIC), name='static')

    @app.middleware('http')
    async def local_session(request: Request, call_next):
        origin = request.headers.get('origin')
        if (request.method == 'POST' and (request.headers.get('sec-fetch-site') == 'cross-site'
                or (origin and origin != f'{request.url.scheme}://{request.url.netloc}'))):
            return Response(status_code=403)
        current = request.cookies.get(COOKIE, '')
        valid = OWNER_TOKEN.fullmatch(current)
        request.state.owner = current if valid else secrets.token_urlsafe(32)
        response = await call_next(request)
        if not valid and not request.url.path.startswith('/static/'):
            response.set_cookie(COOKIE, request.state.owner, httponly=True, samesite='strict', max_age=31536000)
        if request.url.path.startswith('/api/') or request.url.path == '/':
            response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        return response

    @app.get('/')
    async def index():
        return FileResponse(STATIC / 'index.html', headers={'Content-Security-Policy':
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; frame-ancestors 'none'"})

    @app.get('/api/health')
    async def health():
        return {'status': 'ok', 'model_configured': bool(model or provider.key)}

    @app.get('/api/threads')
    async def list_threads(request: Request):
        return {'threads': chat.threads(request.state.owner)}

    @app.post('/api/threads', status_code=201)
    async def new_thread(request: Request):
        return chat.create(request.state.owner)

    @app.get('/api/threads/{thread_id}')
    async def thread_detail(request: Request, thread_id: UUID):
        return view(request.state.owner, get_thread(request, thread_id.hex))

    @app.post('/api/threads/{thread_id}/messages')
    async def send_message(request: Request, thread_id: UUID):
        thread = get_thread(request, thread_id.hex)
        text, images = await read_turn(request)
        if thread['id'] in active:
            raise HTTPException(409, '这个会话正在处理上一条消息。')
        message = {'id': uuid4().hex, 'text': text, 'files': list(images)}
        root = uploads(thread['id']) / message['id']
        created = False
        try:
            if images:
                root.mkdir(parents=True)
                created = True
                for name, image in images.items():
                    with (root / name).open('xb') as stream:
                        stream.write(image)
            chat.begin(thread['id'], message)
        except (OSError, sqlite3.Error):
            if created:
                for name in images:
                    with suppress(OSError):
                        (root / name).unlink(missing_ok=True)
                with suppress(OSError):
                    root.rmdir()
            raise HTTPException(503, '无法保存本轮消息，请检查 HomeScout 数据目录后重试。') from None
        return await start(request.state.owner, thread, message['id'])

    @app.post('/api/threads/{thread_id}/stop')
    async def stop(request: Request, thread_id: UUID):
        thread = get_thread(request, thread_id.hex)
        item = active.get(thread['id'])
        if item:
            item.binding.cancel()
            item.task.cancel()
            with suppress(asyncio.CancelledError):
                await asyncio.shield(item.task)
            # A task cancelled before its first instruction has no finally block.
            if active.get(thread['id']) is item:
                active.pop(thread['id'])
                chat.finish(thread['id'], item.message_id, 'cancelled', STOPPED)
        return view(request.state.owner, chat.get(request.state.owner, thread['id']))

    @app.post('/api/threads/{thread_id}/retry')
    async def retry(request: Request, thread_id: UUID):
        thread = get_thread(request, thread_id.hex)
        if thread['id'] in active:
            raise HTTPException(409, '这个会话正在处理消息。')
        message = retryable(chat.messages(thread['id']))
        if not message:
            raise HTTPException(409, '当前没有可重试的消息。')
        chat.retry(thread['id'], message['id'])
        return await start(request.state.owner, thread, message['id'])

    return app
