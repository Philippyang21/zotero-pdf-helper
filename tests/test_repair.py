"""Offline development tests. These are NOT live PaddleOCR API tests."""
import copy
import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import httpx
import pymupdf as fitz

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'helper'))
from repair.api import OfficialAPI, collect
from repair.engine import Engine
from repair.files import atomic_json, digest
from repair.pdf import generate, inspect, FONT
from repair.schema import normalize


def fixture(root):
    root = Path(root)
    source = root/'scan.pdf'
    rows = []
    with fitz.open() as document:
        for index in range(4):
            with fitz.open() as visual:
                page = visual.new_page(width=400,height=550)
                page.draw_rect(fitz.Rect(15,15,385,535),color=(.1,.3,.5),fill=(.96,.98,1))
                page.insert_font(fontname='CN',fontbuffer=FONT.buffer)
                page.insert_text((35,70),'中文测试 学术文献',fontname='CN',fontsize=16)
                page.insert_text((35,110),'LEFT column',fontsize=12)
                page.insert_text((225,110),'RIGHT column',fontsize=12)
                page.insert_text((35,160),'Table 1 | data 42',fontsize=12)
                image = page.get_pixmap(matrix=fitz.Matrix(1.5,1.5)).tobytes('png')
            page = document.new_page(width=400,height=550)
            page.insert_image(page.rect,stream=image)
            if index==1:
                page.set_rotation(90)
            if index==2:
                page.set_cropbox(fitz.Rect(20,30,380,520))
            if index==3:
                page.set_rotation(270)
            # Coordinates are in each displayed, cropped page image (2x points).
            lines = []
            offset = fitz.Point(page.cropbox.x0,page.cropbox.y0)
            for order,(text,box) in enumerate([
                ('中文测试 学术文献',[35,52,250,76]),
                ('LEFT column',[35,96,150,115]),
                ('RIGHT column',[225,96,350,115]),
                ('Table 1 | data 42',[35,146,200,165])]):
                r=fitz.Rect(box)
                points=[r.tl,r.tr,r.br,r.bl]
                points=[(point-offset)*page.rotation_matrix for point in points]
                # Keep line direction in display space; rotated writing is supported.
                lines.append(dict(text=text,quad=[[p.x*2,p.y*2] for p in points],order=order))
            rows.append(dict(index=index,width=page.rect.width*2,height=page.rect.height*2,lines=lines))
        document.set_metadata({'title':'Offline scan fixture'})
        document[0].add_text_annot((300,180),'Existing annotation')
        document.save(source)
    raw={'schema':'zotero-paddleocr/1','pages':rows}
    atomic_json(root/'scan.json',raw)
    (root/'scan.md').write_text(('中文测试 学术文献\nLEFT column\nRIGHT column\nTable 1 | data 42\n')*4,encoding='utf8')
    return source,raw


def official(raw):
    pages=[]
    for data in raw['pages']:
        pages.append({'prunedResult':{'width':data['width'],'height':data['height'],
            'overall_ocr_res':{'rec_texts':[l['text'] for l in data['lines']],
                               'rec_polys':[l['quad'] for l in data['lines']]},
            'parsing_res_list':[{'block_label':'text','block_content':'中文测试 学术文献',
                                'block_bbox':[0,0,data['width'],data['height']]}]},
            'markdown':{'text':'中文测试 学术文献 LEFT column RIGHT column Table 1 | data 42'}})
    return [{'result':{'layoutParsingResults':pages}}]


class FakeAPI:
    submissions=0
    uncertain=False
    records=[]
    batches={}
    def __init__(self,*args):
        pass
    def submit(self,path,model,batch,options):
        type(self).submissions+=1
        type(self).batches[batch]=[{'jobId':'remote-1','state':'done'}]
        if type(self).uncertain:
            type(self).uncertain=False
            raise httpx.ReadTimeout('intentionally lost response')
        return 'remote-1'
    def batch(self,batch):
        return type(self).batches.get(batch,[])
    def status(self,ident):
        return {'state':'done','resultUrl':{'jsonUrl':'https://results.example/result.jsonl'}}
    def results(self,status):
        return copy.deepcopy(type(self).records)
    def close(self):
        pass


