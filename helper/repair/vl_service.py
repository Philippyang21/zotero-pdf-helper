"""Manage lifecycle of a local external VLM acceleration service (e.g. Docker vLLM)."""
import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SCRIPT_EXTS = {'.cmd', '.bat', '.ps1', '.sh'}


def detect_scripts(python_path, start_script='', stop_script=''):
    """Resolve explicit or deployment-directory start/stop scripts."""
    def _validate(raw, label):
        text = str(raw or '').strip().strip('"')
        if not text:
            return ''
        p = Path(text).expanduser()
        if not p.is_absolute():
            raise ValueError(f'{label}需要完整绝对路径')
        if not p.is_file() or p.suffix.lower() not in SCRIPT_EXTS:
            raise ValueError(f'{label}不存在或扩展名不受支持（支持 .cmd/.bat/.ps1/.sh）')
        return str(p)

    start = _validate(start_script, '启动脚本')
    stop = _validate(stop_script, '停止脚本')

    roots = []
    if python_path:
        p = Path(str(python_path).strip().strip('"')).expanduser()
        envroot = p if p.is_dir() else p.parent
        if envroot.name.lower() in ('scripts', 'bin'):
            envroot = envroot.parent
        roots.append(envroot)
        if envroot.name.lower() in ('.venv', 'venv'):
            roots.append(envroot.parent)

    start_names = ('start_vllm_server.cmd', 'start_vllm_server.bat', 'start_vllm_server.ps1', 'start_vllm_server.sh') if os.name == 'nt' else (
        'start_vllm_server.sh', 'start_vllm_server.cmd')
    stop_names = ('stop_vllm_server.cmd', 'stop_vllm_server.bat', 'stop_vllm_server.ps1', 'stop_vllm_server.sh') if os.name == 'nt' else (
        'stop_vllm_server.sh', 'stop_vllm_server.cmd')

    if not start:
        for root in roots:
            found = next((root / name for name in start_names if (root / name).is_file()), None)
            if found:
                start = str(found)
                break
    if not stop:
        for root in roots:
            found = next((root / name for name in stop_names if (root / name).is_file()), None)
            if found:
                stop = str(found)
                break
    return start, stop


def probe_server(server_url, api_model_name='', api_key='', timeout=3):
    if not server_url:
        return dict(running=False, models=[], error='未配置加速服务地址')
    base = server_url.rstrip('/')
    endpoint = base if base.endswith('/models') else base + '/models'
    headers = {'Accept': 'application/json'}
    if api_key:
        headers['Authorization'] = 'Bearer ' + api_key
    req = urllib.request.Request(endpoint, headers=headers, method='GET')
    host = (urllib.parse.urlparse(endpoint).hostname or '').lower()
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if host in ('127.0.0.1', 'localhost', '::1')
        else urllib.request.build_opener()
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, 'status', 200)
            if status >= 300:
                return dict(running=False, models=[], error=f'HTTP {status}')
            raw = resp.read().decode('utf8', 'replace')
    except urllib.error.HTTPError as exc:
        return dict(running=False, models=[], error=f'HTTP {exc.code}')
    except Exception as exc:
        return dict(running=False, models=[], error=str(exc))

    models = []
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get('data'), list):
            models = [item.get('id') for item in data['data'] if isinstance(item, dict) and item.get('id')]
    except json.JSONDecodeError:
        pass
    if api_model_name and models and api_model_name not in models:
        return dict(
            running=False,
            models=models,
            error=f'服务在线，但可用模型为 {", ".join(models)}，未匹配 {api_model_name}',
        )
    return dict(running=True, models=models, error='')


def _script_command(script_path):
    p = Path(script_path)
    ext = p.suffix.lower()
    if os.name == 'nt':
        if ext in ('.cmd', '.bat'):
            comspec = os.environ.get('COMSPEC', 'cmd.exe')
            return [comspec, '/d', '/c', str(p)]
        if ext == '.ps1':
            return ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(p)]
        return [str(p)]
    if ext == '.sh':
        return ['/bin/sh', str(p)]
    return [str(p)]


