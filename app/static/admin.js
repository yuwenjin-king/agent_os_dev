let adminTab='backups', sourcePresets=[];
const adminTabs=[['backups','备份恢复'],['sources','数据源'],['creds','模型凭证'],['memory','长期记忆'],['tools','MCP 工具'],['users','账号与工作区'],['audit','审计日志']];
const sourceKindLabels={rss:'RSS / Atom',json_api:'JSON API',ai_sales:'AI Sales'};
const adminRoles={admin:'管理员',operator:'操作员',viewer:'只读'};

function adminShell(){
  $('#admin').innerHTML=`<div class="bar"><div><h2>管理中心</h2><p>备份、长期凭证、记忆库、MCP 工具与权限审计。</p></div></div>
    <div class="tabs">${adminTabs.map(([k,n])=>`<button class="${k===adminTab?'active':''}" data-atab="${k}">${n}</button>`).join('')}</div>
    <div id="adminBody">加载中…</div><p id="adminError" role="alert"></p>`;
}

async function refreshAdmin(){
  if(!currentUser){try{currentUser=await fetch('/v1/auth/me').then(r=>r.json())}catch{}}
  if(!currentUser||!currentUser.authenticated){return}
  if(currentUser.role!=='admin'){
    $('#admin').innerHTML='<div class="card"><h2>管理中心</h2><p>当前账号没有管理员权限。</p></div>';return;
  }
  adminShell();
  await adminLoad();
}

