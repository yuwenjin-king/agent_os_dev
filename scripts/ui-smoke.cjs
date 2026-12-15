// Localhost only. This creates two offline replays and one simulated retry, never a recurring schedule.
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
(async()=>{
 const browser=await chromium.launch({channel:'chrome',headless:true});
 try{
 const page=await browser.newPage({viewport:{width:1280,height:900}});
 page.setDefaultTimeout(15000);
 const errors=[];
 page.on('pageerror',err=>errors.push(err.message));
 await page.goto('http://127.0.0.1:8787/');
 const click=name=>page.getByRole('button',{name,exact:true}).click();
 await page.locator('#ops').getByText(/Temporal/).waitFor();
 await click('模型用量');
 await page.getByRole('heading',{name:'今日在线用量'}).waitFor();
 if(process.env.CAPTURE_UI)await page.screenshot({path:'/private/tmp/agent-models.png'});
 for (const [id,model] of [['replay-qwen','qwen4-max'],['replay-deepseek','deepseek-v4.1-flash-1017']]){
   await page.locator('[data-replay="'+id+'"]').click();
   await page.locator('dialog .SUCCEEDED').waitFor();
   const draft=await page.locator('dialog pre').innerText();
   assert.ok(draft.includes('离线回放 '+model));
   assert.equal(draft.split('出处：').length,4);
   const href=await page.locator('dialog .download').getAttribute('href');
   const md=await page.request.get(new URL(href,page.url()).href);
   assert.equal((await md.text()).trim(),draft.trim());
   await click('关闭');
 }
 await click('定时计划');
 await click('＋ 新建计划');
 await click('预览时间');
 await page.locator('#preview p').nth(4).waitFor();
 assert.equal(await page.locator('#preview p').count(),5);
 await click('关闭');
 await click('运行概览');
 await click('＋ 新建任务');
 await page.locator('#mode').selectOption('transient');
 await click('生成简报');
 await page.locator('dialog .SUCCEEDED').waitFor();
 await page.locator('dialog').getByText(/重试 1 次/).waitFor();
 await click('关闭');
 await page.setViewportSize({width:390,height:840});
 await click('模型用量');
 await page.locator('#models .usage').waitFor();
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
 await click('待审批');
 await page.getByRole('heading',{name:'等待审批'}).waitFor();
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
 assert.deepEqual(errors,[]);
 console.log('Schedule preview, retry -> verified draft, mobile approvals passed.');
 }finally{await browser.close()}
})().catch(e=>{console.error(e.message);process.exitCode=1});
