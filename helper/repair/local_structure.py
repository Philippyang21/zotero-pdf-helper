"""Run local PP-StructureV3 or PaddleOCR-VL-1.8 backends in their own Python environments."""
import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
import time
import threading
import uuid
from pathlib import Path
from urllib.parse import urlparse

from .files import read_json
from .vl_service import detect_scripts

LOCAL_MODELS = ('PP-StructureV3', 'PaddleOCR-VL-1.8')
VL_BACKENDS = (
    'native',
    'vllm-server',
    'sglang-server',
    'fastdeploy-server',
    'mlx-vlm-server',
    'llama-cpp-server',
)
VL_PROMPTS = ('ocr', 'table', 'formula', 'chart', 'seal', 'spotting')
VL_MERGE_MODES = ('default', 'large', 'small', 'union')
VL_SHAPE_MODES = ('default', 'auto', 'rect', 'quad', 'poly')


def _optional_float(values, key, label, *, minimum=None, maximum=None, exclusive_min=False):
    raw = values.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{label}必须是数字') from exc
    if not math.isfinite(value):
        raise ValueError(f'{label}必须是有效数字')
    if minimum is not None and (value <= minimum if exclusive_min else value < minimum):
        raise ValueError(f'{label}数值过小')
    if maximum is not None and value > maximum:
        raise ValueError(f'{label}数值过大')
    return value


def _optional_int(values, key, label, *, minimum=1, maximum=None):
    raw = values.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, bool):
        raise ValueError(f'{label}必须是整数')
    try:
        if isinstance(raw, str):
            text = raw.strip()
            if not re.fullmatch(r'-?\d+', text):
                raise ValueError()
            value = int(text)
        elif isinstance(raw, int):
            value = raw
        elif isinstance(raw, float) and raw.is_integer():
            value = int(raw)
        else:
            raise ValueError()
    except ValueError as exc:
        raise ValueError(f'{label}必须是整数') from exc
    if minimum is not None and value < minimum:
        raise ValueError(f'{label}不能小于 {minimum}')
    if maximum is not None and value > maximum:
        raise ValueError(f'{label}不能大于 {maximum}')
    return value


def _optional_tristate(values, key, label):
    raw = values.get(key, 'default')
    if raw is None or raw == '' or raw == 'default':
        return None
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in ('true', '1', 'yes'):
        return True
    if text in ('false', '0', 'no'):
        return False
    raise ValueError(f'{label}设置无效')


def _optional_threshold(values, key):
    raw = values.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        value = float(raw)
        if not math.isfinite(value) or not 0 < value < 1:
            raise ValueError('版面置信度阈值须在 0 和 1 之间')
        return value
    if isinstance(raw, dict):
        parsed = raw
    else:
        text = str(raw).strip()
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError('版面置信度阈值需为 0–1 的小数或合法 JSON 对象') from exc
    if isinstance(parsed, (int, float)) and not isinstance(parsed, bool):
        value = float(parsed)
        if not math.isfinite(value) or not 0 < value < 1:
            raise ValueError('版面置信度阈值须在 0 和 1 之间')
        return value
    if isinstance(parsed, dict) and parsed:
        result = {}
        for k, v in parsed.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 < float(v) < 1:
                raise ValueError('版面置信度阈值字典中的值须在 0 和 1 之间')
            key_out = int(k) if isinstance(k, str) and k.isdigit() else k
            result[key_out] = float(v)
        return result
    raise ValueError('版面置信度阈值需为 0–1 的小数或非空 JSON 对象')