async function adminLoad(){
  const body=$('#adminBody');
  if(!body)return;
  try{
    if(adminTab==='backups'){
      const data=await api('backups');
      body.innerHTML=`<div class="bar"><h2>数据库备份</h2><button class="primary" data-act="bcreate">立即备份</button></div>
        <p>每 ${Math.round(data.interval_seconds/3600)} 小时自动备份，保留 ${data.keep_days} 天。恢复请使用 CLI 并先停止写入。</p>
        ${data.last_error?`<p>最近错误：${esc(data.last_error.message)}</p>`:''}
        <div class="table"><table><thead><tr><th>文件</th><th>类型</th><th>大小</th><th>创建时间</th><th>SHA-256</th><th></th></tr></thead><tbody>
        ${(data.backups||[]).map(b=>`<tr><td>${esc(b.name)}</td><td>${esc(b.kind)}</td><td>${(b.size/1024).toFixed(1)} KB</td><td>${stamp(b.created_at)}</td><td><code>${esc((b.sha256||'').slice(0,12))}…</code></td><td><button class="text" data-act="bverify" data-id="${esc(b.name)}">校验</button></td></tr>`).join('')||'<tr><td colspan="6">暂无备份</td></tr>'}
        </tbody></table></div>`;
    }else if(adminTab==='sources'){
      const [list,presets]=await Promise.all([api('sources?include_builtin=true&include_disabled=true'),api('sources/presets')]);
      sourcePresets=presets||[];
      body.innerHTML=`<div class="card"><h2>快速预置数据源</h2><p>点击预置模板自动填充下方表单。接入 AI_Sales 时可填写企业 API Token（<code>ais_...</code>，本地演示模式可留空）。</p>
        <div class="row" style="flex-wrap:wrap;gap:6px">${sourcePresets.map((p,i)=>`<button data-act="spreset" data-idx="${i}">${esc(p.name)} (${esc(sourceKindLabels[p.kind]||p.kind)})</button>`).join('')}</div></div>
        <div class="card"><h2>注册真实数据源</h2><p>支持 HTTPS RSS/Atom 订阅源、带加密认证头的 JSON API 与 AI_Sales CRM 适配器。认证凭据只写加密存储（需 CREDENTIAL_KEY）。</p>
        <div class="form-grid"><label>编号（小写英文）<input id="srcKey" placeholder="ai-sales-deals"></label><label>显示名称<input id="srcName" placeholder="AI Sales 商机漏斗"></label>
        <label>类型<select id="srcKind"><option value="ai_sales">AI Sales CRM</option><option value="rss">RSS / Atom</option><option value="json_api">JSON API</option></select></label>
        <label>地址<input id="srcUrl" placeholder="http://127.0.0.1:5088"></label></div>
        <div class="form-grid"><label>认证请求头（可选）<input id="srcHeader" placeholder="Authorization"></label><label>认证凭据 / Bearer Token（只写，可选）<input id="srcToken" type="password" autocomplete="off" placeholder="ais_..."></label></div>
        <label>配置 JSON<textarea id="srcConfig">{"dataset":"deals","stage":"active"}</textarea></label>
        <label>亲和关键词（逗号分隔，供自适应规划优先匹配）<input id="srcKeywords" placeholder="销售,商机,超期,报价,签约"></label>
        <button class="primary" data-act="screate">保存数据源</button><div id="sourceTestResult"></div></div>
        <div class="table"><table><thead><tr><th>编号</th><th>名称</th><th>类型</th><th>地址</th><th>凭据</th><th>状态</th><th>操作</th></tr></thead><tbody>
        ${list.map(s=>`<tr><td><code>${esc(s.key)}</code></td><td>${esc(s.name)}</td><td>${esc(sourceKindLabels[s.kind]||s.kind)}${s.builtin?' · 内置':''}</td><td>${esc(s.url)}</td><td>${s.has_secret?esc(s.key_hint):'无'}</td><td>${s.enabled?'启用':'停用'}</td><td>${s.builtin?'<small>内置只读</small>':`<button class="text" data-act="stest" data-id="${s.id}">测试</button> <button class="text" data-act="sswitch" data-id="${s.id}" data-enabled="${s.enabled?1:0}" data-rev="${s.revision}">${s.enabled?'停用':'启用'}</button> <button class="text" data-act="srotate" data-id="${s.id}" data-rev="${s.revision}">更新凭据</button>`}</td></tr>`).join('')||'<tr><td colspan="7">暂无数据源</td></tr>'}
        </tbody></table></div>`;
    }else if(adminTab==='creds'){
      const [creds,ops]=await Promise.all([api('models/credentials'),api('operations')]);
      body.innerHTML=`<div class="card"><h2>新增长期凭证</h2><p>密钥写入加密存储，仅显示末四位。需要环境变量 CREDENTIAL_KEY。</p>
        <div class="form-grid"><label>模型<select id="credModel"><option value="qwen4-max">Qwen4-Max</option><option value="deepseek-v4.1-flash-1017">DeepSeek V4.1 Flash</option></select></label>
        <label>兼容接口地址<input id="credUrl" placeholder="https://实例.区域.maas.aliyuncs.com/compatible-mode/v1"></label></div>
        <label>API Key（只写）<input id="credKey" type="password" autocomplete="off"></label>
        <button class="primary" data-act="ccreate">保存凭证</button></div>
        <div class="table"><table><thead><tr><th>模型</th><th>地址</th><th>密钥</th><th>状态</th><th>版本</th><th></th></tr></thead><tbody>
        ${creds.map(c=>`<tr><td>${esc(c.model)}</td><td>${esc(c.url)}</td><td>${esc(c.key_hint)}</td><td>${c.active?'启用':'停用'}</td><td>v${c.revision}</td><td><button class="text" data-act="cswitch" data-id="${c.id}" data-active="${c.active?1:0}" data-rev="${c.revision}">${c.active?'停用':'启用'}</button></td></tr>`).join('')||'<tr><td colspan="6">暂无长期凭证</td></tr>'}
        </tbody></table></div>
        <div class="card"><h2>路由熔断</h2><p>同一模型连续 5 次可重试失败后熔断 60 秒，随后仅放行一次探测。</p>
        ${(ops.gateway.circuits||[]).map(x=>`<p>${esc(modelName(x.model))} · ${x.state==='closed'?'正常':x.state==='open'?'熔断中':'半开探测'} · 失败 ${x.failures} 次</p>`).join('')||'<p>暂无熔断记录</p>'}</div>`;
    }else if(adminTab==='memory'){
      const data=await api('memory');
      body.innerHTML=`<div class="card"><h2>检索记忆</h2><div class="row"><input id="memQuery" placeholder="输入问题或关键词" style="flex:1"><button data-act="msearch">检索</button></div><div id="memResults"></div></div>
        <div class="card"><h2>添加记忆</h2><div class="form-grid"><label>标题<input id="memTitle"></label><label>来源<input id="memSource" value="管理台"></label></div>
        <label>内容<textarea id="memContent"></textarea></label><label>保留天数<input id="memTtl" type="number" value="30" min="1" max="365"></label>
        <button class="primary" data-act="madd">保存记忆</button></div>
        <div class="table"><table><thead><tr><th>标题</th><th>来源</th><th>分块</th><th>到期</th><th></th></tr></thead><tbody>
        ${data.items.map(d=>`<tr><td>${esc(d.title)}</td><td>${esc(d.source)}</td><td>${d.chunks}</td><td>${stamp(d.expires_at)}</td><td><button class="text" data-act="mdel" data-id="${d.id}">删除</button></td></tr>`).join('')||'<tr><td colspan="5">暂无记忆</td></tr>'}
        </tbody></table></div>`;
    }else if(adminTab==='tools'){
      const list=await api('tools?include_disabled=true');
      body.innerHTML=`<div class="card"><h2>注册 MCP 风格工具</h2><p>L4 高影响工具禁止注册；L3 对外工具调用需独立审批密钥。</p>
        <div class="form-grid"><label>名称<input id="toolName" placeholder="search-docs"></label><label>版本<input id="toolVersion" value="1.0.0"></label>
        <label>级别<select id="toolLevel"><option value="1">L1 读取</option><option value="2">L2 内部写入</option><option value="3">L3 对外发送</option></select></label>
        <label>方法<select id="toolMethod"><option>POST</option><option>GET</option></select></label></div>
        <label>端点<input id="toolEndpoint" placeholder="https://tools.example/api/search"></label>
        <div class="form-grid"><label>允许主机（逗号分隔，留空为端点主机）<input id="toolTargets"></label><label>超时毫秒<input id="toolTimeout" type="number" value="5000"></label></div>
        <label>说明<input id="toolDesc"></label>
        <button class="primary" data-act="tcreate">注册工具</button></div>
        <div class="table"><table><thead><tr><th>名称</th><th>版本</th><th>级别</th><th>端点</th><th>状态</th><th></th></tr></thead><tbody>
        ${list.map(t=>`<tr><td>${esc(t.name)}</td><td>${esc(t.version)}</td><td>L${t.level}</td><td>${esc(t.endpoint)}</td><td>${t.enabled?'启用':'停用'}</td><td><button class="text" data-act="tswitch" data-id="${t.id}" data-enabled="${t.enabled?1:0}" data-rev="${t.revision}">${t.enabled?'停用':'启用'}</button></td></tr>`).join('')||'<tr><td colspan="6">暂无工具</td></tr>'}
        </tbody></table></div>
        <div class="card"><h2>调用工具</h2><label>工具<select id="invokeTool">${list.filter(t=>t.enabled).map(t=>`<option value="${t.id}">${esc(t.name)} v${esc(t.version)} · L${t.level}</option>`).join('')}</select></label>
        <label>输入 JSON<textarea id="invokeInput">{"query": ""}</textarea></label>
        <label>L3 审批单号（仅 L3 需要，申请并经独立审批后填写）<input id="invokeApproval" placeholder="approval id"></label>
        <div class="row"><input id="invokeToken" type="password" autocomplete="off" placeholder="审批密钥（仅审批决定需要）" style="flex:1">
        <button data-act="trequest">申请 L3 审批</button><button data-act="tapprove">同意审批</button><button data-act="treject">拒绝审批</button></div>
        <button class="primary" data-act="tinvoke">调用</button><div id="toolResult"></div></div>`;
    }else if(adminTab==='users'){
      const [users,workspaces]=await Promise.all([api('users'),api('workspaces')]);
      body.innerHTML=`<div class="form-grid">
        <div class="card"><h2>新建工作区</h2><label>编号<input id="wsId" placeholder="team-b"></label><label>名称<input id="wsName"></label><button class="primary" data-act="wcreate">创建</button></div>
        <div class="card"><h2>新建账号</h2><label>用户名<input id="uName"></label><label>密码（至少 8 位）<input id="uPass" type="password" autocomplete="new-password"></label>
        <label>工作区<select id="uWorkspace">${workspaces.map(w=>`<option value="${esc(w.id)}">${esc(w.name)} (${esc(w.id)})</option>`).join('')}</select></label>
        <label>角色<select id="uRole"><option value="operator">操作员</option><option value="viewer">只读</option><option value="admin">管理员</option></select></label>
        <button class="primary" data-act="ucreate">创建账号</button></div></div>
        <div class="table"><table><thead><tr><th>用户名</th><th>工作区</th><th>角色</th><th>状态</th><th>创建时间</th></tr></thead><tbody>
        ${users.map(u=>`<tr><td>${esc(u.username)}</td><td>${esc(u.workspace_id)}</td><td>${adminRoles[u.role]||esc(u.role)}</td><td>${u.enabled?'启用':'停用'}</td><td>${stamp(u.created_at)}</td></tr>`).join('')||'<tr><td colspan="5">暂无账号</td></tr>'}
        </tbody></table></div>`;
    }else if(adminTab==='audit'){
      const data=await api('audit?limit=100');
      body.innerHTML=`<div class="table"><table><thead><tr><th>时间</th><th>操作者</th><th>工作区</th><th>动作</th><th>对象</th></tr></thead><tbody>
        ${data.items.map(a=>`<tr><td>${stamp(a.created_at)}</td><td>${esc(a.actor)}</td><td>${esc(a.workspace_id)}</td><td>${esc(a.action)}</td><td>${esc(a.target)}</td></tr>`).join('')||'<tr><td colspan="5">暂无审计记录</td></tr>'}
        </tbody></table></div>`;
    }
    $('#adminError').textContent='';
  }catch(e){$('#adminError').textContent=e.message}
}

