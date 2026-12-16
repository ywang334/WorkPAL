import {expect,test} from '@playwright/test';
import {loginForBrowser} from './office-helpers';

test('排队、工具执行、断线和保存期间不沿用思考状态',async({page,request})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  const id='progress-test',time='2026-12-01T03:00:00Z';
  const conversation={id,title:'活动测试',agent_id:'builtin-agent-general-assistant',agent_title:'通用助手',created_at:time,examples:[]};
  const run={id:'execution-test',kind:'agent',status:'running',conversation_id:id,created_at:time,
    events:[{time,label:'正在思考'}],files:[],result:null,error:null};
  await page.route('**/api/v1/conversations',route=>route.fulfill({json:{items:[conversation]}}));
  await page.route('**/api/v1/conversations/'+id+'/messages',route=>route.fulfill({json:{items:[
    {id:'question',role:'user',content:'读取文档',execution_id:run.id,created_at:time,files:[]},
  ]}}));
  await page.route('**/api/v1/executions?conversation_id='+id,route=>route.fulfill({json:[{...run,status:'queued'}]}));
  await page.addInitScript(()=>{
    class ProgressStream {
      onmessage?: (e:MessageEvent)=>void;
      onerror?: ()=>void;
      constructor() {
        Object.assign(window,{pushStatus:(event:unknown)=>event
          ?this.onmessage?.(new MessageEvent('message',{data:JSON.stringify(event)}))
          :this.onerror?.()});
      }
      close() {}
    }
    Object.assign(window,{EventSource:ProgressStream});
  });
  await page.goto('/#work/'+id);
  const head=page.locator('.wp-turn-head');
  const send=(value:unknown)=>page.evaluate(data=>(window as Window & {pushStatus:(v:unknown)=>void}).pushStatus(data),value);
  await expect(head).toHaveText('已收到请求，正在排队');
  await page.waitForFunction(()=>'pushStatus' in window);
  await send({execution:run,activity:'thinking'});
  await expect(head).toHaveText('正在思考');
  await send({activity:'tool'});
  await expect(head).toHaveText('正在执行工具');
  const loading={...run,events:[...run.events,{time,label:'正在加载 Skill'}]};
  await send({execution:loading,activity:'tool'});
  await expect(head).toHaveText('正在加载 Skill');
  await send(null);
  await expect(head).toHaveText('正在重新连接');
  await send({execution:{...run,events:[...loading.events,{time,label:'正在保存会话和文件'}]}});
  await send({execution:run,activity:'thinking'});
  await expect(head).toHaveText('正在保存会话和文件');
});

test('执行时逐步显示真实活动，结束后在回答末尾显示总耗时，刷新可回看',async({page,request})=>{
  test.setTimeout(60000);
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/');
  await page.getByRole('textbox',{name:'任务要求'}).fill('验证流式状态');
  await page.getByRole('button',{name:'发送消息'}).click();
  const current=page.locator('.wp-turn-head'),active=page.locator('.wp-turn-active');
  await expect(current).toHaveText('正在思考',{timeout:15000});
  const details=active.getByRole('list',{name:'执行步骤'});
  await expect(current).toHaveAttribute('aria-expanded','false');
  await expect(details).toHaveCount(0);
  await expect(active).not.toContainText('已用时');
  await expect(current).toHaveText('正在隔离环境中运行 Python',{timeout:15000});
  const live=active.locator('.wp-live'),intro='我先计算表达式，再整理结果。';
  await expect(live).toHaveText(intro);
  await current.focus();await page.keyboard.press('Enter');
  await expect(details).toContainText('已收到请求');
  await expect(details).toContainText('正在隔离环境中运行 Python');
  await expect(details).toHaveCSS('border-left-width','0px');
  await expect(current).toHaveText('正在思考',{timeout:15000});
  await expect(live).toHaveText(intro);
  await page.reload();
  await expect(current).toHaveAttribute('aria-expanded','false');
  await expect(details).toHaveCount(0);
  await expect(page.getByText(/已用时/)).toHaveCount(0);
  await expect(live).toHaveText(intro);
  await expect(live).toContainText('公开段落',{timeout:15000});
  await expect(live).not.toContainText(intro);
  await expect(current).toHaveText('正在生成回答');
  const footer=page.locator('article.assistant + .wp-turn-finished');
  await expect(footer).toContainText('已用时',{timeout:15000});
  await expect(active).toHaveCount(0);
  const finished=await footer.innerText();
  await footer.getByRole('button').click();
  await expect(footer.getByRole('list',{name:'执行步骤'})).toHaveCSS('border-left-width','0px');
  const steps=footer.locator('li');
  const labels=await steps.allTextContents();
  let last=-1;
  for(const event of ['思考','生成回答','正在隔离环境中运行 Python','已取得代码运行结果','思考','生成回答','任务已完成']){
    last=labels.findIndex((label,i)=>i>last && label.includes(event));
    expect(last,event).toBeGreaterThanOrEqual(0);
  }
  await page.reload();
  await expect(footer).toHaveText(finished);
  await footer.getByRole('button').click();await expect(footer.locator('li')).toHaveText(labels);
});

