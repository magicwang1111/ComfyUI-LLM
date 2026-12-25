import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import os
import tempfile
from contextlib import suppress
import sqlite3
import time
from pathlib import Path

import httpx

from ..agent_worker_client import AgentWorkerClient
from ..artifact_store import safe_error_message
from ..llm import load_config, resolve_runtime_config
from .runner import deliver


ROOT = Path(__file__).resolve().parents[1]
INTERNAL_PATH = '/account-manager/agent-internal'
LOG = logging.getLogger('agent-service')
EVENT_KEYS = {'event', 'message', 'tool', 'count', 'input_count', 'output_count', 'size', 'skill', 'image_name', 'returncode',
              'call_id', 'stage', 'elapsed_ms', 'request_ms', 'http_status', 'download_status',
              'request_id', 'error_type', 'pending'}


class PendingDelivery(Exception):
    pass


class AgentService:
    def __init__(self, base_url, secret, client, min_available_memory_mb=0, *, local=None, gateway=None):
        self.gateway = gateway
        self.local = local
        self.base_url = base_url.rstrip('/')
        self.secret = secret
        self.client = client
        self.running = set()
        self.last_contact = 0
        self.min_available_memory_mb = min_available_memory_mb
        self.waiting_for_memory = False

    async def request(self, payload):
        body = json.dumps(payload).encode()
        stamp = str(int(time.time()))
        canonical = f'POST\n{INTERNAL_PATH}\n{stamp}\n{hashlib.sha256(body).hexdigest()}'.encode()
        signature = hmac.new(self.secret, canonical, hashlib.sha256).hexdigest()
        response = await self.client.post(self.base_url + INTERNAL_PATH, content=body, headers={
            'Content-Type': 'application/json', 'X-Account-Manager-Timestamp': stamp,
            'X-Account-Manager-Signature': signature,
        })
        response.raise_for_status()
        self.last_contact = time.time()
        return response.json()

    async def claim(self):
        if self.local is None:
            return await self.request({'action': 'claim'})
        task = await asyncio.to_thread(self.local.claim)
        self.last_contact = time.time()
        return task

    async def update(self, task, **fields):
        if self.local is not None:
            state = await asyncio.to_thread(self.local.store.update, task['id'], task['lease'], **fields)
            self.last_contact = time.time()
            return {'state': state}
        return await self.request({'action': 'update', 'id': task['id'], 'lease': task['lease'], **fields})

    async def report_result(self, task, **fields):
        # Only retry delivery acknowledgements, never a worker invocation or a claim.
        for delay in (1, 2, 4, 8, 10, 10, 10, 10, None):
            try:
                return await self.update(task, **fields)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code < 500:
                    raise
            except (httpx.TransportError, sqlite3.OperationalError):
                pass
            if delay is None:
                raise PendingDelivery('Agent result saved; awaiting lease recovery')
            await asyncio.sleep(delay)

    async def execute(self, task):
        events = []
        config = load_config()
        runtime_config = resolve_runtime_config()
        job = task['job']
        environment = {**task['environment'], 'COMFY_TASK_BASE_URL': self.base_url}
        token = environment['COMFY_TASK_TOKEN']

        def on_event(event):
            safe = {key: value for key, value in event.items() if key in EVENT_KEYS}
            events.append(json.loads(json.dumps(safe).replace(token, '<redacted>')))

        async def work():
            result = task['checkpoint']
            if result is None:
                worker = AgentWorkerClient(config, timeout=min(runtime_config['timeout'], 42000))
                if self.gateway is None:
                    result = await worker.run(job, job['job_dir'], on_event=on_event, task_environment=environment)
                else:
                    async with self.gateway.endpoint(token) as url:
                        environment['COMFY_TASK_BASE_URL'] = url
                        environment['COMFY_TASK_SHARED_INGRESS'] = '1'
                        result = await worker.run(job, job['job_dir'], on_event=on_event, task_environment=environment)
                checkpoint = Path(job['job_dir']) / 'agent-worker-result.json'
                temporary = checkpoint.with_suffix('.tmp')
                data = json.dumps(result, ensure_ascii=False).encode()
                mac = hmac.digest(task['lease'].encode(), task['id'].encode() + b'\0' + data, 'sha256')
                temporary.write_bytes(mac)
                temporary.replace(checkpoint.with_suffix('.mac'))
                temporary.write_bytes(data)
                temporary.replace(checkpoint)
                ack = await self.report_result(task, checkpoint=result, state='delivering')
                if ack['state'] == 'cancelled':
                    return
            final = await deliver(job, result, config)
            await self.report_result(task, state='completed', result=final, events=events[:])
            events.clear()

        work_task = asyncio.create_task(work())
        last_heartbeat = time.monotonic()
        try:
            while not work_task.done():
                done, _ = await asyncio.wait({work_task}, timeout=5)
                if done:
                    break
                pending = events[:]
                try:
                    response = await self.update(task, events=pending)
                    del events[:len(pending)]
                    last_heartbeat = time.monotonic()
                except (httpx.HTTPError, sqlite3.OperationalError):
                    if time.monotonic() - last_heartbeat > 60:
                        raise PendingDelivery('Task store unavailable; stopping Agent before lease expiry')
                    continue
                if response['state'] == 'cancel_requested':
                    work_task.cancel()
                    await asyncio.gather(work_task, return_exceptions=True)
                    await self.update(task, state='cancelled', events=events[:])
                    return
            await work_task
        except PendingDelivery as exc:
            work_task.cancel()
            await asyncio.gather(work_task, return_exceptions=True)
            LOG.warning('Task %s: %s', task['id'], exc)
        except asyncio.CancelledError:
            work_task.cancel()
            await asyncio.gather(work_task, return_exceptions=True)
            raise
        except Exception as exc:
            work_task.cancel()
            await asyncio.gather(work_task, return_exceptions=True)
            message = safe_error_message(exc).replace(token, '<redacted>')
            LOG.error('Task %s: %s', task['id'], message)
            try:
                await self.update(task, state='recovery_required', error=message, events=events[:])
            except (httpx.HTTPError, sqlite3.Error, ValueError):
                LOG.error('Task %s: cannot record failure; lease expiry will flag recovery', task['id'])

    async def poll(self):
        try:
            while True:
                try:
                    self.waiting_for_memory = bool(
                        self.min_available_memory_mb
                        and available_memory_mb() < self.min_available_memory_mb
                    )
                    if self.waiting_for_memory:
                        await asyncio.sleep(5)
                        continue
                    task = await self.claim()
                    if task:
                        pending = asyncio.create_task(self.execute(task))
                        self.running.add(pending)
                        pending.add_done_callback(self.running.discard)
                        continue
                except (httpx.HTTPError, sqlite3.Error, ValueError, OSError, KeyError) as exc:
                    LOG.warning('Agent task claim: %s', type(exc).__name__)
                await asyncio.sleep(2)
        finally:
            pending = list(self.running)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def health(self, reader, writer):
        try:
            await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), timeout=5)
            healthy = time.time() - self.last_contact < 30
            state = 'waiting_for_memory' if self.waiting_for_memory else ('ok' if healthy else 'disconnected')
            body = json.dumps({'status': state, 'running': len(self.running),
                               'task_backend': 'local' if self.local is not None else 'http',
                               'child_ingress': 'shared' if self.gateway else 'fixed',
                               'min_available_memory_mb': self.min_available_memory_mb}).encode()
            status = b'200 OK' if healthy or self.waiting_for_memory else b'503 Service Unavailable'
            writer.write(b'HTTP/1.1 ' + status + b'\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: '
                         + str(len(body)).encode() + b'\r\n\r\n' + body)
            await writer.drain()
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()


