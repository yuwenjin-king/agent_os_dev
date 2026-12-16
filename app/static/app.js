const $ = q=>document.querySelector(q);
const dialog=$('dialog'), panel=$('#panel');
const paths={
 monitor:'M2 12h5l3-8 4 16 3-8h5',
 research:'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0 M15 15l6 6',
 models:'M4 19V9h4v10z M10 19V4h4v15z M16 19v-7h4v7z',
 plans:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M12 6v6l4 2',approvals:'M4 4h16v16H4z M8 12l3 3 5-6',
 home:'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
 agents:'M5 7h14q2 0 2 2v9q0 2-2 2H5q-2 0-2-2V9q0-2 2-2 M12 3v4 M8 12v2 M16 12v2 M10 17h4',
 admin:'M12 3l8 4v6c0 5-3.5 7.5-8 8-4.5-.5-8-3-8-8V7Z M9 12l2 2 4-4',
 runs:'M9 5h12M9 12h12M9 19h12M3 5h1M3 12h1M3 19h1',
 drafts:'M5 3h10l5 5v13H5z M14 3v6h6 M9 13h7M9 17h4',
 done:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M8 12l3 3 5-6',
 fail:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M12 7v6M12 16v.5',
 play:'M6 4l13 8-13 8Z', energy:'M14 2 4 14h7l-1 8 10-12h-7Z',
 retail:'M4 8h16l1 13H3zM8 10V7a4 4 0 1 1 8 0v3',
 ai:'M12 2q1 9 10 10-9 1-10 10Q11 13 2 12 11 11 12 2Z'
};
const icon=(key,n=18)=>`<svg width="${n}" height="${n}" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.8" fill="none" stroke-linecap="round" stroke-linejoin="round"><path d="${paths[key]}"/></svg>`;
const tones=[['#5146d7','#efedff'],['#1474c0','#e5f2ff'],['#0f906f','#ddf7ed'],['#d35a34','#fff0e9']];
const symbol=(k,i)=>`<span class="symbol" style="--tone:${tones[i][0]};--tint:${tones[i][1]}">${icon(k)}</span>`;
const labels={RETRY_WAIT:'等待重试',WAIT_APPROVAL:'待审批',DELIVERING:'模拟投递中',RECONCILING:'待核对',QUEUED:'排队中',RUNNING:'运行中',SUCCEEDED:'已完成',FAILED:'失败',PAUSED:'已暂停',CANCELLED:'已取消'};
const badge=s=>`<span class="badge ${s}">${labels[s]}</span>`;
const topics=['人工智能','新能源','消费零售'];
const esc=s=>String(s).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const stamp=t=>new Date(t).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});
let page='home', agents=[], versions=[], cursor='', epoch=0, timer, retry, busy=false, currentUser=null;
async function api(path,body,rev,token,extra){
 const options={};
 if(body){
  const payload=JSON.stringify(body), fingerprint=path+payload+rev;
  if(retry?.fingerprint!==fingerprint)retry={fingerprint,key:crypto.randomUUID()};
  options.method='POST'; options.body=payload;
  options.headers={'Content-Type':'application/json','Idempotency-Key':retry.key,...(extra||{})};
  if(token)options.headers['X-Review-Token']=token;
  if(rev!==undefined)options.headers['If-Match']=String(rev);
 }
 const res=await fetch('/v1/'+path,options), data=await res.json();
 if(res.status===401&&path!=='auth/login'&&$('#loginDialog')&&!$('#loginDialog').open)$('#loginDialog').showModal();
 if(!res.ok)throw Error(data.message||'请求失败');
 if(body)retry=null;
 return data;
}
function show(title,html){
 $('#dialogtitle').textContent=title; panel.innerHTML=html; $('#error').textContent='';
 if(!dialog.open)dialog.showModal();
}
$('#close').onclick=()=>dialog.close();
dialog.onclose=()=>{clearTimeout(timer);retry=null;refresh()};
function go(dest,status=''){
 page=dest; history.replaceState(null,'','#'+dest); $('#status').value=status; $('#search').value='';
 const nav=$('[data-page="'+page+'"]');
 document.querySelectorAll('nav button').forEach(b=>b.classList.toggle('active',b===nav));
 $('#title').textContent=nav.textContent;
 if(page==='admin'&&nav.textContent==='')$('#title').textContent='管理中心';
 $('#crumb').textContent='本地工作区　 /　 '+nav.textContent;
 $('#note').textContent={admin:'管理备份、模型凭证、记忆库、MCP 工具、账号与审计。',monitor:'每 10 秒采样，跟踪受理、执行和草稿下载。时间均为北京时间。',research:'输入研究目标，读取公开订阅源和原文，生成可追溯的简报。',plans:'按指定时区运行，在线计划仅在当前会话内有效。',approvals:'查看草稿与摘要，使用审批密钥决定是否模拟投递。',models:'查看在线额度，或离线回放两份实测简报。',home:'公开资料与模拟样本 · 默认本地处理 · 仅在本机交付',agents:'试跑配置，确认结果后发布新版本。',runs:'查看执行步骤、证据与任务状态。',drafts:'在这里查看和下载已完成的简报。'}[page];
 $('#monitor').hidden=page!=='monitor';
 $('#monitorHint').hidden=true;
 $('#add').hidden=page==='monitor'||page==='admin';
 $('#admin').hidden=page!=='admin';
 if(page==='admin'&&typeof refreshAdmin==='function')refreshAdmin().catch(report);
 $('#research').hidden=page!=='research';
 if(page==='research')loadLibrary().catch(report);
 $('#add').textContent=page==='research'?'＋ 新建调研':page==='plans'?'＋ 新建计划':page==='agents'?'＋ 新建 Agent':'＋ 新建任务';
 $('#stats').hidden=page!=='home';$('#agents').hidden=!['home','agents'].includes(page);
 $('#plans').hidden=page!=='plans';$('#ops').hidden=!['home','plans'].includes(page);$('#models').hidden=page!=='models';$('#records').hidden=['plans','agents','models','research','monitor','admin'].includes(page);$('#filters').hidden=page==='home';
 $('#status').hidden=['approvals','drafts'].includes(page);$('#more').hidden=page!=='home';
 $('#sub').textContent=page==='home'?'最近任务':page==='approvals'?'等待审批':page==='drafts'?'全部草稿':'任务列表';
 refresh();
}
function cards(){
 const visible=page==='home'?agents.slice(0,3):agents;
 $('#agents').innerHTML=`<div class="bar"><h2>已发布的 Agent</h2><button class="text" data-go="agents" ${page==="home"?"":"hidden"}>${page==='home'?'管理 Agent →':''}</button></div><div class="cards">`+visible.map(a=>{
 const c=a.config,study=c.topic===researchTopic,i=study?3:topics.indexOf(c.topic);
 return `<div class="card"><div class="row">${symbol(['ai','energy','retail','research'][i],[0,2,3,1][i])}<div><h3>${esc(c.name)}</h3><small>版本 v${a.number}　·　${c.topic}</small></div></div>
 <p>${study?(c.strategy==='adaptive'?'自适应 · ':'固定 · ')+c.feeds.length+' 个可选来源':'3 个样本来源'}　/　最多 ${c.limit} 条重点</p>
 <div class="bar"><button class="text" data-edit="${a.id}">配置与版本</button><button data-run="${a.id}">${icon('play',14)} 运行</button></div></div>`;
 }).join('')+'</div>';
}
async function refresh(append=false){
 const seq=++epoch;
 if(page==='monitor'||page==='home')refreshMonitor(seq);
 try{
 const params=new URLSearchParams({limit:page==='home'?6:20,drafts:page==='drafts',status:page==='approvals'?'WAIT_APPROVAL':$('#status').value,search:$('#search').value,cursor:append?cursor:''});
 const [result,list,h,opsData,schedules]=await Promise.all([api('runs?'+params),api('agents'),fetch('/health').then(r=>r.json()),api('operations'),page==='plans'?api('schedules'):[]]);
 if(seq!==epoch)return;
 $('#health').textContent=(opsData.gateway.worker?'已连接':'Worker 无心跳')+'　'+(h.database==='sqlite'?'SQLite':'PostgreSQL'); $('#health').className=opsData.gateway.worker?'ok':'';
 versions=list;agents=list.filter(a=>a.number===a.current_version);cards();renderOps(opsData,schedules);renderModels(opsData.gateway);
 const counts=result.counts;
 $('#stats').innerHTML=[['全部任务','runs',''],['运行中','play','RUNNING'],['已完成','done','SUCCEEDED'],['失败','fail','FAILED']].map(([name,k,s],i)=>
 `<button data-status="${s}"><div class="bar">${name}${symbol(k,i)}</div><strong>${s?counts[s]||0:Object.values(counts).reduce((a,b)=>a+b,0)}</strong></button>`).join('');
 if(!append)$('tbody').innerHTML='';
 $('tbody').insertAdjacentHTML('beforeend',result.items.map(r=>`<tr>
 <td><button class="name" data-detail="${r.id}">${esc(r.config.name)}</button><small>#${r.id.slice(0,8)} · ${r.model==='mock'&&r.config.topic===researchTopic?'本地检索':modelName(r.model)}</small></td><td>${badge(r.status)}</td>
 <td>${r.schedule_id?'定时':r.delivery==='test'?'模拟投递':r.agent_version?'草稿':'试跑'}</td><td>${stamp(r.created_at)}</td><td><button class="text" data-detail="${r.id}">查看 →</button></td></tr>`).join('')||'<tr><td colspan="5" style="text-align:center">没有符合条件的记录</td></tr>');
 cursor=result.next_cursor;$('#next').hidden=!cursor||page==='home';
 }catch(e){$('#health').textContent='连接异常 · 保留上次结果';$('#health').className=''}
}
function run(id){
 id=id||agents.find(a=>a.config.topic!==researchTopic)?.id;
 show('新建任务',`<label>选择 Agent<select id="agent">${agents.map(a=>`<option value="${a.id}" ${id===a.id?'selected':''}>${esc(a.config.name)} · v${a.number}</option>`).join('')}</select></label>
 <label>资料场景<select id="mode"><option value="normal">全部来源正常</option><option value="partial">一个来源缺失</option><option value="empty">本期无新增</option><option value="partial_empty">资料不完整且无新增</option><option value="failure">两个来源缺失</option><option value="transient">首次超时后自动重试</option></select></label>
 ${modelOptions()}${deliveryOptions()}<div class="row"><button class="primary" data-submit>生成简报</button></div>`);refreshRoute();
}
function edit(id){
 if(publicAgent(id))return researchForm(id);
 const a=versions.find(v=>v.id===id), cfg=a?.config;
 const choices=a?versions.filter(v=>v.agent_id===a.agent_id):[];
 show(a?'配置与版本':'新建 Agent',`${a?'<p>历史版本只读。载入旧配置并试跑，可将其重新发布为新版本。</p>':''}
 <div class="row">${choices.map(v=>`<button data-edit="${v.id}" ${a.id===v.id?'disabled':''}>v${v.number}${v.number===a.current_version?' 当前':''}</button>`).join('')}</div>
 <label>名称<input id="agentname" maxlength="32" placeholder="为简报命名" value="${esc(cfg?.name||'')}"></label>
 <label>合成资料库<select id="topic">${topics.map(t=>`<option ${t===cfg?.topic?'selected':''}>${t}</option>`).join('')}</select></label>
 <label>重点条数上限<input type="number" min="1" max="5" id="limit" value="${cfg?.limit||5}"></label>
 <div class="row"><button class="primary" data-try="${a?.agent_id||'new'}" data-rev="${a?.current_version||0}">试跑配置</button></div>`);
}
async function detail(id,publish){
 const d=await api('runs/'+id),s=d.status;
 if(!publish&&d.config.topic===researchTopic&&!d.agent_version)publish={agent:'new',rev:0};
 const actions=d.probe_slot!=null?[]:['DELIVERING','RECONCILING'].includes(s)?[]:s==='WAIT_APPROVAL'?['cancel']:['QUEUED','RUNNING','RETRY_WAIT'].includes(s)?['pause','cancel']:s==='PAUSED'?['resume','cancel']:onlineModel(d.model)?[]:['rerun'];
 show(d.config.name,`${badge(s)}<p>#${d.id} · ${d.probe_slot!=null?'系统巡检':d.agent_version?'版本 '+d.agent_version.split('-').pop():'隔离试跑'}</p>
 ${planDetails(d)}<p>${stamp(d.created_at)} 提交</p>${usageText(d)}
 <div class="line"></div><h3>执行步骤</h3>${d.steps.map(x=>`<p>${x.ordinal}. ${esc(x.summary)}</p>`).join('')||'<p>等候 Worker 领取任务</p>'}
 ${d.error?`<p>${esc(d.error)}</p>`:''}
 ${references(d)}
 ${d.draft?`<pre>${esc(d.draft)}</pre>`:''}
 ${reviewBox(d)}<div class="row">${publish&&s==='SUCCEEDED'?`<button class="primary" data-publish="${publish.agent}" data-rev="${publish.rev}" data-trial="${id}">发布此配置</button>`:''}
 ${d.download?`<a class="download" href="${d.download}">下载草稿</a>`:''}
 ${actions.map(a=>`<button data-cmd="${a}" data-id="${id}" data-rev="${d.revision}">${ ({pause:'暂停',resume:'继续',cancel:'取消',rerun:'重新运行'})[a]}</button>`).join('')}</div>`);
 clearTimeout(timer);
 if(['QUEUED','RUNNING','RETRY_WAIT','DELIVERING'].includes(s))timer=setTimeout(()=>{if(dialog.open&&!busy)detail(id,publish).catch(report)},700);
}
function report(e){if(!dialog.open)show('操作失败','');$('#error').textContent=e.message}
document.addEventListener('click',async e=>{
 const b=e.target.closest('button');if(!b||busy)return;
 const d=b.dataset;busy=true;
 try{
 await operationalAction(d);
 await researchClick(d);
 if(d.go)go(d.go);
 if(d.status!==undefined)go('runs',d.status);
 if(d.edit!==undefined)await edit(d.edit);
 if(d.run)run(d.run);
 if(d.detail)await detail(d.detail);
 if(d.session!==undefined)sessionHelp();
 if(d.replay)await detail((await api('runs',{model:d.replay,agent_version:'ai-v1'})).run_id);
 if(d.submit!==undefined)await detail((await api('runs',{...routeBody(),agent_version:$('#agent').value,delivery:$('#delivery').value,input:{scenario:$('#mode').value}})).run_id);
 if(d.try){
 const trial=await api('trials',{name:$('#agentname').value,topic:$('#topic').value,limit:Number($('#limit').value)});
 await detail(trial.run_id,{agent:d.try,rev:d.rev});
 }
 if(d.publish){await api('agents/'+d.publish+'/versions',{trial_id:d.trial},d.rev);dialog.close();go('agents')}
 if(d.cmd)await detail((await api('runs/'+d.id+'/commands',{action:d.cmd,reason:'用户通过控制台操作'},d.rev)).run_id);
 }catch(e){report(e)}finally{busy=false}
});
document.querySelectorAll('nav button').forEach(b=>{b.insertAdjacentHTML('afterbegin',icon(b.dataset.page));b.onclick=()=>go(b.dataset.page)});
$('#research').innerHTML=researchPage();
$('#librarySearch').oninput=()=>loadLibrary().catch(report);
$('#add').onclick=()=>page==='research'?researchForm().catch(report):page==='plans'?scheduleForm():page==='agents'?edit():run();
$('#more').onclick=()=>go('runs');
$('#status').innerHTML='<option value="">全部状态</option>'+Object.entries(labels).map(([s,l])=>`<option value="${s}">${l}</option>`).join('');
$('#status').onchange=$('#search').oninput=()=>refresh();
$('#next').onclick=()=>refresh(true);
function renderUser(me){
 const roles={admin:'管理员',operator:'操作员',viewer:'只读',service:'服务账号'};
 $('#userName').textContent=me.username||'本地工作区';
 $('#userAvatar').textContent=(me.username||'本').slice(0,1).toUpperCase();
 $('#userMeta').textContent=me.auth_required?((roles[me.role]||me.role)+' · '+(me.workspace_id||'default')):'单用户模式';
 $('#logout').hidden=!(me.auth_required&&me.authenticated);
}
async function boot(){
 try{
  const me=await fetch('/v1/auth/me').then(r=>r.json());
  currentUser=me;
  if(me.auth_required&&!me.authenticated){$('#loginDialog').showModal();return}
  renderUser(me);
 }catch{}
 const startPage=location.hash.slice(1);
 go([...document.querySelectorAll('nav button')].some(b=>b.dataset.page===startPage)?startPage:'home');
 setInterval(()=>{if(!dialog.open&&(page==='models'||page==='monitor')&&!document.hidden)refresh()},10000);
}
$('#loginForm').onsubmit=async e=>{
 e.preventDefault();$('#loginError').textContent='';
 try{
  const res=await fetch('/v1/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({username:$('#loginUser').value,password:$('#loginPass').value})});
  const data=await res.json();
  if(!res.ok)throw Error(data.message||'登录失败');
  location.reload();
 }catch(err){$('#loginError').textContent=err.message}
};
$('#logout').onclick=async()=>{await fetch('/v1/auth/logout',{method:'POST'});location.reload()};
boot();