document.addEventListener('click',async e=>{
  const tab=e.target.closest('#admin [data-atab]');
  if(tab){e.stopImmediatePropagation();adminTab=tab.dataset.atab;await refreshAdmin();return}
  const b=e.target.closest('#admin [data-act]');
  if(!b)return;
  e.stopImmediatePropagation();
  const d=b.dataset, err=$('#adminError');
  if(err)err.textContent='';
  const run=async fn=>{try{await fn()}catch(ex){if(err)err.textContent=ex.message;else report(ex)}};
  await run(async()=>{
    if(d.act==='bcreate'){await api('backups',{});await adminLoad()}
    if(d.act==='bverify'){const r=await api(`backups/${encodeURIComponent(d.id)}/verify`,{});if($('#adminError'))$('#adminError').textContent=r.ok?'校验通过':'校验失败：'+r.error}
    if(d.act==='spreset'){
      const p=sourcePresets[Number(d.idx)];
      if(p){
        $('#srcKey').value=p.key;$('#srcName').value=p.name;$('#srcKind').value=p.kind;$('#srcUrl').value=p.url;
        $('#srcConfig').value=JSON.stringify(p.config||{},null,0);
        $('#srcKeywords').value=(p.keywords||[]).join(',');
        $('#srcHeader').value=p.kind==='ai_sales'?'Authorization':'';
      }
    }
    if(d.act==='screate'){
      const cfg=JSON.parse($('#srcConfig').value||'{}');
      const kw=$('#srcKeywords').value.split(/[,，]/).map(x=>x.trim()).filter(Boolean);
      await api('sources',{key:$('#srcKey').value,name:$('#srcName').value,kind:$('#srcKind').value,
        url:$('#srcUrl').value,config:cfg,auth_header:$('#srcHeader').value,auth_token:$('#srcToken').value,keywords:kw});
      await adminLoad();
    }
    if(d.act==='sswitch'){
      await api(`sources/${d.id}/switch`,{enabled:d.enabled!=='1'},Number(d.rev));
      await adminLoad();
    }
    if(d.act==='srotate'){
      const tok=prompt('输入新认证凭据（留空表示清除凭据）');
      if(tok===null)return;
      await api(`sources/${d.id}/rotate`,{auth_token:tok},Number(d.rev));
      await adminLoad();
    }
    if(d.act==='stest'){
      const r=await api(`sources/${d.id}/test`,{});
      const box=$('#sourceTestResult');
      if(box){
        box.innerHTML=r.ok
          ?`<p><b>连通成功</b>（${esc(r.name)} · 共获取 ${r.count} 条）</p>${(r.samples||[]).map(x=>`<p><small>${esc(x.title)}：${esc(x.fact)}</small></p>`).join('')}`
          :`<p><b>连通失败</b>（${esc(r.name)}）：${esc(r.reason||'未知错误')}</p>`;
      }
    }
    if(d.act==='ccreate'){
      await api('models/credentials',{model:$('#credModel').value,url:$('#credUrl').value,api_key:$('#credKey').value});
      await adminLoad();
    }
    if(d.act==='cswitch'){
      await api(`models/credentials/${d.id}/switch`,{active:d.active!=='1'},Number(d.rev));
      await adminLoad();
    }
    if(d.act==='msearch'){
      const r=await api('memory/search',{query:$('#memQuery').value,limit:10});
      $('#memResults').innerHTML=r.items.map(x=>`<p><b>${esc(x.title)}</b> · 相关度 ${x.score} · ${esc(x.source)}<br>${esc(x.content)}</p>`).join('')||'<small>没有匹配结果</small>';
    }
    if(d.act==='madd'){
      await api('memory',{title:$('#memTitle').value,source:$('#memSource').value,content:$('#memContent').value,ttl_days:Number($('#memTtl').value)});
      await adminLoad();
    }
    if(d.act==='mdel'){
      const res=await fetch('/v1/memory/'+d.id,{method:'DELETE',headers:{'Idempotency-Key':crypto.randomUUID()}});
      if(!res.ok)throw Error((await res.json()).message||'删除失败');
      await adminLoad();
    }
    if(d.act==='tcreate'){
      const targets=$('#toolTargets').value.split(',').map(x=>x.trim()).filter(Boolean);
      await api('tools',{name:$('#toolName').value,version:$('#toolVersion').value,description:$('#toolDesc').value,
        level:Number($('#toolLevel').value),endpoint:$('#toolEndpoint').value,method:$('#toolMethod').value,
        allowed_targets:targets,timeout_ms:Number($('#toolTimeout').value),input_schema:{type:'object'},
        output_schema:{type:'object'},cost_cents:0,idempotent:true});
      await adminLoad();
    }
    if(d.act==='tswitch'){
      await api(`tools/${d.id}/switch`,{enabled:d.enabled!=='1'},Number(d.rev));
      await adminLoad();
    }
    if(d.act==='trequest'){
      const input=JSON.parse($('#invokeInput').value||'{}');
      const a=await api(`tools/${$('#invokeTool').value}/approvals`,{input});
      $('#invokeApproval').value=a.id;
      $('#toolResult').innerHTML=`<p>已申请审批单 ${esc(a.id)} · 版本 r${a.revision}</p><p>摘要 <code>${esc(a.fingerprint)}</code></p>`;
    }
    if(d.act==='tapprove'||d.act==='treject'){
      const id=$('#invokeApproval').value.trim();
      if(!id)throw Error('请先申请或填写审批单号');
      const res=await fetch('/v1/tool-approvals/'+encodeURIComponent(id));
      if(!res.ok)throw Error((await res.json()).message||'审批单不存在');
      const a=await res.json();
      const decision=d.act==='tapprove'?'approve':'reject';
      const reason=decision==='reject'?(prompt('拒绝原因')||''):'';
      const out=await api(`tool-approvals/${a.id}/decisions`,{decision,fingerprint:a.fingerprint,reason},a.revision,$('#invokeToken').value);
      $('#toolResult').innerHTML=`<p>审批单 ${esc(out.id)} · 状态 ${esc(out.state)}</p>`;
    }
    if(d.act==='tinvoke'){
      const input=JSON.parse($('#invokeInput').value||'{}');
      const extra={}, approval=$('#invokeApproval').value.trim();
      if(approval)extra['X-Approval-Id']=approval;
      const r=await api(`tools/${$('#invokeTool').value}/invoke`,{input},undefined,undefined,extra);
      $('#toolResult').innerHTML=`<p>状态 ${esc(r.status)} · HTTP ${r.http_status??'—'} · ${r.replayed?'幂等重放':'新调用'}</p><pre>${esc(r.response||'')}</pre>`;
    }
    if(d.act==='wcreate'){await api('workspaces',{id:$('#wsId').value,name:$('#wsName').value});await adminLoad()}
    if(d.act==='ucreate'){
      await api('users',{username:$('#uName').value,password:$('#uPass').value,workspace_id:$('#uWorkspace').value,role:$('#uRole').value});
      await adminLoad();
    }
  });
});