def available_memory_mb():
    path = Path('/proc/meminfo')
    if not path.is_file():
        raise ValueError('--min-available-memory-mb requires Linux /proc/meminfo')
    for line in path.read_text().splitlines():
        if line.startswith('MemAvailable:'):
            return int(line.split()[1]) / 1024
    raise ValueError('MemAvailable is missing from /proc/meminfo')


def parser():
    result = argparse.ArgumentParser(description='Run Agent orchestration outside ComfyUI workers')
    result.add_argument('--base-url', default='http://127.0.0.1:8180', help='Existing Account Manager ingress')
    result.add_argument('--port', type=int, default=8195, help='Local health endpoint (8180–8190 reserved)')
    result.add_argument('--task-backend', choices=('local', 'http'),
                        help='Use the shared AgentTaskStore (default) or signed HTTP for legacy deployments')
    result.add_argument('--secret-file', type=Path, default=None)
    result.add_argument('--min-available-memory-mb', type=int, default=0,
                        help='Linux: pause new Agent claims below this available-memory threshold')
    return result


def write_metrics(root, port, metrics):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = dict(at=time.time(), port=port, pid=os.getpid(), sqlite=metrics.snapshot(),
                sqlite_active=metrics.active_writers())
    with tempfile.NamedTemporaryFile(dir=root, delete=False, mode='w') as handle:
        temp = Path(handle.name)
    try:
        temp.write_text(json.dumps(data), encoding='utf8')
        temp.replace(root/'agent-sqlite.json')
    finally:
        temp.unlink(missing_ok=True)