test('附件状态关联实际处理的文件，运行中与结束后的步骤默认折叠',async({page,request})=>{
  test.setTimeout(75000);
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/');
  await page.locator('.wp-composer input[type=file]').setInputFiles({
    name:'进度测试.csv',mimeType:'text/csv',buffer:Buffer.from('编号,数量\n003,6\n'),
  });
  await expect(page.locator('.wp-chips')).toContainText('进度测试.csv');
  await page.getByRole('textbox',{name:'任务要求'}).fill('CSV转Excel');
  await page.getByRole('button',{name:'发送消息'}).click();
  const active=page.locator('.wp-turn-active');
  const current=active.getByRole('button',{name:'正在隔离环境中运行 Python，处理 1 个文件'});
  await expect(current).toBeVisible({timeout:15000});
  await expect(active.getByRole('list')).toHaveCount(0);
  await current.click();
  await expect(active.getByRole('list')).toContainText('已收到文件「进度测试.csv」');
  await current.click();
  await expect(active.getByRole('list')).toHaveCount(0);
  const footer=page.locator('.wp-turn-finished');
  await expect(footer.getByRole('button',{name:/已用时/})).toBeVisible({timeout:60000});
  await expect(footer.getByRole('list')).toHaveCount(0);
  await footer.getByRole('button',{name:/已用时/}).click();
  await expect(footer.getByRole('list')).toContainText('已生成「进度测试.xlsx」');
});

test('思考菜单支持滑杆键盘、外部点击、切换菜单和 Escape',async({page,request})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.route('**/api/v1/model-services',async route=>{
    const response=await route.fetch(),data=await response.json();
    await route.fulfill({response,json:{...data,items:data.items.map((item:object)=>({...item,adjustable_effort:true}))}});
  });
  await page.goto('/');
  const trigger=page.getByRole('button',{name:/调整思考强度/}),slider=page.getByRole('slider',{name:'思考强度'});
  await trigger.click();await slider.press('End');await expect(trigger).toHaveAccessibleName(/高/);
  await expect(trigger).toHaveCSS('caret-color','rgba(0, 0, 0, 0)');
  await page.locator('.wp-home h1').click();await expect(slider).toHaveCount(0);
  await trigger.click();await page.getByRole('textbox',{name:'任务要求'}).click();await expect(slider).toHaveCount(0);
  await trigger.click();await slider.press('Escape');await expect(trigger).toBeFocused();
  await trigger.click();await page.getByRole('button',{name:/添加文件或 Skill/}).click();await expect(slider).toHaveCount(0);
  await expect(page.getByRole('button',{name:'选择 Skill',exact:true})).toBeVisible();
});

