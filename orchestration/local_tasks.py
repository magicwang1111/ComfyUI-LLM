"""Open the sibling Account Manager stores without importing the ComfyUI server."""
import importlib
import os
import sys
from types import ModuleType, SimpleNamespace
from urllib.parse import urlsplit


def open_tasks(manager, config, base_url):
    name = '_agent_account_manager_utils'
    if name not in sys.modules:
        package = ModuleType(name)
        package.__path__ = [str(manager / 'utils')]
        sys.modules[name] = package
    store_type = importlib.import_module(f'{name}.agent_tasks').AgentTaskStore
    routes_type = importlib.import_module(f'{name}.agent_task_routes').AgentTaskRoutes
    auth = importlib.import_module(f'{name}.jwt_auth')

    database = manager / config.get('agent_tasks_db', 'agent_tasks.sqlite3')
    accounts = manager / config.get('users_db', 'users_db.json')
    # A wrong path must not silently create an empty second queue.
    for path in (database, accounts):
        if not path.is_file():
            raise FileNotFoundError(path)
    key = os.getenv(config.get('secret_key_env', 'SECRET_KEY'))
    if not key:
        key = (manager / config.get('secret_key_file', 'secret_key.txt')).read_text(encoding='utf-8').strip()
    if not key:
        raise ValueError('Empty Account Manager signing key')
    users = auth.UsersDB(accounts)
    sessions = SimpleNamespace(users_db=users, jwt_auth=auth.JWTAuth(users, None, None, key))
    store = store_type(database, concurrency=config.get('agent_concurrency', 4),
                       per_user=config.get('agent_concurrency_per_user', 2),
                       pending_per_user=config.get('agent_pending_per_user', 20))
    return routes_type(store, sessions, None, None, SimpleNamespace(port=urlsplit(base_url).port))


def open_gateway(manager, config, routes, base_url):
    from .child_gateway import ChildGateway
    children = importlib.import_module('_agent_account_manager_utils.agent_children').AgentChildren(
        routes, manager / config.get('scheduler_db', 'scheduler.sqlite3'),
        manager / config.get('history_db', 'history.sqlite3'),
        manager.parent.parent / config.get('agent_output_directory', 'output'),
    )
    port = urlsplit(base_url).port
    defaults = range(8180, 8188) if port in range(8180, 8188) else [port]
    return ChildGateway(children, config.get('agent_ingress_ports', defaults),
                        config.get('worker_stale_seconds', 60))
