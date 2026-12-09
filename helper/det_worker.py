"""Standalone text-line detection helper (Route B for VL-1.8 precision alignment).

Runs in the user's local PaddleOCR Python environment:
- Prefers GPU (auto-growth VRAM, ~0.14s/page on RTX 5060) with automatic OOM fallback to CPU.
- Uses 960px detection resolution + batched inference + live progress updates.
- Only processes pages containing block-level OCR results.
"""
import json
import os
import sys
import time
from pathlib import Path

GPU_DET_MODELS = (
    'PP-OCRv6_medium_det',
    'PP-OCRv5_server_det',
    'PP-OCRv5_mobile_det',
    'PP-OCRv4_server_det',
    'PP-OCRv4_mobile_det',
)

CPU_DET_MODELS = (
    'PP-OCRv5_mobile_det',
    'PP-OCRv4_mobile_det',
    'PP-OCRv6_medium_det',
    'PP-OCRv5_server_det',
    'PP-OCRv4_server_det',
)


def _find_cached_det_model(prefer_mobile=False):
    cache = os.environ.get('PADDLE_PDX_CACHE_HOME', '')
    if not cache:
        return None, None
    official = Path(cache) / 'official_models'
    if not official.is_dir():
        return None, None
    order = CPU_DET_MODELS if prefer_mobile else GPU_DET_MODELS
    for name in order:
        candidate = official / name
        if candidate.is_dir() and any(candidate.iterdir()):
            return name, str(candidate)
    return None, None


def _is_oom_or_cuda_error(exc):
    text = str(exc).lower()
    return any(tok in text for tok in (
        'out of memory', 'cuda', 'cublas', 'cudnn', 'alloc', 'gpu memory', 'resource exhausted',
    ))


def _can_use_gpu(paddle):
    try:
        if paddle.is_compiled_with_cuda() and paddle.device.cuda.device_count() > 0:
            paddle.to_tensor([1], place=paddle.CUDAPlace(0)).numpy()
            return True
    except Exception:
        pass
    return False


def _create_detector(TextDetection, device, limit_side_len):
    is_cpu = device == 'cpu'
    model_name, model_dir = _find_cached_det_model(prefer_mobile=is_cpu)
    init_kwargs = dict(device=device, limit_side_len=limit_side_len)
    if is_cpu:
        init_kwargs['cpu_threads'] = min(8, max(4, (os.cpu_count() or 4) // 2))
    if model_name and model_dir:
        init_kwargs['model_name'] = model_name
        init_kwargs['model_dir'] = model_dir
    return TextDetection(**init_kwargs)


def _poly_to_quad(poly):
    pts = [[float(p[0]), float(p[1])] for p in poly]
    if len(pts) == 4:
        return pts
    if len(pts) < 4:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
    if x1 <= x0 or y1 <= y0:
        return None
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]


def _extract_polys(result):
    raw = getattr(result, 'json', result)
    if isinstance(raw, dict):
        res = raw.get('res', raw)
        polys = res.get('dt_polys') if isinstance(res, dict) else None
    else:
        polys = None
    if polys is None and hasattr(result, 'get'):
        polys = result.get('dt_polys')
    if polys is None:
        return []
    out = []
    for poly in polys:
        if hasattr(poly, 'tolist'):
            poly = poly.tolist()
        q = _poly_to_quad(poly)
        if q is not None:
            out.append(q)
    return out


def _write_status(status_path, completed, total, device):
    if not status_path:
        return
    record = dict(stage='detAlign', completed=completed, total=total, device=device)
    tmp = status_path.with_suffix('.tmp')
    try:
        tmp.write_text(json.dumps(record, ensure_ascii=False), encoding='utf8')
        for retry in range(8):
            try:
                os.replace(tmp, status_path)
                break
            except PermissionError:
                if os.name != 'nt' or retry == 7:
                    break
                time.sleep(0.02)
    except OSError:
        pass


def run():
    init_line = sys.stdin.buffer.readline()
    if not init_line:
        raise ValueError('未收到神经网络行检测配置')
    payload = json.loads(init_line.decode('utf8'))
    source = Path(payload['source'])
    output = Path(payload['output'])
    status_path = Path(payload['status']) if payload.get('status') else None
    max_edge = float(payload.get('maxEdge') or 960)
    limit_side = int(max_edge)
    batch_size = max(1, min(8, int(payload.get('batchSize') or 4)))
    requested_indices = payload.get('pageIndices')

    import numpy as np
    import paddle
    import pypdfium2 as pdfium
    from paddleocr import TextDetection

    active_device = 'gpu:0' if _can_use_gpu(paddle) else 'cpu'
    detector = None
    try:
        detector = _create_detector(TextDetection, active_device, limit_side)
    except Exception as exc:
        if active_device != 'cpu' and _is_oom_or_cuda_error(exc):
            active_device = 'cpu'
            detector = _create_detector(TextDetection, 'cpu', limit_side)
        else:
            raise

    pages = []
    try:
        with pdfium.PdfDocument(str(source)) as pdf:
            total_doc = len(pdf)
            if isinstance(requested_indices, list) and requested_indices:
                indices = [int(i) for i in requested_indices if 0 <= int(i) < total_doc]
            else:
                indices = list(range(total_doc))
            total = len(indices)
            _write_status(status_path, 0, total, active_device)

            completed = 0
            for start in range(0, total, batch_size):
                chunk = indices[start : start + batch_size]
                imgs = []
                meta = []
                for idx in chunk:
                    page = pdf[idx]
                    try:
                        rect = page.get_size()
                        longest = max(rect[0], rect[1])
                        scale = min(2.0, max_edge / longest) if longest > 0 else 1.5
                        bitmap = page.render(scale=scale)
                        try:
                            pixels = np.array(bitmap.to_pil().convert('RGB'))[:, :, ::-1].copy()
                        finally:
                            bitmap.close()
                    finally:
                        page.close()
                    h, w = pixels.shape[:2]
                    imgs.append(pixels)
                    meta.append((idx, w, h))

                try:
                    results = list(detector.predict(input=imgs))
                except Exception as exc:
                    if active_device != 'cpu' and _is_oom_or_cuda_error(exc):
                        if hasattr(detector, 'close'):
                            try:
                                detector.close()
                            except Exception:
                                pass
                        active_device = 'cpu'
                        detector = _create_detector(TextDetection, 'cpu', limit_side)
                        results = list(detector.predict(input=imgs))
                    else:
                        raise

                for (idx, w, h), res in zip(meta, results):
                    pages.append(dict(index=idx, width=w, height=h, polys=_extract_polys(res)))
                completed += len(chunk)
                _write_status(status_path, completed, total, active_device)
    finally:
        if detector is not None and hasattr(detector, 'close'):
            try:
                detector.close()
            except Exception:
                pass

    tmp = output.with_suffix('.tmp')
    tmp.write_text(json.dumps(dict(device=active_device, pages=pages), ensure_ascii=False), encoding='utf8')
    os.replace(tmp, output)
    print('PDF_HELPER_DET_OK', flush=True)


if __name__ == '__main__':
    try:
        run()
    except Exception as exc:
        import traceback
        traceback.print_exc()
        print('PDF_HELPER_ERROR ' + str(exc).replace('\n', ' ')[:420], file=sys.stderr, flush=True)
        os._exit(1)