async def report_metrics(manager, port):
    try:
        from _agent_account_manager_utils import sqlite_metrics as metrics
    except ImportError:
        return
    root = Path(os.getenv('AM_MONITOR_DIR', manager/'resource-monitor'))
    failed = False
    while True:
        try:
            await asyncio.to_thread(write_metrics, root, port, metrics)
            failed = False
        except Exception:
            if not failed:
                LOG.warning('Unable to publish Agent SQLite metrics', exc_info=True)
            failed = True
        await asyncio.sleep(5)


async def serve(args):
    if not 1 <= args.port <= 65535 or 8180 <= args.port <= 8190:
        raise ValueError('Agent service port must be outside 8180–8190 (default: 8195).')
    if not args.base_url.startswith(('http://127.0.0.1:', 'http://localhost:')):
        raise ValueError('This single-machine service requires a loopback Account Manager URL.')
    if args.min_available_memory_mb < 0:
        raise ValueError('Available-memory threshold must not be negative')
    if args.min_available_memory_mb:
        available_memory_mb()
    manager = ROOT.parent / 'ComfyUI-Account-Manager'
    config_path = manager / 'config.json'
    manager_config = json.loads(config_path.read_text(encoding='utf-8')) if config_path.exists() else {}
    backend = args.task_backend or ('http' if args.secret_file else 'local')
    local = secret = gateway = None
    if backend == 'local':
        from .local_tasks import open_gateway, open_tasks
        local = open_tasks(manager, manager_config, args.base_url)
        gateway = open_gateway(manager, manager_config, local, args.base_url)
    else:
        secret_file = args.secret_file or manager / manager_config.get('scheduler_secret_file', 'scheduler_secret.txt')
        secret = secret_file.read_text(encoding='utf-8').strip().encode()
        if not secret:
            raise ValueError('Empty Account Manager scheduler secret')
    async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
        service = AgentService(args.base_url, secret, client, args.min_available_memory_mb, local=local, gateway=gateway)
        # Bind before claiming any task, so an occupied health port fails without starting work.
        server = await asyncio.start_server(service.health, '127.0.0.1', args.port)
        LOG.info('Agent service health: http://127.0.0.1:%s; tasks: %s; child ingress: %s', args.port, backend,
                 sorted(gateway.ports) if gateway else args.base_url)
        async with server:
            reporter = asyncio.create_task(report_metrics(manager, args.port)) if local else None
            try:
                await service.poll()
            finally:
                if reporter:
                    reporter.cancel()
                    with suppress(asyncio.CancelledError):
                        await reporter


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    logging.getLogger('httpx').setLevel(logging.WARNING)
    try:
        asyncio.run(serve(parser().parse_args()))
    except KeyboardInterrupt:
        pass
