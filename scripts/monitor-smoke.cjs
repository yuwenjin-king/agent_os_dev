// Read-only UI checks. The outage is simulated inside this browser tab.
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
(async()=>{
  const browser=await chromium.launch({channel:'chrome',headless:true});
  try{
    const page=await browser.newPage({viewport:{width:1280,height:920}});
    const errors=[];
    page.on('pageerror', e=>errors.push(e.message));
    await page.goto('http://127.0.0.1:8787/#monitor');
    const panel=page.locator('#monitor');
    await panel.getByText('巡检正常',{exact:true}).waitFor({timeout:85000});
    const data=await (await page.request.get('http://127.0.0.1:8787/v1/monitor')).json();
    assert.equal(data.status,'live');
    assert.ok(data.acceptance.ok && data.last.ok && !data.metrics.stopped);
    assert.equal(await panel.locator('.history-bars span').count(),24);
    assert.ok(data.hours.some(h=>h.passed>0));
    const jobs=await (await page.request.get('http://127.0.0.1:8787/v1/runs?limit=100')).json();
    assert.ok(!jobs.items.some(j=>j.id===data.last.id));
    await panel.getByText('查看最近巡检草稿').click();
    await page.locator('dialog .SUCCEEDED').waitFor();
    assert.equal(await page.locator('dialog [data-publish], dialog [data-cmd]').count(),0);
    assert.ok((await page.locator('dialog pre').innerText()).includes('合成样本'));
    await page.getByRole('button',{name:'关闭'}).click();
    await page.route('**/v1/monitor',route=>route.fulfill({json:{...data,status:'stale'}}));
    await page.reload();
    await panel.getByText('巡检数据已过期').waitFor();
    await page.setViewportSize({width:390,height:844});
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
    await panel.getByText('查看排队任务').click();
    assert.equal(await page.locator('#status').inputValue(),'QUEUED');
    assert.deepEqual(errors,[]);
    console.log('Live monitor, Temporal draft, isolation, stale snapshot, mobile and navigation passed.',data.last.id);
  }finally{await browser.close()}
})().catch(e=>{console.error(e.message);process.exitCode=1});
