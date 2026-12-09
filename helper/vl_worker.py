"""Standalone PaddleOCR-VL-1.8 entry point run with the user's PaddleOCR interpreter."""
import base64
import inspect
import io
import json
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from importlib.metadata import version
from pathlib import Path


def portable_markdown(md):
    if isinstance(md, str):
        return md
    text = md.get('markdown_texts', '') if isinstance(md, dict) else ''
    images = md.get('markdown_images', {}) if isinstance(md, dict) else {}
    for name, image in images.items():
        if name not in text:
            continue
        buffer = io.BytesIO()
        image.convert('RGB').save(buffer, format='JPEG', quality=85)
        uri = 'data:image/jpeg;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii')
        text = text.replace('src="' + name + '"', 'src="' + uri + '"').replace('](' + name + ')', '](' + uri + ')')
    return text


def select_device(requested, paddle):
    if requested == 'cpu':
        return 'cpu'
    try:
        if paddle.is_compiled_with_cuda() and paddle.device.cuda.device_count():
            paddle.to_tensor([1], place=paddle.CUDAPlace(0)).numpy()
            return 'gpu:0'
    except (RuntimeError, OSError, ValueError):
        pass
    if requested == 'auto':
        return 'cpu'
    raise ValueError('CUDA GPU 不可用。请选择自动或 CPU，或检查显卡驱动和 Paddle 环境')


def probe_backend(backend, server_url, api_model_name='', api_key='', timeout=10):
    if backend == 'native':
        return []
    if not server_url:
        raise ValueError(f'使用外部推理后端 {backend} 时必须填写加速服务地址')
    base = server_url.rstrip('/')
    endpoint = base if base.endswith('/models') else base + '/models'
    headers = {'Accept': 'application/json'}
    if api_key:
        headers['Authorization'] = 'Bearer ' + api_key
    req = urllib.request.Request(endpoint, headers=headers, method='GET')
    host = (urllib.parse.urlparse(endpoint).hostname or '').lower() if hasattr(urllib, 'parse') else ''
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if host in ('127.0.0.1', 'localhost', '::1')
        else urllib.request.build_opener()
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, 'status', 200)
            if status >= 300:
                raise ValueError(f'HTTP {status}')
            raw = resp.read().decode('utf8', 'replace')
    except urllib.error.HTTPError as exc:
        raise ValueError(
            f'外部 VLM 加速服务（{server_url}）返回 HTTP {exc.code}。请检查服务状态、地址或 API Key。'
        ) from exc
    except Exception as exc:
        raise ValueError(
            f'无法连接外部 VLM 加速服务（{server_url}）：{exc}。请先启动对应推理服务（例如 Docker vLLM）后再试。'
        ) from exc
    models = []
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get('data'), list):
            models = [item.get('id') for item in data['data'] if isinstance(item, dict) and item.get('id')]
    except json.JSONDecodeError:
        pass
    if api_model_name and models and api_model_name not in models:
        raise ValueError(
            f'外部 VLM 服务可用模型为 {", ".join(models)}，未找到配置的模型名 {api_model_name}'
        )
    return models


def is_oom_error(exc):
    text = str(exc).lower()
    return any(token in text for token in (
        'out of memory', 'cuda error', 'cublas', 'cudnn', 'alloc', 'gpu memory', 'resource exhausted',
    ))


def _filter_supported(fn, kwargs, explicit_keys):
    sig = inspect.signature(fn)
    params = sig.parameters
    accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    filtered = {}
    for key, value in kwargs.items():
        if value is None:
            continue
        if key in params or accepts_varkw:
            filtered[key] = value
        elif key in explicit_keys:
            raise ValueError(f'当前安装的 PaddleOCR 版本不支持参数 {key}，请升级到 PaddleOCR 3.8+ 或留空该选项')
    return filtered