for(const width of [1440,390]){
  test(`历史会话菜单悬浮、滚动定位、底部翻转及键盘退出 ${width}`,async({page,request},info)=>{
    await page.context().addCookies((await loginForBrowser(request)).cookies);
    await page.setViewportSize({width,height:650});
    await page.route('**/api/v1/conversations',async route=>{
      if(route.request().method()!=='GET')return route.continue();
      await route.fulfill({json:{items:Array.from({length:42},(_,n)=>({id:'history-'+n,title:'历史会话 '+n}))}});
    });
    await page.goto('/');
    if(width<761) await page.getByRole('button',{name:'展开主侧栏'}).click();
    const rows=page.locator('.wp-recent-row'),menu=page.getByRole('group',{name:'对话操作'});
    await expect(rows).toHaveCount(42);
    const layout=()=>rows.evaluateAll(els=>els.map(el=>el.getBoundingClientRect().y));
    const trigger=rows.nth(2).getByRole('button',{name:/更多操作/});
    await trigger.hover();const before=await layout();await trigger.click();
    await expect(menu).toBeInViewport();expect(await layout()).toEqual(before);
    expect(await menu.evaluate(el=>getComputedStyle(el).position)).toBe('fixed');
    await page.screenshot({path:info.outputPath('history-menu.png')});
    const top=(await menu.boundingBox())!.y;
    await page.locator('.of-sidebar-scroll').evaluate(el=>{el.scrollTop+=24;});
    await expect.poll(async()=>(await menu.boundingBox())?.y).toBe(top-24);
    await page.keyboard.press('Escape');await expect(menu).toHaveCount(0);await expect(trigger).toBeFocused();
    const last=rows.last().getByRole('button',{name:/更多操作/});
    await last.scrollIntoViewIfNeeded();await last.hover();const atEnd=await layout();await last.click();
    expect(await layout()).toEqual(atEnd);await expect(menu).toBeInViewport();
    const box=(await menu.boundingBox())!;expect(box.y+box.height).toBeLessThanOrEqual(650);
    const anchor=(await last.boundingBox())!;
    if(anchor.y+anchor.height+box.height+13>650)expect(box.y+box.height).toBeLessThanOrEqual(anchor.y);
    await page.locator('.wp-profile').click();await expect(menu).toHaveCount(0);
  });
}

test('停止生成后在最后一步显示固定耗时，重新打开仍可查看记录',async({page,request})=>{
  test.setTimeout(60000);
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  await page.goto('/');
  await page.getByRole('textbox',{name:'任务要求'}).fill('验证流式状态');
  await page.getByRole('button',{name:'发送消息'}).click();
  await expect(page.locator('.wp-turn-head')).toHaveText('正在思考',{timeout:20000});
  await page.getByRole('button',{name:'停止生成'}).click();
  const summary=page.locator('.wp-turn-finished button.wp-progress');
  await expect(summary).toHaveText(/已取消 · 已用时/);
  const text=await summary.innerText();await page.reload();await expect(summary).toHaveText(text);
  await summary.click();await expect(page.locator('.wp-steps')).toContainText('思考');
  await expect(page.locator('article.assistant')).toHaveCount(0);
});

test('旧会话和失败任务以各自的结束记录计算耗时，普通消息没有思考步骤',async({page,request})=>{
  await page.context().addCookies((await loginForBrowser(request)).cookies);
  const start='2026-12-01T03:00:00Z', end='2026-12-01T03:01:03Z', id='saved-turns';
  const conversation={id,title:'会话记录',agent_id:'builtin-agent-general-assistant',agent_title:'通用助手',created_at:start,examples:[]};
  const run={kind:'agent',conversation_id:id,created_at:start,events:[{time:start,label:'任务已排队'},{time:end,label:'任务已完成'}],files:[],result:null,error:null};
  await page.route('**/api/v1/conversations',route=>route.fulfill({json:{items:[conversation]}}));
  await page.route('**/api/v1/conversations/'+id+'/messages',route=>route.fulfill({json:{items:[
    {id:'q1',role:'user',content:'第一问',execution_id:'s'},
    {id:'a1',role:'assistant',content:'第一答',execution_id:'s'},
    {id:'q2',role:'user',content:'第二问',execution_id:'f'},
  ].map(m=>({...m,created_at:start,files:[]}))}}));
  await page.route('**/api/v1/executions?conversation_id='+id,route=>route.fulfill({json:[
    {...run,id:'f',status:'failed',finished_at:'2026-12-01T03:02:07Z',error:'工具退出'},
    {...run,id:'s',status:'succeeded'},
  ]}));
  await page.goto('/#work/'+id);
  const completed=page.locator('article.assistant + .wp-turn-finished .wp-progress');
  await expect(completed).toHaveText('已用时 1 分 3 秒');
  await completed.click();await expect(page.locator('.wp-steps')).not.toContainText('思考');
  await expect(page.locator('article.user + .wp-turn-finished .wp-progress')).toHaveText('处理失败 · 已用时 2 分 7 秒');
});