def _optional_unclip(values, key):
    raw = values.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        value = float(raw)
        if not math.isfinite(value) or value <= 0:
            raise ValueError('版面框外扩比例必须大于 0')
        return value
    if isinstance(raw, (list, dict)):
        parsed = raw
    else:
        text = str(raw).strip()
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError('版面框外扩比例需为正数、二元数组（如 [1.0, 1.0]）或 JSON 对象') from exc
    if isinstance(parsed, (int, float)) and not isinstance(parsed, bool):
        value = float(parsed)
        if not math.isfinite(value) or value <= 0:
            raise ValueError('版面框外扩比例必须大于 0')
        return value
    if isinstance(parsed, list) and len(parsed) == 2 and all(
        not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v) and v > 0 for v in parsed
    ):
        return [float(v) for v in parsed]
    if isinstance(parsed, dict) and parsed:
        return parsed
    raise ValueError('版面框外扩比例格式无效')


def _optional_labels(values, key):
    raw = values.get(key)
    if raw is None:
        return None
    if isinstance(raw, list):
        labels = [str(item).strip() for item in raw if str(item).strip()]
        return labels or None
    text = str(raw).strip()
    if not text:
        return None
    if text.startswith('['):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError('Markdown 忽略标签格式无效，请用英文逗号分隔或填写 JSON 数组') from exc
        if not isinstance(parsed, list) or not all(isinstance(v, str) for v in parsed):
            raise ValueError('Markdown 忽略标签 JSON 必须是字符串数组')
        labels = [v.strip() for v in parsed if v.strip()]
        return labels or None
    labels = [part.strip() for part in re.split(r'[,，\s]+', text) if part.strip()]
    return labels or None


def _resolve_python_and_cache(values, python_key, cache_key, config_key, config_label):
    def path(key):
        value = str(values.get(key) or '').strip().strip('"')
        if not value:
            return None
        p = Path(value).expanduser()
        if not p.is_absolute():
            raise ValueError('本地模型设置需要完整路径')
        return p

    location = path(python_key)
    if not location:
        raise ValueError('请选择已安装 PaddleOCR 的 Python 或部署目录')
    envroot = location
    if location.is_dir():
        candidates = ['python.exe', 'Scripts/python.exe', '.venv/Scripts/python.exe', 'venv/Scripts/python.exe'] if os.name == 'nt' else [
            'bin/python', 'bin/python3', '.venv/bin/python', '.venv/bin/python3', 'venv/bin/python']
        binary = next((location / p for p in candidates if (location / p).is_file()), None)
    else:
        binary = location
        envroot = location.parent
        if envroot.name.lower() in ('scripts', 'bin'):
            envroot = envroot.parent
    if not binary or not binary.is_file() or not re.fullmatch(r'python(?:\d+(?:\.\d+)*)?(?:\.exe)?', binary.name, re.I):
        raise ValueError('找不到 Python。请在部署环境中运行 python -c "import sys; print(sys.executable)" 并填写输出的完整路径')
    cache = path(cache_key)
    if not cache:
        roots = [envroot, envroot.parent] if envroot.name in ('.venv', 'venv') else [envroot]
        cache = next((p / 'models' for p in roots if (p / 'models/official_models').is_dir()), None)
    if cache and not cache.is_dir():
        raise ValueError('指定的 PaddleX 模型缓存目录不存在')
    config = path(config_key)
    if config and (not config.is_file() or config.suffix.lower() not in ('.yml', '.yaml')):
        raise ValueError(f'请选择有效的 {config_label} YAML 配置文件')
    return str(binary), str(cache or ''), str(config or '')