def build_kwargs(config, api_key, device, pipeline_cls):
    backend = config.get('backend', 'native')
    init_kwargs = dict(
        pipeline_version='v1.8',
        device=device,
        vl_rec_backend=backend,
        use_doc_orientation_classify=bool(config.get('useDocOrientation', False)),
        use_doc_unwarping=bool(config.get('useDocUnwarping', False)),
        use_layout_detection=bool(config.get('useLayoutDetection', True)),
        use_layout_deform=bool(config.get('useLayoutDeform', False)),
        use_chart_recognition=bool(config.get('useChartRecognition', False)),
        use_seal_recognition=bool(config.get('useSealRecognition', False)),
        use_ocr_for_image_block=bool(config.get('useOcrForImageBlock', False)),
        format_block_content=bool(config.get('formatBlockContent', False)),
        merge_layout_blocks=bool(config.get('mergeLayoutBlocks', True)),
        use_queues=bool(config.get('useQueues', True)),
    )
    if device == 'cpu':
        init_kwargs['cpu_threads'] = min(4, os.cpu_count() or 1)
    if config.get('config'):
        init_kwargs['paddlex_config'] = config['config']

    explicit_init = set()
    if backend != 'native':
        init_kwargs['vl_rec_server_url'] = config.get('serverURL')
        explicit_init.add('vl_rec_server_url')
        if config.get('apiModelName'):
            init_kwargs['vl_rec_api_model_name'] = config['apiModelName']
            explicit_init.add('vl_rec_api_model_name')
        if api_key:
            init_kwargs['vl_rec_api_key'] = api_key
            explicit_init.add('vl_rec_api_key')
        if config.get('maxConcurrency') is not None:
            init_kwargs['vl_rec_max_concurrency'] = config['maxConcurrency']
            explicit_init.add('vl_rec_max_concurrency')

    optional_init_map = (
        ('layoutThreshold', 'layout_threshold'),
        ('layoutNMS', 'layout_nms'),
        ('layoutUnclipRatio', 'layout_unclip_ratio'),
        ('layoutMergeMode', 'layout_merge_bboxes_mode'),
        ('layoutDeformConfThresh', 'layout_deform_conf_thresh'),
        ('layoutDeformMinRoll', 'layout_deform_min_roll'),
        ('layoutDeformMinShear', 'layout_deform_min_shear'),
        ('layoutDeformMinKeystone', 'layout_deform_min_keystone'),
        ('markdownIgnoreLabels', 'markdown_ignore_labels'),
    )
    for cfg_key, py_key in optional_init_map:
        val = config.get(cfg_key)
        if val is not None:
            init_kwargs[py_key] = val
            explicit_init.add(py_key)

    predict_kwargs = {}
    explicit_predict = set()
    if config.get('layoutShapeMode') and config['layoutShapeMode'] != 'default':
        predict_kwargs['layout_shape_mode'] = config['layoutShapeMode']
        explicit_predict.add('layout_shape_mode')
    if not config.get('useLayoutDetection', True) and config.get('promptLabel'):
        predict_kwargs['prompt_label'] = config['promptLabel']
        explicit_predict.add('prompt_label')

    optional_predict_map = (
        ('temperature', 'temperature'),
        ('topP', 'top_p'),
        ('repetitionPenalty', 'repetition_penalty'),
        ('minPixels', 'min_pixels'),
        ('maxPixels', 'max_pixels'),
        ('maxNewTokens', 'max_new_tokens'),
    )
    for cfg_key, py_key in optional_predict_map:
        val = config.get(cfg_key)
        if val is not None:
            predict_kwargs[py_key] = val
            explicit_predict.add(py_key)

    return (
        _filter_supported(pipeline_cls.__init__, init_kwargs, explicit_init),
        _filter_supported(pipeline_cls.predict, predict_kwargs, explicit_predict),
    )


def parse_pdf(pipeline, directory, config, predict_kwargs):
    import numpy as np
    import pypdfium2 as pdfium

    max_edge = float(config.get('maxImageEdge') or 2000)
    max_scale = max(2.0, max_edge / 1000.0)
    allow_geom_change = bool(config.get('useDocOrientation') or config.get('useDocUnwarping'))
    want_restructure = bool(config.get('restructurePages', False))
    page_results = []
    all_in_memory = True

    with pdfium.PdfDocument(str(directory / 'source.pdf')) as pdf:
        total = len(pdf)
        for index in range(total):
            checkpoint = directory / 'local-pages' / f'{index}.json'
            if checkpoint.is_file():
                all_in_memory = False
                continue
            page = pdf[index]
            try:
                rect = page.get_size()
                longest = max(rect[0], rect[1])
                scale = min(max_scale, max_edge / longest) if longest > 0 else 2.0
                bitmap = page.render(scale=scale)
                try:
                    pixels = np.array(bitmap.to_pil().convert('RGB'))[:, :, ::-1].copy()
                finally:
                    bitmap.close()
            finally:
                page.close()

            results = list(pipeline.predict(input=pixels, **predict_kwargs))
            if len(results) != 1 or (isinstance(results[0], dict) and 'error' in results[0]):
                raise ValueError(f'第 {index+1} 页未取得有效的 VL-1.8 识别结果')
            result = results[0]
            raw = result.json
            raw = raw.get('res', raw)
            height, width = pixels.shape[:2]
            if not allow_geom_change and (raw.get('width', width), raw.get('height', height)) != (width, height):
                raise ValueError(f'第 {index+1} 页坐标尺寸与输入图像不符')
            if allow_geom_change:
                raw.setdefault('width', width)
                raw.setdefault('height', height)
                raw.update(page_index=index, page_count=total)
            else:
                raw.update(width=width, height=height, page_index=index, page_count=total)

            if want_restructure:
                try:
                    result['page_index'] = index
                    result['page_count'] = total
                except Exception:
                    pass
                page_results.append(result)

            record = dict(page=raw, markdown=portable_markdown(result.markdown))
            temp = checkpoint.with_suffix('.tmp')
            with temp.open('w', encoding='utf8') as out:
                json.dump(record, out, ensure_ascii=False)
            os.replace(temp, checkpoint)

    restructured_path = directory / 'local-pages' / 'restructured.md'
    if want_restructure and all_in_memory and page_results and hasattr(pipeline, 'restructure_pages'):
        restructured = list(pipeline.restructure_pages(
            page_results,
            merge_tables=bool(config.get('mergeTables', True)),
            relevel_titles=bool(config.get('relevelTitles', True)),
            concatenate_pages=bool(config.get('concatenatePages', False)),
        ))
        md_text = '\n\n'.join(portable_markdown(item.markdown) for item in restructured)
        tmp = restructured_path.with_suffix('.tmp')
        tmp.write_text(md_text, encoding='utf8')
        os.replace(tmp, restructured_path)
    elif restructured_path.exists():
        try:
            restructured_path.unlink()
        except OSError:
            pass


