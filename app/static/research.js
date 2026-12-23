let libraryOffset=0, librarySeq=0;
const researchTopic='公开调研';
const publicAgent=id=>versions.find(a=>a.id===id)?.config.topic===researchTopic;

function researchPage(){
  return `<div class="card">
    <div class="bar"><h2>已核对的来源</h2><button class="text" data-library>刷新</button></div>
    <p>按原文链接去重，保留最近一次报告的摘录。点击标题可查看发布方网页。</p>
    <input type="search" id="librarySearch" placeholder="搜索标题、摘录或来源" aria-label="搜索调研资料" maxlength="64">
    <div id="entries" aria-live="polite"></div>
    <div class="bar"><button id="libPrev" data-shift="-20">上一页</button>
    <button id="libNext" data-shift="20">下一页</button></div></div>`;
}
async function loadLibrary(offset=0){
  const seq=++librarySeq;
  const response=await api('research/library?'+new URLSearchParams({offset,search:$('#librarySearch').value}));
  if(seq!==librarySeq)return;
  libraryOffset=offset;
  $('#entries').innerHTML=response.items.map(x=>`<div class="entry">
    <small>${esc(x.source)}　·　${stamp(x.published_at)}　·　${esc(x.mode)}</small>
    <a target="_blank" rel="noopener noreferrer" href="${esc(x.url)}">${esc(x.title)} ↗</a>
    <p>${esc(x.fact)}</p>
    <button class="text" data-detail="${x.run_id}">查看关联简报 →</button></div>`).join('')
    ||'<p class="no-results">没有匹配的资料。新建调研并完成核对后，摘录会出现在这里。</p>';
  $('#libPrev').hidden=!offset;
  $('#libNext').hidden=!response.more;
}
async function researchForm(id){
  const feeds=await api('research/sources');
  const a=versions.find(v=>v.id===id), cfg=a?.config;
  const choices=a?versions.filter(v=>v.agent_id===a.agent_id):[];
  show('新建公开调研',`
    <div class="row">${choices.map(v=>`<button data-edit="${v.id}" ${a.id===v.id?'disabled':''}>v${v.number}${v.number===a.current_version?' 当前':''}</button>`).join('')}</div>
    <label>简报名称<input id="rName" maxlength="32" value="${esc(cfg?.name||'AI 行业观察')}"></label>
    <label>研究目标<textarea id="rGoal" rows="2" maxlength="160">${esc(cfg?.goal||'跟踪人工智能模型和智能体的最新进展')}</textarea></label>
    <div class="research-settings">
    <label>回溯天数<input id="rDays" type="number" min="1" max="30" value="${cfg?.days||7}"></label>
    <label>最多收录篇数<input type="number" id="rLimit" min="1" max="5" value="${cfg?.limit||3}"></label></div>
    <label>检索策略<select id="rStrategy">
      <option value="adaptive">自适应 · 先查两个来源，覆盖不足时补查一次</option>
      <option value="fixed" ${cfg&&cfg.strategy!=='adaptive'?'selected':''}>固定 · 一次查询全部所选来源</option>
    </select></label>
    <b>数据源（可在“管理中心 → 数据源”添加 RSS / JSON API / AI Sales）</b><div class="research-settings">${feeds.map(f=>`<label class="check">
      <input type="checkbox" name="publisher" value="${f.key}" ${cfg?cfg.feeds.includes(f.key)?'checked':'':f.builtin!==false?'checked':''}>${esc(f.name)}<small>${f.kind==='ai_sales'?' · AI Sales':f.kind==='json_api'?' · API':''}</small></label>`).join('')}</div>
    <p>至少选择两个来源（最多 8 个）。用双引号限定检索词，如“推理”。预览和试跑使用本地规则。发布后选择在线模型才会付费调用。</p>
    <div id="researchSteps"></div><div class="row"><button data-propose>预览计划</button>
    <button class="primary" data-start-study="${a?.agent_id||'new'}" data-rev="${a?.current_version||0}" disabled>联网试跑</button></div>`);
  panel.oninput=()=>{if($('#researchSteps')){$('#researchSteps').innerHTML='';$('[data-start-study]').disabled=true}};
}
function configForStudy(){
  return {topic:researchTopic,strategy:$('#rStrategy').value,name:$('#rName').value,goal:$('#rGoal').value,days:Number($('#rDays').value),
    limit:Number($('#rLimit').value),feeds:[...panel.querySelectorAll('[name=publisher]:checked')].map(v=>v.value)};
}
async function researchClick(d){
  if(d.library!==undefined)await loadLibrary();
  if(d.shift)await loadLibrary(libraryOffset+Number(d.shift));
  if(d.propose!==undefined){
    const cfg=configForStudy();
    const plan=await api('research/plan',cfg);
    if(!$('#researchSteps')||JSON.stringify(configForStudy())!==JSON.stringify(cfg))return;
    $('#researchSteps').innerHTML=`<b>${esc(plan.summary)}</b><ol>${plan.tasks.map(t=>`<li>${esc(t)}</li>`).join('')}</ol>`;
    $('[data-start-study]').disabled=false;
    $('#error').textContent='';
  }
  if(d.startStudy){
    const res=await api('trials',configForStudy());
    await detail(res.run_id,{agent:d.startStudy,rev:d.rev});
  }
}
function references(d){
  return `<details><summary>来源与证据（${d.evidence.length}）</summary>
    ${d.sources.map(x=>`<p>${esc(x.name)} · ${x.ok?x.count+' 条':esc(x.reason||'读取失败')}</p>`).join('')}
    ${d.evidence.map(x=>`<p>[${esc(x.id)}] ${stamp(x.published_at)} · ${esc(x.fact)}
      ${x.url?`<br><a href="${esc(x.url)}" target="_blank" rel="noopener noreferrer">${esc(x.source)} · ${esc(x.mode)} ↗</a>`:''}${x.fallback_reason?' · '+esc(x.fallback_reason):''}</p>`).join('')}</details>`;
}

function planDetails(d){
  const p=d.research_plan;
  if(!p)return '';
  if(p.strategy!=='adaptive')return '<p>固定检索 · '+esc(p.summary)+'</p>';
  if(!p.planner)return '<p>自适应检索 · 等待规划</p>';
  return `<h3>自适应检索</h3>${p.tasks.map(t=>`<p>${esc(t)}</p>`).join('')}`;
}