def settings(values):
    model = values.get('localModel') or 'PP-StructureV3'
    if model not in LOCAL_MODELS:
        raise ValueError('不支持的本机识别模型')

    if model == 'PP-StructureV3':
        binary, cache, config = _resolve_python_and_cache(
            values, 'localPython', 'localCache', 'localConfig', 'PP-StructureV3'
        )
        device = values.get('localDevice', 'auto')
        if device not in ('auto', 'cpu', 'gpu:0'):
            raise ValueError('不支持的运行设备')
        # Keep the venv interpreter symlink: resolving it can select the system environment.
        return dict(
            model='PP-StructureV3',
            python=binary,
            cache=cache,
            config=config,
            device=device,
            formula=values.get('localFormula', True) is True,
        )

    binary, cache, config = _resolve_python_and_cache(
        values, 'localVLPython', 'localVLCache', 'localVLConfig', 'PaddleOCR-VL-1.8'
    )
    device = values.get('localVLDevice', 'auto')
    if device not in ('auto', 'cpu', 'gpu:0'):
        raise ValueError('不支持的运行设备')
    backend = values.get('localVLBackend', 'native') or 'native'
    if backend not in VL_BACKENDS:
        raise ValueError('不支持的 VLM 推理后端')

    server_url = str(values.get('localVLServerURL') or '').strip()
    if backend != 'native':
        if not server_url:
            raise ValueError(f'使用外部推理后端 {backend} 时必须填写加速服务地址（如 http://127.0.0.1:8118/v1）')
        parsed = urlparse(server_url)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError('加速服务地址必须以 http:// 或 https:// 开头，且不能包含内嵌账号密码或查询参数')
    else:
        server_url = ''

    api_model_name = str(values.get('localVLApiModelName') or '').strip() if backend != 'native' else ''
    max_concurrency = _optional_int(values, 'localVLMaxConcurrency', 'VLM 最大并发数', minimum=1, maximum=128) if backend != 'native' else None

    prompt_label = str(values.get('localVLPromptLabel') or 'ocr').strip()
    if prompt_label not in VL_PROMPTS:
        raise ValueError('不支持的整页提示词模式')
    merge_mode = str(values.get('localVLLayoutMergeMode') or 'default').strip()
    if merge_mode not in VL_MERGE_MODES:
        raise ValueError('不支持的重叠框合并模式')
    shape_mode = str(values.get('localVLLayoutShapeMode') or 'default').strip()
    if shape_mode not in VL_SHAPE_MODES:
        raise ValueError('不支持的版面形状模式')

    min_pixels = _optional_int(values, 'localVLMinPixels', '最小像素 min_pixels', minimum=1)
    max_pixels = _optional_int(values, 'localVLMaxPixels', '最大像素 max_pixels', minimum=1)
    if min_pixels is not None and max_pixels is not None and min_pixels > max_pixels:
        raise ValueError('min_pixels 不能大于 max_pixels')

    max_image_edge = _optional_int(values, 'localVLMaxImageEdge', '单页渲染最大长边像素', minimum=800, maximum=6000)
    if max_image_edge is None:
        max_image_edge = 2000

    start_script, stop_script = detect_scripts(
        values.get('localVLPython'),
        values.get('localVLStartScript'),
        values.get('localVLStopScript'),
    ) if backend != 'native' else ('', '')

    return dict(
        model='PaddleOCR-VL-1.8',
        python=binary,
        cache=cache,
        config=config,
        device=device,
        backend=backend,
        serverURL=server_url,
        apiModelName=api_model_name,
        maxConcurrency=max_concurrency,
        startScript=start_script,
        stopScript=stop_script,
        autoStartService=values.get('localVLAutoStartService', False) is True if backend != 'native' else False,
        autoStopService=values.get('localVLAutoStopService', True) is True if backend != 'native' else False,
        useQueues=values.get('localVLUseQueues', True) is True,
        useLayoutDetection=values.get('localVLUseLayoutDetection', True) is True,
        useLayoutDeform=values.get('localVLUseLayoutDeform', False) is True,
        useChartRecognition=values.get('localVLUseChartRecognition', False) is True,
        useSealRecognition=values.get('localVLUseSealRecognition', False) is True,
        useOcrForImageBlock=values.get('localVLUseOcrForImageBlock', False) is True,
        mergeLayoutBlocks=values.get('localVLMergeLayoutBlocks', True) is True,
        formatBlockContent=values.get('localVLFormatBlockContent', False) is True,
        promptLabel=prompt_label,
        restructurePages=values.get('localVLRestructurePages', False) is True,
        mergeTables=values.get('localVLMergeTables', True) is True,
        relevelTitles=values.get('localVLRelevelTitles', True) is True,
        concatenatePages=values.get('localVLConcatenatePages', False) is True,
        useDocOrientation=values.get('localVLUseDocOrientation', False) is True,
        useDocUnwarping=values.get('localVLUseDocUnwarping', False) is True,
        layoutThreshold=_optional_threshold(values, 'localVLLayoutThreshold'),
        layoutNMS=_optional_tristate(values, 'localVLLayoutNMS', '版面 NMS 去重'),
        layoutUnclipRatio=_optional_unclip(values, 'localVLLayoutUnclipRatio'),
        layoutMergeMode=None if merge_mode == 'default' else merge_mode,
        layoutShapeMode=shape_mode,
        layoutDeformConfThresh=_optional_float(values, 'localVLLayoutDeformConfThresh', '形变置信度阈值', minimum=0, maximum=1),
        layoutDeformMinRoll=_optional_float(values, 'localVLLayoutDeformMinRoll', '最小滚转角', minimum=0),
        layoutDeformMinShear=_optional_float(values, 'localVLLayoutDeformMinShear', '最小剪切角', minimum=0),
        layoutDeformMinKeystone=_optional_float(values, 'localVLLayoutDeformMinKeystone', '最小梯形角', minimum=0),
        markdownIgnoreLabels=_optional_labels(values, 'localVLMarkdownIgnoreLabels'),
        temperature=_optional_float(values, 'localVLTemperature', '采样温度 temperature', minimum=0, maximum=2),
        topP=_optional_float(values, 'localVLTopP', '核采样 top_p', minimum=0, maximum=1, exclusive_min=True),
        repetitionPenalty=_optional_float(values, 'localVLRepetitionPenalty', '重复惩罚 repetition_penalty', minimum=0, exclusive_min=True),
        maxNewTokens=_optional_int(values, 'localVLMaxNewTokens', '最大生成 Token 数', minimum=1),
        minPixels=min_pixels,
        maxPixels=max_pixels,
        maxImageEdge=max_image_edge,
    )


