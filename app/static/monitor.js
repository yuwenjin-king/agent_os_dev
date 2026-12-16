function renderMonitor(s){
  const panel=$('#monitor'), hint=$('#monitorHint');
  const alerts=Object.values(s.alerts||{});
  const fresh=s.status==='live';
  const disconnected=s.status==='offline';
  const stale={missing:'未收到巡检数据',disabled:'未启用独立巡检',stale:'巡检数据已过期',offline:'监控接口连接失败'}[s.status];
  const paused=s.metrics?.stopped;
  const waiting=!s.last||!s.acceptance?.ok;
  const title=stale||(s.unreachable?'业务接口暂时不可达':alerts.length?alerts.length+' 项告警':paused?'派发已暂停':s.acceptance?.ok===false?'读写检查失败':waiting?'等待巡检通过':'巡检正常');
  const flag=!fresh||s.unreachable||alerts.length||s.acceptance?.ok===false;
  hint.hidden=page!=='home'||(!flag&& !paused)||s.status==='disabled';
  hint.textContent=title+' · 查看系统监控 →';
  if(page!=='monitor')return;
  const m=s.metrics||{}, last=s.last;
  const time=t=>t?stamp(t):'暂无';
  const ago=t=>t==null?'暂无':Math.max(0,Math.floor((m.at-t)/1000))+' 秒';
  const severity={critical:'紧急',warning:'提醒',resolved:'已恢复'};
  const row=e=>`<div class="incident"><span class="badge ${e.severity==='resolved'?'SUCCEEDED':e.severity==='critical'?'FAILED':'RETRY_WAIT'}">${severity[e.severity]}</span>
    <div>${esc(e.message)}<small>${time(e.at)}${e.severity==='resolved'?' · 持续 '+Math.round((e.at-e.since)/1000)+' 秒':''}</small></div></div>`;
  const card=(name,value,info)=>`<div class="card"><small>${name}</small><strong>${esc(value)}</strong><small>${esc(info)}</small></div>`;
  panel.innerHTML=`<div class="card"><div class="bar"><h2>独立巡检</h2><span class="badge ${flag?'FAILED':paused||waiting?'RETRY_WAIT':'SUCCEEDED'}">${title}</span></div>
    <p>最近采样　${time(s.checked_at)}　·　业务数据　${time(m.at)}</p>
    ${!fresh?`<p>${disconnected?'无法获取最新状态。':'请检查 monitor 容器和共享卷。'} 历史结果仅供参考。</p>`:''}
    ${paused?'<p>派发已暂停，暂停期间跳过新草稿巡检，保留尚未解除的告警。</p>':''}
    ${alerts.map(row).join('')}</div>
    <div class="cards">
    ${card('数据库写入与读回',s.acceptance?(s.acceptance.ok?s.acceptance.ms+' ms':'失败'):'等待采样',time(s.acceptance?.at))}
    ${card('Worker 心跳距采样',ago(m.heartbeat),'超过 30 秒触发紧急告警')}
    ${card('业务待执行',m.at?m.queued+' 项':'—','另有 '+(m.probes??'—')+' 项巡检 · 最久等待 '+(m.oldest?ago(m.oldest):'—'))}
    ${card('端到端草稿',last?(last.ok?'校验通过':'失败'):'等待结果',last?last.reason+' · '+time(last.finished):'每 5 分钟测试一次')}
    ${card('模型错误 / 调用',m.at?m.errors+' / '+m.calls:'—','近 5 分钟 · 不含待确认请求')}
    ${card('待核对投递',m.at?m.uncertain+' 项':'—','不确定的投递保持冻结')}
    </div>
    <div class="bar monitor-actions"><button data-status="QUEUED">查看排队任务</button><button data-status="RECONCILING">查看待核对任务</button>
    ${last?.id?`<button data-detail="${esc(last.id)}">查看最近巡检草稿</button>`:''}</div>
    ${monitorHistory(s.hours)}
    <div class="card"><h2>跨主机监控</h2><p>由 REMOTE_MONITORS 配置的远端巡检节点。</p>
    ${(s.fleet||[]).map(h=>`<div class="incident"><span class="badge ${h.status==='ok'?'SUCCEEDED':'FAILED'}">${h.status==='ok'?'正常':'异常'}</span>
      <div>${esc(h.name)}${h.alerts?' · '+h.alerts+' 项告警':''}<small>${esc(h.error||('最近快照 '+time(h.checked_at)))}</small></div></div>`).join('')||'<small>未配置远端主机</small>'}</div>
    <div class="card"><h2>外部通知记录</h2><p>告警与恢复通过主备 Webhook 外发，紧急告警 5 分钟未恢复升级备班（主备 Webhook 环境变量配置）。待发送 ${ (s.outbox||[]).length } 条。</p>
    ${(s.deliveries||[]).slice(0,8).map(n=>`<div class="incident"><span class="badge ${n.status==='delivered'?'SUCCEEDED':'FAILED'}">${n.event==='resolved'?'恢复':n.event==='escalate'?'升级':'告警'}</span>
      <div>${esc(n.key)} · ${esc(n.severity)}　${n.channel==='backup'?'备用渠道':'主渠道'}${n.status==='failed'?' · 投递失败':''}<small>${time(n.delivered_at||n.at)}</small></div></div>`).join('')||'<small>暂无外发记录</small>'}</div>
    <div class="card"><h2>告警与恢复记录</h2><p>仅保存在本机，最近 100 次状态变化。</p>
    ${(s.events||[]).map(row).join('')||'<small>暂无记录</small>'}</div>`;
}
let lastMonitor={};
async function refreshMonitor(seq){
  try{
    const data=await api('monitor');
    if(seq!==epoch)return;
    lastMonitor=data;
    renderMonitor(data);
  }catch{
    if(seq===epoch)renderMonitor({...lastMonitor,status:'offline'});
  }
}
function monitorHistory(hours){
  if(!hours?.length)return '';
  const sum=key=>hours.reduce((total,h)=>total+h[key],0);
  const bars=hours.map(h=>{
    const t=h.passed+h.failed+h.missing;
    const label=stamp(h.at)+' 起 · '+(t?`成功 ${h.passed}，失败 ${h.failed}，缺测 ${h.missing}`:'没有记录');
    return `<span class="${!t?'empty':h.failed?'bad':h.missing?'gap':'good'}" role="img" aria-label="${esc(label)}" title="${esc(label)}"></span>`;
  }).join('');
  return `<div class="card history"><h2>最近 24 小时 · 数据库读写</h2>
    <p>成功 ${sum('passed')} 次　失败 ${sum('failed')} 次　缺测 ${sum('missing')} 分钟</p>
    <div class="history-bars">${bars}</div>
    <small>从左到右每格一小时。绿色为成功，红色含失败，橙色有缺测，灰色暂无记录。首次启动前的时间不计入缺测。</small></div>`;
}
