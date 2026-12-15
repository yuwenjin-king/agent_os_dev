let ops, plans=[];
const deliveryOptions=()=>`<label>交付方式<select id="delivery"><option value="draft">保存草稿</option>
<option value="test" ${ops?.review?'':'disabled'}>审批后投递到本地测试群</option></select></label>`;
const money=n=>'$'+(n/100).toFixed(2);
const fmt=(ts,z)=>new Date(ts).toLocaleString('zh-CN',{timeZone:z,hour12:false});
function renderOps(data,list){
 ops=data; plans=list;
 const b=ops.budget;
 $('#ops').innerHTML=`<div class="bar"><div><b>${ops.runtime} · ${ops.stopped?'已暂停派发':'允许派发'}</b>
 <p>今日模拟额度 ${money(b.used)} / ${money(b.daily)}　已预留 ${money(b.used-b.settled)}　待审批 ${ops.pending} 项</p></div>
 <button data-stop="${ops.stopped}" data-rev="${ops.revision}">${ops.stopped?'恢复派发':'暂停派发'}</button></div>`;
 const states={REPLACED:'已替换',PENDING:'等待前次完成',EXPIRED:'已过期',SKIPPED:'已跳过',STARTED:'已受理'};
 $('#plans').innerHTML=plans.map(p=>{
 const v=versions.find(a=>a.id===p.agent_version);
 return `<div class="card"><div class="bar"><h3>${esc(v.config.name)} · v${v.number}</h3><button data-switch="${p.id}" data-rev="${p.revision}" data-enable="${1-p.enabled}">${p.enabled?'停用':'启用'}</button></div>
 <p>${esc(p.cron)}　${esc(p.zone)} · ${p.model==='mock'&&v.config.topic===researchTopic?'本地检索':modelName(p.model)} · ${p.delivery==='test'?'审批后模拟投递':'仅保存草稿'}</p>
 <b>${p.enabled?'下次执行 '+fmt(p.next_at,p.zone):'计划已停用'}</b>
 <details><summary>最近触发</summary>${p.history.map(t=>`<p>${fmt(t.due_at,p.zone)}　${states[t.status]} ${t.run_id?`<button class="text" data-detail="${t.run_id}">查看任务</button>`:''}</p>`).join('')||'<p>暂无触发记录</p>'}</details></div>`;
 }).join('')||'<p>还没有计划。新建后可预览未来五次触发时间。</p>';
}
function scheduleForm(){
 show('新建计划',`<label>绑定版本<select id="agent">${agents.map(a=>`<option value="${a.id}">${esc(a.config.name)} · v${a.number}</option>`).join('')}</select></label>
 <label>Cron 表达式（分 时 日 月 周）<input id="cron" value="0 8 * * *"></label>
 <label>时区<input id="zone" value="Asia/Shanghai"></label>${modelOptions()}${deliveryOptions()}
 <p>中断后仅补最近 24 小时内的最新时段。前次未完成时，只保留最新待执行时段。</p>
 <div id="preview"></div><div class="row"><button data-preview>预览时间</button>
 <button class="primary" data-create disabled>启用计划</button></div>`);
 refreshRoute();
 panel.oninput=()=>{if($('[data-create]')){$('[data-create]').disabled=true;$('#preview').innerHTML=''}};
}
function reviewBox(d){
 const a=d.approval;
 if(!a)return '';
 return `<p>目标为本地测试群，审批截止 ${stamp(a.expires)}。摘要 ${a.fingerprint.slice(0,12)}</p>
 ${a.decision?`<p>${a.decision==='approve'?'已批准':'已拒绝'}　${esc(a.reason)}</p>`:''}
 ${d.action?`<p>模拟投递 ${d.action.state}　回执 ${d.action.receipt||'待核对'}</p>`:''}
 ${d.status==='WAIT_APPROVAL'&&Date.now()<a.expires?`
 <label>独立审批密钥<input type="password" id="reviewKey" autocomplete="off"></label>
 <label>审批意见（拒绝时必填）<input maxlength="200" id="why"></label>
 <div class="row"><button class="primary" data-decision="approve" data-id="${d.id}" data-rev="${d.revision}" data-fp="${a.fingerprint}">批准模拟投递</button>
 <button data-decision="reject" data-id="${d.id}" data-rev="${d.revision}" data-fp="${a.fingerprint}">拒绝</button></div>`:''}`;
}
async function operationalAction(d){
 if(d.preview!==undefined||d.create!==undefined){
  const body={...routeBody(),agent_version:$('#agent').value,cron:$('#cron').value,zone:$('#zone').value,delivery:$('#delivery').value};
  const res=await api('schedules'+(d.create!==undefined?'':'/preview'),body);
  if(d.create!==undefined)dialog.close();
  else if($('#preview')&&body.cron===$('#cron').value&&body.zone===$('#zone').value){
   $('#preview').innerHTML=res.times.map(t=>`<p>${fmt(t,body.zone)}</p>`).join('');
   $('[data-create]').disabled=false;$('#error').textContent='';
  }
 }
 if(d.switch||d.stop!==undefined){
   await api(d.switch?'schedules/'+d.switch+'/switch':'controls',{enabled:(d.enable??d.stop)==='1'},d.rev);
   await refresh();
 }
 if(d.decision){
   await api('approvals/'+d.id+'/decisions',{decision:d.decision,reason:$('#why').value,fingerprint:d.fp},d.rev,$('#reviewKey').value);
   await detail(d.id);
 }
}