def service_config(values):
    """Extract and validate external VLM service control settings without requiring full job validation."""
    backend = values.get('localVLBackend', 'native') or 'native'
    if backend not in VL_BACKENDS:
        raise ValueError('不支持的 VLM 推理后端')
    server_url = str(values.get('localVLServerURL') or '').strip()
    if backend != 'native' and server_url:
        parsed = urlparse(server_url)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError('加速服务地址必须以 http:// 或 https:// 开头，且不能包含内嵌账号密码或查询参数')
    start_script, stop_script = detect_scripts(
        values.get('localVLPython'),
        values.get('localVLStartScript'),
        values.get('localVLStopScript'),
    ) if backend != 'native' else ('', '')
    return dict(
        backend=backend,
        serverURL=server_url,
        apiModelName=str(values.get('localVLApiModelName') or '').strip(),
        startScript=start_script,
        stopScript=stop_script,
    )


def _detect_postprocess_dir(cache):
    if not cache:
        return ''
    root = Path(cache)
    candidates = [
        root / 'doc_postprocess' / 'PaddleOCR-VL-1.8-doc-postprocess-models',
        root / 'doc_postprocess' / 'models',
        root / 'doc_postprocess',
    ]
    for candidate in candidates:
        if (candidate / 'bundle.json').is_file():
            return str(candidate)
    return ''


def _has_cached_det_model(cache):
    if not cache:
        return False
    official = Path(cache) / 'official_models'
    if not official.is_dir():
        return False
    for name in (
        'PP-OCRv6_medium_det',
        'PP-OCRv5_server_det',
        'PP-OCRv5_mobile_det',
        'PP-OCRv4_server_det',
        'PP-OCRv4_mobile_det',
    ):
        cand = official / name
        if cand.is_dir() and any(cand.iterdir()):
            return True
    return False


