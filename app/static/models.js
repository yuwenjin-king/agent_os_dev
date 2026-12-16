const names = {
  mock: '本地模拟',
  'replay-qwen': 'Qwen 离线回放',
  'replay-deepseek': 'DeepSeek 离线回放',
  'qwen4-max': 'Qwen4-Max',
  'deepseek-v4.1-flash-1017': 'DeepSeek V4.1 Flash'
};
const onlineModel = m => ['qwen4-max','deepseek-v4.1-flash-1017'].includes(m);
const modelName = m => names[m] || '未知模型';
const tokens = n => Number(n).toLocaleString('zh-CN');
function modelOptions(){
  return `<label>生成方式<select id="model">${Object.entries(names).map(([key,name])=>
    `<option value="${key}" ${onlineModel(key)&&!ops?.gateway?.online?'disabled':''}>${name}${onlineModel(key)?' · 在线':''}</option>`).join('')}</select></label>
    <p id="routeHelp"></p>
    <div id="charge" hidden>
      <label class="check"><input type="checkbox" id="fallback">每个阶段服务不可用时允许另一模型接替一次</label>
      <label class="check"><input type="checkbox" id="confirmLive">我确认向阿里云提交任务资料和调研目标（如有），并承担在线调用费用</label>
    </div>`;
}
function refreshRoute(){
  const box=$('#model');
  if(!box)return;
  const study=publicAgent($('#agent').value);
  if($('#mode')){
    $('#mode').closest('label').hidden=study;
    if(study)$('#mode').value='normal';
  }
  box.options[0].textContent=study?'本地检索与摘录':'本地模拟';
  const replayAllowed=agents.find(a=>a.id===$('#agent').value)?.config.topic==='人工智能'
    && (!$('#mode')||$('#mode').value==='normal');
  for(const opt of box.options){
    if(opt.value.startsWith('replay-'))opt.disabled=!replayAllowed;
  }
  if(box.selectedOptions[0]?.disabled) box.value='mock';
  const adaptive=versions.find(v=>v.id===$('#agent').value)?.config.strategy==='adaptive';
  const live=onlineModel(box.value);
  $('#charge').hidden=!live;
  $('#confirmLive').checked=false;
  $('#fallback').checked=false;
  $('#routeHelp').textContent=live?
    (adaptive?'每次运行最多调用 3 次，分别用于规划、按需补检和整理。允许切换模型时最多 6 次请求。':'每次运行最多调用 1 次，允许切换模型时最多 2 次请求。')+
    '每次输出上限 1,200 tokens。'+(ops?.gateway?.session?'计划在会话结束后自动停用。':'使用工作区长期凭证，凭证停用后计划失效。'):
    box.value==='mock'&&study?'从公开来源提取原文，不调用模型。':box.value==='mock'?'模拟不计真实费用。人工智能主题的完整样本支持离线回放。':
    '使用已保存的模型响应，重新校验原文和出处。不会调用在线接口。';
}
function routeBody(){
  const model=$('#model').value;
  if(!onlineModel(model))return {model};
  if(!$('#confirmLive').checked)throw Error('请先确认在线调用费用。');
  return {model, fallback:$('#fallback').checked, confirm_live:true};
}
document.addEventListener('change',e=>{
  if(['model','mode','agent'].includes(e.target.id))refreshRoute();
});
function renderModels(g){
  const spent=g.usage.reduce((n,x)=>n+x.input_tokens+x.output_tokens,0);
  const held=g.usage.reduce((n,x)=>n+x.reserved,0);
  $('#models').innerHTML=`<div class="card usage">
    <div class="bar"><h2>今日在线用量</h2><span class="badge ${g.online?'SUCCEEDED':'PAUSED'}">${g.session?'会话至 '+stamp(g.expires):g.online?'长期凭证已配置':'在线调用已关闭'}</span></div>
    <strong>${tokens(spent)} <small>/ ${tokens(g.daily_limit)} tokens</small></strong>
    <progress value="${spent+held}" max="${Math.max(1,g.daily_limit)}"></progress>
    <p>预留 ${tokens(held)}　可用 ${tokens(Math.max(0,g.daily_limit-spent-held))}　北京时间每日重置</p>
    <button class="text" data-session>如何开启在线模型 →</button></div>
    <div class="cards model-grid">${Object.entries(g.samples).map(([m,sample],i)=>{
      const used=g.usage.find(x=>x.model===m);
      return `<div class="card"><div class="row">${symbol('ai',i)}<div><h3>${modelName(m)}</h3><small>${esc(m)}</small></div></div>
       <p>今日请求 ${used?.attempts||0} 次　输入 ${tokens(used?.input_tokens||0)}　输出 ${tokens(used?.output_tokens||0)}</p>
       <div class="line"></div><h3>上次实测样本</h3>
       <p>${sample.seconds} 秒　共 ${tokens(sample.usage.total_tokens)} tokens</p>
       <button data-replay="${i===0?'replay-qwen':'replay-deepseek'}">回放并校验简报</button></div>`;
    }).join('')}</div>
    <p>回放使用同一组人工智能合成资料。样本耗时为单次历史测量，不计入今日在线用量。</p>
    ${(g.circuits||[]).length?`<div class="card"><h2>路由熔断状态</h2>${g.circuits.map(x=>`<p>${modelName(x.model)} · ${x.state==='closed'?'正常':x.state==='open'?'熔断中（连续失败 '+x.failures+' 次）':'半开探测'}${x.probe_until?' · 探测窗口至 '+stamp(x.probe_until):''}</p>`).join('')}</div>`:''}`;
}
function sessionHelp(){
  show('开启在线模型',`<p>在项目目录的终端中执行以下命令，按提示输入阿里云 MaaS 兼容地址和 API Key。</p>
  <pre>docker compose exec worker python -m app.session</pre>
  <p>密钥只写入 Worker 容器的临时内存卷。会话有效 60 分钟，结束后计划自动停用。重新启动 Worker 会清空会话。长期凭证可在“管理中心 → 模型凭证”配置。</p>
  <p>如需提前停止，可执行</p><pre>docker compose exec worker python -m app.session stop</pre>
  <p>启用期间，本机控制台可以创建付费任务。请仅在可信的单用户环境使用。</p>`);
}
function usageText(d){
  const phases={plan:'规划',adjust:'补检',compose:'整理'};
  const states={OK:'成功',PENDING:'已预留',DENIED:'请求被拒绝',INVALID:'校验未通过',UNAVAILABLE:'不可用',UNKNOWN:'结果未知',DISABLED:'会话失效'};
  return `<p>${d.config.topic===researchTopic&&d.model==='mock'?'本地检索与摘录':modelName(d.model)} · ${d.config.topic===researchTopic&&d.model==='mock'?'无在线费用':d.model==='mock'?'模拟费用 '+money(d.cost?.cents||0):onlineModel(d.model)?'在线调用':'无在线费用'} · 重试 ${d.retries} 次</p>
    ${d.calls.map(c=>`<p>第 ${c.attempt} 次 · ${phases[c.phase]} · ${modelName(c.model)} · ${states[c.status]} ${c.http_status||''} · ${c.elapsed_ms??'—'} ms<br>
    输入 ${c.prompt_tokens??'—'} / 输出 ${c.completion_tokens??'—'} / 预留 ${c.reserved} tokens</p>`).join('')}`;
}
