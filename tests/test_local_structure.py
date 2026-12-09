"""Local backend tests; the release test suite does not install Paddle or download weights."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_repair import Engine, fixture, digest
from repair import local_structure


class LocalStructureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.pdf, self.raw = fixture(self.root)
        self.engine = Engine(self.root/'jobs', api_factory=self.forbid_cloud)
        self.addCleanup(self.engine.close)
        self.values = dict(pdf=str(self.pdf), mode='local', localPython=sys.executable)

    def forbid_cloud(self, *args):
        self.fail('Local job attempted a cloud request')

    def finish(self, jid):
        for _ in range(200):
            job = self.engine.snapshot()['jobs']
            current = next(j for j in job if j['id']==jid)
            if current['state'] in ('ready','failed','cancelled','paused'):
                return current
            time.sleep(.05)
        self.fail('timeout waiting for local job')

    def test_failed_model_does_not_upload_replace_or_consume_quota(self):
        before = digest(self.pdf)
        with patch.object(self.engine.model_session,'recognize',side_effect=ValueError('model unavailable')):
            jid = self.engine.create(self.values)['id']
            self.assertEqual(self.finish(jid)['state'],'failed')
        self.assertEqual(digest(self.pdf),before)
        self.assertFalse(self.engine.remote_paused)
        self.assertEqual(self.engine.snapshot()['usage'],{})

    def test_local_and_cloud_jobs_are_separate_and_only_cloud_needs_token(self):
        def fake_model(config, directory, pages, cancel, progress):
            (directory/'result.json').write_text(json.dumps(self.raw),encoding='utf8')
            (directory/'result.md').write_text('fixture',encoding='utf8')
        cloud = self.engine.create(dict(pdf=str(self.pdf),mode='ocr'))
        self.assertEqual(cloud['state'],'paused')
        with patch.object(self.engine.model_session,'recognize',side_effect=fake_model) as infer:
            local = self.engine.create(self.values)
            self.assertNotEqual(local['id'],cloud['id'])
            self.assertEqual(self.finish(local['id'])['state'],'ready')
            self.assertEqual(self.engine.create(self.values)['id'],local['id'])
            self.assertEqual(infer.call_count,1)

    def test_resolves_deployment_or_interpreter_and_rejects_missing_paths(self):
        env = self.root/'OCR 环境' / '.venv'
        binary = env / ('Scripts/python.exe' if os.name=='nt' else 'bin/python')
        binary.parent.mkdir(parents=True)
        binary.touch()
        cache = env.parent/'models'
        (cache/'official_models').mkdir(parents=True)
        for location in [env.parent,env,binary]:
            config = local_structure.settings(dict(localPython=str(location)))
            self.assertEqual(config['python'],str(binary))
            self.assertEqual(config['cache'],str(cache))
        for extra in [dict(localCache=str(cache/'missing')),dict(localConfig='relative.yml'),dict(localDevice='invalid')]:
            with self.assertRaises(ValueError):
                local_structure.settings(dict(self.values,**extra))

    def test_vl18_settings_validation_and_secret_isolation(self):
        env = self.root/'paddleocr-vl'/'.venv'
        binary = env / ('Scripts/python.exe' if os.name=='nt' else 'bin/python')
        binary.parent.mkdir(parents=True)
        binary.touch()
        cache = env.parent/'models'
        (cache/'official_models').mkdir(parents=True)
        post = cache/'doc_postprocess'/'PaddleOCR-VL-1.8-doc-postprocess-models'
        post.mkdir(parents=True)
        (post/'bundle.json').write_text('{}',encoding='utf8')
        base = dict(
            localModel='PaddleOCR-VL-1.8',
            localVLPython=str(env.parent),
            localVLDevice='cpu',
            localVLBackend='vllm-server',
            localVLServerURL='http://127.0.0.1:8118/v1',
            localVLApiModelName='PaddleOCR-VL-1.8-0.9B',
            localVLMaxConcurrency='4',
            localVLUseLayoutDeform=True,
            localVLUseChartRecognition=True,
            localVLUseSealRecognition=True,
            localVLUseOcrForImageBlock=True,
            localVLRestructurePages=True,
            localVLLayoutThreshold='0.45',
            localVLLayoutNMS='true',
            localVLLayoutUnclipRatio='[1.0, 1.2]',
            localVLLayoutMergeMode='large',
            localVLLayoutShapeMode='quad',
            localVLMarkdownIgnoreLabels='header,footer',
            localVLTemperature='0.0',
            localVLTopP='0.95',
            localVLRepetitionPenalty='1.1',
            localVLMaxNewTokens='2048',
            localVLMinPixels='10000',
            localVLMaxPixels='2000000',
            localVLMaxImageEdge='2400',
            vlApiKey='super-secret-vl-key',
        )
        cfg = local_structure.settings(base)
        self.assertEqual(cfg['model'],'PaddleOCR-VL-1.8')
        self.assertEqual(cfg['python'],str(binary))
        self.assertEqual(cfg['cache'],str(cache))
        self.assertEqual(cfg['backend'],'vllm-server')
        self.assertEqual(cfg['maxConcurrency'],4)
        self.assertEqual(cfg['layoutThreshold'],0.45)
        self.assertTrue(cfg['layoutNMS'])
        self.assertEqual(cfg['layoutUnclipRatio'],[1.0,1.2])
        self.assertEqual(cfg['markdownIgnoreLabels'],['header','footer'])
        self.assertEqual(cfg['maxImageEdge'],2400)
        self.assertNotIn('super-secret-vl-key',json.dumps(cfg))
        self.assertEqual(local_structure._detect_postprocess_dir(cfg['cache']),str(post))
        for bad in [
            dict(localVLServerURL=''),
            dict(localVLServerURL='ftp://127.0.0.1:8118/v1'),
            dict(localVLBackend='unknown'),
            dict(localVLMaxConcurrency='0'),
            dict(localVLMaxImageEdge='500'),
            dict(localVLTemperature='3.0'),
            dict(localVLMinPixels='500',localVLMaxPixels='400'),
            dict(localVLLayoutThreshold='1.5'),
        ]:
            with self.assertRaises(ValueError):
                local_structure.settings(dict(base,**bad))

    def test_vl18_local_job_runs_and_preserves_restructured_md_and_failed_outputs(self):
        import vl_worker
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading

        class MockVLLM(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                body = json.dumps({'data':[{'id':'PaddleOCR-VL-1.8-0.9B'}]}).encode('utf8')
                self.send_response(200)
                self.send_header('Content-Type','application/json')
                self.send_header('Content-Length',str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = HTTPServer(('127.0.0.1',0), MockVLLM)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f'http://127.0.0.1:{srv.server_port}/v1'
            self.assertEqual(vl_worker.probe_backend('vllm-server', url, 'PaddleOCR-VL-1.8-0.9B'), ['PaddleOCR-VL-1.8-0.9B'])
            with self.assertRaises(ValueError):
                vl_worker.probe_backend('vllm-server', url, 'Wrong-Model')
        finally:
            srv.shutdown()
            srv.server_close()

        # combine() uses restructured.md when present while preserving per-page JSON coordinates.
        work = self.root/'combine-test'
        parts = work/'local-pages'
        parts.mkdir(parents=True)
        for i in range(2):
            (parts/f'{i}.json').write_text(json.dumps({'page':{'page_index':i,'width':100,'height':100},'markdown':f'page {i}'}),encoding='utf8')
        (parts/'restructured.md').write_text('# Merged Title\n\nMerged table',encoding='utf8')
        local_structure.combine(work, 2, lambda: None)
        self.assertEqual((work/'result.md').read_text(encoding='utf8'),'# Merged Title\n\nMerged table')
        self.assertEqual(len(json.loads((work/'result.json').read_text(encoding='utf8'))),2)

        # High-risk unwarped output fails PDF generation yet preserves md/json paths on the job.
        def fake_unwarped(config, directory, pages, cancel, progress, api_key=''):
            bad = [{'page_index':i,'width':800,'height':1100,'doc_preprocessor_res':{'model_settings':{'use_doc_unwarping':True}},'parsing_res_list':[{'block_label':'text','block_content':'hello','block_bbox':[10,10,100,40]}]} for i in range(pages)]
            (directory/'result.json').write_text(json.dumps(bad),encoding='utf8')
            (directory/'result.md').write_text('# hello',encoding='utf8')
            return dict(device='cpu',reused=False,loadSeconds=0.1)

        vl_values = dict(pdf=str(self.pdf), mode='local', localModel='PaddleOCR-VL-1.8',
                         localVLPython=sys.executable, localVLUseDocUnwarping=True, vlApiKey='secret-not-saved')
        with patch.object(self.engine.model_session,'recognize',side_effect=fake_unwarped):
            job = self.engine.create(vl_values)
            self.assertEqual(job['model'],'PaddleOCR-VL-1.8')
            done = self.finish(job['id'])
            self.assertEqual(done['state'],'failed')
            self.assertIn('扭曲矫正',done['message'])
            self.assertTrue(Path(done['json']).is_file())
            self.assertTrue(Path(done['md']).is_file())
            persisted = (self.engine.directory(done)/'job.json').read_text(encoding='utf8')
            self.assertNotIn('secret-not-saved',persisted)

    def test_vl_service_detects_scripts_diagnoses_docker_and_manages_lifecycle(self):
        from repair.vl_service import VLServiceManager, detect_scripts, _diagnose_failure
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading

        deploy = self.root/'vl-deploy'
        (deploy/'.venv/Scripts').mkdir(parents=True)
        (deploy/'.venv/Scripts/python.exe').touch()
        start_cmd = deploy/('start_vllm_server.cmd' if os.name=='nt' else 'start_vllm_server.sh')
        stop_cmd = deploy/('stop_vllm_server.cmd' if os.name=='nt' else 'stop_vllm_server.sh')
        start_cmd.write_text('@echo off\r\nexit /b 0\r\n' if os.name=='nt' else '#!/bin/sh\nexit 0\n', encoding='utf8')
        stop_cmd.write_text('@echo off\r\nexit /b 0\r\n' if os.name=='nt' else '#!/bin/sh\nexit 0\n', encoding='utf8')

        found_start, found_stop = detect_scripts(str(deploy))
        self.assertEqual(found_start, str(start_cmd))
        self.assertEqual(found_stop, str(stop_cmd))
        self.assertIn('Docker', _diagnose_failure('error during connect: open //./pipe/dockerDesktopLinuxEngine: failed', 1))

        class MockServer(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                body = json.dumps({'data':[{'id':'PaddleOCR-VL-1.8-0.9B'}]}).encode('utf8')
                self.send_response(200)
                self.send_header('Content-Type','application/json')
                self.send_header('Content-Length',str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = HTTPServer(('127.0.0.1', 0), MockServer)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        mgr = VLServiceManager(self.root/'svc-root')
        try:
            cfg = local_structure.service_config(dict(
                localVLPython=str(deploy),
                localVLBackend='vllm-server',
                localVLServerURL=f'http://127.0.0.1:{srv.server_port}/v1',
                localVLApiModelName='PaddleOCR-VL-1.8-0.9B',
            ))
            st = mgr.status(cfg)
            self.assertTrue(st['running'])
            self.assertEqual(st['models'], ['PaddleOCR-VL-1.8-0.9B'])
            self.assertEqual(st['startScript'], str(start_cmd))
            # Unmanaged running server is not stopped by only_if_managed=True.
            self.assertTrue(mgr.stop(cfg, only_if_managed=True)['skipped'])
            self.assertTrue(mgr.stop(cfg, only_if_managed=False)['stopped'])
        finally:
            srv.shutdown()
            srv.server_close()