class RepairTests(unittest.TestCase):
    def setUp(self):
        scratch=Path.cwd()/'work'/'test-temp'
        scratch.mkdir(parents=True,exist_ok=True)
        self.temp=tempfile.TemporaryDirectory(dir=scratch)
        self.root=Path(self.temp.name)
        self.pdf,self.raw=fixture(self.root)
        self.md=(self.root/'scan.md').read_text(encoding='utf8')
        FakeAPI.submissions=0
        FakeAPI.uncertain=False
        FakeAPI.records=official(self.raw)
        FakeAPI.batches={}
        self.engines=[]

    def tearDown(self):
        for e in self.engines:
            e.close()
        self.temp.cleanup()

    def engine(self):
        e=Engine(self.root/'data',api_factory=FakeAPI)
        self.engines.append(e)
        e.configure({'token':'fixture-not-real','backupDir':str(self.root/'backups')})
        return e

    def wait(self,e,ident,state='ready'):
        deadline=time.monotonic()+20
        while time.monotonic()<deadline:
            job=e.jobs[ident]
            if job['state']==state and ident not in e.running:
                return job
            if job['state'] in ('failed','paused','cancelled') and ident not in e.running:
                if state!=job['state']:
                    self.fail(str(job))
                return job
            time.sleep(.03)
        self.fail('task timed out')

    def test_unicode_rotation_crop_visual_identity_and_annotations(self):
        output=self.root/'searchable.pdf'
        report=generate(self.pdf,self.raw,self.md,output)
        self.assertEqual(report['inserted'],16)
        with fitz.open(self.pdf) as before,fitz.open(output) as after:
            for old,new in zip(before,after):
                self.assertEqual(old.get_pixmap().samples,new.get_pixmap().samples)
                self.assertIn('中文测试',new.get_text())
                self.assertIn('RIGHT column',new.get_text())
                self.assertEqual(new.rotation,old.rotation)
                self.assertEqual(new.cropbox,old.cropbox)
                # Transform extracted glyph bbox back to display coordinates for selection.
                self.assertTrue(new.search_for('LEFT'))
                for box in new.search_for('中文测试'):
                    self.assertTrue((box & fitz.Rect(0,0,new.cropbox.width,new.cropbox.height)).get_area()>0)
            self.assertEqual(len(list(after[0].annots())),1)
            self.assertEqual(after.metadata['title'],'Offline scan fixture')
            fonts=after[0].get_fonts()
            self.assertTrue(any(after.xref_get_key(f[0],'ToUnicode')[0]=='xref' for f in fonts))

    def test_missing_coordinates_and_bad_page_count_rejected(self):
        bad=copy.deepcopy(self.raw)
        del bad['pages'][0]['width']
        with self.assertRaises(ValueError):
            generate(self.pdf,bad,self.md,self.root/'bad.pdf')
        with self.assertRaises(ValueError):
            normalize(self.raw,3)
        self.assertFalse((self.root/'bad.pdf').exists())

    def test_page_progress_and_cancel_preserve_source(self):
        events=[]
        source_hash=digest(self.pdf)
        generate(self.pdf,self.raw,self.md,self.root/'progress.pdf',progress=lambda *args:events.append(args))
        self.assertEqual([e[1] for e in events if e[0]=='writing'],[0,1,2,3,4])
        self.assertEqual([e[1] for e in events if e[0]=='checking'],[0,1,2,3,4])
        self.assertIn(('saving',0,0),events)
        events.clear()
        with self.assertRaises(InterruptedError):
            generate(self.pdf,self.raw,self.md,self.root/'cancelled.pdf',
                     progress=lambda *args:events.append(args),
                     cancelled=lambda:any(e[0]=='writing' and e[1]>=1 for e in events))
        self.assertFalse((self.root/'cancelled.pdf').exists())
        self.assertEqual(digest(self.pdf),source_hash)

    def test_storage_modes_quota_unknown_and_index_warning(self):
        e=self.engine()
        for mode in ('hidden','archive','import','link'):
            e.configure({'sidecars':mode})
            self.assertEqual(e.config['sidecars'],mode)
        job=e.create(dict(mode='merge',pdf=str(self.pdf),md=str(self.root/'scan.md'),json=str(self.root/'scan.json')))
        ready=self.wait(e,job['id'])
        self.assertEqual(ready['progress']['stage'],'ready')
        self.assertEqual(e.snapshot()['usage'],{})
        self.assertFalse(e.snapshot()['accountQuota']['available'])
        self.assertNotIn('remaining',e.snapshot()['accountQuota'])
        e.commit(job['id'])
        e.acknowledge(job['id'],indexed=False)
        self.assertTrue(e.jobs[job['id']]['indexPending'])
        self.assertEqual(FakeAPI.submissions,0)

    def test_official_adapter_and_block_order(self):
        pages,markdown=collect(FakeAPI.records)
        normalized,warnings=normalize({'result':{'layoutParsingResults':pages}},4,markdown)
        self.assertEqual(len(normalized),4)
        self.assertEqual(normalized[0]['lines'][0]['text'],'中文测试 学术文献')

    def test_vl18_block_quad_seal_chart_and_image_ocr_adapter(self):
        vl_pages=[{
            'width':1000,'height':1400,'page_index':0,
            'model_settings':{'use_ocr_for_image_block':False},
            'parsing_res_list':[
                {'block_label':'doc_title','block_content':'标题文字','block_bbox':[100,100,500,150],
                 'block_quad':[[100,102],[500,98],[501,148],[101,152]]},
                {'block_label':'seal','block_content':'测试公章','block_bbox':[600,100,760,220]},
                {'block_label':'chart','block_content':'<table><tr><td>A</td><td>1</td></tr></table>','block_bbox':[100,300,500,500],
                 'block_polygon_points':[[100,300],[300,295],[500,300],[500,500],[100,500]]},
                {'block_label':'image','block_content':'ignored unless enabled','block_bbox':[100,600,400,800]},
            ],
        }]
        normalized,warnings=normalize(vl_pages,1,'标题文字 测试公章 A 1')
        self.assertEqual([l['text'] for l in normalized[0]['lines']],['标题文字','测试公章','A  1'])
        self.assertEqual(normalized[0]['lines'][0]['quad'],[[100,102],[500,98],[501,148],[101,152]])
        # 5-point polygon falls back cleanly to block_bbox.
        self.assertEqual(normalized[0]['lines'][2]['quad'],[[100,300],[500,300],[500,500],[100,500]])
        self.assertTrue(any('块级定位' in w for w in warnings))
        # When use_ocr_for_image_block is True, recognized image block text is included.
        vl_pages[0]['model_settings']['use_ocr_for_image_block']=True
        normalized_img,_=normalize(vl_pages,1,'标题文字 测试公章 A 1 ignored unless enabled')
        self.assertEqual(len(normalized_img[0]['lines']),4)

    def test_legacy_paddle_result_uses_explicit_pdf_render_scale(self):
        legacy=copy.deepcopy(FakeAPI.records)
        for page in legacy[0]['result']['layoutParsingResults']:
            del page['prunedResult']['width']
            del page['prunedResult']['height']
        # Strict mode remains strict. Thumbnail sizes must never be guessed.
        with self.assertRaises(ValueError):
            generate(self.pdf,legacy,self.md,self.root/'bad-legacy.pdf')
        result=generate(self.pdf,legacy,self.md,self.root/'legacy.pdf',legacy_scale=2)
        self.assertEqual(result['inserted'],16)
        self.assertTrue(any('倍率 2' in w for w in result['warnings']))
        with fitz.open(self.pdf) as source,fitz.open(self.root/'legacy.pdf') as target:
            for before,after in zip(source,target):
                self.assertEqual(before.get_pixmap().samples,after.get_pixmap().samples)
                self.assertIn('中文测试',after.get_text())
        # A wrong scale that pushes coordinates beyond the page still fails.
        with self.assertRaises(ValueError):
            generate(self.pdf,legacy,self.md,self.root/'wrong-scale.pdf',legacy_scale=1)

    def test_legacy_scale_saved_in_merge_job_without_api(self):
        e=self.engine()
        e.configure({'legacyPDFScale':2})
        legacy=copy.deepcopy(FakeAPI.records)
        for page in legacy[0]['result']['layoutParsingResults']:
            del page['prunedResult']['width']
            del page['prunedResult']['height']
        atomic_json(self.root/'legacy.json',legacy)
        job=e.create(dict(mode='merge',pdf=str(self.pdf),md=str(self.root/'scan.md'),json=str(self.root/'legacy.json')))
        self.wait(e,job['id'])
        self.assertEqual(e.jobs[job['id']]['legacyPDFScale'],2)
        self.assertEqual(FakeAPI.submissions,0)

    def test_merge_zero_network_commit_restore_and_dedup(self):
        e=self.engine()
        with patch.object(FakeAPI,'submit',side_effect=AssertionError('merge must never submit')):
            original=digest(self.pdf)
            job=e.create(dict(mode='merge',pdf=str(self.pdf),md=str(self.root/'scan.md'),json=str(self.root/'scan.json')))
            job=self.wait(e,job['id'])
            e.commit(job['id'])
            self.assertNotEqual(digest(self.pdf),original)
            self.assertEqual(digest(job['backup']),original)
            e.acknowledge(job['id'])
            again=e.create(dict(mode='merge',pdf=str(self.pdf),md=str(self.root/'scan.md'),json=str(self.root/'scan.json')))
            self.assertEqual(again['id'],job['id'])
            e.restore(self.pdf)
            self.assertEqual(digest(self.pdf),original)
            regenerated=e.create(dict(mode='merge',pdf=str(self.pdf),md=str(self.root/'scan.md'),json=str(self.root/'scan.json')))
            self.assertEqual(regenerated['id'],job['id'])
            self.wait(e,regenerated['id'])
            e.commit(regenerated['id'])
            self.assertNotEqual(digest(self.pdf),original)

    def test_complete_ocr_cache_can_be_reused_without_token(self):
        e=self.engine()
        job=e.create(dict(mode='ocr',pdf=str(self.pdf)))
        self.wait(e,job['id'])
        duplicate=self.root/'cached-without-key.pdf'
        shutil.copyfile(self.pdf,duplicate)
        e.configure({'token':''})
        other=e.create(dict(mode='ocr',pdf=str(duplicate)))
        self.wait(e,other['id'])
        self.assertEqual(FakeAPI.submissions,1)

    def test_shutdown_pauses_and_restart_auto_resumes(self):
        e=self.engine()
        started=__import__('threading').Event()
        def interrupted_generation(*args,**kwargs):
            started.set()
            while not e.stopping:
                time.sleep(.01)
            raise InterruptedError()
        with patch('repair.engine.generate',interrupted_generation):
            job=e.create(dict(mode='merge',pdf=str(self.pdf),md=str(self.root/'scan.md'),json=str(self.root/'scan.json')))
            self.assertTrue(started.wait(3))
            e.close()
            self.engines.remove(e)
        self.assertTrue(e.jobs[job['id']]['recoverable'])
        self.assertEqual(e.jobs[job['id']]['state'],'paused')
        recovered=self.engine()
        self.wait(recovered,job['id'])
        self.assertEqual(FakeAPI.submissions,0)

    def test_daily_threshold_pauses_without_submission(self):
        e=self.engine()
        e.configure({'dailyThreshold':1})
        job=e.create(dict(mode='ocr',pdf=str(self.pdf)))
        self.wait(e,job['id'],'paused')
        self.assertEqual(FakeAPI.submissions,0)

    def test_changed_source_cannot_be_overwritten(self):
        e=self.engine()
        job=e.create(dict(mode='merge',pdf=str(self.pdf),md=str(self.root/'scan.md'),json=str(self.root/'scan.json')))
        self.wait(e,job['id'])
        with open(self.pdf,'ab') as f:
            f.write(b'\n%external edit')
        edited=digest(self.pdf)
        with self.assertRaises(ValueError):
            e.commit(job['id'])
        self.assertEqual(digest(self.pdf),edited)

    def test_uncertain_submit_restart_recovers_without_repost(self):
        e=self.engine()
        FakeAPI.uncertain=True
        job=e.create(dict(mode='ocr',pdf=str(self.pdf)))
        self.wait(e,job['id'],'paused')
        self.assertEqual(FakeAPI.submissions,1)
        e.close()
        self.engines.remove(e)
        recovered=self.engine()
        recovered.resume(job['id'])
        self.wait(recovered,job['id'])
        self.assertEqual(FakeAPI.submissions,1)
        self.assertEqual(recovered.jobs[job['id']]['parts'][0]['remoteID'],'remote-1')

    def test_cache_reused_by_duplicate_attachment(self):
        e=self.engine()
        job=e.create(dict(mode='ocr',pdf=str(self.pdf)))
        self.wait(e,job['id'])
        duplicate=self.root/'other.pdf'
        shutil.copyfile(self.pdf,duplicate)
        other=e.create(dict(mode='ocr',pdf=str(duplicate)))
        self.wait(e,other['id'])
        self.assertEqual(FakeAPI.submissions,1)
        self.assertTrue(e.jobs[other['id']]['reused'])

    def test_uncertain_missing_batch_never_reposts(self):
        e=self.engine()
        FakeAPI.uncertain=True
        job=e.create(dict(mode='ocr',pdf=str(self.pdf)))
        self.wait(e,job['id'],'paused')
        FakeAPI.batches={}
        e.resume(job['id'])
        self.wait(e,job['id'],'paused')
        self.assertEqual(FakeAPI.submissions,1)

    def test_split_is_contiguous_without_repeated_pages(self):
        e=self.engine()
        e.config['concurrency']=1
        with patch.object(e,'schedule'):
            job=e.create(dict(mode='ocr',pdf=str(self.pdf)))
        with patch('repair.engine.MAX_PAGES',2):
            e._split(e.jobs[job['id']])
        parts=e.jobs[job['id']]['parts']
        self.assertEqual([(p['start'],p['end']) for p in parts],[(0,2),(2,4)])
        self.assertEqual(sum(inspect(p['path'])['pages'] for p in parts),4)

    def test_http_protocol_and_download_does_not_leak_token(self):
        calls=[]
        def transport(request):
            calls.append(request)
            if request.method=='POST':
                self.assertIn(b'name="optionalPayload"',request.content)
                self.assertIn(b'name="batchId"',request.content)
                return httpx.Response(200,json={'code':0,'data':{'jobId':'official-shape'}})
            if request.url.host=='results.example':
                self.assertNotIn('Authorization',request.headers)
                return httpx.Response(200,text=json.dumps(FakeAPI.records[0]))
            return httpx.Response(200,json={'code':0,'data':{'state':'done','resultUrl':{'jsonUrl':'https://results.example/a'}}})
        api=OfficialAPI('https://paddleocr.aistudio-app.com','secret-for-test',httpx.MockTransport(transport))
        self.assertEqual(api.submit(self.pdf,'PP-StructureV3','batch',{}),'official-shape')
        self.assertEqual(len(api.results(api.status('official-shape'))),1)
        self.assertEqual(len(calls),3)
        api.close()

    def _make_scan_pdf(self, target, draw_fn, width=600, height=840):
        # Render drawn shapes/text to a raster image and re-embed as a pure scan PDF.
        with fitz.open() as src:
            p = src.new_page(width=width, height=height)
            p.insert_font(fontname='TestCJK', fontbuffer=fitz.Font('cjk').buffer)
            draw_fn(p)
            pm = p.get_pixmap(dpi=144)
        with fitz.open() as scan:
            p = scan.new_page(width=width, height=height)
            p.insert_image(p.rect, stream=pm.tobytes('png'))
            scan.save(target)

    def test_vl18_pixel_alignment_splits_multiline_indent_short_tail_and_table(self):
        scan_pdf = self.root / 'vl-scan.pdf'
        l1 = '第一行缩进中文测试文本段落演示'
        l2 = '第二行顶格完整长度中文测试段落内容演示文本'
        l3 = '末行短尾。'
        def draw(p):
            p.insert_text((90, 120), l1, fontsize=16, fontname='TestCJK', color=(0, 0, 0))
            p.insert_text((60, 152), l2, fontsize=16, fontname='TestCJK', color=(0, 0, 0))
            p.insert_text((60, 184), l3, fontsize=16, fontname='TestCJK', color=(0, 0, 0))
            # Draw a 3x3 bordered table at (60, 260, 510, 380)
            for r in range(4):
                y = 260 + r * 40
                p.draw_line((60, y), (510, y), color=(0, 0, 0), width=1.2)
            for c in range(4):
                x = 60 + c * 150
                p.draw_line((x, 260), (x, 380), color=(0, 0, 0), width=1.2)
            cells = [['模型', '精度', '备注'], ['V3', '高', '行级'], ['VL18', '优', '块级']]
            for r, row in enumerate(cells):
                for c, txt in enumerate(row):
                    p.insert_text((72 + c * 150, 286 + r * 40), txt, fontsize=14, fontname='TestCJK', color=(0, 0, 0))
        self._make_scan_pdf(scan_pdf, draw)

        vl_raw = [{
            'width': 1200, 'height': 1680, 'page_index': 0,
            'parsing_res_list': [
                {'block_label': 'text', 'block_content': l1 + l2 + l3, 'block_bbox': [110, 195, 860, 395]},
                {'block_label': 'table',
                 'block_content': '<table><tr><td>模型</td><td>精度</td><td>备注</td></tr><tr><td>V3</td><td>高</td><td>行级</td></tr><tr><td>VL18</td><td>优</td><td>块级</td></tr></table>',
                 'block_bbox': [120, 520, 1020, 760]},
            ],
        }]
        out_pixel = self.root / 'vl-pixel.pdf'
        res_pixel = generate(scan_pdf, vl_raw, l1 + l2 + l3, out_pixel, align_mode='pixel')
        self.assertEqual(res_pixel['inserted'], 12)  # 3 paragraph lines + 9 table cells
        self.assertFalse(any('块级定位' in w for w in res_pixel['warnings']))

        with fitz.open(scan_pdf) as before, fitz.open(out_pixel) as after:
            self.assertEqual(before[0].get_pixmap().samples, after[0].get_pixmap().samples)
            r1 = after[0].search_for('缩进中文')
            r2 = after[0].search_for('第二行顶格')
            r3 = after[0].search_for('末行短尾')
            self.assertTrue(r1 and r2 and r3)
            # Distinct vertical bands in reading order
            self.assertLess(r1[0].y1, r2[0].y0 + 4)
            self.assertLess(r2[0].y1, r3[0].y0 + 4)
            # First line starts indented right of line 2; short tail ends left of full line 2
            line1_start = after[0].search_for('第一行')[0]
            line2_end = after[0].search_for('演示文本')[0]
            self.assertGreater(line1_start.x0, r2[0].x0 + 12)
            self.assertLess(r3[0].x1, line2_end.x1 - 80)
            # Table cells occupy distinct row/column positions
            c_v3 = after[0].search_for('V3')[0]
            c_vl = after[0].search_for('VL18')[0]
            c_note = after[0].search_for('块级')[0]
            self.assertLess(c_v3.y1, c_vl.y0 + 6)
            self.assertGreater(c_note.x0, c_vl.x1 + 50)

        out_off = self.root / 'vl-off.pdf'
        res_off = generate(scan_pdf, vl_raw, l1 + l2 + l3, out_off, align_mode='off')
        self.assertEqual(res_off['inserted'], 2)

    def test_vl18_vertical_classical_chinese_and_dark_background_fallback(self):
        scan_pdf = self.root / 'vl-vertical.pdf'
        cols = ['天地玄黄宇宙洪荒', '日月盈昃辰宿列张', '寒来暑往秋收冬藏']
        def draw(p):
            # 3 classical vertical columns ordered right-to-left with clear column spacing
            xs = [460, 405, 350]
            for cx, col in zip(xs, cols):
                for idx, ch in enumerate(col):
                    p.insert_text((cx, 100 + idx * 24), ch, fontsize=18, fontname='TestCJK', color=(0, 0, 0))
            # Solid dark noisy block to exercise geometric line-wrap fallback
            p.draw_rect(fitz.Rect(60, 420, 460, 520), color=(0.1, 0.1, 0.1), fill=(0.1, 0.1, 0.1))
        self._make_scan_pdf(scan_pdf, draw)

        fallback_text = '这是一段在极暗底纹上需要几何折行兜底的中文段落文字内容演示。' * 2
        vl_raw = [{
            'width': 1200, 'height': 1680, 'page_index': 0,
            'parsing_res_list': [
                {'block_label': 'text', 'block_content': ''.join(cols), 'block_bbox': [680, 155, 975, 600]},
                {'block_label': 'text', 'block_content': fallback_text, 'block_bbox': [120, 840, 920, 1040]},
            ],
        }]
        out_pdf = self.root / 'vl-vertical-out.pdf'
        res = generate(scan_pdf, vl_raw, ''.join(cols) + fallback_text, out_pdf, align_mode='pixel')
        self.assertGreaterEqual(res['inserted'], 5)  # 3 vertical columns + >=2 fallback lines
        with fitz.open(out_pdf) as doc:
            extracted = doc[0].get_text()
            self.assertIn('天地玄黄', extracted)
            self.assertIn('寒来暑往', extracted)
            self.assertIn('几何折行', extracted)
            # First column (rightmost) sits right of third column (leftmost)
            r_first = doc[0].search_for('天地')[0]
            r_third = doc[0].search_for('寒来')[0]
            self.assertGreater(r_first.x0, r_third.x1)
            # Verify top-to-bottom ordering and exact in-band coordinates for every column
            for top_word, bot_word in [('天地', '玄黄'), ('玄黄', '宇宙'), ('宇宙', '洪荒'), ('日月', '列张'), ('寒来', '冬藏')]:
                tops = doc[0].search_for(top_word)
                bots = doc[0].search_for(bot_word)
                self.assertTrue(tops and bots, f'Missing {top_word} or {bot_word}')
                rt, rb = tops[0], bots[0]
                self.assertLessEqual(rt.y1, rb.y0 + 2)
                for r in (rt, rb):
                    self.assertGreaterEqual(r.y0, 70)
                    self.assertLessEqual(r.y1, 300)
                    self.assertGreaterEqual(r.x0, 335)
                    self.assertLessEqual(r.x1, 495)

    def test_vl18_vertical_with_ruling_lines_border_and_short_title(self):
        scan_pdf = self.root / 'vl-ruled-vertical.pdf'
        cols = ['子曰学而时习之', '不亦说乎有朋自', '远方来不亦乐乎']
        def draw(p):
            # Horizontal top/bottom frame borders
            p.draw_line((315, 76), (510, 76), color=(0, 0, 0), width=2.0)
            p.draw_line((315, 290), (510, 290), color=(0, 0, 0), width=2.0)
            # 4 vertical ruling lines (乌丝栏) surrounding 3 columns
            for lx in (315, 380, 445, 510):
                p.draw_line((lx, 76), (lx, 290), color=(0, 0, 0), width=1.6)
            col_centers = [466, 401, 336]
            for cx, col in zip(col_centers, cols):
                for idx, ch in enumerate(col):
                    p.insert_text((cx, 108 + idx * 26), ch, fontsize=18, fontname='TestCJK', color=(0, 0, 0))
            # Short 2-character vertical title
            p.insert_text((535, 110), '卷', fontsize=20, fontname='TestCJK', color=(0, 0, 0))
            p.insert_text((535, 138), '一', fontsize=20, fontname='TestCJK', color=(0, 0, 0))
        self._make_scan_pdf(scan_pdf, draw)

        vl_raw = [{
            'width': 1200, 'height': 1680, 'page_index': 0,
            'parsing_res_list': [
                {'block_label': 'text', 'block_content': ''.join(cols), 'block_bbox': [626, 148, 1024, 584]},
                {'block_label': 'vertical_text', 'block_content': '卷一', 'block_bbox': [1062, 175, 1120, 300]},
            ],
        }]
        out_pdf = self.root / 'vl-ruled-vertical-out.pdf'
        res = generate(scan_pdf, vl_raw, ''.join(cols) + '卷一', out_pdf, align_mode='pixel')
        self.assertEqual(res['inserted'], 4)  # 3 columns + 1 short vertical title
        with fitz.open(out_pdf) as doc:
            page = doc[0]
            for top_word, bot_word, x_lo, x_hi in [
                ('子曰', '习之', 445, 510),
                ('不亦', '朋自', 380, 445),
                ('远方', '乐乎', 315, 380),
            ]:
                rt = page.search_for(top_word)[0]
                rb = page.search_for(bot_word)[0]
                self.assertLess(rt.y1, rb.y0 + 2)
                self.assertGreaterEqual(rt.x0, x_lo - 4)
                self.assertLessEqual(rt.x1, x_hi + 4)
                self.assertGreaterEqual(rt.y0, 72)
                self.assertLessEqual(rb.y1, 294)
            r_juan = page.search_for('卷')[0]
            r_yi = page.search_for('一')[0]
            self.assertLess(r_juan.y1, r_yi.y0 + 2)

    def test_vl18_det_vertical_alignment_weighted_and_exact_coords(self):
        scan_pdf = self.root / 'vl-det-vertical.pdf'
        cols = ['天地玄黄宇宙洪荒', '日月盈昃辰宿列张', '寒来暑往秋收冬藏']
        def draw(p):
            for cx, col in zip([460, 405, 350], cols):
                for idx, ch in enumerate(col):
                    p.insert_text((cx, 100 + idx * 24), ch, fontsize=18, fontname='TestCJK', color=(0, 0, 0))
        self._make_scan_pdf(scan_pdf, draw)

        vl_raw = [{
            'width': 1200, 'height': 1680, 'page_index': 0,
            'parsing_res_list': [
                {'block_label': 'text', 'block_content': ''.join(cols), 'block_bbox': [680, 155, 975, 600]},
            ],
        }]
        # 3 tall vertical columns + 4 tiny square punctuation boxes inside the block
        det_pages = {'pages': [{
            'index': 0, 'width': 600, 'height': 840,
            'polys': [
                [[348, 82], [372, 82], [372, 274], [348, 274]],
                [[458, 82], [482, 82], [482, 274], [458, 274]],
                [[403, 82], [427, 82], [427, 274], [403, 274]],
                [[372, 120], [380, 120], [380, 128], [372, 128]],
                [[427, 150], [435, 150], [435, 158], [427, 158]],
                [[482, 180], [490, 180], [490, 188], [482, 188]],
                [[372, 210], [380, 210], [380, 218], [372, 218]],
            ],
        }]}
        out_pdf = self.root / 'vl-det-vertical-out.pdf'
        generate(scan_pdf, vl_raw, ''.join(cols), out_pdf, align_mode='det', det_pages=det_pages)
        with fitz.open(out_pdf) as doc:
            page = doc[0]
            rt = page.search_for('天地')[0]
            rb = page.search_for('洪荒')[0]
            r_mid = page.search_for('日月')[0]
            r_left = page.search_for('寒来')[0]
            self.assertLess(rt.y1, rb.y0)
            self.assertGreater(rt.x0, r_mid.x1)
            self.assertGreater(r_mid.x0, r_left.x1)
            self.assertGreaterEqual(rt.y0, 80)
            self.assertLessEqual(rb.y1, 276)

    def test_structure_v3_vertical_overall_ocr_res_orientation_and_order(self):
        scan_pdf = self.root / 'v3-vertical.pdf'
        col1, col2, col3 = '天地玄黄宇宙', '日月盈昃辰宿', '寒来暑往秋收'
        def draw(p):
            for cx, col in zip([460, 405, 350], [col1, col2, col3]):
                for idx, ch in enumerate(col):
                    p.insert_text((cx, 100 + idx * 24), ch, fontsize=18, fontname='TestCJK', color=(0, 0, 0))
        self._make_scan_pdf(scan_pdf, draw)

        # Scrambled order with standard top-left image rec_polys (tl->tr narrow, tl->bl tall)
        v3_raw = [{
            'width': 600, 'height': 840, 'page_index': 0,
            'parsing_res_list': [
                {'block_label': 'text', 'block_bbox': [340, 75, 490, 260]},
            ],
            'overall_ocr_res': {
                'rec_texts': [col3, col1, col2],
                'rec_polys': [
                    [[348, 82], [372, 82], [372, 240], [348, 240]],
                    [[458, 82], [482, 82], [482, 240], [458, 240]],
                    [[403, 82], [427, 82], [427, 240], [403, 240]],
                ],
            },
        }]
        out_pdf = self.root / 'v3-vertical-out.pdf'
        res = generate(scan_pdf, v3_raw, col1 + col2 + col3, out_pdf, align_mode='pixel')
        self.assertEqual(res['inserted'], 3)
        with fitz.open(out_pdf) as doc:
            page = doc[0]
            text = page.get_text()
            self.assertLess(text.index(col1), text.index(col2))
            self.assertLess(text.index(col2), text.index(col3))
            for top_word, bot_word, x_lo, x_hi in [
                ('天地', '宇宙', 456, 484),
                ('日月', '辰宿', 401, 429),
                ('寒来', '秋收', 346, 374),
            ]:
                rt = page.search_for(top_word)[0]
                rb = page.search_for(bot_word)[0]
                self.assertLess(rt.y1, rb.y0)
                self.assertGreaterEqual(rt.x0, x_lo)
                self.assertLessEqual(rt.x1, x_hi)
                self.assertGreaterEqual(rt.y0, 80)
                self.assertLessEqual(rb.y1, 242)

    def test_rotated_page_vertical_and_horizontal_display_coords(self):
        for rot in (90, 270):
            src = self.root / f'rot-{rot}.pdf'
            out = self.root / f'rot-{rot}-out.pdf'
            with fitz.open() as doc:
                p = doc.new_page(width=400, height=600)
                p.set_rotation(rot)
                doc.save(src)
            # In display space (600x400), horizontal at [50,80,250,100], vertical at [300,80,320,280]
            raw = {
                'schema': 'zotero-paddleocr/1',
                'pages': [{
                    'index': 0, 'width': 600, 'height': 400, 'space': 'display',
                    'lines': [
                        {'text': '横排测试', 'quad': [[50, 80], [250, 80], [250, 100], [50, 100]], 'order': 0},
                        {'text': '天地玄黄', 'quad': [[320, 80], [320, 280], [300, 280], [300, 80]], 'order': 1},
                    ],
                }],
            }
            generate(src, raw, '横排测试天地玄黄', out)
            with fitz.open(out) as doc:
                page = doc[0]
                rh = page.search_for('横排测试')[0] * page.rotation_matrix
                rt = page.search_for('天')[0] * page.rotation_matrix
                rb = page.search_for('黄')[0] * page.rotation_matrix
                for got, exp in [
                    (rh, fitz.Rect(50, 80, 250, 100)),
                    (rt, fitz.Rect(300, 80, 320, 130)),
                    (rb, fitz.Rect(300, 230, 320, 280)),
                ]:
                    self.assertAlmostEqual(got.x0, exp.x0, delta=1.5)
                    self.assertAlmostEqual(got.y0, exp.y0, delta=1.5)
                    self.assertAlmostEqual(got.x1, exp.x1, delta=1.5)
                    self.assertAlmostEqual(got.y1, exp.y1, delta=1.5)

    def test_vl18_det_alignment_and_graceful_fallback_in_engine(self):
        scan_pdf = self.root / 'vl-det.pdf'
        def draw(p):
            p.insert_text((60, 120), '神经行检测试第一行', fontsize=16, fontname='TestCJK', color=(0, 0, 0))
            p.insert_text((60, 160), '神经行检测试第二行', fontsize=16, fontname='TestCJK', color=(0, 0, 0))
        self._make_scan_pdf(scan_pdf, draw)

        vl_raw = [{
            'width': 1200, 'height': 1680, 'page_index': 0,
            'parsing_res_list': [
                {'block_label': 'text', 'block_content': '神经行检测试第一行神经行检测试第二行', 'block_bbox': [100, 190, 620, 360]},
            ],
        }]
        det_pages = {'pages': [{
            'index': 0, 'width': 600, 'height': 840,
            'polys': [
                [[58, 104], [220, 104], [220, 124], [58, 124]],
                [[58, 144], [220, 144], [220, 164], [58, 164]],
            ],
        }]}
        out_det = self.root / 'vl-det-out.pdf'
        res_det = generate(scan_pdf, vl_raw, '神经行检测试第一行神经行检测试第二行', out_det,
                           align_mode='det', det_pages=det_pages)
        self.assertEqual(res_det['inserted'], 2)
        with fitz.open(out_det) as doc:
            h1 = doc[0].search_for('第一行')[0]
            h2 = doc[0].search_for('第二行')[0]
            self.assertLess(h1.y1, h2.y0)

        # Engine with vlAlignMode='det' and no local PaddleOCR falls back cleanly to pixel without failing.
        json_path = self.root / 'vl-det.json'
        md_path = self.root / 'vl-det.md'
        atomic_json(json_path, vl_raw)
        md_path.write_text('神经行检测试第一行神经行检测试第二行', encoding='utf8')
        e = self.engine()
        e.configure({'vlAlignMode': 'det'})
        job = e.create(dict(mode='merge', pdf=str(scan_pdf), json=str(json_path), md=str(md_path)))
        done = self.wait(e, job['id'])
        self.assertEqual(done['state'], 'ready')
        self.assertEqual(done['report']['inserted'], 2)
        self.assertTrue(any('自动回退为像素投影' in w for w in done['report']['warnings']))
        # Changing vlAlignMode creates a new local merge regeneration without API submission.
        e.configure({'vlAlignMode': 'off'})
        job_off = e.create(dict(mode='merge', pdf=str(scan_pdf), json=str(json_path), md=str(md_path)))
        self.assertNotEqual(job_off['id'], job['id'])
        done_off = self.wait(e, job_off['id'])
        self.assertEqual(done_off['report']['inserted'], 1)
        self.assertEqual(FakeAPI.submissions, 0)


if __name__=='__main__':
    unittest.main(verbosity=2)