def _tail_log(path, max_bytes=8192):
    if not path.is_file():
        return ''
    try:
        with path.open('rb') as f:
            size = f.seek(0, 2)
            f.seek(max(0, size - max_bytes))
            return f.read().decode('utf8', 'replace')
    except OSError:
        return ''


def _diagnose_failure(log_text, returncode):
    lower = log_text.lower()
    if any(k in lower for k in (
        'dockerdesktoplinuxengine', 'cannot connect to the docker daemon',
        'error during connect', 'is the docker daemon running', 'pipe/docker_engine',
    )):
        return 'Docker 未运行或未就绪。请先打开 Docker Desktop，待右下角图标就绪后再点启动。'
    if 'is already in use by container' in lower or 'conflict.' in lower:
        return '检测到同名残留容器，请先点击“停止加速服务”清理后再启动。'
    if 'out of memory' in lower or 'cuda' in lower and 'error' in lower:
        return '显卡显存不足或 CUDA 初始化失败，请关闭其他占用显存的程序后重试。'
    lines = [line.strip() for line in log_text.splitlines() if line.strip()]
    tail = lines[-1][:220] if lines else f'脚本退出码 {returncode}'
    return f'加速服务启动失败：{tail}'


class VLServiceManager:
    """Start, monitor, and stop the local external VLM backend script."""

    def __init__(self, root):
        self.root = Path(root)
        self.lock = threading.RLock()
        self.process = None
        self.log_file = None
        self.log_path = self.root / 'vl-backend.log'
        self.state = 'stopped'  # stopped | starting | running | error
        self.started_at = 0.0
        self.last_error = ''
        self.managed = False
        self.active_start_script = ''
        self.active_stop_script = ''
        self.active_server_url = ''
        self.active_model_name = ''
        self.stop_event = threading.Event()
        self.watch_thread = None

    def _spawn(self, script_path, log_handle):
        cmd = _script_command(script_path)
        env = os.environ.copy()
        env['PYTHONUTF8'] = '1'
        env['PYTHONIOENCODING'] = 'utf-8'
        return subprocess.Popen(
            cmd,
            cwd=str(Path(script_path).parent),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )

    def _run_stop_script(self, stop_script):
        if not stop_script or not Path(stop_script).is_file():
            return
        try:
            subprocess.run(
                _script_command(stop_script),
                cwd=str(Path(stop_script).parent),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
        except Exception:
            pass

    def _terminate_process(self):
        proc = self.process
        self.process = None
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=3)
                except Exception:
                    pass
        if self.log_file:
            try:
                self.log_file.close()
            except OSError:
                pass
            self.log_file = None

    def status(self, config, api_key=''):
        backend = config.get('backend', 'native')
        server_url = config.get('serverURL', '')
        api_model = config.get('apiModelName', '')
        start_script = config.get('startScript', '')
        stop_script = config.get('stopScript', '')
        if backend == 'native':
            return dict(
                applicable=False, state='native', running=False, starting=False,
                managed=False, models=[], elapsedSeconds=0,
                startScript='', stopScript='', error='',
            )

        probed = probe_server(server_url, api_model, api_key, timeout=2.5)
        with self.lock:
            if probed['running']:
                if self.state in ('starting', 'error', 'stopped'):
                    self.state = 'running'
                    self.last_error = ''
                elapsed = round(time.monotonic() - self.started_at, 1) if self.started_at else 0
                return dict(
                    applicable=True, state='running', running=True, starting=False,
                    managed=self.managed, models=probed['models'], elapsedSeconds=elapsed,
                    startScript=start_script, stopScript=stop_script, error='',
                )
            if self.state == 'starting':
                elapsed = round(max(0.0, time.monotonic() - self.started_at), 1)
                return dict(
                    applicable=True, state='starting', running=False, starting=True,
                    managed=self.managed, models=[], elapsedSeconds=elapsed,
                    startScript=start_script, stopScript=stop_script, error='',
                )
            if self.state == 'running':
                self.state = 'stopped'
                self.managed = False
            return dict(
                applicable=True, state=self.state, running=False, starting=False,
                managed=self.managed, models=probed['models'], elapsedSeconds=0,
                startScript=start_script, stopScript=stop_script,
                error=self.last_error if self.state == 'error' else '',
            )

    def start(self, config, api_key='', *, wait_ready=False, timeout=210, cancel=lambda: False):
        backend = config.get('backend', 'native')
        if backend == 'native':
            raise ValueError('当前后端为 native 原生模式，无需启动外部加速服务')
        server_url = config.get('serverURL', '')
        api_model = config.get('apiModelName', '')
        start_script = config.get('startScript', '')
        stop_script = config.get('stopScript', '')

        already = probe_server(server_url, api_model, api_key, timeout=3)
        if already['running']:
            with self.lock:
                self.state = 'running'
                self.last_error = ''
                self.active_server_url = server_url
                self.active_model_name = api_model
                if stop_script:
                    self.active_stop_script = stop_script
            return self.status(config, api_key=api_key)

        if not start_script or not Path(start_script).is_file():
            raise ValueError('未找到加速服务启动脚本。请在部署目录放置 start_vllm_server.cmd，或在设置中指定启动脚本完整路径。')

        with self.lock:
            if self.state != 'starting':
                self.stop_event.clear()
                self._terminate_process()
                # Clear any stale leftover container before launching a fresh one.
                if stop_script:
                    self._run_stop_script(stop_script)
                self.root.mkdir(parents=True, exist_ok=True)
                self.log_file = self.log_path.open('w+b')
                self.process = self._spawn(start_script, self.log_file)
                self.state = 'starting'
                self.started_at = time.monotonic()
                self.last_error = ''
                self.managed = True
                self.active_start_script = start_script
                self.active_stop_script = stop_script
                self.active_server_url = server_url
                self.active_model_name = api_model
                self.watch_thread = threading.Thread(
                    target=self._watch_startup,
                    args=(server_url, api_model, api_key, timeout),
                    name='vl-service-watch',
                    daemon=True,
                )
                self.watch_thread.start()

        if not wait_ready:
            return self.status(config, api_key=api_key)

        deadline = time.monotonic() + timeout
        while True:
            cancel()
            st = self.status(config, api_key=api_key)
            if st['running']:
                return st
            if st['state'] == 'error':
                raise ValueError(st['error'] or '加速服务启动失败')
            if st['state'] == 'stopped':
                raise ValueError('加速服务已停止')
            if time.monotonic() > deadline:
                raise ValueError('等待本地 VLM 加速服务就绪超时；请检查 Docker Desktop 状态或 vl-backend.log')
            time.sleep(0.5)

    def _watch_startup(self, server_url, api_model, api_key, timeout):
        deadline = time.monotonic() + timeout
        while not self.stop_event.is_set():
            probed = probe_server(server_url, api_model, api_key, timeout=2.5)
            if probed['running']:
                with self.lock:
                    if not self.stop_event.is_set():
                        self.state = 'running'
                        self.last_error = ''
                return
            with self.lock:
                proc = self.process
                code = proc.poll() if proc else None
            if code is not None:
                # Some scripts run `docker run -d` and exit 0 immediately while the container warms up.
                if code != 0:
                    msg = _diagnose_failure(_tail_log(self.log_path), code)
                    with self.lock:
                        if not self.stop_event.is_set():
                            self.state = 'error'
                            self.last_error = msg
                            self.managed = False
                    return
            if time.monotonic() > deadline:
                with self.lock:
                    if not self.stop_event.is_set():
                        self.state = 'error'
                        self.last_error = '等待加速服务启动超时（容器仍在初始化或启动失败），请查看 Docker Desktop 或 vl-backend.log。'
                return
            self.stop_event.wait(1.0)

    def stop(self, config=None, *, only_if_managed=False):
        with self.lock:
            if only_if_managed and not self.managed:
                return dict(stopped=False, skipped=True)
            stop_script = (config or {}).get('stopScript') or self.active_stop_script
            self.stop_event.set()
            self.state = 'stopped'
            self.last_error = ''
            self.managed = False
            self.started_at = 0.0
        if stop_script:
            self._run_stop_script(stop_script)
        with self.lock:
            self._terminate_process()
        return dict(stopped=True, state='stopped', running=False, starting=False, managed=False, models=[], error='')