def resolve_det_env(values):
    """Find a local PaddleOCR Python environment for CPU TextDetection, preferring one with cached det weights."""
    candidates = []
    for py_key, cache_key, cfg_key, label in (
        ('localPython', 'localCache', 'localConfig', 'PP-StructureV3'),
        ('localVLPython', 'localVLCache', 'localVLConfig', 'PaddleOCR-VL-1.8'),
    ):
        if not str(values.get(py_key) or '').strip():
            continue
        try:
            binary, cache, _ = _resolve_python_and_cache(values, py_key, cache_key, cfg_key, label)
            candidates.append(dict(python=binary, cache=cache, hasDet=_has_cached_det_model(cache)))
        except ValueError:
            continue
    if not candidates:
        return None
    candidates.sort(key=lambda item: (0 if item['hasDet'] else 1))
    chosen = candidates[0]
    return dict(python=chosen['python'], cache=chosen['cache'])


def detect_lines(env_cfg, source_pdf, output_json, *, page_indices=None, cancel=lambda: None, progress=lambda *args: None, timeout=600):
    """Run helper/det_worker.py (GPU-first with auto OOM->CPU fallback) to detect line polygons for VL-1.8 alignment."""
    env = os.environ.copy()
    env['PYTHONUTF8'] = '1'
    env['PYTHONIOENCODING'] = 'utf-8'
    if env_cfg.get('cache'):
        env['PADDLE_PDX_CACHE_HOME'] = env_cfg['cache']
    env['PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK'] = 'True'
    env.setdefault('FLAGS_allocator_strategy', 'auto_growth')
    binary = Path(env_cfg['python'])
    if os.name == 'nt' and (binary.parent / 'Library/bin').is_dir():
        env['PATH'] = os.pathsep.join([str(binary.parent), str(binary.parent / 'Library/bin'), env.get('PATH', '')])
    worker = Path(__file__).resolve().parents[1] / 'det_worker.py'
    output_path = Path(output_json)
    status_path = output_path.parent / 'det-status.json'
    try:
        status_path.unlink(missing_ok=True)
    except OSError:
        pass
    with tempfile.TemporaryFile() as log:
        process = subprocess.Popen(
            [str(binary), '-B', '-X', 'faulthandler', '-X', 'utf8', str(worker)],
            cwd=str(output_path.parent), env=env, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        try:
            payload = dict(
                source=str(Path(source_pdf).resolve()),
                output=str(output_path.resolve()),
                status=str(status_path.resolve()),
                maxEdge=960,
                batchSize=4,
            )
            if page_indices is not None:
                payload['pageIndices'] = list(page_indices)
            process.stdin.write(json.dumps(payload, ensure_ascii=False).encode('utf8') + b'\n')
            process.stdin.flush()
            process.stdin.close()
            deadline = time.monotonic() + timeout
            last_prog = None
            while process.poll() is None:
                cancel()
                if status_path.is_file():
                    try:
                        info = read_json(status_path)
                        cur = (info.get('completed', 0), info.get('total', 0))
                        if cur != last_prog and cur[1] > 0:
                            progress('detAlign', cur[0], cur[1])
                            last_prog = cur
                    except Exception:
                        pass
                if time.monotonic() > deadline:
                    raise ValueError('本机神经网络行检测超时')
                time.sleep(0.25)
            if process.returncode or not output_path.is_file():
                raise diagnostic(log, process.returncode, model='TextDetection')
            return read_json(output_path)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            try:
                status_path.unlink(missing_ok=True)
            except OSError:
                pass


def _key_fingerprint(api_key):
    return hashlib.sha256(api_key.encode('utf8')).hexdigest() if api_key else ''


def launch(config, verb, directory, log, api_key=''):
    env = os.environ.copy()
    env['PYTHONUTF8'] = '1'
    env['PYTHONIOENCODING'] = 'utf-8'
    if config['device'] == 'cpu':
        env['CUDA_VISIBLE_DEVICES'] = '-1'
    if config['cache']:
        env['PADDLE_PDX_CACHE_HOME'] = config['cache']
    env['PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK'] = 'True'
    env.setdefault('FLAGS_allocator_strategy', 'auto_growth')
    binary = Path(config['python'])
    if os.name == 'nt' and (binary.parent / 'Library/bin').is_dir():  # activated conda DLL search path
        env['PATH'] = os.pathsep.join([str(binary.parent), str(binary.parent / 'Library/bin'), env.get('PATH', '')])

    model = config.get('model') or 'PP-StructureV3'
    if model == 'PaddleOCR-VL-1.8':
        if config.get('backend', 'native') != 'native' and config.get('serverURL'):
            host = (urlparse(config['serverURL']).hostname or '').lower()
            if host in ('127.0.0.1', 'localhost', '::1'):
                for key in ('NO_PROXY', 'no_proxy'):
                    existing = [v.strip() for v in env.get(key, '').split(',') if v.strip()]
                    for item in ('127.0.0.1', 'localhost', '::1'):
                        if item not in existing:
                            existing.append(item)
                    env[key] = ','.join(existing)
        if config['cache']:
            cache_path = Path(config['cache'])
            env.setdefault('HF_HOME', str(cache_path / '_hf'))
            env.setdefault('MODELSCOPE_CACHE', str(cache_path / '_modelscope'))
            env.setdefault('PADDLE_PDX_MODEL_SOURCE', 'modelscope')
            post_dir = _detect_postprocess_dir(config['cache'])
            if post_dir and not env.get('PADDLEX_DOC_POSTPROCESS_MODELS'):
                env['PADDLEX_DOC_POSTPROCESS_MODELS'] = post_dir
        worker = Path(__file__).resolve().parents[1] / 'vl_worker.py'
        process = subprocess.Popen(
            [str(binary), '-B', '-X', 'faulthandler', '-X', 'utf8', str(worker), verb],
            cwd=directory, env=env, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        init_payload = {'config': config, 'apiKey': api_key or ''}
        process.stdin.write(json.dumps(init_payload, ensure_ascii=False).encode('utf8') + b'\n')
        process.stdin.flush()
        return process

    worker = Path(__file__).resolve().parents[1] / 'structure_worker.py'
    return subprocess.Popen(
        [str(binary), '-B', '-X', 'faulthandler', '-X', 'utf8', str(worker), verb,
         config['device'], config['config'], 'yes' if config.get('formula', True) else 'no'],
        cwd=directory, env=env, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )


def diagnostic(log, code=None, model='PP-StructureV3'):
    log.seek(max(0, log.seek(0, 2) - 16384))
    lines = log.read().decode('utf8', 'replace').splitlines()
    message = next((s.partition('PDF_HELPER_ERROR ')[2] for s in reversed(lines) if s.startswith('PDF_HELPER_ERROR ')), '')
    return ValueError(f'本地 {model} 未能运行：' + (message or f'模型进程退出（{code}）。请检查 Python 环境、设备和内存。'))


def probe(values, fallback_api_key=''):
    config = settings(values)
    model = config.get('model') or 'PP-StructureV3'
    api_key = str(values.get('vlApiKey') or '') or fallback_api_key
    with tempfile.TemporaryFile() as log:
        process = launch(config, 'check', None, log, api_key=api_key)
        try:
            process.wait(timeout=90)
        except subprocess.TimeoutExpired:
            raise ValueError('导入本地 PaddleOCR 超时，请检查此 Python 环境')
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdin.close()
        if process.returncode:
            raise diagnostic(log, process.returncode, model=model)
        log.seek(0)
        for line in log:
            if line.startswith(b'PDF_HELPER_OK '):
                return json.loads(line.split(b' ', 1)[1])
        raise diagnostic(log, process.returncode, model=model)


class ModelSession:
    """Own one model process. The scheduler admits one local job at a time."""
    def __init__(self, root):
        self.root = root
        self.lock = threading.RLock()
        self.process = self.log = self.config = self.retain = None
        self.key_hash = self.retain_key_hash = ''
        self.busy = False

    def configure(self, retain, api_key=''):
        key_hash = _key_fingerprint(api_key) if retain and retain.get('model') == 'PaddleOCR-VL-1.8' else ''
        with self.lock:
            self.retain = retain
            self.retain_key_hash = key_hash
            if not self.busy and (self.config != retain or self.key_hash != key_hash):
                self._release()

    def _release(self):
        if self.process:
            if self.process.poll() is None:
                self.process.kill()
            self.process.wait()
            self.process.stdin.close()
        if self.log:
            self.log.close()
        self.process = self.log = self.config = None
        self.key_hash = ''

    def recognize(self, config, directory, pages, cancel, progress, api_key=''):
        parts = directory / 'local-pages'
        parts.mkdir(exist_ok=True)
        attempt = uuid.uuid4().hex
        status = directory / 'local-status.json'
        model = config.get('model') or 'PP-StructureV3'
        effective_key = api_key if model == 'PaddleOCR-VL-1.8' else ''
        key_hash = _key_fingerprint(effective_key)
        success = False
        try:
            with self.lock:
                self.busy = True
                if self.config != config or self.key_hash != key_hash or not self.process or self.process.poll() is not None:
                    self._release()
                    self.log = (self.root / 'local-model.log').open('w+b')
                    self.process = launch(config, 'serve', self.root, self.log, api_key=effective_key)
                    self.config = config
                    self.key_hash = key_hash
                data = dict(directory=str(directory.resolve()), attempt=attempt)
                self.process.stdin.write(json.dumps(data).encode('utf8') + b'\n')
                self.process.stdin.flush()
            last = None
            completed = 0
            while True:
                cancel()
                if self.process.poll() is not None:
                    raise diagnostic(self.log, self.process.returncode, model=model)
                info = read_json(status) if status.exists() else {}
                if info.get('attempt') == attempt:
                    while completed < pages and (parts / f'{completed}.json').is_file():
                        completed += 1
                    stage = info['stage']
                    if (stage, completed) != last:
                        progress('localLoading' if stage == 'loading' else 'local', completed, pages)
                        last = (stage, completed)
                    if stage == 'complete':
                        break
                time.sleep(.3)
            success = True
        finally:
            with self.lock:
                self.busy = False
                if not success or self.config != self.retain or self.key_hash != self.retain_key_hash:
                    self._release()
        progress('localSaving', pages, pages)
        combine(directory, pages, cancel)
        return dict(device=info['device'], reused=info['reused'], loadSeconds=info['loadSeconds'])


def combine(directory, pages, cancel):
    parts = directory / 'local-pages'
    restructured_md = parts / 'restructured.md'
    has_restructured = restructured_md.is_file()
    # Publish the pair only after the worker successfully processed the whole source.
    raw_tmp, md_tmp = directory / 'local-result.tmp', directory / 'local-md.tmp'
    with raw_tmp.open('w', encoding='utf8') as raw, md_tmp.open('w', encoding='utf8') as md:
        raw.write('[')
        for index in range(pages):
            cancel()
            record = read_json(parts / f'{index}.json')
            if record['page']['page_index'] != index:
                raise ValueError('本地结果页序不匹配')
            if index:
                raw.write(',')
                if not has_restructured:
                    md.write('\n\n')
            json.dump(record['page'], raw, ensure_ascii=False)
            if not has_restructured:
                md.write(record['markdown'])
        raw.write(']')
        if has_restructured:
            md.write(restructured_md.read_text(encoding='utf8'))
    os.replace(md_tmp, directory / 'result.md')
    os.replace(raw_tmp, directory / 'result.json')
