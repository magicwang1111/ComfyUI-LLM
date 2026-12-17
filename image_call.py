"""Job-scoped paid image calls. Never replay a POST whose outcome is unknown."""
import asyncio
import json
import re
import time
from contextvars import ContextVar
from functools import wraps
from uuid import uuid4

from .artifact_store import redact_task_credentials


current_call = ContextVar('image_call', default=None)


def clean(value, *secrets, limit=500):
    text = redact_task_credentials(str(value))
    for secret in secrets:
        if isinstance(secret, str) and secret:
            text = text.replace(secret, '<redacted>')
    text = re.sub(r'(?i)https?://\S+|data:image/\S+|\bsk-[\w.-]+|bearer\s+\S+', '<redacted>', text)
    text = re.sub(r'''(?ix)(?:api[_-]?key|authorization|password|[\w-]*token|signature|access[_-]?key\w*|secret|cookie|prompt)["']?\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^,;\n]+)''', '<redacted>', text)
    return re.sub(r'[A-Za-z0-9+/=_-]{100,}', '<redacted>', text)[:limit]


def response_id(headers, fields, message):
    error = fields.get('error')
    value = (headers.get('x-request-id') or headers.get('x-oneapi-request-id')
             or headers.get('request-id') or fields.get('request_id')
             or (error.get('request_id') if isinstance(error, dict) else ''))
    if not value:
        match = re.search(r'(?i)\brequest[ _-]?id[ :=#]+([a-z0-9_-]{8,96})', str(message))
        value = match.group(1) if match else ''
    return value if isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9_.:-]{1,96}', value) else ''


class ImageBatch:
    """Parallel calls share a directory. Unresolved calls leave it locked across worker restarts."""
    def __init__(self, runtime):
        self.runtime = runtime
        self.active = set()

    @property
    def directory(self):
        return self.runtime.artifact_store.job_dir / '.image-pending'

    def reserve(self, marker):
        # All operations before the first await run on the same event loop.
        if not self.active:
            self.directory.mkdir(mode=0o700)
        elif set(self.directory.iterdir()) != self.active:
            raise FileExistsError
        self.active.add(marker)

    def finish(self, marker):
        if marker in self.active:
            self.active.remove(marker)
            if not self.active and not any(self.directory.iterdir()):
                self.directory.rmdir()


class ImageCall:
    def __init__(self, runtime, tool, batch):
        self.runtime = runtime
        self.tool = tool
        self.stage = 'validate'
        self.meta = {'call_id': uuid4().hex}
        self.batch = batch
        self.marker = batch.directory / (self.meta['call_id'] + '.json')
        self.started = time.monotonic()
        self.submitted = False
        self.completed_requests = 0

    def event(self, name, message, **extra):
        self.runtime._record(name, message, tool=self.tool, stage=self.stage,
                             elapsed_ms=round((time.monotonic() - self.started) * 1000),
                             **self.meta, **extra)

    def begin(self):
        self.stage = 'submit'
        self.meta.pop('request_id', None)
        self.meta.pop('http_status', None)
        self.meta.pop('request_ms', None)
        if not self.submitted:
            try:
                self.batch.reserve(self.marker)
                with self.marker.open('x', encoding='utf-8') as file:
                    self.submitted = True
                    json.dump(self.meta, file)
            except FileExistsError:
                self.stage = 'blocked'
                raise ValueError('前次图片请求尚未核实，请核对上游结果与账单，已阻止重复提交。') from None
        self.event('image_request', '正在提交图片请求')

    def release(self):
        if self.submitted:
            self.marker.unlink()
            self.submitted = False

    def response(self, status, request_id, duration):
        self.meta.update(http_status=status, request_id=request_id, request_ms=duration)
        self.stage = 'response'
        self.event('image_response', f'图片接口 HTTP {status} · {duration} ms {request_id}'.rstrip())
        if status in {400, 401, 403, 404, 405, 413, 415, 422, 429} and not self.completed_requests:
            self.release()
        if 200 <= status < 300:
            self.completed_requests += 1
        if self.submitted:
            with self.marker.open('w', encoding='utf-8') as file:
                json.dump(self.meta, file)


def traced_image_tool(runtime, batch, function):
    @wraps(function)
    async def invoke(*args, **kwargs):
        call = ImageCall(runtime, function.__name__, batch)
        token = current_call.set(call)
        try:
            result = await function(*args, **kwargs)
            call.release()
            return result
        except (Exception, asyncio.CancelledError) as exc:
            prompt = kwargs.get('prompt') or (args[0] if args else '')
            detail = clean(exc, getattr(runtime.image_client, 'api_key', ''), prompt, limit=240)
            identity = call.meta.get('request_id', '')
            if identity and identity not in detail:
                identity = f'ID {identity} '
            else:
                identity = ''
            warning = '结果待核实，禁止重发。' if call.submitted else ''
            message = f'{call.tool} ({call.stage}) {identity}{warning}{type(exc).__name__} {detail}'
            call.event('tool_error', message, error_type=type(exc).__name__, pending=call.submitted)
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise ValueError(message) from None
        finally:
            current_call.reset(token)
            batch.finish(call.marker)
    return invoke