def run():
    verb = sys.argv[1]
    init_line = sys.stdin.buffer.readline()
    if not init_line:
        raise ValueError('未收到本地 VL-1.8 初始化配置')
    payload = json.loads(init_line.decode('utf8'))
    config = payload.get('config') or {}
    api_key = payload.get('apiKey') or ''

    import paddle
    import pypdfium2  # noqa: F401 - Verify PDF input dependency during environment check.
    from paddleocr import PaddleOCRVL

    sig = inspect.signature(PaddleOCRVL.__init__)
    if 'pipeline_version' not in sig.parameters:
        raise ValueError('当前 PaddleOCR 版本不支持 PaddleOCR-VL-1.8（缺少 pipeline_version 参数），请升级至 PaddleOCR 3.8+')

    requested_device = config.get('device', 'auto')
    device = select_device(requested_device, paddle)
    backend = config.get('backend', 'native')

    if verb == 'check':
        models = probe_backend(
            backend,
            config.get('serverURL', ''),
            config.get('apiModelName', ''),
            api_key,
            timeout=10,
        )
        post_dir = os.environ.get('PADDLEX_DOC_POSTPROCESS_MODELS', '')
        post_ready = bool(post_dir and (Path(post_dir) / 'bundle.json').is_file())
        info = {
            'version': version('paddleocr'),
            'device': device,
            'model': 'PaddleOCR-VL-1.8',
            'backend': backend,
            'models': models,
            'postprocessReady': post_ready,
        }
        print('PDF_HELPER_OK ' + json.dumps(info, ensure_ascii=False), flush=True)
        return

    commands = queue.Queue()

    def receive():
        for line in sys.stdin.buffer:
            line = line.strip()
            if line:
                commands.put(json.loads(line.decode('utf8')))
        os._exit(0)

    threading.Thread(target=receive, daemon=True).start()
    pipeline = None
    active_device = device
    predict_kwargs = {}

    while True:
        command = commands.get()
        directory = Path(command['directory'])
        status = directory / 'local-status.json'

        def report(stage, **details):
            record = dict(attempt=command['attempt'], stage=stage, device=active_device, **details)
            temp = status.with_suffix('.tmp')
            temp.write_text(json.dumps(record, ensure_ascii=False), encoding='utf8')
            for retry in range(10):
                try:
                    os.replace(temp, status)
                    break
                except PermissionError:
                    if os.name != 'nt' or retry == 9:
                        raise
                    time.sleep(.02)

        if backend != 'native':
            # Fail fast if external VLM server is down; never silently fall back to slow native mode.
            probe_backend(backend, config.get('serverURL', ''), config.get('apiModelName', ''), api_key, timeout=8)

        reused = pipeline is not None
        start = time.monotonic()
        report('loading')
        if not reused:
            init_kwargs, predict_kwargs = build_kwargs(config, api_key, active_device, PaddleOCRVL)
            try:
                pipeline = PaddleOCRVL(**init_kwargs)
            except Exception as exc:
                if requested_device == 'auto' and active_device != 'cpu' and backend != 'native' and is_oom_error(exc):
                    active_device = 'cpu'
                    init_kwargs, predict_kwargs = build_kwargs(config, api_key, active_device, PaddleOCRVL)
                    pipeline = PaddleOCRVL(**init_kwargs)
                else:
                    raise
        load_seconds = round(time.monotonic() - start, 2)
        report('local', reused=reused, loadSeconds=load_seconds)
        try:
            parse_pdf(pipeline, directory, config, predict_kwargs)
        except Exception as exc:
            if requested_device == 'auto' and active_device != 'cpu' and backend != 'native' and is_oom_error(exc):
                active_device = 'cpu'
                init_kwargs, predict_kwargs = build_kwargs(config, api_key, active_device, PaddleOCRVL)
                pipeline = PaddleOCRVL(**init_kwargs)
                parse_pdf(pipeline, directory, config, predict_kwargs)
            else:
                raise
        report('complete', reused=reused, loadSeconds=load_seconds)


if __name__ == '__main__':
    try:
        run()
    except Exception as exc:
        import traceback
        traceback.print_exc()
        print('PDF_HELPER_ERROR ' + str(exc).replace('\n', ' ')[:420], file=sys.stderr, flush=True)
        os._exit(1)
