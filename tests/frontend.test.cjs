const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function setup() {
  const elements = new Map(), requests = [];
  const get = id => {
    if (!elements.has(id)) elements.set(id, {
      value: '', checked: false, textContent: '', innerHTML: '', style: {}, listeners: {}, dataset: {},
      setAttribute() {}, removeAttribute() {}, replaceChildren() {}, appendChild() {},
      reset() {},
      classList: (() => {
        const classes = new Set();
        return {
          add: (...names) => names.forEach(n => classes.add(n)),
          remove: (...names) => names.forEach(n => classes.delete(n)),
          toggle: (name, force) => {
            const on = force === undefined ? !classes.has(name) : Boolean(force);
            if (on) classes.add(name); else classes.delete(name);
            return on;
          },
          contains: name => classes.has(name),
        };
      })(),
      addEventListener(type, fn) { this.listeners[type] = fn; },
      showModal() {}, close() {},
    });
    return elements.get(id);
  };
  const responses = {
    '/api/bootstrap': { user: {}, budget_timezone: 'Europe/Moscow', settings: {currency:'RUB'}, categories: [], income_rules: [], bill_rules: [] },
    '/api/payroll-settings': {settings: {}}, '/api/vacations': [], '/api/transactions': [], '/api/plan': [],
    '/api/dashboard': {daily_available: 999, period: {start:'2026-09-07',end:'2026-09-21',days_left:7}, reserve: {}, forecast: []},
    '/api/cashflow-settings': {cashflow_enabled:1,start_date:'2026-09-01'},
    '/api/cashflow': {enabled:true,period_budget:100,available_today:5.25,remaining_period:50,buffer_balance:40,current_cash:45.25,periods:[],horizon_end:'2026-10-15',overspend:0,today_target:5.25,period:{start:'2026-09-07',end:'2026-09-21',payday:'2026-09-21',payday_kind:'Выплата'}},
    '/api/piggy-bank': {balance:0,movements:[]},
  };
  const sandbox = {
    console, URLSearchParams, Intl, Date, Number, JSON,
    setTimeout: () => 0, setInterval: () => 0, clearInterval() {},
    window: {location:{hash:'',search:''},addEventListener(){}},
    document: {addEventListener(){}, body:{classList:{toggle(){}}}, createElement:()=>({}),getElementById:get, querySelectorAll:()=>[],querySelector:()=>null},
    fetch: async (url, options) => {
      requests.push({url,body:options?.body,method:options?.method});
      return {ok:true,status:200,json:async()=>responses[url] ?? responses[url.split('?')[0]] ?? {}};
    },
  };
  vm.createContext(sandbox);
  for (const name of ['budget-date.js','money-input.js','app.js','cashflow-ui.js','buffer-ui.js','design-ui.js','irregular-ui.js']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname,'../app/static',name),'utf8'),sandbox);
  }
  return {sandbox, get, requests, responses};
}

test('refresh renders the safe calculation and buffer, without changing algorithms', async () => {
  const {get, requests} = setup();
  await get('refreshBtn').listeners.click();
  assert.equal(requests.filter(r=>r.url==='/api/cashflow').length,1);
  assert.match(get('dailyAvailable').textContent,/5,25/);
  assert.match(get('bufferPageDaily').textContent,/5,25/);
  assert.doesNotMatch(get('dailyAvailable').textContent,/999/);
  await get('refreshBtn').listeners.click();
  assert.match(get('dailyAvailable').textContent,/5,25/);
});

test('home reserve tiles use the balance held while payroll is pending', async () => {
  const {get, responses} = setup();
  Object.assign(responses['/api/cashflow'], {
    payday_waiting: '2026-09-22', buffer_balance: -40, home_buffer_balance: 20, piggy_bank_balance: 30,
  });
  await get('refreshBtn').listeners.click();
  assert.match(get('cardBuffer').textContent, /20,00/);
  assert.match(get('cardPiggy').textContent, /30,00/);
  assert.match(get('cardReservesTotal').textContent, /50,00/);
  assert.match(get('reserveBalance').textContent, /-40,00/);
});


test('home wide reserve tiles use the API breakdown, never add goals twice', async () => {
  const {get,responses,requests}=setup();
  Object.assign(responses['/api/cashflow'], {home_buffer_balance:60739,piggy_bank_balance:27716.14});
  responses['/api/piggy-bank']={balance:27716.14,unassigned:17716.14,goals_saved:10000,goals_shortfall:0,vacation_reserves:[],movements:[]};
  await get('refreshBtn').listeners.click();
  assert.match(get('cardPiggy').textContent,/27\s716,14/);
  assert.match(get('cardPiggyFree').textContent,/17\s716,14/);
  assert.match(get('cardPiggyGoals').textContent,/10\s000,00/);
  assert.match(get('cardReservesTotal').textContent,/88\s455,14/);
  assert.equal(get('cardPiggyVacationRow').classList.contains('hidden'),true);
  assert.equal(get('cardPiggyShortfallRow').classList.contains('hidden'),true);
  assert.equal(requests.filter(r=>['POST','PUT','DELETE'].includes(r.method)).length,0);
});

test('home breakdown includes only funded vacation reserves and flags goal shortfall', async () => {
  const {get,responses}=setup();
  Object.assign(responses['/api/cashflow'], {piggy_bank_balance:12000});
  responses['/api/piggy-bank']={balance:12000,unassigned:1000,goals_saved:0,goals_shortfall:0,
    vacation_reserves:[{amount:11000,reserved:11000}],movements:[]};
  await get('refreshBtn').listeners.click();
  assert.match(get('cardPiggyFree').textContent,/1\s000,00/);
  assert.match(get('cardPiggyVacation').textContent,/11\s000,00/);
  assert.equal(get('cardPiggyVacationRow').classList.contains('hidden'),false);
  Object.assign(responses['/api/cashflow'], {piggy_bank_balance:3000});
  responses['/api/piggy-bank']={balance:3000,unassigned:0,goals_saved:5000,goals_shortfall:2000,
    vacation_reserves:[],movements:[]};
  await get('refreshBtn').listeners.click();
  assert.match(get('cardPiggyFree').textContent,/^0,00/);
  assert.match(get('cardPiggyShortfall').textContent,/2\s000,00/);
  assert.equal(get('cardPiggyShortfallRow').classList.contains('hidden'),false);
  assert.equal(get('cardPiggyVacationRow').classList.contains('hidden'),true);
});

test('home breakdown does not show stale, incomplete or inconsistent values', async () => {
  const {get,responses}=setup();
  Object.assign(responses['/api/cashflow'], {piggy_bank_balance:3000});
  responses['/api/piggy-bank']={balance:3000,unassigned:1000,goals_saved:2000,goals_shortfall:0,movements:[]};
  await get('refreshBtn').listeners.click();
  assert.match(get('cardPiggyGoals').textContent,/2\s000,00/);
  responses['/api/piggy-bank']={balance:4000,unassigned:1000,goals_saved:3000,movements:[]};
  await get('refreshBtn').listeners.click();
  assert.equal(get('cardPiggyFree').textContent,'—');
  assert.equal(get('cardPiggyGoals').textContent,'—');
  assert.match(get('cardPiggy').textContent,/3\s000,00/);
  responses['/api/piggy-bank']={balance:3000,movements:[]};
  await get('refreshBtn').listeners.click();
  assert.equal(get('cardPiggyFree').textContent,'—');
  responses['/api/piggy-bank']={balance:3000,unassigned:1000,goals_saved:1000,movements:[]};
  await get('refreshBtn').listeners.click();
  assert.equal(get('cardPiggyGoals').textContent,'—');
});

test('home breakdown updates immediately on moving money inside the piggy bank', async () => {
  const {get,responses}=setup();
  Object.assign(responses['/api/cashflow'], {piggy_bank_balance:3000});
  responses['/api/piggy-bank']={balance:3000,unassigned:1000,goals_saved:2000,goals_shortfall:0,movements:[]};
  await get('refreshBtn').listeners.click();
  responses['/api/piggy-goals/transfer']={balance:3000,unassigned:500,goals_saved:2500,goals_shortfall:0,movements:[]};
  get('piggyGoalMoveFrom').value='';
  get('piggyGoalMoveTo').value='1';
  get('piggyGoalMoveAmount').value='500';
  await get('piggyGoalMoveForm').listeners.submit({preventDefault(){}});
  assert.match(get('cardPiggyFree').textContent,/500,00/);
  assert.match(get('cardPiggyGoals').textContent,/2\s500,00/);
  assert.match(get('cardPiggy').textContent,/3\s000,00/);
  assert.match(get('cardReservesTotal').textContent,/3\s040,00/);
});

test('home wide reserve cards share an equal-height grid and inline breakdown', () => {
  const html=fs.readFileSync(path.join(__dirname,'../app/static/index.html'),'utf8');
  const css=fs.readFileSync(path.join(__dirname,'../app/static/styles.css'),'utf8');
  assert.match(html,/class="mtile-wide-stack"[\s\S]*class="mtile mtile-wide mtile-piggy"[\s\S]*class="mtile mtile-wide mtile-sum"/);
  assert.match(html,/class="mtile-breakdown"[\s\S]*Свободно <b[^>]*id="cardPiggyFree"[\s\S]*Цели <b[^>]*id="cardPiggyGoals"/);
  assert.match(css,/\.hero-card \.mtile-wide-stack\{[^}]*grid-template-rows:repeat\(2,minmax\(0,1fr\)\)/);
});

