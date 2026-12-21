"""Local Codex App Server client using the existing ChatGPT login."""

import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import ExitStack
from pathlib import Path


class CodexError(RuntimeError):
    pass


class UsageLimitExceeded(CodexError):
    pass


class CodexTimeout(CodexError):
    pass


def cli_command():
    if os.name == 'nt':
        npm_shim = shutil.which('codex.cmd')
        node = shutil.which('node')
        if npm_shim and node:
            entry = Path(npm_shim).parent / 'node_modules/@openai/codex/bin/codex.js'
            if entry.is_file():
                return [node, str(entry)]
        executable = shutil.which('codex.exe') or os.environ.get('CODEX_APP_RUNTIME_CLI_PATH')
    else:
        executable = shutil.which('codex')
    if not executable:
        raise CodexError('Codex CLI not found on PATH.')
    return [executable]


class CodexClient:
    def __init__(self, timeout):
        self.timeout = timeout
        self.messages = queue.Queue()
        self.request_id = 0
        self.resources = ExitStack()

    def __enter__(self):
        try:
            return self.start()
        except BaseException:
            self.resources.close()
            raise

    def __exit__(self, *_):
        self.resources.close()

    def start(self):
        self.cwd = self.resources.enter_context(tempfile.TemporaryDirectory(prefix='map-eval-'))
        env = os.environ.copy()
        for key in ('OPENAI_API_KEY', 'CODEX_API_KEY', 'OPENAI_BASE_URL', 'CODEX_THREAD_ID'):
            env.pop(key, None)
        self.version = subprocess.check_output([*cli_command(), '--version'], env=env, text=True).strip()
        self.process = subprocess.Popen(
            [*cli_command(), 'app-server', '--listen', 'stdio://',
             '-c', 'model_provider="openai"', '-c', 'web_search="disabled"',
             '-c', 'project_doc_max_bytes=0', '-c', 'memories.use_memories=false',
             '-c', 'memories.generate_memories=false', '--disable', 'memories',
             '--disable', 'skill_search', '--enable', 'omit_skill_descriptions', '--disable', 'shell_tool',
             '--disable', 'plugins', '--disable', 'apps', '--disable', 'hooks',
             '--enable', 'skip_host_skill_discovery'],
            cwd=self.cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding='utf-8', bufsize=1,
        )
        self.resources.callback(self.stop)
        threading.Thread(target=self.read_messages, daemon=True).start()
        self.request('initialize', {
            'clientInfo': {'name': 'land-water-eval', 'version': '0.1.0'},
            'capabilities': {'experimentalApi': True},
        })
        self.send({'method': 'initialized'})
        account = self.request('account/read', {'refreshToken': False}).get('account') or {}
        if account.get('type') != 'chatgpt':
            raise CodexError('ChatGPT sign-in is required. Run codex login, then check codex login status.')
        config = self.request('config/read', {'includeLayers': False})['config']
        if config.get('web_search') != 'disabled':
            raise CodexError('The effective Codex configuration must disable web search.')
        features = config.get('features', {})
        for name in ('shell_tool', 'plugins', 'apps', 'hooks', 'memories', 'skill_search'):
            if features.get(name) is not False:
                raise CodexError(f'The effective Codex configuration must disable {name}.')
        for name in ('skip_host_skill_discovery', 'omit_skill_descriptions'):
            if features.get(name) is not True:
                raise CodexError(f'The effective Codex configuration must enable {name}.')
        self.mcp_servers = {name: {'enabled': False} for name in config.get('mcp_servers', {})}
        return self

    def stop(self):
        try:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
        finally:
            if self.process.stdin and not self.process.stdin.closed:
                self.process.stdin.close()
            if self.process.stdout and not self.process.stdout.closed:
                self.process.stdout.close()

    def read_messages(self):
        try:
            for line in self.process.stdout:
                self.messages.put(json.loads(line))
        finally:
            self.messages.put(None)

    def send(self, message):
        self.process.stdin.write(json.dumps(message) + '\n')
        self.process.stdin.flush()

    def receive(self, deadline, stage):
        try:
            message = self.messages.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            raise CodexTimeout(f'{stage}: timed out waiting for Codex.') from None
        if message is None:
            raise CodexError('Codex App Server closed the connection. Check your CLI version and run codex app-server.')
        if 'method' in message and 'id' in message:
            raise CodexError(f"Unexpected Codex request: {message['method']}")
        return message

    def request(self, method, params, handle=lambda _: None):
        self.request_id += 1
        self.send({'id': self.request_id, 'method': method, 'params': params})
        deadline = time.monotonic() + self.timeout
        while True:
            message = self.receive(deadline, method)
            if message.get('id') == self.request_id:
                if 'error' in message:
                    raise CodexError(f"{method}: {message['error']['message']}")
                return message['result']
            handle(message)

    def models(self):
        models = {}
        cursor = None
        while True:
            page = self.request('model/list', {'cursor': cursor, 'includeHidden': False})
            models.update((entry['model'], entry) for entry in page['data'])
            cursor = page.get('nextCursor')
            if not cursor:
                return models

    def classify(self, model, effort, prompt):
        started = time.monotonic()
        thread = self.request('thread/start', {
            'model': model, 'modelProvider': 'openai', 'cwd': self.cwd,
            'approvalPolicy': 'never', 'sandbox': 'read-only', 'ephemeral': True,
            'environments': [], 'dynamicTools': [],
            'baseInstructions': 'Answer the user directly using your own knowledge.',
            'developerInstructions': '',
            'config': {'web_search': 'disabled', 'mcp_servers': self.mcp_servers},
        })
        if thread['model'] != model:
            raise CodexError(f"Requested {model}, but Codex selected {thread['model']}.")
        if thread.get('instructionSources'):
            raise CodexError('Codex loaded instruction files. The run has stopped.')
        thread_id = thread['thread']['id']
        answers = []
        completed = None

        def handle(message):
            nonlocal completed
            params = message.get('params', {})
            if params.get('threadId') != thread_id:
                return
            method = message['method']
            if method == 'model/rerouted':
                raise CodexError(f"Codex switched models: {params.get('toModel', params)}")
            if method in ('item/started', 'item/completed'):
                item = params['item']
                if item['type'] not in {'userMessage', 'agentMessage', 'reasoning'}:
                    raise CodexError(f"Unexpected Codex action during the response: {item['type']}")
                if method == 'item/completed' and item['type'] == 'agentMessage':
                    if item.get('phase') != 'commentary':
                        answers.append(item['text'])
            if method == 'turn/completed':
                completed = params['turn']

        self.request('turn/start', {
            'threadId': thread_id, 'effort': effort,
            'input': [{'type': 'text', 'text': prompt}],
        }, handle)
        deadline = started + self.timeout
        while completed is None:
            handle(self.receive(deadline, 'turn/completed'))
        if completed['status'] != 'completed':
            error = completed.get('error') or {}
            kind = error.get('codexErrorInfo')
            exception = UsageLimitExceeded if kind == 'usageLimitExceeded' else CodexError
            raise exception(error.get('message', completed['status']))
        latency_ms = round((time.monotonic() - started) * 1000)
        self.request('thread/unsubscribe', {'threadId': thread_id})
        return '\n'.join(answers), latency_ms
