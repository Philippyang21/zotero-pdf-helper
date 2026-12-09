'use strict';
var pocrPrefAttempts=0;
function pocrBindPrefs(){
  const root=document.getElementById('pocr-preferences');
  if(!root){if(++pocrPrefAttempts<100)setTimeout(pocrBindPrefs,50);return;}
  if(root.dataset.bound)return;root.dataset.bound='1';
  const app=Zotero.PaddleOCRRepair,el=id=>document.getElementById(id);
  const links=[...root.querySelectorAll('[data-page-target]')],pages=[...root.querySelectorAll('[data-settings-page]')];
  function showPage(name){
    const link=links.find(node=>node.dataset.pageTarget===name);if(!link)return;
    for(const page of pages)page.hidden=page.dataset.settingsPage!==name;
    for(const group of root.querySelectorAll('[data-settings-group]'))group.hidden=group.dataset.settingsGroup!==link.dataset.pageGroup;
    for(const other of links){if(other===link)other.setAttribute('aria-current','page');else other.removeAttribute('aria-current');}
    link.closest('details').open=true;el('pocr-settings-location').textContent=link.dataset.pageLabel;
  }
  root.pocrShowPage=showPage;
  for(const link of links)link.addEventListener('click',()=>showPage(link.dataset.pageTarget));
  showPage('text');
  const localV3Keys=['localPython','localDevice','localCache','localConfig','localFormula'];
  const localVLKeys=[
    'localVLPython','localVLDevice','localVLCache','localVLConfig',
    'localVLBackend','localVLServerURL','localVLApiModelName','localVLMaxConcurrency',
    'localVLStartScript','localVLStopScript','localVLAutoStartService','localVLAutoStopService','localVLUseQueues',
    'localVLUseLayoutDetection','localVLUseLayoutDeform','localVLUseChartRecognition','localVLUseSealRecognition',
    'localVLUseOcrForImageBlock','localVLMergeLayoutBlocks','localVLFormatBlockContent','localVLPromptLabel',
    'localVLRestructurePages','localVLMergeTables','localVLRelevelTitles','localVLConcatenatePages',
    'localVLUseDocOrientation','localVLUseDocUnwarping',
    'localVLLayoutThreshold','localVLLayoutNMS','localVLLayoutUnclipRatio','localVLLayoutMergeMode','localVLLayoutShapeMode',
    'localVLLayoutDeformConfThresh','localVLLayoutDeformMinRoll','localVLLayoutDeformMinShear','localVLLayoutDeformMinKeystone',
    'localVLMarkdownIgnoreLabels','localVLTemperature','localVLTopP','localVLRepetitionPenalty',
    'localVLMaxNewTokens','localVLMinPixels','localVLMaxPixels','localVLMaxImageEdge'
  ];
  const localKeys=['localModel',...localV3Keys,...localVLKeys];
  const checkboxes=new Set([
    'autoReplace','localEnabled','localFormula','localKeepModel',
    'localVLAutoStartService','localVLAutoStopService',
    'localVLUseQueues','localVLUseLayoutDetection','localVLUseLayoutDeform','localVLUseChartRecognition',
    'localVLUseSealRecognition','localVLUseOcrForImageBlock','localVLMergeLayoutBlocks','localVLFormatBlockContent',
    'localVLRestructurePages','localVLMergeTables','localVLRelevelTitles','localVLConcatenatePages',
    'localVLUseDocOrientation','localVLUseDocUnwarping'
  ]);
  const fields=['localEnabled','localKeepModel',...localKeys,'baseURL','model','dailyThreshold','concurrency','partConcurrency','autoReplace','backupDir','sidecars','pythonPath','legacyPDFScale','vlAlignMode'];
  for(const key of fields){
    const field=el('pocr-'+key);if(!field)continue;
    let value=app.pref(key);
    if(key==='model'&&['PaddleOCR-VL','PaddleOCR-VL-1.5','PaddleOCR-VL-1.6'].includes(value)){
      value='PaddleOCR-VL-1.8';app.setPref('model',value);
    }
    if(key==='localModel'&&value!=='PaddleOCR-VL-1.8')value='PP-StructureV3';
    if(key==='vlAlignMode'&&!['pixel','det','off'].includes(value))value='pixel';
    if(checkboxes.has(key))field.checked=!!value;else field.value=value??'';
  }
  const vlPresets={
    book:{
      desc:'关闭歪斜矫正、图表和印章识别，开启多页 Markdown 重构（跨页表合并 + 标题重排）。适合绝大多数平整扫描书与期刊，速度最快、排版最稳。',
      values:{localVLUseLayoutDeform:false,localVLUseChartRecognition:false,localVLUseSealRecognition:false,localVLRestructurePages:true,localVLMergeTables:true,localVLRelevelTitles:true,localVLConcatenatePages:false}
    },
    skewed:{
      desc:'开启歪斜与翻拍矫正（保留原图精确坐标），同时保留多页 Markdown 重构。适合手机拍摄书页、扫描偏斜或轻微变形的影印件。',
      values:{localVLUseLayoutDeform:true,localVLUseChartRecognition:false,localVLUseSealRecognition:false,localVLRestructurePages:true,localVLMergeTables:true,localVLRelevelTitles:true,localVLConcatenatePages:false}
    },
    academic:{
      desc:'开启图表转表格与印章文字识别，同时保留多页 Markdown 重构。适合社科统计图表文献、档案公文及带藏书印的古籍。',
      values:{localVLUseLayoutDeform:false,localVLUseChartRecognition:true,localVLUseSealRecognition:true,localVLRestructurePages:true,localVLMergeTables:true,localVLRelevelTitles:true,localVLConcatenatePages:false}
    }
  };
  const vlPresetKeys=Object.keys(vlPresets.book.values);
  const detectVLPreset=()=>{
    for(const [name,spec] of Object.entries(vlPresets)){
      if(vlPresetKeys.every(k=>!!el('pocr-'+k)?.checked===spec.values[k]))return name;
    }
    return 'custom';
  };
  const renderVLPresetDesc=()=>{
    const sel=el('pocr-localVLPreset'),desc=el('pocr-vl-preset-description');
    if(!sel||!desc)return;
    desc.textContent=vlPresets[sel.value]?.desc || '当前为自定义组合；改动下方任意开关都会自动切到这里并保留你的选择。';
  };
  if(el('pocr-localVLPreset')){
    const matched=detectVLPreset();
    el('pocr-localVLPreset').value=matched;
    app.setPref('localVLPreset',matched);
    renderVLPresetDesc();
  }
  const alignHelpMap={
    pixel:'零依赖方案：用本机 PyMuPDF 扫描原页像素墨迹切分行（约 0.03 秒/页，不占显存），云端与本机 VL-1.8 均可直接用；遇扫描倾斜、底纹或密集排版时精度略低于神经网络检测。',
    det:'高精度方案（推荐有本机 PaddleOCR 环境时开启）：调用本机文字行检测模型精确定位每一行真实四点框，优先使用 GPU 批量加速（约 0.14 秒/页，检测完立即释放显存；显存不足或无显卡时自动退回 CPU）；未装本机 PaddleOCR 时自动安全回退像素对齐。',
    off:'关闭对齐：按 VL-1.8 原始段落块写入文字层（与 0.1.21 相同）；鼠标选区可能一次选中整段，不建议日常阅读使用。'
  };
  const updateAlignHelp=()=>{
    const sel=el('pocr-vlAlignMode'),box=el('pocr-vl-align-help');
    if(sel&&box)box.textContent=alignHelpMap[sel.value]||alignHelpMap.pixel;
  };
  el('pocr-vlAlignMode')?.addEventListener('change',updateAlignHelp);
  updateAlignHelp();
  const updateBackend=()=>{
    el('pocr-local-fields').hidden=!el('pocr-localEnabled').checked;
    const isVL=el('pocr-localModel').value==='PaddleOCR-VL-1.8';
    el('pocr-local-v3-panel').hidden=isVL;
    el('pocr-local-vl-panel').hidden=!isVL;
    el('pocr-local-vl-server-fields').hidden=!isVL||el('pocr-localVLBackend').value==='native';
    const noLayout=!el('pocr-localVLUseLayoutDetection').checked;
    el('pocr-vl-nolayout-warn').hidden=!noLayout;
    el('pocr-vl-prompt-field').hidden=!noLayout;
    el('pocr-vl-restructure-fields').hidden=!el('pocr-localVLRestructurePages').checked;
  };
  for(const id of ['pocr-localEnabled','pocr-localModel','pocr-localVLBackend','pocr-localVLUseLayoutDetection','pocr-localVLRestructurePages'])
    el(id).addEventListener('change',updateBackend);
  updateBackend();
  const bindFolderBrowse=(btnId,inputId,title)=>{
    el(btnId).addEventListener('click',()=>action(async()=>{
      const {FilePicker}=ChromeUtils.importESModule('chrome://zotero/content/modules/filePicker.mjs');
      const picker=new FilePicker();picker.init(window,title,picker.modeGetFolder);
      if(await picker.show()===picker.returnOK){
        el(inputId).value=picker.file;
        el(inputId).dispatchEvent(new Event('input',{bubbles:true}));
      }
    })());
  };
  bindFolderBrowse('pocr-local-browse','pocr-localPython','选择 PP-StructureV3 部署目录或 Python 环境目录');
  bindFolderBrowse('pocr-local-vl-browse','pocr-localVLPython','选择 PaddleOCR-VL-1.8 部署目录或 Python 环境目录');
  el('pocr-local-check').addEventListener('click',async()=>{
    const button=el('pocr-local-check'),state=el('pocr-local-state');
    button.disabled=true;state.textContent='正在检测本地环境…';
    try {
      const values=Object.fromEntries(localKeys.map(k=>[k,checkboxes.has(k) ? el('pocr-'+k).checked : el('pocr-'+k).value.trim()]));
      const isVL=values.localModel==='PaddleOCR-VL-1.8';
      if(isVL){
        if(!values.localVLPython)throw new Error('请先选择 PaddleOCR-VL-1.8 部署目录或输入 Python 路径。');
        if(values.localVLBackend!=='native'&&!values.localVLServerURL)throw new Error('已选择外部推理后端，请先填写加速服务地址（如 http://127.0.0.1:8118/v1）。');
        const typedKey=el('pocr-localVLApiKey').value.trim();
        values.vlApiKey=typedKey || await app.vlApiKey();
      } else if(!values.localPython){
        throw new Error('请先选择部署目录或输入模型环境的 Python 路径。');
      }
      await app.ensure();
      const info=await app.request('POST','/local/check',values,100000);
      if(isVL){
        const backendNote=info.backend==='native' ? '原生推理' : info.backend+(info.models?.length ? '（在线模型：'+info.models.join(', ')+'）' : '（服务连通）');
        const postNote=info.postprocessReady ? '；离线多页后处理包已就绪' : '';
        state.textContent='已载入 PaddleOCR '+info.version+'（VL-1.8），设备 '+info.device+'，后端 '+backendNote+postNote+'。';
      } else {
        state.textContent='已载入 PaddleOCR '+info.version+'，设备 '+info.device+'。可直接识别 PDF；首次识别时加载模型权重。';
      }
    } catch(e){state.textContent=e.message;}
    finally {button.disabled=false;}
  });
  const storage={archive:'资料放入“PDF Repair 识别存档”集合，并关联原文献；原文献下不再堆放 MD/JSON，可按 Zotero 附件规则同步。',
    hidden:'资料只保存在当前电脑的插件目录，不新增 Zotero 附件，也不会通过文献库同步。',
    import:'MD/JSON 作为普通附件，直接显示在原文献下，可按 Zotero 附件规则同步。',
    link:'原文献下只保留指向文件的链接；Zotero 不会同步这些文件，跨设备时需自己管理路径。'};
  const storageHelp=()=>el('pocr-sidecars-help').textContent=storage[el('pocr-sidecars').value]||'';
  el('pocr-sidecars').addEventListener('change',storageHelp);storageHelp();
  const tokenState=async()=>{
    try{el('pocr-token-state').textContent=await app.token() ? '已保存访问令牌；留空不会删除，也不会回显。' : '尚未保存访问令牌；仍可合并已有 MD/JSON。';}
    catch(_){el('pocr-token-state').textContent='暂时无法读取令牌状态，请重试；不会显示令牌内容。';}
  };
  const vlKeyState=async()=>{
    try{el('pocr-vl-key-state').textContent=await app.vlApiKey() ? '已保存 VLM 服务端 API Key；留空不会删除，也不会回显。' : '尚未保存 VLM API Key（本机 Docker vLLM 通常无需填写）。';}
    catch(_){el('pocr-vl-key-state').textContent='暂时无法读取 VLM 密钥状态，请重试。';}
  };
  const action=fn=>async()=>{
    try{await fn();}
    catch(e){
      if(e.field){const field=el(e.field);showPage(field.closest('[data-settings-page]').dataset.settingsPage);field.focus();}
      el('pocr-message').textContent=e.message;
    }
  };
  const invalid=(message,key)=>{const error=new Error(message);error.field='pocr-'+key;throw error;};

  // Persist each edited field independently. Unfinished input on another page must
  // not block a valid change. Serialize backend configuration and token writes.
  const pending=new Map();let syncQueue=Promise.resolve();
  const synchronize=()=>{
    if(!app.connection)return;
    syncQueue=syncQueue.then(()=>app.configure()).catch(()=>{
      el('pocr-message').textContent='设置已保存，后台暂未同步；下次识别前会重新读取设置。';
    });
  };
  function saveField(key){
    clearTimeout(pending.get(key));pending.delete(key);
    const field=el('pocr-'+key);if(!field)return;
    let value=checkboxes.has(key)?field.checked:field.value.trim();
    try{
      if(key==='baseURL'){
        let url;try{url=new URL(value);}catch(_){invalid('请填写完整的识别服务地址，例如默认的 https:// 地址。','baseURL');}
        if(url.protocol!=='https:'||url.username||url.password||url.search||url.hash)invalid('服务地址须以 https:// 开头，不能在地址中附带账号、密码或查询参数。','baseURL');
      }
      if(key==='localVLServerURL'&&value){
        let url;try{url=new URL(value);}catch(_){invalid('请填写完整的加速服务地址，例如 http://127.0.0.1:8118/v1。','localVLServerURL');}
        if(!['http:','https:'].includes(url.protocol)||url.username||url.password||url.search||url.hash)
          invalid('加速服务地址须以 http:// 或 https:// 开头，不能包含账号、密码或查询参数。','localVLServerURL');
      }
      if(['dailyThreshold','concurrency','partConcurrency'].includes(key)){
        value=Number(value);
        if(!Number.isInteger(value)||value<1||(key!=='dailyThreshold'&&value>2))
          invalid(key==='dailyThreshold' ? '页数提醒请填大于 0 的整数。' : '同时处理的数量只能选择 1 或 2。',key);
      }
      if(key==='legacyPDFScale'&&(!value||!Number.isFinite(Number(value))||Number(value)<0||Number(value)>8))
        invalid('坐标倍率请填 0–8 之间的数字；不确定时保持 0。','legacyPDFScale');
      if(key==='localVLMaxConcurrency'&&value&&(!/^\d+$/.test(value)||Number(value)<1||Number(value)>128))
        invalid('VLM 最大并发数须为 1–128 的整数，或留空。',key);
      if(key==='localVLMaxImageEdge'&&value&&(!/^\d+$/.test(value)||Number(value)<800||Number(value)>6000))
        invalid('单页渲染最大长边像素须为 800–6000 的整数，默认 2000。',key);
      if(['localVLMaxNewTokens','localVLMinPixels','localVLMaxPixels'].includes(key)&&value&&(!/^\d+$/.test(value)||Number(value)<1))
        invalid('请填写大于 0 的整数，或留空沿用官方默认。',key);
      if(['localVLMinPixels','localVLMaxPixels'].includes(key)){
        const mn=el('pocr-localVLMinPixels').value.trim(),mx=el('pocr-localVLMaxPixels').value.trim();
        if(mn&&mx&&/^\d+$/.test(mn)&&/^\d+$/.test(mx)&&Number(mn)>Number(mx))
          invalid('min_pixels 不能大于 max_pixels。',key);
      }
      if(key==='localVLTemperature'&&value&&(!Number.isFinite(Number(value))||Number(value)<0||Number(value)>2))
        invalid('temperature 须在 0–2 之间，或留空。',key);
      if(key==='localVLTopP'&&value&&(!Number.isFinite(Number(value))||Number(value)<=0||Number(value)>1))
        invalid('top_p 须在 0–1 之间（大于 0），或留空。',key);
      if(key==='localVLRepetitionPenalty'&&value&&(!Number.isFinite(Number(value))||Number(value)<=0))
        invalid('repetition_penalty 必须大于 0，或留空。',key);
      if(key==='localVLLayoutDeformConfThresh'&&value&&(!Number.isFinite(Number(value))||Number(value)<0||Number(value)>1))
        invalid('形变方向置信度阈值须在 0–1 之间，或留空。',key);
      if(['localVLLayoutDeformMinRoll','localVLLayoutDeformMinShear','localVLLayoutDeformMinKeystone'].includes(key)&&value&&(!Number.isFinite(Number(value))||Number(value)<0))
        invalid('形变最小角度不能小于 0，或留空。',key);
      if(key==='localVLLayoutThreshold'&&value){
        let parsed;try{parsed=JSON.parse(value);}catch(_){invalid('版面置信度阈值须为 0–1 的小数或合法 JSON 字典。',key);}
        if(typeof parsed==='number'){
          if(!Number.isFinite(parsed)||parsed<=0||parsed>=1)invalid('版面置信度阈值须在 0 和 1 之间。',key);
        } else if(parsed&&typeof parsed==='object'&&!Array.isArray(parsed)&&Object.keys(parsed).length){
          for(const v of Object.values(parsed))if(typeof v!=='number'||!Number.isFinite(v)||v<=0||v>=1)invalid('版面置信度阈值字典的值须在 0 和 1 之间。',key);
        } else invalid('版面置信度阈值须为 0–1 的小数或非空 JSON 字典。',key);
      }
      if(key==='localVLLayoutUnclipRatio'&&value){
        let parsed;try{parsed=JSON.parse(value);}catch(_){invalid('版面框外扩比例须为正数、二元数组或 JSON 字典。',key);}
        const validNum=v=>typeof v==='number'&&Number.isFinite(v)&&v>0;
        const ok=validNum(parsed)||(Array.isArray(parsed)&&parsed.length===2&&parsed.every(validNum))||(parsed&&typeof parsed==='object'&&!Array.isArray(parsed)&&Object.keys(parsed).length>0);
        if(!ok)invalid('版面框外扩比例格式无效。',key);
      }
      if(key==='localVLMarkdownIgnoreLabels'&&value.startsWith('[')){
        let parsed;try{parsed=JSON.parse(value);}catch(_){invalid('Markdown 忽略标签 JSON 格式无效。',key);}
        if(!Array.isArray(parsed)||!parsed.every(v=>typeof v==='string'))invalid('Markdown 忽略标签 JSON 须为字符串数组。',key);
      }
      app.setPref(key,value);field.removeAttribute('aria-invalid');
      if(vlPresetKeys.includes(key)&&el('pocr-localVLPreset')){
        const matched=detectVLPreset();
        el('pocr-localVLPreset').value=matched;
        app.setPref('localVLPreset',matched);
        renderVLPresetDesc();
      }
      synchronize();
      el('pocr-message').textContent='设置已自动保存。';
    }catch(e){field.setAttribute('aria-invalid','true');el('pocr-message').textContent='此项未保存：'+e.message;}
  }
  if(el('pocr-localVLPreset')){
    el('pocr-localVLPreset').addEventListener('change',()=>{
      const preset=el('pocr-localVLPreset').value;
      app.setPref('localVLPreset',preset);
      const spec=vlPresets[preset];
      if(spec){
        for(const [k,v] of Object.entries(spec.values)){
          const box=el('pocr-'+k);
          if(box)box.checked=v;
          app.setPref(k,v);
        }
        updateBackend();
        synchronize();
        el('pocr-message').textContent='已应用快捷场景预设并自动保存。';
      }
      renderVLPresetDesc();
    });
  }
  for(const key of fields){
    const field=el('pocr-'+key);if(!field)continue;
    field.addEventListener('change',()=>saveField(key));
    if(!checkboxes.has(key)&&field.tagName.toLowerCase()!=='select')field.addEventListener('input',()=>{
      clearTimeout(pending.get(key));pending.set(key,setTimeout(()=>saveField(key),500));
    });
  }
  let tokenQueue=Promise.resolve();
  const saveToken=()=>{
    const token=el('pocr-token'),value=token.value.trim();if(!value)return;
    tokenQueue=tokenQueue.then(async()=>{
      await app.saveToken(value);if(token.value.trim()===value)token.value='';
      await tokenState();synchronize();el('pocr-message').textContent='访问令牌已自动保存。';
    }).catch(()=>{el('pocr-message').textContent='访问令牌未能保存，请重新填写并重试。';});
  };
  el('pocr-token').addEventListener('change',saveToken);
  const saveVLKey=()=>{
    const input=el('pocr-localVLApiKey'),value=input.value.trim();if(!value)return;
    tokenQueue=tokenQueue.then(async()=>{
      await app.saveVLApiKey(value);if(input.value.trim()===value)input.value='';
      await vlKeyState();synchronize();el('pocr-message').textContent='VLM 服务端 API Key 已自动保存。';
    }).catch(()=>{el('pocr-message').textContent='VLM 服务端 API Key 未能保存，请重新填写并重试。';});
  };
  el('pocr-localVLApiKey').addEventListener('change',saveVLKey);
  let servicePoll=null;
  const stopServicePoll=()=>{if(servicePoll){clearInterval(servicePoll);servicePoll=null;}};
  const collectServicePayload=async()=>{
    const payload=Object.fromEntries(['localVLPython','localVLBackend','localVLServerURL','localVLApiModelName','localVLStartScript','localVLStopScript'].map(k=>[k,el('pocr-'+k).value.trim()]));
    const typedKey=el('pocr-localVLApiKey').value.trim();
    payload.vlApiKey=typedKey || await app.vlApiKey();
    return payload;
  };
  const renderServiceStatus=info=>{
    const box=el('pocr-vl-service-status'),startBtn=el('pocr-vl-service-start'),stopBtn=el('pocr-vl-service-stop');
    if(!info||!info.applicable){
      box.textContent='当前为原生推理模式，无需启动外部加速服务。';
      startBtn.disabled=true;stopBtn.disabled=true;stopServicePoll();return;
    }
    if(info.running){
      const models=info.models?.length ? '（在线模型：'+info.models.join(', ')+'）' : '';
      box.textContent='加速服务状态：运行中'+models+(info.managed ? ' · 由本插件托管' : '');
      startBtn.disabled=true;stopBtn.disabled=false;stopServicePoll();
    } else if(info.starting){
      const sec=Math.max(0,Math.floor(Number(info.elapsedSeconds)||0));
      box.textContent=`加速服务状态：正在启动（已耗时 ${sec} 秒；Docker vLLM 冷启动约需 1–2 分钟）…`;
      startBtn.disabled=true;stopBtn.disabled=false;
    } else if(info.state==='error'&&info.error){
      box.textContent='加速服务状态：'+info.error;
      startBtn.disabled=false;stopBtn.disabled=false;stopServicePoll();
    } else {
      const hint=info.startScript ? '（已识别脚本：'+info.startScript.split(/[\\/]/).pop()+'）' : '（未检测到默认启动脚本，可展开下方手动指定）';
      box.textContent='加速服务状态：已停止'+hint;
      startBtn.disabled=false;stopBtn.disabled=false;stopServicePoll();
    }
  };
  const refreshServiceStatus=async({silent=false}={})=>{
    const box=el('pocr-vl-service-status');
    try {
      const payload=await collectServicePayload();
      if(payload.localVLBackend==='native')return;
      if(!payload.localVLServerURL){if(!silent)box.textContent='请先填写加速服务地址（例如 http://127.0.0.1:8118/v1）。';return;}
      if(!silent)await app.ensure();
      else if(!app.connection)return;
      const info=await app.request('POST','/local/service/status',payload,15000);
      renderServiceStatus(info);
    } catch(e){if(!silent)box.textContent='无法查询服务状态：'+e.message;stopServicePoll();}
  };
  el('pocr-vl-service-refresh').addEventListener('click',()=>refreshServiceStatus({silent:false}));
  el('pocr-vl-service-start').addEventListener('click',async()=>{
    const box=el('pocr-vl-service-status'),startBtn=el('pocr-vl-service-start');
    startBtn.disabled=true;box.textContent='正在拉起加速服务，请稍候…';
    try {
      const payload=await collectServicePayload();
      if(!payload.localVLServerURL)throw new Error('请先填写加速服务地址（例如 http://127.0.0.1:8118/v1）。');
      await app.ensure();
      const info=await app.request('POST','/local/service/start',payload,30000);
      renderServiceStatus(info);
      if(info.starting&&!servicePoll)servicePoll=setInterval(()=>refreshServiceStatus({silent:true}),2000);
    } catch(e){box.textContent=e.message;startBtn.disabled=false;stopServicePoll();}
  });
  el('pocr-vl-service-stop').addEventListener('click',async()=>{
    const box=el('pocr-vl-service-status'),stopBtn=el('pocr-vl-service-stop');
    stopBtn.disabled=true;stopServicePoll();box.textContent='正在停止加速服务并释放显存…';
    try {
      const payload=await collectServicePayload();
      await app.ensure();
      const info=await app.request('POST','/local/service/stop',payload,45000);
      renderServiceStatus({...info,applicable:true});
      box.textContent='加速服务已停止，GPU 显存已释放。';
    } catch(e){box.textContent='停止失败：'+e.message;}
    finally {stopBtn.disabled=false;}
  });
  // Write pending ordinary preferences synchronously before the pane is removed.
  const flush=()=>{stopServicePoll();for(const key of [...pending.keys()])saveField(key);};
  window.addEventListener('pagehide',flush);window.addEventListener('unload',flush);

  el('pocr-delete-token').addEventListener('click',action(async()=>{
    if(!window.confirm('删除已保存的访问令牌？下次云端识别需重新填写；本地合并不受影响。'))return;
    el('pocr-token').value='';await tokenQueue;await app.saveToken('');await tokenState();
    if(app.connection)await app.configure();el('pocr-message').textContent='已删除访问令牌。已有文件、任务记录和备份未删除。';
  }));
  el('pocr-delete-vl-key').addEventListener('click',action(async()=>{
    if(!window.confirm('删除已保存的 VLM 服务端 API Key？'))return;
    el('pocr-localVLApiKey').value='';await tokenQueue;await app.saveVLApiKey('');await vlKeyState();
    if(app.connection)await app.configure();el('pocr-message').textContent='已删除 VLM 服务端 API Key。';
  }));
  el('pocr-status').addEventListener('click',()=>app.openStatus());
  el('pocr-clear-cache').addEventListener('click',action(async()=>{
    if(!window.confirm('清理可重新生成的派生缓存？任务记录、原始响应、MD/JSON、PDF 和恢复备份都会保留。'))return;
    await app.ensure();await app.request('POST','/cache/clear',{});
    el('pocr-message').textContent='派生缓存已清理。任务记录、识别资料和恢复备份保留。';
  }));
  root.addEventListener('input',event=>{
    if(event.target.closest('#markdown-sync-settings')||event.target.id==='pocr-token'||event.target.id==='pocr-localVLApiKey')return;
    if(event.target.id.startsWith('text-preview-'))return;
    const group=event.target.closest('[data-settings-group]');if(!group)return;
    el(group.dataset.settingsGroup==='text'?'text-settings-message':'pocr-message').textContent='正在自动保存…';
  });
  tokenState();
  vlKeyState();
  if(app.connection&&el('pocr-localModel').value==='PaddleOCR-VL-1.8'&&el('pocr-localVLBackend').value!=='native')refreshServiceStatus({silent:true});
}
pocrBindPrefs();