test('paid bill card keeps title, amount and paid total in horizontal rows', () => {
  const {sandbox,get} = setup();
  vm.runInContext(`state.plan=[{
    id:11,title:'интернет',amount:0,planned_amount:1400,due_date:'2026-09-17',
    paid:true,payment_id:19,category_emoji:'📌',remainder_amount:0
  }]; renderPlan();`, sandbox);
  const html = get('planList').innerHTML;
  assert.match(html, /bill-heading/);
  assert.match(html, /интернет<\/div><div class="amount expense">0,00/);
  // The paid status sits next to the date; the button only offers to change the payment.
  assert.match(html, /17 сент\. · оплачено из 1[\s\u00a0]400,00[\s\u00a0]₽<\/div>/);
  assert.match(html, /editBillPayment\(19\)">Изменить<\/button><\/div>/);
  assert.doesNotMatch(html, /bill-paid-caption/);
});

test('unpaid bills of earlier periods are debts, unpaid ones after their date are overdue', () => {
  const {sandbox,get} = setup();
  sandbox.window.budgetDate.today = () => '2026-12-08';
  vm.runInContext(`state.plan=[
    {id:1,title:'Страховка',amount:11000,due_date:'2026-12-06',paid:false,debt:true},
    {id:2,title:'Интернет',amount:1400,due_date:'2026-12-07',paid:false},
    {id:3,title:'Связь',amount:700,due_date:'2026-12-23',paid:false},
    {id:4,title:'Коммуналка',amount:9000,planned_amount:9000,due_date:'2026-11-08',paid:true,debt:true,payment_id:5},
  ]; renderPlan(); renderHomeLists();`, sandbox);
  const html = get('planList').innerHTML;
  assert.match(html, /bill-row  overdue[\s\S]*Страховка[\s\S]*6 дек\. · долг · деньги ждут в буфере[\s\S]*payBill\(1,'2026-12-06'\)">Отметить оплату/);
  assert.match(html, /Интернет[\s\S]*7 дек\. · просрочен · деньги ждут в буфере/);
  assert.match(html, /Связь[\s\S]*23 дек\. · уже учтено в бюджете/);
  // A debt paid in this period is shown as any paid bill.
  assert.match(html, /bill-row paid [^"]*"[\s\S]*Коммуналка[\s\S]*8 нояб\. · оплачено</);
  const home = get('homeBills').innerHTML;
  assert.match(home, /Страховка[\s\S]*6 дек\. · <span class="bill-overdue">долг<\/span>[\s\S]*Интернет[\s\S]*<span class="bill-overdue">просрочен<\/span>[\s\S]*Связь[\s\S]*через 15 дней/);
  assert.doesNotMatch(home, /Коммуналка/);
});

test('editing manual salary preserves kind, payday flag and active state', async () => {
  const {sandbox,get,requests} = setup();
  vm.runInContext("openRule('income',{id:7,title:'Зарплата',amount:10000,day_of_month:7,kind:'salary',is_payday:true,active:0})",sandbox);
  await get('ruleForm').listeners.submit({preventDefault(){}});
  const body = JSON.parse(requests[0].body);
  assert.equal(body.kind,'salary');
  assert.equal(body.is_payday,true);
  assert.equal(body.active,false);
  assert.match(body.effective_date,/^\d{4}-\d{2}-\d{2}$/);
});

test('disabled cashflow intentionally displays legacy calculation', async () => {
  const {get,responses} = setup();
  responses['/api/cashflow'] = {enabled:false,settings:{}};
  responses['/api/cashflow-settings'].cashflow_enabled = 0;
  await get('refreshBtn').listeners.click();
  assert.match(get('dailyAvailable').textContent,/999/);
  assert.equal(get('bufferPageDaily').textContent,'—');
});

test('budget dates follow configured timezone, including local midnight', () => {
  const {sandbox} = setup();
  const helper = sandbox.window.budgetDate;
  assert.equal(helper.today(new Date('2026-09-14T21:30:00Z')),'2026-09-15');
  helper.configure('Asia/Vladivostok');
  assert.equal(helper.today(new Date('2026-09-14T15:00:00Z')),'2026-09-15');
  assert.equal(helper.shift('2026-03-01',-1),'2026-02-28');
});

test('older reload responses cannot overwrite newer values', async () => {
  const {sandbox,get,responses} = setup();
  const initialFetch=sandbox.fetch;
  let release;
  let first=true;
  sandbox.fetch=async(url, options)=>{
    if(url==='/api/cashflow' && first){
      first=false;
      const old={...responses[url],available_today:777};
      return new Promise(resolve=>{release=()=>resolve({ok:true,status:200,json:async()=>old});});
    }
    return initialFetch(url,options);
  };
  const oldLoad=get('refreshBtn').listeners.click();
  await get('refreshBtn').listeners.click();
  release();
  await oldLoad;
  assert.match(get('dailyAvailable').textContent,/5,25/);
});

test('paid bill can be edited from transaction history and its remainder sent to piggy bank', async () => {
  const {sandbox,get,requests,responses} = setup();
  responses['/api/transactions'] = [{
    id: 17, bill_rule_id: 3, bill_title: 'Коммуналка', tx_date: '2026-08-10',
    type: 'expense', amount: 10000, bill_planned_amount: 10000,
    remainder_destination: 'budget', remainder_amount: 0,
  }];
  await get('refreshBtn').listeners.click();
  assert.match(get('transactionsList').innerHTML,/Пока нет операций/);
  vm.runInContext('transactionView="bills"; renderTransactions()', sandbox);
  assert.match(get('transactionsList').innerHTML,/Изменить/);

  sandbox.window.editBillPayment(17);
  assert.equal(get('billPaymentAmount').value,10000);
  assert.equal(get('billRemainderDestination').value,'budget');
  get('billPaymentAmount').value='8000';
  get('billRemainderDestination').value='piggy';
  await get('billPaymentForm').listeners.submit({preventDefault(){}});

  const request = requests.find(r => r.url === '/api/bill-payments/17');
  assert.deepEqual(JSON.parse(request.body), {amount:8000,remainder_destination:'piggy'});
});

test('bill overrun offers piggy funding and reopens with the saved source', async () => {
  const {sandbox,get,requests,responses} = setup();
  const bill = {
    id: 3, title: 'Интернет', due_date: '2026-09-10', paid: true, payment_id: 17,
    amount: 2000, planned_amount: 2000,
  };
  responses['/api/plan'] = [bill];
  await get('refreshBtn').listeners.click();
  sandbox.window.editBillPayment(17);
  assert.equal(get('billOverrunOptions').hidden, true);
  const input = get('billPaymentAmount');
  input.value = '2 500,50';
  input.listeners.input();
  assert.equal(get('billOverrunOptions').hidden, false);
  assert.equal(get('billRemainderOptions').hidden, true);
  assert.match(get('billOverrunLabel').textContent, /500,50/);
  assert.equal(get('billOverrunSource').value, 'budget');
  get('billOverrunSource').value = 'piggy';
  await get('billPaymentForm').listeners.submit({preventDefault(){}});
  const request = requests.find(r => r.url === '/api/bill-payments/17');
  assert.deepEqual(JSON.parse(request.body), {amount:2500.50,remainder_destination:'budget',overrun_source:'piggy'});

  Object.assign(bill, {amount:2500.50,overrun_source:'piggy',overrun_from_piggy:500.50});
  await get('refreshBtn').listeners.click();
  assert.match(get('planList').innerHTML, /500,50[^<]*из копилки/);
  sandbox.window.editBillPayment(17);
  assert.equal(get('billOverrunOptions').hidden, false);
  assert.equal(get('billOverrunSource').value, 'piggy');
});

test('piggy bank remains accessible through reserves tabs', () => {
  const html = fs.readFileSync(path.join(__dirname,'../app/static/index.html'),'utf8');
  const styles = fs.readFileSync(path.join(__dirname,'../app/static/styles.css'),'utf8');
  const bufferStart = html.indexOf('data-page="buffer"');
  const piggyStart = html.indexOf('data-page="piggy"');
  const settingsStart = html.indexOf('data-page="settings"');
  assert.ok(bufferStart >= 0 && piggyStart > bufferStart && settingsStart > piggyStart);
  assert.match(html,/data-seg="piggy"/);
  assert.match(styles,/grid-template-columns:repeat\(5,1fr\)/);
});

test('legacy payroll correction section is removed', () => {
  const html = fs.readFileSync(path.join(__dirname,'../app/static/index.html'),'utf8');
  assert.doesNotMatch(html,/Исправить расчёт за текущий или прошлый период/);
  assert.doesNotMatch(html,/payrollEffectiveDate/);
});

test('category order uses a touch-friendly drag handle', async () => {
  const {get,responses}=setup();
  responses['/api/bootstrap'].categories=[
    {id:1,title:'Продукты',emoji:'🛒'},
    {id:2,title:'Транспорт',emoji:'🚕'},
    {id:3,title:'Обед',emoji:'🍲'},
  ];
  await get('refreshBtn').listeners.click();
  assert.match(get('categoriesList').innerHTML,/category-drag-handle/);
  assert.match(get('categoriesList').innerHTML,/data-category-id="3"/);
  assert.doesNotMatch(get('categoriesList').innerHTML,/category-move/);
  const script = fs.readFileSync(path.join(__dirname,'../app/static/app.js'),'utf8');
  assert.match(script,/pointermove/);
  assert.match(script,/touchstart/);
  assert.match(script,/touchmove/);
  assert.match(script,/passive:false/);
  assert.match(script,/\/api\/categories\/order/);
});

test('category can be renamed and deleted from settings', async () => {
  const {sandbox,get,responses,requests}=setup();
  sandbox.confirm=()=>true;
  responses['/api/bootstrap'].categories=[
    {id:1,title:'Продукты',emoji:'🛒'},
    {id:2,title:'Транспорт',emoji:'🚕'},
  ];
  await get('refreshBtn').listeners.click();
  assert.match(get('categoriesList').innerHTML,/data-edit-category="2"/);
  const edit={dataset:{editCategory:'2'}};
  get('categoriesList').listeners.click({target:{closest:()=>edit}});
  assert.equal(get('categoryTitle').value,'Транспорт');
  assert.equal(get('categoryEmoji').value,'🚕');
  assert.match(get('categoryMoveTo').innerHTML,/value="1"/);
  assert.doesNotMatch(get('categoryMoveTo').innerHTML,/value="2"/);

  get('categoryTitle').value='Такси';
  await get('categoryForm').listeners.submit({preventDefault(){}});
  const put=requests.find(r=>r.url==='/api/categories/2');
  assert.equal(put.method,'PUT');
  assert.deepEqual(JSON.parse(put.body),{title:'Такси',emoji:'🚕'});

  get('categoriesList').listeners.click({target:{closest:()=>edit}});
  get('categoryMoveTo').value='1';
  await get('deleteCategoryBtn').listeners.click();
  const del=requests.find(r=>r.url==='/api/categories/2?move_to=1');
  assert.equal(del.method,'DELETE');
});

test('"В буфере сейчас" lives on the buffer tab, not on home', () => {
  const html = fs.readFileSync(path.join(__dirname,'../app/static/index.html'),'utf8');
  const page = name => html.match(new RegExp(`<section class="page[^"]*" data-page="${name}">[\\s\\S]*?</section>`))[0];
  for (const id of ['reserveBalance','bufferMeter','reserveReason']) {
    assert.match(page('buffer'),new RegExp(`id="${id}"`));
    assert.doesNotMatch(page('home'),new RegExp(`id="${id}"`));
  }
  assert.equal((html.match(/В буфере сейчас/g) || []).length,1);
  // The forecast hint already sits under the plan chart on the same tab.
  assert.doesNotMatch(html,/bufferForecastWarning|bufferPageBalance|deficitWarning/);
});

test('buffer has no separate vacation reserve card', () => {
  const html = fs.readFileSync(path.join(__dirname,'../app/static/index.html'),'utf8');
  assert.doesNotMatch(html,/Отложено из отпускных|vacationReserve/);
});

test('layout expands responsively on tablets and desktop screens', () => {
  const html = fs.readFileSync(path.join(__dirname,'../app/static/index.html'),'utf8');
  const styles = fs.readFileSync(path.join(__dirname,'../app/static/styles.css'),'utf8');
  assert.match(html,/class="card home-forecast"/);
  assert.match(styles,/#app\{width:100%;max-width:none/);
  assert.match(styles,/@media\(min-width:900px\)[\s\S]*\.page\[data-page="home"\]\.active[\s\S]*grid-template-columns/);
  // Cards flow into whichever column is shortest so far, so a short card
  // never leaves a gap below it next to a tall neighbour (a plain 2-column
  // grid would lock every row's height to its tallest cell).
  assert.match(styles,/\.page\[data-page="settings"\]\.active\{[\s\S]*column-count:2/);
  assert.match(styles,/\.page\[data-page="settings"\]>\.card\{[\s\S]*break-inside:avoid/);
  assert.match(styles,/max-width:1360px/);
  assert.match(styles,/body\.wide \.page\[data-page="buffer"\]\{[\s\S]*max-width:none/);
});


test('redesign uses today target without subtracting expenses twice and preserves overspending', async () => {
 const {get,responses}=setup();
 responses['/api/dashboard'].spent_today=2190;
 Object.assign(responses['/api/cashflow'],{today_target:1272.13,available_today:-917.87});
 await get('refreshBtn').listeners.click();
 // The limit stays the limit; the overspend is the (negative) remaining amount.
 assert.match(get('dailyAvailable').textContent,/1.272,13/);
 assert.match(get('leftToday').textContent,/-917,87/);
 assert.equal(get('spendFill').style.width,'100%');
 Object.assign(responses['/api/cashflow'],{today_target:4255,available_today:2975});
 responses['/api/dashboard'].spent_today=1280;
 await get('refreshBtn').listeners.click();
 assert.match(get('dailyAvailable').textContent,/4.255,00/);
 assert.match(get('leftToday').textContent,/2.975,00/);
});

test('home period shows the actual receipt date when a delayed payout arrives', async () => {
 const {get,responses}=setup();
 responses['/api/dashboard'].period.end='2026-09-24';
 Object.assign(responses['/api/cashflow'],{
   today:'2026-09-24',
   period:{payday:'2026-09-22',payday_kind:'Аванс',payday_received_on:'2026-09-24'},
 });
 await get('refreshBtn').listeners.click();
 assert.equal(get('nextPayTitle').textContent,'Получено: аванс');
 assert.match(get('nextPayDate').textContent,/24/);
});

test('buffer renders responsive cards and table, escaping user-provided labels', async () => {
 const {get,responses}=setup();
 responses['/api/cashflow'].periods=[
 {start:'2026-09-07',end:'2026-09-21',kind:'<img src=x>',days:15,received:30000,mandatory:5000,free:25000,to_card:15000,daily:1000,put_aside:10000,take:0,buffer:10000},
 {start:'2026-09-22',end:'2026-10-06',kind:'Аванс',days:15,received:20000,mandatory:10000,free:10000,to_card:15000,daily:1000,put_aside:0,take:5000,buffer:5000}
 ];
 await get('refreshBtn').listeners.click();
 assert.match(get('planCards').innerHTML,/&lt;img/);
 assert.doesNotMatch(get('bufferPeriods').innerHTML,/<img/);
 assert.match(get('bufWarn').textContent,/5.000/);
 assert.match(get('planDaily').textContent,/В день везде/);
 assert.equal(get('bufferHead').innerHTML,'<tr><th>Период</th><th>Пришло</th><th>Обязательные</th><th>На карту</th><th>Буфер</th><th>Остаток буфера</th></tr>');
 // The columns read as a sum, said once above the plan.
 assert.equal(get('planHint').textContent,'Пришло − обязательные − на карту = сколько положить в буфер или взять из него.');
 assert.match(get('bufferPeriods').innerHTML,/neg movement-cell"><span>5.000,00.₽<\/span><small>взять из буфера/);
 assert.match(get('bufferPeriods').innerHTML,/pos movement-cell"><span>10.000,00.₽<\/span><small>положить в буфер/);
 assert.match(get('planCards').innerHTML,/5.000,00.₽<small>взять из буфера/);
 // Every period shows its daily amount under «На карту».
 assert.match(get('bufferPeriods').innerHTML,/15.000,00.₽<small>1.000,00.₽ в день<\/small><\/td>/);
 assert.match(get('planCards').innerHTML,/15.000,00.₽<\/b><\/div><small>1.000,00.₽ в день/);
});

test('buffer plan shows money sent to the piggy bank and differing daily rates per period', async () => {
 const {get,responses}=setup();
 responses['/api/cashflow'].periods=[
 {start:'2026-10-07',end:'2026-10-21',kind:'Зарплата',payday:'2026-10-07',days:15,received:58124.16,mandatory:39900,free:18224.16,to_card:20880.45,daily:1377.94,put_aside:0,take:2656.29,buffer:17908.09,yearly_saved:0},
 {start:'2026-10-22',end:'2026-11-05',kind:'Аванс',payday:'2026-10-22',days:15,received:48149.71,mandatory:27700,free:20449.71,to_card:27000,daily:1799.99,daily_set:1800,put_aside:0,take:10619.49,buffer:7288.6,cap_kept:4069.2,cap_kept_piggy:4069.2,to_piggy:4069.2,yearly_saved:214.28}
 ];
 await get('refreshBtn').listeners.click();
 const table=get('bufferPeriods').innerHTML, cards=get('planCards').innerHTML;
 // Money for the piggy bank gets its own column, so the row adds up:
 // 48 149,71 − 27 700 − 27 000 − 4 069,20 = −10 619,49.
 assert.match(get('bufferHead').innerHTML,/<th>На карту<\/th><th>В копилку<\/th><th>Буфер<\/th>/);
 assert.match(table,/<td class="num">4.069,20.₽<\/td><td class="num sep neg movement-cell"><span>10.619,49.₽<\/span><small>взять из буфера/);
 assert.match(get('planHint').textContent,/на карту − в копилку =/);
 assert.match(cards,/− В копилку<\/span><b class="num">4.069,20.₽/);
 // Every period shows its daily amount; one limited by «Максимум в день»
 // shows the amount set by hand.
 assert.match(get('planDaily').textContent,/В день обычно 1.800,00/);
 assert.match(table,/20.880,45.₽<small>1.377,94.₽ в день/);
 assert.match(table,/27.000,00.₽<small>1.800,00.₽ в день/);
 // The yearly part of the buffer is shown for the current period only.
 assert.doesNotMatch(table+cards,/на годовые/);
});

test('start row shows the start capital as its money and the horizon with a year', async () => {
 const {get,responses}=setup();
 Object.assign(responses['/api/cashflow'],{horizon_end:'2027-09-23'});
 responses['/api/cashflow'].periods=[
 {start:'2026-09-23',end:'2026-10-06',kind:'Старт',payday:null,days:14,received:0,mandatory:27700,free:-27700,to_card:20269.95,daily:1351.33,buffer_start:68534.33,put_aside:0,take:47969.95,buffer:20564.38},
 {start:'2026-10-07',end:'2026-10-21',kind:'Зарплата',payday:'2026-10-07',days:15,received:81199.72,mandatory:41900,free:39299.72,to_card:20270.10,daily:1351.33,buffer_start:20564.38,put_aside:0,take:970.38,buffer:19594}
 ];
 await get('refreshBtn').listeners.click();
 const table=get('bufferPeriods').innerHTML;
 assert.match(table,/68.534,33/);
 assert.match(table,/20.564,38.₽<\/span><small>положить в буфер/);
 assert.doesNotMatch(table,/47.969,95/);
 assert.doesNotMatch(get('bufWarn').textContent,/23 сент/);
 // The forecast ends with its last period, the date the plan ends on; the year is always shown.
 assert.match(get('bufferHorizon').innerHTML,/^21 окт\. <small>2026 г\.<\/small>$/);
});

test('a period whose money falls short of its payments shows the minus in red with a buffer note', async () => {
 const {get,responses}=setup();
 responses['/api/cashflow'].periods=[
 {start:'2026-12-30',end:'2027-01-21',kind:'Зарплата + премия',payday:'2026-12-30',days:23,received:61199.72,mandatory:15400,free:45799.72,to_card:44059.49,daily:1915.63,buffer_start:25178.8,put_aside:1740.23,take:0,buffer:26919.03},
 {start:'2027-01-22',end:'2027-02-04',kind:'Аванс',payday:'2027-01-22',days:14,received:32099.81,mandatory:32200,free:-100.19,to_card:26818.82,daily:1915.63,buffer_start:26919.03,put_aside:0,take:26919.01,buffer:0.02}
 ];
 await get('refreshBtn').listeners.click();
 for (const html of [get('bufferPeriods').innerHTML, get('planCards').innerHTML]) {
  assert.match(html,/<small class="free-short">не хватает 100,19.₽<\/small>/);
 }
});

test('received amount is edited only in the current period and sent for budget recalculation', async () => {
 const {sandbox,get,requests,responses}=setup();
 responses['/api/cashflow'].periods=[
  {start:'2026-09-07',end:'2026-09-21',kind:'Зарплата',days:15,payday:'2026-09-07',received:26246.45,planned_received:26246.45,received_editable:true,income_overridden:false,override_key:'2026-09-08',payday_amount:26246.45,planned_payday_amount:26246.45,mandatory:0,free:26246.45,daily:1000,put_aside:0,take:0,buffer:10000,to_card:0},
  {start:'2026-09-22',end:'2026-10-06',kind:'Аванс',days:15,payday:'2026-09-22',received:39395.22,planned_received:39395.22,received_editable:true,income_overridden:false,override_key:'2026-09-23',payday_amount:39395.22,planned_payday_amount:39395.22,mandatory:10000,free:29395.22,daily:1000,put_aside:10000,take:0,buffer:20000,to_card:10000}
 ];
 await get('refreshBtn').listeners.click();
 // Later paydays are corrected once their period comes.
 assert.doesNotMatch(get('planCards').innerHTML,/editCashflowIncome\('2026-09-23'\)/);
 assert.doesNotMatch(get('bufferPeriods').innerHTML,/editCashflowIncome\('2026-09-23'\)/);
 assert.match(get('planCards').innerHTML,/editCashflowIncome\('2026-09-08'\)/);

 sandbox.window.editCashflowIncome('2026-09-08');
 assert.equal(get('cashflowIncomeAmount').value,26246.45);
 get('cashflowIncomeAmount').value='27000';
 await get('cashflowIncomeForm').listeners.submit({preventDefault(){}});

 const request=requests.find(row=>row.url==='/api/cashflow/income-overrides/2026-09-08');
 assert.deepEqual(JSON.parse(request.body),{amount:27000});
});

test('closed periods are hidden behind a toggle', async () => {
 const {get,responses}=setup();
 responses['/api/cashflow'].periods=[
  {start:'2026-10-07',end:'2026-10-21',kind:'Зарплата',days:15,payday:'2026-10-07',received:58124.16,mandatory:39900,free:18224.16,to_card:20880.45,carry_in:1124.66,daily:1467,put_aside:0,take:0,buffer:17908.09}
 ];
 responses['/api/cashflow'].past_periods=[
  {start:'2026-09-23',end:'2026-10-06',kind:'Старт',days:14,payday:'2026-09-23',received:39395.86,mandatory:27700,free:11695.86,to_card:20269.95,carry_in:0,daily:1351.33,put_aside:0,take:8574.09,buffer:20564.38,past:true}
 ];
 await get('refreshBtn').listeners.click();
 assert.equal(get('bufPastToggle').hidden,false);
 assert.match(get('bufPastToggle').textContent,/Показать прошлые периоды \(1\)/);
 assert.doesNotMatch(get('bufferPeriods').innerHTML,/23 сент/);
 assert.doesNotMatch(get('bufferPeriods').innerHTML,/остаток прошлого периода/);
 get('bufPastToggle').listeners.click();
 assert.match(get('bufferPeriods').innerHTML,/<tr class="past">[\s\S]*23 сент/);
 assert.match(get('planCards').innerHTML,/<article class="pc past">/);
 // The current period stays highlighted after the closed ones.
 assert.match(get('bufferPeriods').innerHTML,/<tr class="cur">[\s\S]*7 окт/);
 assert.match(get('bufPastToggle').textContent,/Скрыть прошлые периоды/);
});

test('payout due today can be confirmed with the received amount', async () => {
 const {sandbox,get,requests,responses}=setup();
 responses['/api/cashflow'].periods=[
  {start:'2026-10-07',end:'2026-10-21',kind:'Зарплата',days:15,payday:'2026-10-07',received:61199.72,planned_received:61199.72,received_editable:true,income_overridden:false,income_pending:true,income_confirmed:false,override_key:'2026-10-08',payday_amount:61199.72,planned_payday_amount:61199.72,mandatory:39900,free:21299.72,daily:1479.29,put_aside:0,take:0,buffer:20602.35,to_card:21261.75}
 ];
 await get('refreshBtn').listeners.click();
 assert.match(get('planCards').innerHTML,/confirmCashflowIncome\('2026-10-08'\)/);
 assert.match(get('planCards').innerHTML,/editCashflowIncome\('2026-10-08'\)/);
 // Amount, status and both actions as one compact block in the table too.
 const table=get('bufferPeriods').innerHTML;
 assert.match(table,/class="income-cell"><span class="income-amount">61.199,72.₽<\/span><small class="income-status pending">ждём подтверждения<\/small><span class="income-actions"><button class="income-btn"[^>]*>Изменить<\/button><button class="income-btn accent"[^>]*>Получил ✓<\/button>/);

 sandbox.window.confirmCashflowIncome('2026-10-08');
 assert.equal(get('cashflowIncomeAmount').value,61199.72);
 get('cashflowIncomeAmount').value='58000';
 await get('cashflowIncomeForm').listeners.submit({preventDefault(){}});

 const request=requests.find(row=>row.url==='/api/cashflow/income-overrides/2026-10-08');
 assert.deepEqual(JSON.parse(request.body),{amount:58000,confirmed:true});
});

test('vacation reserve is explained separately from the salary being confirmed', async () => {
 const {sandbox,get,responses}=setup();
 const reserve={vacation_id:1,part:'2026-09:salary',payday:'2026-10-07',period_end:'2026-10-21',
  start_date:'2026-09-21',end_date:'2026-09-25',workdays:5,amount:32000,reserved:32000,can_transfer:false};
 responses['/api/cashflow'].periods=[{
  start:'2026-10-07',end:'2026-10-21',kind:'Зарплата',days:15,payday:'2026-10-07',received:77000,
  received_editable:true,income_pending:true,override_key:'2026-10-08',payday_amount:45000,
  planned_payday_amount:45000,regular_payday_amount:70000,vacation_included:32000,
  vacation_funds:[reserve],mandatory:12000,to_card:22500,daily:1500,buffer:42500,
 }];
 Object.assign(responses['/api/piggy-bank'],{balance:52000,unassigned:20000,vacation_reserves:[reserve]});
 await get('refreshBtn').listeners.click();
 assert.match(get('planCards').innerHTML,/Отпускные из копилки · 32.000,00/);
 assert.match(get('bufferPeriods').innerHTML,/Всего к распределению · 77.000,00/);
 assert.match(get('piggyVacationReserves').innerHTML,/не трогать/);
 assert.match(get('piggyGoalsUnassignedText').textContent,/20.000/);
 sandbox.window.openVacationCalculation('2026-10-07');
 assert.match(get('vacationCalculationBody').innerHTML,/25.000,00/);
 assert.match(get('vacationCalculationBody').innerHTML,/Рабочих дней для этой выплаты: 5/);
 sandbox.window.confirmCashflowIncome('2026-10-08');
 assert.equal(get('cashflowIncomeAmount').value,45000);
});

test('payday delay previews the automatic piggy transfer and submits only the number of days', async () => {
 const {sandbox,get,requests,responses}=setup();
 responses['/api/cashflow'].periods=[{
  start:'2026-10-07',end:'2026-10-21',kind:'Зарплата',days:15,payday:'2026-10-07',
  received_editable:true,income_pending:true,override_key:'2026-10-08',delay_daily:1800,
 }];
 await get('refreshBtn').listeners.click();
 assert.match(get('planCards').innerHTML,/Задержка выплаты/);
 sandbox.window.openPaydayDelay('2026-10-08');
 get('paydayDelayDays').value='2';
 get('paydayDelayDays').listeners.input();
 assert.match(get('paydayDelayPreview').textContent,/3.600,00/);
 await get('paydayDelayForm').listeners.submit({preventDefault(){}});
 const sent=JSON.parse(requests.find(row=>row.url==='/api/cashflow/payday-delays/2026-10-08').body);
 assert.equal(sent.days,2);
 assert.equal(typeof sent.request_id,'string');
 assert.equal('amount' in sent,false);
});

test('pending delay can be shortened or cancelled from the same dialog', async () => {
 const {sandbox,get,requests,responses}=setup();
 const key='2026-10-08';
 const revision='a'.repeat(64);
 responses['/api/cashflow'].periods=[{
  start:'2026-10-07',end:'2026-10-21',kind:'Зарплата',days:15,payday:'2026-10-07',
  received_editable:true,income_pending:true,override_key:key,delay_daily:1800,delay_pending:true,
  delay_revision:revision,delay_future_days:2,delay_locked_days:0,delay_can_cancel:true,delay_check_until:'2026-10-09',
 }];
 await get('refreshBtn').listeners.click();
 for(const id of ['bufferPeriods','planCards']) assert.match(get(id).innerHTML,/Изменить задержку/);
 sandbox.window.openPaydayDelay(key,true);
 assert.equal(get('paydayDelayDays').value,'2');
 get('paydayDelayDays').value='1';
 get('paydayDelayDays').listeners.input();
 assert.match(get('paydayDelayPreview').textContent,/Вернётся в копилку 1.800,00/);
 await get('paydayDelayForm').listeners.submit({preventDefault(){}});
 sandbox.confirm=()=>true;
 sandbox.window.openPaydayDelay(key,true);
 assert.equal(get('cancelPaydayDelay').hidden,false);
 await get('cancelPaydayDelay').listeners.click();
 const sent=requests.filter(r=>r.url.endsWith('/payday-delays/'+key));
 assert.deepEqual(sent.map(r=>r.method),['PUT','PUT']);
 assert.deepEqual(sent.map(r=>JSON.parse(r.body)),[{future_days:1,revision},{future_days:null,revision}]);
});

test('pending delay distinguishes unpaid bills due by the selected day from the period forecast', async () => {
 const {get,responses}=setup();
 const period={start:'2026-10-07',end:'2026-10-21',kind:'Зарплата',days:15,payday:'2026-10-07',
  income_pending:true,received_editable:true,delay_pending:true,delay_until:'2026-10-09',delay_daily:900,
  delay_check_until:'2026-10-09',delay_due:0,delay_shortfall:0,mandatory:8000,free:2000,take:8000,
  to_card:11700,daily:900,to_piggy:2300,delay_return_in_plan:1800,card_period:{start:'2026-10-10',days:13}};
 const flow=responses['/api/cashflow'];
 Object.assign(flow,{periods:[period],capital_shortfall:0});
 await get('refreshBtn').listeners.click();
 assert.equal(get('bufferShortfall').classList.contains('hidden'),true);
 for(const id of ['bufferPeriods','planCards']){
  assert.match(get(id).innerHTML,/К оплате до 9 окт. включительно · 0,00/);
  assert.doesNotMatch(get(id).innerHTML,/не хватает 8.000/i);
  assert.match(get(id).innerHTML,/взять из буфера/);
  assert.match(get(id).innerHTML,/С 10 окт. · 13 дней/);
  assert.match(get(id).innerHTML,/Пополнение 500,00.*<br>Возврат 1.800,00/);
 }
 Object.assign(period,{delay_due:2000,delay_shortfall:300});
 await get('refreshBtn').listeners.click();
 for(const id of ['bufferPeriods','planCards']) assert.match(get(id).innerHTML,/Не хватает в буфере 300,00/);
});

test('settled delay displays when the new budget starts and how much was repaid', async () => {
 const {get,responses}=setup();
 responses['/api/cashflow'].periods=[{
  start:'2026-10-07',end:'2026-10-21',kind:'Зарплата',days:15,payday:'2026-10-07',income_confirmed:true,
  received_on:'2026-10-10',funding_on:'2026-10-11',days_funded_after_delay:12,delay_repaid:5400,
 }];
 await get('refreshBtn').listeners.click();
 const card=get('planCards').innerHTML;
 assert.match(card,/Новый бюджет с 11 окт/);
 assert.match(card,/Возвращено в копилку · 5.400,00/);
 assert.match(card,/Дней в новом расчёте: 12/);
});

test('saving received vacation pay from settings sends the piggy deposit with the actual date', async () => {
 const {sandbox,get,requests}=setup();
 sandbox.window.budgetDate.today = () => '2026-09-18';
 get('addVacationBtn').listeners.click();
 assert.equal(get('vacationPiggy').checked,true);
 assert.equal(get('vacationPaymentDate').value,'');
 get('vacationStart').value='2026-09-21';
 get('vacationEnd').value='2026-09-25';
 get('vacationAmount').value='32 000,00';
 get('vacationPaymentDate').value='2026-09-18';
 get('vacationPaymentDate').listeners.change();
 await get('vacationForm').listeners.submit({preventDefault(){}});
 const saved=requests.find(row=>row.method==='POST' && row.url==='/api/vacations');
 assert.equal(JSON.parse(saved.body).reserve_in_piggy,true);
 assert.equal(JSON.parse(saved.body).amount,32000);
 assert.equal(JSON.parse(saved.body).payment_date,'2026-09-18');
 get('vacationPaymentDate').value='2026-09-20';
 get('vacationPaymentDate').listeners.change();
 assert.equal(get('vacationPiggy').disabled,true);
 assert.equal(get('vacationPiggy').checked,false);
});

test('overspend panel appears with a positive overspend and the spread button hides it', async () => {
 const {get,responses}=setup();
 Object.assign(responses['/api/cashflow'],{overspend:1000,available_today:-1000,today_target:100});
 await get('refreshBtn').listeners.click();
 assert.equal(get('overspendPanel').classList.contains('hidden'),false);
 assert.match(get('overspendAmount').textContent,/1.000,00/);
 get('spreadOverspendBtn').listeners.click();
 assert.equal(get('overspendPanel').classList.contains('hidden'),true);
});

test('overspend panel is hidden without an overspend', async () => {
 const {get,responses}=setup();
 Object.assign(responses['/api/cashflow'],{overspend:0});
 await get('refreshBtn').listeners.click();
 assert.equal(get('overspendPanel').classList.contains('hidden'),true);
});

test('cover-overspend button opens the piggy dialog set up for the transfer', async () => {
 const {get}=setup();
 await get('refreshBtn').listeners.click();
 get('coverFromPiggyBtn').listeners.click();
 assert.equal(get('piggyForm').dataset.mode,'coverOverspend');
 assert.equal(get('piggyPurpose').value,'cover_overspend');
});

test('piggy to-card transfer posts to the dedicated endpoint with its purpose', async () => {
 const {get,requests}=setup();
 await get('refreshBtn').listeners.click();
 get('piggyToCardBtn').listeners.click();
 assert.equal(get('piggyForm').dataset.mode,'toCard');
 get('piggyAmount').value='500';
 await get('piggyForm').listeners.submit({preventDefault(){}});
 const request=requests.find(row=>row.url==='/api/piggy-bank/to-card');
 assert.ok(request,'expected a request to /api/piggy-bank/to-card');
 const body=JSON.parse(request.body);
 assert.equal(body.amount,500);
 assert.equal(body.purpose,'today');
 assert.equal(get('piggyPurposeField').classList.contains('hidden'),false);
});

test('piggy to-card transfer can be spread over the period', async () => {
 const {get,requests}=setup();
 await get('refreshBtn').listeners.click();
 get('piggyToCardBtn').listeners.click();
 get('piggyPurposeChoice').value='transfer';
 get('piggyAmount').value='500';
 await get('piggyForm').listeners.submit({preventDefault(){}});
 const request=requests.find(row=>row.url==='/api/piggy-bank/to-card');
 assert.equal(JSON.parse(request.body).purpose,'transfer');
});

test('operations list shows card and piggy bank transfers', async () => {
 const {get,responses}=setup();
 responses['/api/piggy-bank']={balance:100,movements:[
  {id:5,direction:'withdraw',amount:1400,movement_date:'2026-09-15',note:'интернет',source:'daily_budget',purpose:'today'},
  {id:6,direction:'deposit',amount:50,movement_date:'2026-09-15',note:'',source:'daily_budget',purpose:null,bill_payment_id:9},
  {id:7,direction:'deposit',amount:70,movement_date:'2026-09-15',note:'',source:'external',purpose:null},
 ]};
 await get('refreshBtn').listeners.click();
 const html=get('transactionsList').innerHTML;
 assert.match(html,/Копилка → карта/);
 assert.match(html,/на сегодня/);
 assert.match(html,/deletePiggyMovement\(5\)/);
 assert.doesNotMatch(html,/deletePiggyMovement\(6\)/);
 assert.doesNotMatch(html,/deletePiggyMovement\(7\)/);
});

test('localized money is parsed before expense submission', async () => {
  const {get,requests} = setup();
  get('expenseAmount').value = '2 070,00';
  get('expenseDate').value = '2026-09-15';
  get('expenseCategory').value = '1';
  await get('expenseForm').listeners.submit({preventDefault(){},target:get('expenseForm')});
  const request = requests.find(item => item.url === '/api/transactions' && item.body);
  assert.equal(JSON.parse(request.body).amount,2070);
});

test('irregular payments tab shows only payments up to the current month', () => {
  const {sandbox,get} = setup();
  vm.runInContext(`state.plan=[
    {id:1,title:'Подорожник',amount:2500,due_date:'2000-01-01',paid:false,reserved:2500,missing:0},
    {id:2,title:'Комуналка',amount:12000,due_date:'2999-01-06',paid:false,reserved:0,missing:12000},
  ]; renderPlan();`, sandbox);
  assert.match(get('planList').innerHTML, /Подорожник[\s\S]*Комуналка/);
  vm.runInContext(`state.bootstrap={settings:{budget_mode:'irregular'}}; renderPlan();`, sandbox);
  assert.match(get('planList').innerHTML, /Подорожник/);
  assert.doesNotMatch(get('planList').innerHTML, /Комуналка/);
});

test('home screen lists upcoming unpaid bills and the latest operations', async () => {
  const {get,responses} = setup();
  responses['/api/plan'] = [
    {id:1,title:'Аренда',amount:35000,due_date:'2099-10-05',paid:false},
    {id:2,title:'<b>Связь</b>',amount:450,due_date:'2099-09-30',paid:false},
    {id:3,title:'Кредит',amount:12000,due_date:'2026-09-15',paid:true},
  ];
  responses['/api/transactions'] = [
    {id:9,type:'expense',amount:897,tx_date:'2026-09-15',note:'Пятёрочка',category_title:'Продукты',category_emoji:'🛒'},
    {id:8,type:'income',amount:5000,tx_date:'2026-09-14',note:'Премия'},
  ];
  await get('refreshBtn').listeners.click();
  const bills = get('homeBills').innerHTML;
  assert.match(bills, /&lt;b&gt;Связь[\s\S]*Аренда/);
  assert.doesNotMatch(bills, /Кредит/);
  const recent = get('homeRecent').innerHTML;
  assert.match(recent, /Пятёрочка[\s\S]*Продукты · 15 сент\.[\s\S]*−897,00/);
  assert.match(recent, /class="amount income">\+5[\s ]000,00/);
});

test('operations can be searched and filtered by type', async () => {
  const {sandbox,get,responses} = setup();
  responses['/api/transactions'] = [
    {id:1,type:'expense',amount:100,tx_date:'2026-09-15',note:'Кофе',category_title:'Кафе'},
    {id:2,type:'income',amount:500,tx_date:'2026-09-14',note:'Возврат'},
    {id:3,type:'expense',amount:900,tx_date:'2026-09-10',bill_rule_id:4,bill_title:'Интернет'},
  ];
  await get('refreshBtn').listeners.click();
  get('txSearch').value = 'кафе';
  vm.runInContext('renderTransactions()', sandbox);
  assert.match(get('transactionsList').innerHTML, /Кофе/);
  assert.doesNotMatch(get('transactionsList').innerHTML, /Возврат|Интернет/);
  get('txSearch').value = '';
  vm.runInContext('transactionFilter="income"; renderTransactions()', sandbox);
  assert.match(get('transactionsList').innerHTML, /Возврат/);
  assert.doesNotMatch(get('transactionsList').innerHTML, /Кофе|Интернет/);
  get('txSearch').value = 'нет такого';
  vm.runInContext('renderTransactions()', sandbox);
  assert.match(get('transactionsList').innerHTML, /Ничего не найдено/);
});

test('operations cap the unfiltered history at 150 rows across expenses and transfers', async () => {
  const {get, responses, requests} = setup();
  const recent = Array.from({length: 148}, (_, i) => ({
    id: i + 3, type: 'expense', amount: 1, tx_date: '2026-09-15',
  }));
  responses['/api/transactions?limit=150'] = [...recent,
    {id: 2, type: 'expense', amount: 1, tx_date: '2026-09-14', note: 'Последняя запись'},
    {id: 1, type: 'expense', amount: 1, tx_date: '2026-09-13', note: 'Более старая запись'},
  ];
  responses['/api/piggy-bank?limit=150'] = {balance: 1, movements: [
    {id: 1, direction: 'deposit', amount: 1, movement_date: '2026-09-15', source: 'daily_budget'},
  ]};
  await get('refreshBtn').listeners.click();

  assert.equal((get('transactionsList').innerHTML.match(/class="list-row"/g) || []).length, 150);
  assert.match(get('transactionsList').innerHTML, /Карта → копилка/);
  assert.match(get('transactionsList').innerHTML, /Последняя запись/);
  assert.doesNotMatch(get('transactionsList').innerHTML, /Более старая запись/);

  responses['/api/transactions?limit=150&since=2026-09-07'] = responses['/api/transactions?limit=150'];
  responses['/api/piggy-bank?limit=150&since=2026-09-07'] = responses['/api/piggy-bank?limit=150'];
  get('txPeriod').listeners.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(requests.some(r => r.url === '/api/transactions?limit=150&since=2026-09-07'));
  assert.match(get('transactionsList').innerHTML, /Более старая запись/);
});

test('«Сегодня» narrows everyday operations to today and combines with the type chips', async () => {
  const {sandbox,get,responses} = setup();
  responses['/api/transactions'] = [
    {id:1,type:'expense',amount:100,tx_date:'2026-09-15',note:'Кофе',category_title:'Кафе'},
    {id:2,type:'income',amount:500,tx_date:'2026-09-15',note:'Возврат'},
    {id:3,type:'expense',amount:250,tx_date:'2026-09-14',note:'Обед'},
    {id:4,type:'expense',amount:900,tx_date:'2026-09-10',bill_rule_id:4,bill_title:'Интернет'},
  ];
  responses['/api/piggy-bank'] = {balance:300,movements:[
    {id:7,direction:'deposit',amount:300,movement_date:'2026-09-15',source:'daily_budget'},
  ]};
  await get('refreshBtn').listeners.click();
  sandbox.window.budgetDate.today = () => '2026-09-15';

  get('txToday').listeners.click();
  let html = get('transactionsList').innerHTML;
  assert.match(html, /Сегодня, 15 сент\./);
  assert.match(html, /Кофе/);
  assert.match(html, /Возврат/);
  assert.match(html, /Карта → копилка/);
  assert.doesNotMatch(html, /Обед|Интернет/);
  assert.match(html, /−100,00/);

  vm.runInContext('transactionFilter="expense"; renderTransactions()', sandbox);
  html = get('transactionsList').innerHTML;
  assert.match(html, /Кофе/);
  assert.doesNotMatch(html, /Возврат|копилка|Обед/);

  // The mandatory tab has no chips, so «Сегодня» does not hide older bills there.
  vm.runInContext('transactionView="bills"; renderTransactions()', sandbox);
  assert.match(get('transactionsList').innerHTML, /Интернет/);

  vm.runInContext('transactionView="daily"; transactionFilter="all"', sandbox);
  sandbox.window.budgetDate.today = () => '2026-09-20';
  vm.runInContext('renderTransactions()', sandbox);
  assert.match(get('transactionsList').innerHTML, /Сегодня операций пока нет/);

  get('txToday').listeners.click();
  html = get('transactionsList').innerHTML;
  assert.match(html, /Обед/);
  assert.doesNotMatch(html, /Сегодня,/);
});

test('«Период» shows the card period from the header and excludes «Сегодня»', async () => {
  const {sandbox,get,responses,requests} = setup();
  responses['/api/transactions'] = [
    {id:1,type:'expense',amount:100,tx_date:'2026-09-15',note:'Кофе',category_title:'Кафе'},
    {id:2,type:'income',amount:500,tx_date:'2026-09-10',note:'Возврат'},
    {id:3,type:'expense',amount:250,tx_date:'2026-09-07',note:'Обед'},
    {id:4,type:'expense',amount:700,tx_date:'2026-09-06',note:'Такси'},
    {id:5,type:'expense',amount:900,tx_date:'2026-09-10',bill_rule_id:4,bill_title:'Интернет'},
  ];
  responses['/api/piggy-bank'] = {balance:300,movements:[
    {id:7,direction:'deposit',amount:300,movement_date:'2026-09-12',source:'daily_budget'},
  ]};
  await get('refreshBtn').listeners.click();
  sandbox.window.budgetDate.today = () => '2026-09-15';

  // The first load did not know the period: «Период» loads it whole.
  vm.runInContext('transactionsSince = null', sandbox);
  get('txPeriod').listeners.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(requests.some(r => r.url === '/api/transactions?limit=150&since=2026-09-07'));

  let html = get('transactionsList').innerHTML;
  assert.match(html, /7 сент\. — 21 сент\./);
  assert.match(html, /4 операции/);
  assert.match(html, /Кофе[\s\S]*Карта → копилка[\s\S]*Возврат[\s\S]*Обед/);
  assert.doesNotMatch(html, /Такси|Интернет/);
  // Only everyday spending is in the total: 100 + 250.
  assert.match(html, /−350,00/);

  vm.runInContext('transactionFilter="income"; renderTransactions()', sandbox);
  html = get('transactionsList').innerHTML;
  assert.match(html, /Возврат/);
  assert.doesNotMatch(html, /Кофе|Обед/);
  vm.runInContext('transactionFilter="all"', sandbox);

  // «Сегодня» replaces «Период», a second tap turns it off.
  get('txToday').listeners.click();
  assert.equal(vm.runInContext('transactionRange', sandbox), 'today');
  assert.match(get('transactionsList').innerHTML, /Сегодня, 15 сент\./);
  get('txToday').listeners.click();
  assert.equal(vm.runInContext('transactionRange', sandbox), 'all');
  assert.match(get('transactionsList').innerHTML, /Такси/);

  // «Подработки» have no card period: the chip is hidden and changes nothing.
  get('txPeriod').listeners.click();
  vm.runInContext('state.bootstrap.settings.budget_mode="irregular"; renderTransactions()', sandbox);
  assert.match(get('transactionsList').innerHTML, /Такси/);
  vm.runInContext('state.bootstrap.settings.budget_mode="payroll"', sandbox);

  responses['/api/transactions'] = [{id:4,type:'expense',amount:700,tx_date:'2026-09-06',note:'Такси'}];
  responses['/api/piggy-bank'] = {balance:300,movements:[]};
  await get('refreshBtn').listeners.click();
  assert.match(get('transactionsList').innerHTML, /В этом периоде операций пока нет/);
  const html2 = fs.readFileSync(path.join(__dirname,'../app/static/index.html'),'utf8');
  assert.match(html2, /class="chip payroll-only" type="button" id="txPeriod"/);
});

test('‹ › step «Период» through earlier card periods and load them whole', async () => {
  const {sandbox,get,responses,requests} = setup();
  responses['/api/transactions'] = [
    {id:1,type:'expense',amount:100,tx_date:'2026-09-15',note:'Кофе'},
    {id:2,type:'expense',amount:250,tx_date:'2026-09-01',note:'Обед'},
    {id:3,type:'expense',amount:40,tx_date:'2026-08-20',note:'Метро'},
  ];
  responses['/api/piggy-bank'] = {balance:300,movements:[
    {id:7,direction:'deposit',amount:300,movement_date:'2026-08-30',source:'daily_budget'},
  ]};
  await get('refreshBtn').listeners.click();
  await get('refreshBtn').listeners.click();
  const card = {'2026-09-06':{start:'2026-08-22',end:'2026-09-06'},'2026-08-21':{start:'2026-08-07',end:'2026-08-21'}};
  sandbox.fetch = (fetch => async (url, options) => {
    const day = url.match(/card-period\?day=(.+)/)?.[1];
    if (day) { requests.push({url}); return {ok:true,status:200,json:async()=>card[day]}; }
    return fetch(url, options);
  })(sandbox.fetch);

  get('txPeriod').listeners.click();
  assert.equal(get('txPeriodNav').classList.contains('hidden'), false);
  assert.equal(get('txPeriodLabel').textContent, '7 сент. — 21 сент.');
  assert.equal(get('txPeriodNext').disabled, true);
  assert.match(get('transactionsList').innerHTML, /Кофе/);
  assert.doesNotMatch(get('transactionsList').innerHTML, /Обед/);

  await get('txPeriodPrev').listeners.click();
  assert.equal(get('txPeriodLabel').textContent, '22 авг. — 6 сент.');
  assert.equal(get('txPeriodNext').disabled, false);
  // The list did not reach so far back: operations and transfers are loaded from the period start.
  assert.ok(requests.some(r => r.url === '/api/transactions?limit=150&since=2026-08-22'));
  assert.ok(requests.some(r => r.url === '/api/piggy-bank?limit=150&since=2026-08-22'));
  let html = get('transactionsList').innerHTML;
  assert.match(html, /22 авг\. — 6 сент\./);
  assert.match(html, /Обед[\s\S]*Карта → копилка/);
  assert.doesNotMatch(html, /Кофе|Метро/);
  assert.match(html, /−250,00/);

  await get('txPeriodPrev').listeners.click();
  assert.match(get('transactionsList').innerHTML, /Метро/);
  // A reload keeps the period on screen whole.
  await get('refreshBtn').listeners.click();
  assert.ok(requests.some(r => r.url === '/api/transactions?limit=150&since=2026-08-07'));
  assert.equal(get('txPeriodLabel').textContent, '7 авг. — 21 авг.');

  await get('txPeriodNext').listeners.click();
  await get('txPeriodNext').listeners.click();
  assert.equal(get('txPeriodLabel').textContent, '7 сент. — 21 сент.');
  assert.equal(get('txPeriodNext').disabled, true);

  // Turned off and on, «Период» starts from the current period again.
  await get('txPeriodPrev').listeners.click();
  get('txPeriod').listeners.click();
  assert.equal(get('txPeriodNav').classList.contains('hidden'), true);
  get('txPeriod').listeners.click();
  assert.equal(get('txPeriodLabel').textContent, '7 сент. — 21 сент.');
});

test('operation counts agree with the number: 21 операция, 24 операции, 12 операций', async () => {
  const {sandbox,get,responses} = setup();
  const label = async count => {
    responses['/api/transactions'] = Array.from({length:count}, (_, i) => ({id:i+1,type:'expense',amount:1,tx_date:'2026-09-15',note:'x'}));
    await get('refreshBtn').listeners.click();
    return get('transactionsList').innerHTML.match(/<small>(\d+ \S+)<\/small>/)[1];
  };
  sandbox.window.budgetDate.today = () => '2026-09-15';
  assert.equal(await label(1), '1 операция');
  assert.equal(await label(3), '3 операции');
  assert.equal(await label(12), '12 операций');
  assert.equal(await label(21), '21 операция');
  assert.equal(await label(24), '24 операции');
  assert.equal(await label(25), '25 операций');
});

test('mandatory bill payments are kept in their own operations tab', async () => {
  const {sandbox,get,responses} = setup();
  responses['/api/transactions'] = [
    {id:1,type:'expense',amount:100,tx_date:'2026-09-15',note:'Кофе',category_title:'Кафе'},
    {id:2,type:'income',amount:500,tx_date:'2026-09-14',note:'Возврат'},
    {id:3,type:'expense',amount:900,tx_date:'2026-09-15',bill_rule_id:4,bill_title:'Интернет'},
  ];
  responses['/api/piggy-bank'] = {balance:300,movements:[
    {id:7,direction:'deposit',amount:300,movement_date:'2026-09-15',source:'daily_budget'},
  ]};
  await get('refreshBtn').listeners.click();
  const daily = get('transactionsList').innerHTML;
  assert.match(daily, /Кофе[\s\S]*Карта → копилка|Карта → копилка[\s\S]*Кофе/);
  assert.match(daily, /Возврат/);
  assert.doesNotMatch(daily, /Интернет/);
  // The weekly total counts only everyday spending, not the bill.
  assert.match(daily, /−100,00/);
  assert.doesNotMatch(daily, /1[\s ]000,00/);

  vm.runInContext('transactionView="bills"; transactionFilter="expense"; renderTransactions()', sandbox);
  const bills = get('transactionsList').innerHTML;
  assert.match(bills, /Интернет/);
  assert.match(bills, /editBillPayment\(3\)/);
  assert.doesNotMatch(bills, /Кофе|Возврат|копилка/);

  responses['/api/transactions'] = responses['/api/transactions'].filter(t => !t.bill_rule_id);
  await get('refreshBtn').listeners.click();
  assert.match(get('transactionsList').innerHTML, /Оплаченных обязательных платежей пока нет/);
});


const IRREGULAR = {
  enabled:true, configured:true, today:'2026-10-03', start_date:'2026-10-01',
  settings:{budget_mode:'irregular',reserve_percent:10,reserve_target:null,stretch_days:14,lookahead_days:30,start_date:'2026-10-01',start_total:0,start_reserve:0},
  today_target:785.71, available_today:785.71, spent_today:0, overspend:0, tomorrow_limit:846.15,
  free_balance:11000, stretch_until:'2026-10-16', days_left:14, window_extended:false,
  reserve_balance:2000, avg_daily_spending:500, reserve_days:4, bills_reserved:7000,
  next_bill:{id:1,title:'Интернет',due_date:'2026-10-10',amount:1000,reserved:1000,missing:0,paid:false},
  bills_shortfall:{amount:2500,date:'2026-10-25'}, last_income_date:'2026-10-03', days_without_income:0,
  no_income_warning:false, piggy_bank_balance:0,
  bills:[{id:1,title:'Интернет',due_date:'2026-10-10',amount:1000,reserved:1000,missing:0,paid:false,payment_id:null,paid_amount:null}],
};

function irregularSetup() {
  const env = setup();
  env.responses['/api/bootstrap'].settings.budget_mode = 'irregular';
  env.responses['/api/bootstrap'].categories = [{id:5,title:'Здоровье',emoji:'💊'}];
  env.responses['/api/irregular'] = JSON.parse(JSON.stringify(IRREGULAR));
  env.responses['/api/irregular/reserve'] = {balance:2000,movements:[
    {id:null,income_id:3,kind:'income',title:'Процент от дохода',date:'2026-10-03',amount:2000,balance:2000,reason:'ремонт',expense_id:null}]};
  env.responses['/api/irregular/preview'] = {reserve:2000,bills:7000,free:11000,piggy:0,amount:20000,percent:10,stretch_until:'2026-10-16',
    summary:'Пришло 20 000 ₽ → 2 000 ₽ в резерв (10%), 7 000 ₽ на обязательные, 11 000 ₽ свободных'};
  env.responses['/api/irregular/incomes'] = {id:9,summary:'Пришло 20 000 ₽ → 2 000 ₽ в резерв (10%), 7 000 ₽ на обязательные, 11 000 ₽ свободных'};
  return env;
}

test('irregular mode shows its own home numbers and warnings', async () => {
  const {get} = irregularSetup();
  await get('refreshBtn').listeners.click();
  assert.match(get('dailyAvailable').textContent,/785,71/);
  assert.match(get('irrFree').textContent,/11[\s ]000,00/);
  assert.equal(get('irrStretch').textContent,'Растягиваем до 16.10 (осталось 14 дн.)');
  assert.match(get('irrReserve').textContent,/2[\s ]000,00/);
  assert.match(get('irrReserveDays').textContent,/4 дня/);
  assert.match(get('irrNextBill').textContent,/Интернет/);
  assert.match(get('irrBillsWarning').textContent,/^На обязательные не хватает 2[\s ]500,00[\s ]₽ к 25\.10$/);
  assert.equal(get('irrBillsWarning').classList.contains('hidden'),false);
  assert.equal(get('irrNoIncomeWarning').classList.contains('hidden'),true);
  assert.match(get('irrReserveMovements').innerHTML,/Процент от дохода/);
  assert.match(get('irrObligationsList').innerHTML,/отложено полностью/);
});

test('irregular settings choose bills of the current month or N days ahead', async () => {
  const {get,responses,requests} = irregularSetup();
  responses['/api/irregular'].settings.bills_scope = 'month';
  responses['/api/irregular/settings'] = responses['/api/irregular'].settings;
  await get('refreshBtn').listeners.click();
  assert.equal(get('irrBillsScope').value,'month');
  assert.equal(get('irrLookaheadField').classList.contains('hidden'),true);
  assert.equal(get('irrBillsScopeHint').classList.contains('hidden'),false);
  get('irrBillsScope').value = 'days';
  get('irrBillsScope').listeners.change();
  assert.equal(get('irrLookaheadField').classList.contains('hidden'),false);
  assert.equal(get('irrBillsScopeHint').classList.contains('hidden'),true);
  await get('saveIrregularBtn').listeners.click();
  const saved = requests.find(r => r.url === '/api/irregular/settings' && r.body);
  assert.equal(JSON.parse(saved.body).bills_scope,'days');
});

test('no income for a long time offers to take money from the reserve', async () => {
  const {get,responses} = irregularSetup();
  Object.assign(responses['/api/irregular'],{no_income_warning:true,days_without_income:17,window_extended:true});
  await get('refreshBtn').listeners.click();
  assert.equal(get('irrNoIncomeWarning').classList.contains('hidden'),false);
  assert.match(get('irrNoIncomeText').textContent,/Дохода не было 17 дней/);
  get('irrTakeReserveBtn').listeners.click();
  assert.equal(get('irrReserveMode').value,'withdraw');
  assert.equal(get('irrReservePurpose').value,'to_free');
});

test('income dialog fills the percent, previews the split and saves', async () => {
  const {sandbox,get,requests} = irregularSetup();
  await get('refreshBtn').listeners.click();
  get('quickIncomeBtn').listeners.click();
  assert.equal(get('irrIncomePercent').value,10);
  assert.equal(get('irrIncomeDestination').value,'split');
  get('irrIncomeAmount').value = '20 000';
  get('irrIncomeSource').value = 'ремонт';
  await sandbox.window.irregularUi.preview();
  const previewRequest = requests.find(r => r.url === '/api/irregular/preview');
  assert.deepEqual(JSON.parse(previewRequest.body),{amount:20000,tx_date:get('irrIncomeDate').value,reserve_percent:10,destination:'split',exclude_id:null});
  assert.match(get('irrIncomePreview').innerHTML,/На обязательные/);
  assert.match(get('irrIncomePreview').innerHTML,/11 000 ₽ свободных/);
  await get('irrIncomeForm').listeners.submit({preventDefault(){}});
  const saved = requests.find(r => r.url === '/api/irregular/incomes');
  const body = JSON.parse(saved.body);
  assert.equal(body.amount,20000);
  assert.equal(body.income_source,'ремонт');
  assert.equal(body.reserve_percent,10);
  assert.equal(body.destination,'split');
  assert.match(get('toast').textContent,/Пришло 20 000 ₽ → 2 000 ₽ в резерв \(10%\)/);
});

test('editing an income in irregular mode opens the income dialog with its own percent', async () => {
  const {sandbox,get,responses} = irregularSetup();
  responses['/api/transactions'] = [{id:4,type:'income',amount:5000,tx_date:'2026-10-02',income_source:'доставка',reserve_percent:5,income_destination:'reserve',note:''}];
  await get('refreshBtn').listeners.click();
  sandbox.window.editTransaction(4);
  assert.equal(get('irrIncomeId').value,4);
  assert.equal(get('irrIncomePercent').value,5);
  assert.equal(get('irrIncomeDestination').value,'reserve');
  assert.match(get('transactionsList').innerHTML,/доставка/);
});

test('paying an expense from the reserve sends the category and the reason', async () => {
  const {sandbox,get,requests} = irregularSetup();
  await get('refreshBtn').listeners.click();
  sandbox.window.irregularUi.openReserve('withdraw','pay_expense');
  get('irrReserveAmount').value = '1 500';
  get('irrReserveCategory').value = '5';
  get('irrReserveReason').value = '';
  await get('irrReserveForm').listeners.submit({preventDefault(){}});
  assert.equal(requests.filter(r => r.url === '/api/irregular/reserve/withdraw').length,0);
  assert.match(get('toast').textContent,/Укажите причину/);
  get('irrReserveReason').value = 'Стоматолог';
  await get('irrReserveForm').listeners.submit({preventDefault(){}});
  const body = JSON.parse(requests.find(r => r.url === '/api/irregular/reserve/withdraw').body);
  assert.deepEqual({...body,movement_date:undefined},{amount:1500,movement_date:undefined,purpose:'pay_expense',reason:'Стоматолог',category_id:5});
});

test('reserve operations allowed only today reset a date picked for an expense', async () => {
  const {sandbox,get} = irregularSetup();
  await get('refreshBtn').listeners.click();
  sandbox.window.irregularUi.openReserve('withdraw','pay_expense');
  get('irrReserveDate').value = '2026-10-01';
  get('irrReservePurpose').value = 'to_free';
  get('irrReservePurpose').listeners.change();
  assert.equal(get('irrReserveDate').disabled,true);
  assert.equal(get('irrReserveDate').value,sandbox.window.budgetDate.today());
});

test('payroll mode keeps the old income dialog and never asks for the reserve', async () => {
  const {get,requests} = setup();
  await get('refreshBtn').listeners.click();
  get('quickIncomeBtn').listeners.click();
  assert.equal(get('irrIncomeAmount').value,'');
  assert.match(get('incomeTxDate').value,/^\d{4}-\d{2}-\d{2}$/);
  assert.equal(requests.filter(r => r.url === '/api/irregular/reserve').length,0);
});

test('switching to side jobs without a start asks for it first', async () => {
  const {sandbox,get,requests,responses} = setup();
  responses['/api/irregular'] = {enabled:false,configured:false,settings:{budget_mode:'payroll',reserve_percent:10,stretch_days:14,lookahead_days:30}};
  await get('refreshBtn').listeners.click();
  await sandbox.window.irregularUi.chooseMode('irregular');
  assert.equal(requests.filter(r => r.url === '/api/budget-mode').length,0);
  assert.equal(get('irrStretchDays').value,14);
  get('irrStartTotal').value = '30 000';
  get('irrStartReserve').value = '5 000';
  await sandbox.window.irregularUi.saveSettings();
  const mode = JSON.parse(requests.find(r => r.url === '/api/budget-mode').body);
  assert.equal(mode.budget_mode,'irregular');
  assert.equal(mode.start_total,30000);
  assert.equal(mode.start_reserve,5000);
});

test('expense "+" sums several amounts into one expense with the parts in the note', async () => {
  const {get,requests} = setup();
  await get('refreshBtn').listeners.click();
  get('expenseAmount').focus = () => {};
  get('quickExpenseBtn').listeners.click();
  get('expenseAmount').value = '305,00';
  get('expenseAddPart').listeners.click();
  assert.equal(get('expenseAmount').value,'');
  assert.equal(get('expenseAmount').required,false);
  // A keyboard with "+" (or a pasted "=…+…") splits the same way as the button.
  get('expenseAmount').value = '=589,00+102';
  get('expenseAmount').listeners.input({target:get('expenseAmount')});
  assert.equal(get('expenseAmount').value,'102');
  assert.match(get('expenseParts').innerHTML,/Итого 996,00/);
  get('expenseCategory').value = '3';
  await get('expenseForm').listeners.submit({preventDefault(){},target:get('expenseForm')});
  const body = JSON.parse(requests.filter(r => r.url === '/api/transactions' && r.method === 'POST').at(-1).body);
  assert.equal(body.amount,996);
  assert.equal(body.note,'305 + 589 + 102');
  assert.equal(get('expenseAmount').required,true);
});

test('expense "+" with an empty amount adds nothing and a typed note is kept', async () => {
  const {get,requests} = setup();
  await get('refreshBtn').listeners.click();
  get('expenseAmount').focus = () => {};
  get('quickExpenseBtn').listeners.click();
  get('expenseAddPart').listeners.click();
  assert.equal(get('expenseAmount').required,true);
  get('expenseAmount').value = '0,10+0,20+';
  get('expenseAmount').listeners.input({target:get('expenseAmount')});
  get('expenseNote').value = 'Магнит';
  await get('expenseForm').listeners.submit({preventDefault(){},target:get('expenseForm')});
  const body = JSON.parse(requests.filter(r => r.url === '/api/transactions' && r.method === 'POST').at(-1).body);
  assert.equal(body.amount,0.3);
  assert.equal(body.note,'Магнит');
});

test('buffer floor is saved from settings and warned about on the buffer page', async () => {
  const {get, requests, responses} = setup();
  responses['/api/cashflow-settings'] = {cashflow_enabled:1,start_date:'2026-09-01',buffer_floor:5000};
  responses['/api/buffer-floor'] = {buffer_floor:7000};
  Object.assign(responses['/api/cashflow'], {buffer_floor:5000, floor_gap:1500, floor_gap_date:'2026-10-07', periods:[
    {start:'2026-09-07',end:'2026-09-21',kind:'Зарплата',payday:'2026-09-07',days:15,received:30000,mandatory:5000,free:25000,to_card:15000,daily:1000,put_aside:0,take:0,buffer:6000},
    {start:'2026-09-22',end:'2026-10-06',kind:'Аванс',payday:'2026-09-22',days:15,received:20000,mandatory:10000,free:10000,to_card:12500,daily:833.33,put_aside:0,take:2500,buffer:3500},
  ]});
  await get('refreshBtn').listeners.click();
  assert.equal(get('bufferFloor').value, 5000);
  // The income cannot hold the minimum: said like a shortfall, the balance is red.
  assert.match(get('bufferShortfall').textContent, /оставить в буфере минимум 5.000,00.₽, к 7 окт. 2026 г. даже без повседневных трат не хватает 1.500,00.₽/);
  assert.equal(get('bufferShortfall').classList.contains('hidden'), false);
  assert.match(get('bufferPeriods').innerHTML, /<td class="num low">3.500,00.₽/);
  get('bufferFloor').value = '7000';
  await get('saveBufferFloorBtn').listeners.click();
  const put = requests.find(r => r.url === '/api/buffer-floor');
  assert.equal(put.method, 'PUT');
  assert.deepEqual(JSON.parse(put.body), {amount:7000});
});

const GOALS_PIGGY = {balance:14500,movements:[{id:7,direction:'deposit',amount:12500,movement_date:'2026-09-13',note:'',source:'external',purpose:null,goal_title:'Отпуск'}],
  goals:[{id:1,title:'Отпуск',target:50000,saved:12500,left:37500,percent:25,reached:false},
         {id:2,title:'Подарок',target:5000,saved:0,left:5000,percent:0,reached:false}],
  goals_saved:12500,unassigned:2000,goals_shortfall:0};

test('piggy goals show the saved percent, the amounts and the money without a goal', async () => {
 const {get,responses}=setup();
 responses['/api/piggy-bank']=GOALS_PIGGY;
 await get('refreshBtn').listeners.click();
 const html=get('piggyGoals').innerHTML;
 assert.match(html,/Отпуск/);
 assert.match(html,/25%/);
 assert.match(html,/width:25%/);
 assert.match(html,/12\s500\s₽ из 50\s000\s₽/);
 assert.match(html,/осталось 37\s500\s₽/);
 // A goal with nothing saved has nothing to take or move.
 assert.match(html,/withdrawFromPiggyGoal\(2\)" disabled/);
 assert.equal(get('piggyUnassignedCard').classList.contains('hidden'),false);
 assert.match(get('piggyGoalsUnassignedText').textContent,/^2\s000\s₽$/);
 assert.match(get('piggyGoalsUnassignedPct').textContent,/^14% копилки$/);
 assert.match(get('piggyGoalsUnassignedTotal').textContent,/14\s500\s₽/);
 assert.match(get('piggyGoalsUnassignedOnGoals').textContent,/12\s500\s₽/);
 assert.equal(get('piggyGoalsShortfall').classList.contains('hidden'),true);
 assert.match(get('piggyMovements').innerHTML,/на цель «Отпуск»/);
});

test('money without a goal has its own card and is recalculated in kopecks', async () => {
 const html=fs.readFileSync(path.join(__dirname,'../app/static/index.html'),'utf8');
 const total=html.indexOf('id="piggyBalance"');
 const free=html.indexOf('id="piggyUnassignedCard"');
 const goals=html.indexOf('class="card piggy-goals-card"');
 assert.ok(total>=0 && total<free && free<goals, 'Без цели must be between total and goals');
 assert.equal(html.split('id="piggyUnassignedCard"').length - 1, 1);
 const {get,responses,requests}=setup();
 responses['/api/piggy-bank']={
   balance:34498.87,goals_saved:11530.58,unassigned:22968.29,goals_shortfall:0,
   goals:[{id:1,title:'Отпуск',target:50000,saved:11530.58,left:38469.42,percent:23,reached:false}],
   movements:[],
 };
 await get('refreshBtn').listeners.click();
 assert.match(get('piggyGoalsUnassignedText').textContent,/22\s968,29\s₽/);
 assert.match(get('piggyGoalsUnassignedOnGoals').textContent,/11\s530,58\s₽/);
 assert.equal(get('piggyUnassignedCard').classList.contains('hidden'),false);
 assert.equal(get('piggyGoalsPutBtn').disabled,false);
 responses['/api/piggy-bank']={...responses['/api/piggy-bank'],goals_saved:34498.87,unassigned:0};
 await get('refreshBtn').listeners.click();
 assert.match(get('piggyGoalsUnassignedText').textContent,/^0\s₽$/);
 assert.equal(get('piggyGoalsPutBtn').disabled,true);
 assert.equal(get('piggyUnassignedCard').classList.contains('hidden'),false);
 responses['/api/piggy-bank']={balance:300,movements:[],goals:[],goals_saved:0,unassigned:300,goals_shortfall:0};
 await get('refreshBtn').listeners.click();
 assert.match(get('piggyGoalsUnassignedText').textContent,/^300\s₽$/);
 assert.equal(get('piggyGoalsPutBtn').disabled,true);
 assert.equal(requests.filter(r=>r.method==='POST' || r.method==='PUT' || r.method==='DELETE').length,0);
});

test('piggy unassigned and goals cards use equal responsive desktop columns and a contrasting action', () => {
 const html=fs.readFileSync(path.join(__dirname,'../app/static/index.html'),'utf8');
 const css=fs.readFileSync(path.join(__dirname,'../app/static/styles.css'),'utf8');
 const start=html.indexOf('class="piggy-goals-layout"');
 const free=html.indexOf('id="piggyUnassignedCard"',start);
 const goals=html.indexOf('class="card piggy-goals-card"',start);
 const history=html.indexOf('<div class="card"><h3>История</h3>',start);
 assert.ok(start>=0 && start<free && free<goals && goals<history);
 const wrapper=html.slice(start,history);
 assert.ok(wrapper.includes('id="piggyGoalsPutBtn"'));
 assert.ok(wrapper.includes('id="piggyGoalsShortfall"'));
 assert.ok(css.includes('.piggy-goals-layout{display:grid;grid-template-columns:minmax(0,1fr);gap:12px;align-items:stretch;margin:0 0 12px}'));
 assert.ok(css.includes('.piggy-goals-layout{grid-template-columns:repeat(2,minmax(0,1fr))}'));
 assert.ok(css.includes('.piggy-goals-layout>.card{min-width:0;margin:0}'));
 assert.ok(css.includes('background:var(--surface-2);border:1px solid var(--line)'));
 assert.match(html,/styles\.css\?v=[^"]+/);
});

test('piggy without goals invites to add one and sends no goal', async () => {
 const {get,requests}=setup();
 await get('refreshBtn').listeners.click();
 assert.match(get('piggyGoals').innerHTML,/Добавьте цель/);
 get('piggyDepositBtn').listeners.click();
 assert.equal(get('piggyGoalField').classList.contains('hidden'),true);
 get('piggyAmount').value='300';
 await get('piggyForm').listeners.submit({preventDefault(){}});
 const body=JSON.parse(requests.find(r=>r.url==='/api/piggy-bank/deposit').body);
 assert.equal('goal_id' in body,false);
});

test('deposit from a goal card is set aside for that goal', async () => {
 const {sandbox,get,requests,responses}=setup();
 responses['/api/piggy-bank']=GOALS_PIGGY;
 await get('refreshBtn').listeners.click();
 sandbox.window.depositToPiggyGoal(1);
 assert.equal(get('piggyGoalField').classList.contains('hidden'),false);
 assert.equal(get('piggyGoalLabel').textContent,'На цель');
 assert.equal(get('piggyGoal').value,'1');
 assert.equal(get('piggyDialogTitle').textContent,'Пополнить «Отпуск»');
 get('piggyAmount').value='1000';
 await get('piggyForm').listeners.submit({preventDefault(){}});
 const body=JSON.parse(requests.find(r=>r.url==='/api/piggy-bank/deposit').body);
 assert.equal(body.goal_id,1);
 assert.equal(body.amount,1000);
});

test('new piggy goal posts its title and target', async () => {
 const {get,requests}=setup();
 await get('refreshBtn').listeners.click();
 get('piggyGoalAddBtn').listeners.click();
 assert.equal(get('piggyGoalDialogTitle').textContent,'Новая цель');
 assert.equal(get('deletePiggyGoalBtn').classList.contains('hidden'),true);
 get('piggyGoalTitle').value=' Отпуск ';
 get('piggyGoalTarget').value='50 000,00';
 await get('piggyGoalForm').listeners.submit({preventDefault(){}});
 const request=requests.find(r=>r.url==='/api/piggy-goals');
 assert.equal(request.method,'POST');
 assert.deepEqual(JSON.parse(request.body),{title:'Отпуск',target:50000});
});

test('payday over plan compares first, invalidates a changed amount and confirms the selected distribution', async () => {
 const {sandbox,get,requests,responses}=setup();
 const path='/api/cashflow/income-overrides/2026-10-08';
 responses['/api/cashflow'].periods=[{
  start:'2026-10-07',end:'2026-10-21',kind:'Зарплата',days:15,payday:'2026-10-07',
  received_editable:true,income_pending:true,override_key:'2026-10-08',
  payday_amount:60000,planned_payday_amount:60000,expected_amount:60000,
  mandatory:10000,buffer:20000,to_card:21261.75
 }];
 responses[path+'/preview']={
  expected_amount:60000,
  forecast:{delay_repaid:5400,to_card:21600,to_piggy:13500,put_aside:24900},
  piggy:{delay_repaid:5400,to_card:21600,to_piggy:22000,put_aside:16400}
 };
 await get('refreshBtn').listeners.click();
 sandbox.window.confirmCashflowIncome('2026-10-08');
 const submit=()=>get('cashflowIncomeForm').listeners.submit({preventDefault(){}});
 const change=value=>{
   get('cashflowIncomeAmount').value=value;
   get('cashflowIncomeAmount').listeners.input();
 };
 change('70 000,00');
 await submit();
 assert.equal(get('cashflowIncomeChoices').hidden,false);
 assert.equal(get('cashflowIncomeForecast').checked,true);
 assert.match(get('cashflowIncomeRepaid').textContent,/5.400/);
 assert.match(get('cashflowIncomePiggyDetails').textContent,/22.000/);
 assert.equal(requests.filter(x=>x.url===path).length,0);
 change('71 000,01');
 assert.equal(get('cashflowIncomeChoices').hidden,true);
 await submit();
 assert.equal(requests.filter(x=>x.url===path+'/preview').length,2);
 get('cashflowIncomePiggy').checked=true;
 await submit();
 const saved=requests.filter(x=>x.url===path);
 assert.equal(saved.length,1);
 assert.deepEqual(JSON.parse(saved[0].body),{amount:71000.01,confirmed:true,distribution:'piggy',expected_amount:60000,preview:responses[path+'/preview'].piggy});
});
