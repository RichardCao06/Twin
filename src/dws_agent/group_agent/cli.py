"""CLI for the opt-in group agent; dwsd remains model-free."""

from __future__ import annotations

import fcntl
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from subprocess import TimeoutExpired

from dws_agent.core.crypto import get_keychain_secret
from dws_agent.core.paths import get_paths
from dws_agent.kdl.dws_read import DwsReader
from dws_agent.policy.gate import PolicyGate
from dws_agent.store.state_db import open_state_db

from .ingress import Account, IngressError, digest, identity
from .processor import ClaudeTextAgent
from .runtime import INTERRUPTED, GroupSender, Runtime
from .store import TaskStore


def _report(stage, exc) -> None:
    detail = str(exc) if isinstance(exc, IngressError) else type(exc).__name__
    print(f"group-agent {stage}: {detail}", file=sys.stderr)


def _worker(paths, scope, key, gate, agent, sender, stop):
    with closing(open_state_db(paths)) as conn:
        runtime = Runtime(TaskStore(conn, scope, key), gate)
        while not stop.is_set():
            if not runtime.step(agent, sender, _report):
                stop.wait(1)


def _watch(runtime, reader, account, group, paths, scope, key, gate, agent, sender, interval):
    stop = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(_worker, paths, scope, key, gate, agent, sender, stop)
        try:
            delay = interval
            while True:
                if worker.done():
                    worker.result()
                    raise RuntimeError("group worker stopped unexpectedly")
                try:
                    if not gate.check_kill_switch():
                        if Account.read(reader, account.user) != account:
                            raise IngressError("DWS identity changed; restart the group agent")
                        runtime.ingest(reader, account, group)
                    delay = interval
                except (RuntimeError, OSError, TimeoutExpired) as exc:
                    _report("poll", exc)
                    delay = min(delay * 2, max(60, interval))
                stop.wait(delay)
        finally:
            stop.set()


def _run(args) -> int:
    if not args.enable_group_replies or not args.share_text_with_claude:
        print("group-agent requires --enable-group-replies and --share-text-with-claude", file=sys.stderr)
        return 2
    if not all(map(identity, (args.group, args.user_id, args.robot_code))) or args.poll_seconds < 3:
        print("group-agent requires valid identifiers and a poll interval of at least 3 seconds", file=sys.stderr)
        return 2
    try:
        from anthropic import Anthropic
    except ImportError:
        print("install the group-agent extra: pip install '.[group-agent]'", file=sys.stderr)
        return 2
    paths = get_paths()
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    reader, gate = DwsReader(), PolicyGate(paths=paths)
    try:
        with (paths.state_dir / "group-agent.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("group-agent is already running in this DWS_AGENT_HOME", file=sys.stderr)
                return 2
            if gate.check_kill_switch():
                print("group-agent is paused by the kill switch", file=sys.stderr)
                return 2
            account = Account.read(reader, args.user_id)
            scope = digest(account.corp, account.user, args.group)
            key = get_keychain_secret("fileenc")
            with Anthropic(max_retries=0) as client, closing(open_state_db(paths)) as conn:
                agent = ClaudeTextAgent(client)
                sender = GroupSender(paths, gate, args.group, args.robot_code)
                store = TaskStore(conn, scope, key)
                store.recover(INTERRUPTED)
                runtime = Runtime(store, gate)
                if args.once:
                    runtime.ingest(reader, account, args.group)
                    while runtime.step(agent, sender, _report):
                        pass
                else:
                    _watch(runtime, reader, account, args.group, paths, scope, key, gate, agent, sender, args.poll_seconds)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        _report("run", exc)
        return 1
    return 0


def _status(_args) -> int:
    with closing(open_state_db(get_paths())) as conn:
        print(json.dumps(TaskStore(conn, "").status(), indent=2))
    return 0


def register_group_agent(subparsers) -> None:
    group = subparsers.add_parser("group-agent", help="opt-in DingTalk group tasks and AI feedback")
    commands = group.add_subparsers(dest="group_agent_command", required=True)
    run = commands.add_parser("run", help="poll mentions of the current account in one group")
    run.add_argument("--group", required=True, help="allowlisted openConversationId")
    run.add_argument("--user-id", required=True, help="expected DWS account userId")
    run.add_argument("--robot-code", required=True, help="code of the bot installed in this group")
    run.add_argument("--poll-seconds", type=int, default=5)
    run.add_argument("--once", action="store_true", help="poll once and drain pending tasks")
    run.add_argument("--enable-group-replies", action="store_true", help="preauthorize AI status/result posts to this group only")
    run.add_argument("--share-text-with-claude", action="store_true", help="allow screened task text from this group to be sent to Claude")
    run.set_defaults(func=_run)
    status = commands.add_parser("status", help="inspect work and delivery states without exposing task text")
    status.set_defaults(func=_status)
