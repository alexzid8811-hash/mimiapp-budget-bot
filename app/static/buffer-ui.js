(() => {
  let bufferState = { buffer: null, piggy: { balance: 0, movements: [] } };
  // Closed periods of the plan are hidden until the user asks for them.
  let showPast = false;
  let refreshVersion = 0;

  function initData() {
    if (typeof getTelegramInitData === "function") return getTelegramInitData();
    return window.Telegram?.WebApp?.initData || "";
  }

  async function request(path, options = {}) {
    const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
    const value = initData();
    if (value) headers["X-Telegram-Init-Data"] = value;
    const response = await fetch(path, { ...options, headers });
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new Error(typeof apiErrorMessage === "function"
        ? apiErrorMessage(body, response.status)
        : (typeof body.detail === "string" && body.detail) || `Ошибка ${response.status}`);
    }
    return response.json();
  }

  function formatMoney(value) {
    const code = document.getElementById("currency")?.value || "RUB";
    return new Intl.NumberFormat("ru-RU", {
      style: "currency", currency: code, minimumFractionDigits: 2, maximumFractionDigits: 2,
    }).format(Number(value || 0));
  }

  function formatDate(value, withYear = false) {
    const options = withYear ? { day: "numeric", month: "short", year: "numeric" } : { day: "numeric", month: "short" };
    return new Intl.DateTimeFormat("ru-RU", options).format(new Date(`${value}T12:00:00`));
  }

  // The start row has no payday: its money is the start capital, so it is
  // shown as received and the buffer movement is counted from zero.
  function withStartCapital(period) {
    if (period.payday !== null) return period;
    const capital = Number(period.buffer_start) || 0;
    const buffer = Number(period.buffer) || 0;
    const round = value => Math.round(value * 100) / 100;
    return {
      ...period,
      received: round(Number(period.received) + capital),
      free: round(Number(period.free) + capital),
      buffer_start: 0,
      put_aside: Math.max(0, buffer),
      take: Math.max(0, -buffer),
    };
  }

  function safe(value) {
    if (typeof escapeHtml === "function") return escapeHtml(value);
    return String(value ?? "").replace(/[&<>'"]/g, char => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;",
    })[char]);
  }

  function setText(id, value) {
    const element = document.getElementById(id);
    if (element) element.textContent = value;
  }

  // "Изменить" is offered for the current period only; later paydays are
  // corrected once their period comes.
  function receivedMarkup(period, compact = false, current = false) {
    const hasVacation = period.vacation_funds?.length > 0;
    const value = formatMoney(hasVacation || period.delay_pending ? period.payday_amount : period.received);
    if (!period.received_editable) return compact ? `<span>${value}</span>` : `<b><span>${value}</span></b>`;
    const status = period.income_confirmed ? '<small class="income-status done">получено ✓</small>'
      : period.income_pending ? '<small class="income-status pending">ждём подтверждения</small>'
        : period.income_overridden ? '<small class="income-status">изменено</small>' : '';
    const edit = !current ? "" : `<button class="income-btn" type="button" onclick="editCashflowIncome('${period.override_key}')" aria-label="Изменить полученную сумму">Изменить</button>`;
    // The payday has come but the money is not confirmed yet: offer to enter
    // the amount actually received next to "Изменить".
    const confirm = period.income_pending
      ? `<button class="income-btn accent" type="button" onclick="confirmCashflowIncome('${period.override_key}')" aria-label="Подтвердить получение выплаты">Получил ✓</button>`
      : '';
    return `<span class="income-cell"><span class="income-amount">${value}</span>${status}<span class="income-actions">${edit}${confirm}${delayButton(period)}</span></span>${delayDetails(period)}`;
  }

  function delayButton(period) {
    if (!period.income_pending || period.delay_daily == null) return "";
    const add = `<button class="income-btn" type="button" onclick="openPaydayDelay('${period.override_key}')">${period.delay_pending ? "Продлить задержку" : "Задержка выплаты"}</button>`;
    const edit = period.delay_pending && period.delay_revision
      ? `<button class="income-btn" type="button" onclick="openPaydayDelay('${period.override_key}', true)">Изменить задержку</button>`
      : "";
    return add + edit;
  }

  function delayDetails(period) {
    const rows = [];
    if (period.payday_excess > 0) rows.push("Превышение в копилку · " + formatMoney(period.payday_excess));
    if (period.delay_until) rows.push(`Из копилки до ${formatDate(period.delay_until)} включительно · ${formatMoney(period.delay_daily)} в день`);
    if (period.received_on) rows.push(`Получено ${formatDate(period.received_on)}`);
    if (period.funding_on && period.funding_on !== period.received_on && period.days_funded_after_delay > 0) {
      rows.push(`Новый бюджет с ${formatDate(period.funding_on)}`);
    }
    if (period.delay_repaid > 0) rows.push(`Возвращено в копилку · ${formatMoney(period.delay_repaid)}`);
    if (period.delay_repayment_remaining > 0) rows.push(`Осталось вернуть в копилку · ${formatMoney(period.delay_repayment_remaining)}`);
    if (period.days_funded_after_delay != null) rows.push(`Дней в новом расчёте: ${period.days_funded_after_delay}`);
    return rows.map(label => `<div class="row-sub delay-note">${label}</div>`).join("");
  }

  function vacationIncomeMarkup(period) {
    if (!period.vacation_funds?.length) return "";
    return `<div class="row-sub">Отпускные из копилки · ${formatMoney(period.vacation_included)}</div>
      <div class="row-sub">Всего к распределению · ${formatMoney(period.forecast_received ?? period.received)}</div>
      <button class="tiny" type="button" onclick="openVacationCalculation('${period.start}')">Как посчитано</button>`;
  }

  function vacationStatus(part) {
    if (part.transfer_date) return `Переведено ${formatDate(part.transfer_date)}`;
    if (Number(part.reserved) < Number(part.amount)) {
      return `В резерве ${formatMoney(part.reserved)} · не хватает ${formatMoney(part.amount - part.reserved)}`;
    }
    return "В копилке · не трогать";
  }

  window.openVacationCalculation = start => {
    const data = bufferState.buffer;
    const period = [...(data.periods || []), ...(data.past_periods || [])].find(item => item.start === start);
    if (!period?.vacation_funds?.length) return;
    const line = (label, value) => `<div class="preview-line"><span>${label}</span><strong>${formatMoney(value)}</strong></div>`;
    const loss = Number(period.regular_payday_amount) - Number(period.planned_payday_amount);
    const vacations = period.vacation_funds.map(part =>
      `<div class="list-row"><div><div>Отпуск ${formatDate(part.start_date)} — ${formatDate(part.end_date)}</div>
      <div class="row-sub">Рабочих дней для этой выплаты: ${part.workdays} · ${vacationStatus(part)}</div></div>
      <strong class="num">${formatMoney(part.amount)}</strong></div>`);
    document.getElementById("vacationCalculationBody").innerHTML =
      `<p class="muted">${formatDate(period.start)} — ${formatDate(period.end)}</p>`
      + line("Выплата без отпуска", period.regular_payday_amount)
      + line("Уменьшение за рабочие дни отпуска", -loss)
      + line("Расчётная выплата", period.planned_payday_amount)
      + (period.income_overridden || period.income_confirmed ? line("Введённая сумма выплаты", period.payday_amount) : "")
      + vacations.join("")
      + line("Отпускные в расчёте периода", period.vacation_included)
      + line("Всего к распределению", period.forecast_received ?? period.received);
    document.getElementById("vacationCalculationDialog").showModal();
  };

  function renderBuffer() {
    const data = bufferState.buffer;
    if (!data) return;
    const disabled = document.getElementById("bufferDisabled");
    disabled?.classList.toggle("hidden", Boolean(data.enabled));
    // The forecast ends with its last period: the date the chart and the plan below end on.
    // The year goes on its own small line so the date fits the tile.
    const horizon = document.getElementById("bufferHorizon");
    const planned = data.periods || [];
    const forecastEnd = planned.length ? planned[planned.length - 1].end : data.horizon_end;
    if (horizon) horizon.innerHTML = !data.enabled ? "выключен" : !forecastEnd ? "—"
      : `${formatDate(forecastEnd)} <small>${forecastEnd.slice(0, 4)} г.</small>`;
    setText("reserveBalance", data.enabled ? formatMoney(data.buffer_balance) : "—");
    setText("bufferPageDaily", data.enabled ? formatMoney(data.available_today) : "—");
    const cycles = data.cycle_savings || [];
    const cycleList = document.getElementById("bufferCycleList");
    document.getElementById("bufferCycleSavings")?.classList.toggle("hidden", !(data.enabled && cycles.length));
    if (cycleList) cycleList.innerHTML = cycles.map(c => {
      const due = c.next_due ? `до ${formatDate(c.next_due, true)} · цель ${formatMoney(c.target)}` : "Остаток без следующей даты";
      const missing = c.next_due ? ` · осталось ${formatMoney(c.missing)}` : "";
      const debt = Number(c.debt) > 0 ? `<div class="row-sub">Долг отдельно: ${formatMoney(c.debt)}</div>` : "";
      return `<div class="list-row"><div class="row-text"><div class="row-title">${safe(c.title)}</div><div class="row-sub">${due}${missing}</div>${debt}</div><strong class="num">${formatMoney(c.saved)}</strong></div>`;
    }).join("");
    setText("bufferCycleNote", Number(data.cycle_reserve_gap) > 0
      ? `Расчётный резерв пока не полностью обеспечен: не хватает ${formatMoney(data.cycle_reserve_gap)}. Долги и новые циклы учитываются отдельно.`
      : "Долги и деньги нового цикла учитываются отдельно. Остатки не идут в дневной бюджет или копилку.");
    const shortfall = document.getElementById("bufferShortfall");
    if (data.enabled && Number(data.capital_shortfall || 0) > 0) {
      shortfall.textContent = `Даже без повседневных трат не хватает ${formatMoney(data.capital_shortfall)}. Увеличьте стартовый капитал или скорректируйте обязательные платежи.`;
      shortfall.classList.remove("hidden");
    } else if (data.enabled && Number(data.floor_gap || 0) > 0) {
      // Like the shortfall above, with «Минимум буфера» instead of zero.
      shortfall.textContent = `Чтобы оплатить обязательные платежи и оставить в буфере минимум ${formatMoney(data.buffer_floor)}, к ${formatDate(data.floor_gap_date, true)} даже без повседневных трат не хватает ${formatMoney(data.floor_gap)}. Увеличьте стартовый капитал, скорректируйте обязательные платежи или минимум.`;
      shortfall.classList.remove("hidden");
    } else {
      shortfall.classList.add("hidden");
    }
    // Money the daily maximum left in the buffer that no period and no
    // obligation needs: offered to the piggy bank.
    const spare = Number(data.spare_buffer || 0);
    document.getElementById("bufferSpare")?.classList.toggle("hidden", !(data.enabled && spare > 0));
    if (data.enabled && spare > 0) {
      setText("bufferSpareAmount", formatMoney(spare));
      setText("bufferSpareText", `Из-за максимума ${formatMoney(data.daily_cap)} в день в буфере собралось больше, чем нужно. `
        + "Эту сумму можно перевести в копилку: дневной лимит всех периодов и обязательные платежи останутся как есть.");
    }

    const body = document.getElementById("bufferPeriods");
    const cards = document.getElementById("planCards");
    const chart = document.getElementById("bufChart");
    const warning = document.getElementById("bufWarn");
    warning.classList.add("hidden");
    chart.innerHTML = ""; setText("bufChartEnd", "—"); setText("planDaily", "");
    const periods = data.enabled ? (data.periods || []).map(withStartCapital) : [];
    if (!periods.length) {
      const message = data.enabled ? "Нет периодов для прогноза." : "План появится после включения расчёта в настройках.";
      body.innerHTML = `<tr><td colspan="8"><div class="empty">${message}</div></td></tr>`;
      cards.innerHTML = `<div class="empty">${message}</div>`;
      document.getElementById("bufferHead").innerHTML = "";
      return;
    }
    const max = Math.max(0, ...periods.map(p => Number(p.buffer) || 0));
    // The period's daily amount; one limited by «Максимум в день» shows the
    // amount set by hand.
    const dailyOf = p => Number(p.daily_set ?? p.daily);
    // The usual daily rate is said once above the plan.  On a tie the later
    // periods win: the current one is the usual odd one out.
    const dailyCounts = new Map();
    [...periods].reverse().forEach(p => dailyCounts.set(dailyOf(p), (dailyCounts.get(dailyOf(p)) || 0) + 1));
    const usualDaily = [...dailyCounts].sort((a, b) => b[1] - a[1])[0][0];
    const commonDaily = dailyCounts.size === 1;
    setText("planDaily", (commonDaily ? "В день везде " : "В день обычно ") + formatMoney(usualDaily));
    // Red marks only the three smallest balances ahead; the current period is blue.
    const lowest = new Set(periods.map((p,i)=>({i,b:Number(p.buffer)||0})).filter(x=>x.i>0).sort((a,b)=>a.b-b.b).slice(0,3).map(x=>x.i));
    chart.innerHTML = periods.map((p,i) => `<div class="bar ${i===0?"cur":lowest.has(i)?"low":""}" style="height:${max>0?Math.max(3,Math.max(0,Number(p.buffer))/max*100):3}%" title="${safe(formatDate(p.start)+" — "+formatDate(p.end)+": "+formatMoney(p.buffer))}"></div>`).join("");
    const last = periods[periods.length-1];
    setText("bufChartEnd", formatDate(last.end)+": "+formatMoney(last.buffer));
    const worst = periods.map((p,i)=>({...p,index:i})).filter(p=>p.take>0).sort((a,b)=>b.take-a.take).slice(0,2).sort((a,b)=>a.index-b.index);
    if(worst.length) {
      const text = "Больше всего возьмёте из буфера в периоды "+worst.map(p=>formatDate(p.start)+" — "+formatDate(p.end)).join(" и ")+": "+formatMoney(worst.reduce((a,p)=>a+Number(p.take),0))+". К концу прогноза останется "+formatMoney(last.buffer)+".";
      warning.textContent=text;
      warning.classList.remove("hidden");
    }
    // What the period does with the buffer, in words: green goes into it,
    // red is taken from it.
    const movement = p => p.take>0
      ? ["neg",formatMoney(p.take),"взять из буфера"]
      : p.put_aside>0
        ? ["pos",formatMoney(p.put_aside),"положить в буфер"]
        : ["zero","—","без движения"];
    // The period's own money may fall short of its obligatory payments (a
    // small advance after the January holidays): a short red note under them;
    // the missing money is already planned in the buffer.
    const shortNote = p => {
      if (p.delay_pending) {
        const due = `К оплате до ${formatDate(p.delay_check_until)} включительно · ${formatMoney(p.delay_due)}`;
        const gap = p.delay_shortfall > 0 ? `<small class="free-short delay-note">Не хватает в буфере ${formatMoney(p.delay_shortfall)}</small>` : "";
        return `<small class="delay-note">${due}</small>${gap}`;
      }
      return Number(p.free) < 0 ? `<small class="free-short">не хватает ${formatMoney(-Number(p.free))}</small>` : "";
    };
    // Every period shows its daily amount under «На карту».
    const dailyNote = p => {
      if (p.delay_pending && p.card_period && p.delay_until) {
        return `<small class="delay-note">${formatMoney(dailyOf(p))} в день<br>С ${formatDate(p.card_period.start)} · ${p.card_period.days} ${plural(p.card_period.days)}</small>`;
      }
      return Number(p.to_card) > 0 || p.daily_set != null ? `<small>${formatMoney(dailyOf(p))} в день</small>` : "";
    };
    // Money leaving for the piggy bank: the excess over «Максимум в день»
    // and spare buffer money.  Excess kept in the buffer is already part of
    // the movement and is not repeated.
    const toPiggy = p => Math.max(Number(p.to_piggy || 0), Number(p.cap_kept_piggy || 0));
    const piggyNote = p => p.delay_return_in_plan > 0
      ? `<small class="delay-note">Пополнение ${formatMoney(toPiggy(p) - p.delay_return_in_plan)}<br>Возврат ${formatMoney(p.delay_return_in_plan)}</small>` : "";
    // The columns read as a sum: what came minus where it went is what the
    // buffer gets or gives; the hint says so once.
    const past = (data.past_periods || []).map(withStartCapital).map(p => ({...p, past: true}));
    const shown = [...(showPast ? past : past.filter(period => period.income_pending)), ...periods];
    const piggyColumn = shown.some(p => toPiggy(p) > 0.004);
    setText("planHint", `Пришло − обязательные − на карту${piggyColumn ? " − в копилку" : ""} = сколько положить в буфер или взять из него.`);
    // Yearly payments are saved up in equal parts on every payday; the sum
    // is shown for the current period only. In the table it may wrap: it is
    // the widest text of the last column.
    const yearlyNote = (p, current) => current && Number(p.yearly_saved) > 0
      ? `<small class="yearly-note">из них ${cycles.length ? "накоплено на платежи" : "на годовые"} ${formatMoney(p.yearly_saved)}</small>` : "";
    const plural = n => n%100>=11&&n%100<=14?"дней":n%10===1?"день":n%10>=2&&n%10<=4?"дня":"дней";
    const pastToggle = document.getElementById("bufPastToggle");
    if (pastToggle) {
      pastToggle.hidden = !past.length;
      pastToggle.textContent = showPast ? "Скрыть прошлые периоды" : `Показать прошлые периоды (${past.length})`;
    }
    // A small balance, or one below «Минимум буфера», is red.
    const floor = Number(data.buffer_floor || 0);
    const lowBuffer = p => p.buffer < max * .1 || (floor > 0 && Number(p.buffer) < floor - 0.004);
    const rowClass = (p, i) => p.past ? "past" : (i === 0 ? "cur" : "");
    const statusMark = p => p.income_confirmed || (p.past && !p.received_editable)
      ? '<span class="pc-status done" title="получено">✓</span>'
      : p.income_pending ? '<span class="pc-status pending">ждём</span>'
        : p.income_overridden ? '<span class="pc-status">изменено</span>' : "";
    const payoutActions = (p, current) => {
      if (!p.received_editable) return "";
      const edit = !current ? "" : `<button class="income-btn" type="button" onclick="editCashflowIncome('${p.override_key}')" aria-label="Изменить полученную сумму">Изменить</button>`;
      const confirm = p.income_pending
        ? `<button class="income-btn accent" type="button" onclick="confirmCashflowIncome('${p.override_key}')" aria-label="Подтвердить получение выплаты">Получил ✓</button>`
        : "";
      const delay = delayButton(p);
      return edit || confirm || delay ? `<div class="pc-pay-actions">${confirm}${edit}${delay}</div>` : "";
    };
    // Cards: period and buffer movement on top, then a plain list of
    // label — amount rows, then what stays in the buffer.
    const row = (label, value, extra = "") => `<div class="pc-row"><span>${label}</span><b class="num">${value}</b></div>${extra}`;
    const groupTitle = (p, i, j) => {
      if (p.past) return j === 0 ? '<h4 class="pc-group">Прошедшие</h4>' : "";
      if (i === 0) return '<h4 class="pc-group">Сейчас</h4>';
      return i === 1 ? '<h4 class="pc-group">Следующие</h4>' : "";
    };
    cards.innerHTML = shown.map((p,j)=>{
      const i = j - (shown.length - periods.length);
      const current = !p.past && i===0;
      const [c,m,label]=movement(p);
      const chip = p.past ? '<span class="pc-chip past">прошёл</span>' : current ? '<span class="pc-chip">сейчас</span>' : "";
      const payLabel = `${p.delay_pending ? "Ожидается за" : p.past || current ? "Пришло" : "Придёт"}${p.payday ? ` ${formatDate(p.payday)}` : ""}`;
      const pay = `<div class="pc-pay">${row(`${payLabel} ${statusMark(p)}`, formatMoney(p.vacation_funds?.length || p.delay_pending ? p.payday_amount : p.received))}${vacationIncomeMarkup(p)}${delayDetails(p)}${payoutActions(p,current)}</div>`;
      const flow = `<div class="pc-flow">${row("− Обязательные", formatMoney(p.mandatory), shortNote(p))}${Number(p.to_card) > 0 ? row("− На карту", formatMoney(p.to_card), dailyNote(p)) : ""}${toPiggy(p) > 0.004 ? row("− В копилку", formatMoney(toPiggy(p)), piggyNote(p)) : ""}</div>`;
      const footLabel = p.past ? "Осталось в буфере" : "Останется в буфере";
      return `${groupTitle(p,i,j)}<article class="pc ${rowClass(p,i)}"><div class="pc-top"><div><div class="pc-date">${formatDate(p.start)} — ${formatDate(p.end)}${chip}</div><div class="pc-kind">${safe(p.kind)} · ${Number(p.days)} ${plural(Number(p.days))}</div></div><div class="pc-move ${c} num">${m}<small>${label}</small></div></div>${pay}${flow}<div class="pc-foot"><span>${footLabel}</span><b class="num ${lowBuffer(p)?"low":""}">${formatMoney(p.buffer)}</b></div>${yearlyNote(p,current)}</article>`;
    }).join("");
    const heads = ["Период","Пришло","Обязательные","На карту",...(piggyColumn ? ["В копилку"] : []),"Буфер","Остаток буфера"];
    document.getElementById("bufferHead").innerHTML = "<tr>"+heads.map(t=>`<th>${t}</th>`).join("")+"</tr>";
    body.innerHTML = shown.map((p,j)=>{
      const i = j - (shown.length - periods.length);
      const current = !p.past && i===0;
      const [c,m,label]=movement(p);
      const period = `<strong>${formatDate(p.start)} — ${formatDate(p.end)}</strong><small>${safe(p.kind)} · ${Number(p.days)} ${plural(Number(p.days))}</small>`;
      const cells = [
        `<td>${period}</td>`,
        `<td class="num">${receivedMarkup(p,true,current)}${vacationIncomeMarkup(p)}</td>`,
        `<td class="num">${formatMoney(p.mandatory)}${shortNote(p)}</td>`,
        `<td class="num">${formatMoney(p.to_card)}${dailyNote(p)}</td>`,
        ...(piggyColumn ? [`<td class="num">${toPiggy(p) > 0.004 ? formatMoney(toPiggy(p)) : '<span class="zero">—</span>'}${piggyNote(p)}</td>`] : []),
        `<td class="num sep ${c} movement-cell"><span>${m}</span><small>${label}</small></td>`,
        `<td class="num ${lowBuffer(p)?"low":""}">${formatMoney(p.buffer)}${yearlyNote(p,current)}</td>`,
      ];
      return `<tr class="${rowClass(p,i)}">${cells.join("")}</tr>`;
    }).join("");
  }

  document.getElementById("bufPastToggle")?.addEventListener("click", () => {
    showPast = !showPast;
    renderBuffer();
  });

  function findPayday(overrideKey) {
    const { periods = [], past_periods = [] } = bufferState.buffer || {};
    return [...periods, ...past_periods].find(item => item.override_key === overrideKey);
  }

  let delayDraft = null;
  function renderDelayPreview() {
    if (!delayDraft) return;
    const input = document.getElementById("paydayDelayDays");
    const days = Number(input.value);
    const {period, editing} = delayDraft;
    if (editing) {
      const difference = days - period.delay_future_days;
      const value = formatMoney(Math.abs(difference) * period.delay_daily);
      const movement = difference < 0 ? `Вернётся в копилку ${value}`
        : difference > 0 ? `Из копилки ${value}` : "";
      setText("paydayDelayPreview", input.value === "" ? "" : movement);
      return;
    }
    const start = period.delay_start ? ` с ${formatDate(period.delay_start)}` : "";
    setText("paydayDelayPreview", `${formatMoney(period.delay_daily)} в день${start} · из копилки ${formatMoney(period.delay_daily * days)}`);
  }
  window.openPaydayDelay = (overrideKey, editing = false) => {
    const period = findPayday(overrideKey);
    if (!period?.income_pending || period.delay_daily == null || (editing && !period.delay_revision)) return;
    delayDraft = {
      period,
      editing,
      requestId: globalThis.crypto?.randomUUID?.() || `delay-${Date.now()}-${Math.random().toString(36).slice(2)}`,
    };
    const input = document.getElementById("paydayDelayDays");
    input.min = editing ? "0" : "1";
    input.max = String(editing ? period.delay_future_days + 366 : 366);
    input.value = String(editing ? period.delay_future_days : 1);
    setText("paydayDelayTitle", editing ? "Изменить задержку" : period.delay_pending ? "Продлить задержку" : "Задержка выплаты");
    setText("paydayDelayDaysLabel", editing ? "На сколько будущих дней нужны деньги" : "На сколько дней нужны деньги");
    setText("savePaydayDelayBtn", editing ? "Сохранить" : "Подтвердить перевод");
    document.getElementById("markPaydayDelayOnly").hidden = editing || period.delay_pending;
    document.getElementById("cancelPaydayDelay").hidden = !editing || !period.delay_can_cancel;
    document.getElementById("paydayDelayHelp").hidden = !editing;
    const locked = period.delay_locked_days > 0 ? `Дней уже учтено по сегодня включительно — ${period.delay_locked_days}. ` : "";
    setText("paydayDelayHelp", editing ? locked + "Введи 0, чтобы вернуть деньги за все будущие дни и продолжить ждать выплату." : "");
    renderDelayPreview();
    document.getElementById("paydayDelayDialog").showModal();
  };
  document.getElementById("paydayDelayDays")?.addEventListener("input", renderDelayPreview);
  async function savePaydayDelay(days) {
    const button = document.getElementById("savePaydayDelayBtn");
    if (!delayDraft || button.disabled) return;
    const { period, requestId, editing } = delayDraft;
    button.disabled = true;
    try {
      await request(`/api/cashflow/payday-delays/${period.override_key}`, {
        method: editing ? "PUT" : "POST",
        body: JSON.stringify(editing ? { future_days: days, revision: period.delay_revision } : { days, request_id: requestId }),
      });
      document.getElementById("paydayDelayDialog").close();
      delayDraft = null;
      await loadAll();
    } catch (error) {
      if (typeof toast === "function") toast(error.message);
    } finally {
      button.disabled = false;
    }
  }
  document.getElementById("paydayDelayForm")?.addEventListener("submit", event => {
    event.preventDefault();
    return savePaydayDelay(Number(document.getElementById("paydayDelayDays").value));
  });
  document.getElementById("markPaydayDelayOnly")?.addEventListener("click", () => savePaydayDelay(0));
  document.getElementById("cancelPaydayDelay")?.addEventListener("click", () => {
    if (!delayDraft?.editing || !delayDraft.period.delay_can_cancel) return;
    const {delay_daily, delay_future_days} = delayDraft.period;
    const total = delay_daily * delay_future_days;
    const refund = total > 0 ? ` В копилку вернётся ${formatMoney(total)}.` : "";
    if (confirm(`Отменить задержку?${refund} Выплата останется в ожидании подтверждения.`)) return savePaydayDelay(null);
  });

  function openIncomeDialog(overrideKey, confirm) {
    const period = findPayday(overrideKey);
    if (!period?.received_editable) return;
    document.getElementById("cashflowIncomeForm").dataset.mode = confirm ? "confirm" : "edit";
    setText("cashflowIncomeTitle", confirm ? "Подтвердить получение" : "Фактическая сумма выплаты");
    setText("cashflowIncomeLabel", confirm ? "Сколько пришло" : "Получено фактически");
    setText("saveCashflowIncomeBtn", confirm ? "Получил, пересчитать" : "Сохранить и пересчитать");
    document.getElementById("cashflowIncomePeriodStart").value = period.override_key;
    document.getElementById("cashflowIncomeAmount").value = period.payday_amount;
    document.getElementById("cashflowIncomeCaption").textContent =
      `${period.kind} ${formatDate(period.payday)} · ожидалось ${formatMoney(period.expected_amount ?? period.planned_payday_amount)}`;
    document.getElementById("resetCashflowIncomeBtn").hidden = confirm || !period.income_overridden || Boolean(period.received_on);
    // Cards and accounts: the confirmed money arrives on the main card or the chosen one.
    window.accountsUi?.prepareField?.("cashflowIncome", { fallback: window.accountsUi?.mainAccountId?.(), visible: confirm });
    resetIncomePreview();
    document.getElementById("cashflowIncomeDialog").showModal();
  }

  window.editCashflowIncome = overrideKey => openIncomeDialog(overrideKey, false);
  window.confirmCashflowIncome = overrideKey => openIncomeDialog(overrideKey, true);

  let incomePreview = null;
  let incomeVersion = 0;
  const incomeEl = name => document.getElementById("cashflowIncome" + name);

  function incomeAmount() {
    const raw = incomeEl("Amount").value;
    return window.ruMoneyInput?.parseMoney ? window.ruMoneyInput.parseMoney(raw) : Number(raw);
  }

  function hasExcess(period, value) {
    return period?.expected_amount != null && (period.income_pending || period.income_confirmed)
      && Math.round(value * 100) > Math.round(period.expected_amount * 100);
  }

  function resetIncomePreview() {
    ++incomeVersion;
    incomePreview = null;
    const period = findPayday(incomeEl("PeriodStart").value);
    const over = hasExcess(period, incomeAmount());
    incomeEl("Choices").hidden = true;
    incomeEl("Explanation").hidden = false;
    incomeEl("Explanation").textContent = over
      ? "Сумма выше прогноза. Перед сохранением сравните два варианта распределения."
      : "После сохранения приложение пересчитает бюджет текущего и следующих периодов.";
    const button = document.getElementById("saveCashflowIncomeBtn");
    button.disabled = false;
    button.textContent = over ? "Сравнить варианты"
      : incomeEl("Form").dataset.mode === "confirm" ? "Получил, пересчитать" : "Сохранить и пересчитать";
  }

  function showDistribution(period, preview) {
    const { forecast, piggy } = preview;
    const excess = (Math.round(incomeAmount() * 100) - Math.round(preview.expected_amount * 100)) / 100;
    incomeEl("Legend").textContent = "Как распределить превышение " + formatMoney(excess) + "?";
    const repaid = piggy.delay_repaid || forecast.delay_repaid;
    incomeEl("Repaid").hidden = !repaid;
    incomeEl("Repaid").textContent = repaid
      ? "В суммы пополнений включён возврат за задержку " + formatMoney(repaid) + "." : "";
    for (const [name, result] of [["Forecast", forecast], ["Piggy", piggy]]) {
      incomeEl(name).disabled = !!result.error;
      const buffer = result.take > 0 ? "Из буфера " + formatMoney(result.take)
        : "В буфер " + formatMoney(result.put_aside);
      incomeEl(name + "Details").textContent = result.error ||
        buffer + " · В копилку " + formatMoney(result.to_piggy) + " · На карту " + formatMoney(result.to_card);
    }
    const choosePiggy = !piggy.error && (period.payday_excess > 0 || !!forecast.error);
    incomeEl("Forecast").checked = !forecast.error && !choosePiggy;
    incomeEl("Piggy").checked = choosePiggy;
    incomeEl("Choices").hidden = false;
    incomeEl("Explanation").hidden = true;
    setText("saveCashflowIncomeBtn", "Подтвердить распределение");
    incomeEl("Choices").scrollIntoView?.({ block: "nearest" });
  }

  incomeEl("Amount")?.addEventListener("input", resetIncomePreview);
  incomeEl("Account")?.addEventListener("change", resetIncomePreview);
  incomeEl("Dialog")?.addEventListener("close", () => { ++incomeVersion; });

  incomeEl("Form")?.addEventListener("submit", async event => {
    event.preventDefault();
    const button = document.getElementById("saveCashflowIncomeBtn");
    if (button.disabled) return;
    const periodStart = incomeEl("PeriodStart").value;
    const period = findPayday(periodStart);
    const amount = incomeAmount();
    const confirm = incomeEl("Form").dataset.mode === "confirm";
    const payload = confirm ? { amount, confirmed: true, ...(window.accountsUi?.fieldPayload?.("cashflowIncome") || {}) } : { amount };
    const path = "/api/cashflow/income-overrides/" + periodStart;
    const version = incomeVersion;
    const compare = hasExcess(period, amount);
    const needsPreview = compare && incomePreview?.amount !== amount;
    button.disabled = true;
    if (needsPreview) button.textContent = "Рассчитываем…";
    try {
      if (compare) {
        payload.expected_amount = period.expected_amount;
        if (needsPreview) {
          const preview = await request(path + "/preview", { method: "POST", body: JSON.stringify(payload) });
          if (incomeVersion !== version) return;
          showDistribution(period, preview);
          incomePreview = { amount, preview, blocked: !!(preview.forecast.error && preview.piggy.error) };
          return;
        }
        payload.distribution = incomeEl("Piggy").checked ? "piggy" : "forecast";
        payload.preview = incomePreview.preview[payload.distribution];
      }
      await request(path, { method: "PUT", body: JSON.stringify(payload) });
      if (version === incomeVersion) incomeEl("Dialog").close();
      if (typeof toast === "function") {
        toast(confirm ? "Получение подтверждено, бюджет пересчитан" : "Сумма выплаты изменена, бюджет пересчитан");
      }
      await loadAll();
    } catch (error) {
      if (version !== incomeVersion) return;
      resetIncomePreview();
      incomeEl("Explanation").textContent = error.message;
      if (typeof toast === "function") toast(error.message);
    } finally {
      if (version === incomeVersion) button.disabled = !!incomePreview?.blocked;
    }
  });

  document.getElementById("resetCashflowIncomeBtn")?.addEventListener("click", async () => {
    const periodStart = document.getElementById("cashflowIncomePeriodStart").value;
    try {
      await request(`/api/cashflow/income-overrides/${periodStart}`, { method: "DELETE" });
      document.getElementById("cashflowIncomeDialog").close();
      if (typeof toast === "function") toast("Возвращён автоматический расчёт выплаты");
      await loadAll();
    } catch (error) {
      if (typeof toast === "function") toast(error.message);
    }
  });

  function renderPiggy() {
    const piggy = bufferState.piggy || { balance: 0, movements: [] };
    // Goal mutations also call renderPiggy directly, without a full reload.
    ++refreshVersion;
    window.renderHomePiggyBreakdown?.(piggy);
    setText("piggyBalance", formatMoney(piggy.balance));
    renderGoals(piggy);
    renderVacationReserves(piggy);
    const withdraw = document.getElementById("piggyWithdrawBtn");
    if (withdraw) withdraw.disabled = Number(piggy.balance || 0) <= 0;
    const list = document.getElementById("piggyMovements");
    if (!piggy.movements?.length) {
      list.innerHTML = '<div class="empty">В копилке пока нет операций.</div>';
      return;
    }
    list.innerHTML = piggy.movements.map(item => {
      const deposit = item.direction === "deposit";
      const vacationDeposit = item.purpose === "vacation_deposit" || item.purpose === "vacation_existing_deposit";
      const toCard = !deposit && item.source === "daily_budget";
      const delayMove = ["payday_delay", "payday_delay_return", "payday_delay_edit_return", "payday_delay_repayment"].includes(item.purpose);
      const title = item.purpose === "payday_excess" ? "Превышение выплаты"
        : delayMove || item.bill_payment_id ? item.note : deposit && item.source === "daily_budget" ? "Из остатка дня"
        : deposit && item.purpose === "from_buffer" ? "Лишнее из буфера"
          : deposit && item.purpose === "cap_excess" ? "Сверх максимума в день" : vacationDeposit ? "Отпускные" : deposit ? "Пополнение"
        : item.purpose === "vacation_buffer" ? "Отпускные в буфер"
        : toCard ? (item.purpose === "transfer" ? "На карту · по дням периода" : "На карту · на сегодня") : "Снятие";
      const sub = [formatDate(item.movement_date), item.goal_title && `${deposit ? "на цель" : "с цели"} «${safe(item.goal_title)}»`,
        item.note && item.note !== title && safe(item.note)].filter(Boolean).join(" · ");
      const linkedBill = Boolean(item.bill_payment_id);
      return `<div class="list-row"><div class="row-main"><div class="movement-icon ${item.direction}">${deposit ? "+" : "−"}</div><div class="row-text"><div class="row-title">${safe(title)}</div><div class="row-sub">${sub}</div></div></div><div><div class="amount ${deposit ? "income" : "expense"}">${deposit ? "+" : "−"}${formatMoney(item.amount)}</div>${item.purpose === "cap_excess" || item.purpose === "payday_excess" || vacationDeposit || delayMove || linkedBill ? "" : `<div class="actions"><button class="tiny danger" type="button" onclick="deletePiggyMovement(${item.id})">Удалить</button></div>`}</div></div>`;
    }).join("");
  }

  function renderVacationReserves(piggy) {
    const card = document.getElementById("piggyVacationCard");
    if (!card) return;
    const rows = piggy.vacation_reserves || [];
    card.classList.toggle("hidden", rows.length === 0);
    const list = document.getElementById("piggyVacationReserves");
    list.innerHTML = rows.map(part => {
      const period = part.payday && part.period_end
        ? `${formatDate(part.payday)} — ${formatDate(part.period_end)}` : "Выплата не определена";
      return `<div class="list-row"><div class="row-text">
        <div class="row-title">Отпускные · ${period}</div><div class="row-sub">${vacationStatus(part)}</div>
        </div><div><strong class="num">${formatMoney(part.reserved)}</strong>
        ${part.can_transfer ? `<div class="actions"><button class="tiny" type="button" data-vacation-id="${part.vacation_id}" data-vacation-part="${safe(part.part)}">Перевести в буфер</button></div>` : ""}
        </div></div>`;
    }).join("");
  }

  document.getElementById("piggyVacationReserves")?.addEventListener("click", async event => {
    const button = event.target.closest("[data-vacation-part]");
    if (!button) return;
    const { vacationId, vacationPart } = button.dataset;
    const part = (bufferState.piggy?.vacation_reserves || [])
      .find(row => row.vacation_id === Number(vacationId) && row.part === vacationPart);
    if (!part || !confirm(`Перевести ${formatMoney(part.amount)} из копилки в буфер?`)) return;
    button.disabled = true;
    try {
      await request(`/api/piggy-bank/vacations/${vacationId}/transfer`, {
        method: "POST", body: JSON.stringify({ part: vacationPart }),
      });
      await loadAll();
      if (typeof toast === "function") toast("Отпускные переведены в буфер");
    } catch (error) {
      if (typeof toast === "function") toast(error.message);
    } finally {
      button.disabled = false;
    }
  });

  // ---------- Цели копилки ----------
  // A goal is a label over the piggy bank: «Отпуск» 50 000 ₽, of them saved
  // 12 500 ₽ (25 %).  The money stays in the piggy bank.

  const goalsOf = piggy => (piggy || bufferState.piggy || {}).goals || [];
  const goalById = id => goalsOf().find(g => g.id === Number(id));

  // 12 500 ₽ rather than 12 500,00 ₽: goals are round numbers.
  function goalMoney(value) {
    const number = Number(value || 0);
    const whole = Math.abs(number - Math.round(number)) < 0.005;
    const code = document.getElementById("currency")?.value || "RUB";
    return new Intl.NumberFormat("ru-RU", {
      style: "currency", currency: code,
      minimumFractionDigits: whole ? 0 : 2, maximumFractionDigits: whole ? 0 : 2,
    }).format(number);
  }

  function goalCard(goal) {
    const percent = Math.max(0, Number(goal.percent || 0));
    const width = Math.min(100, percent);
    const saved = Number(goal.saved || 0) > 0;
    const status = goal.reached ? "Цель достигнута 🎉" : `осталось ${goalMoney(goal.left)}`;
    return `<div class="goal${goal.reached ? " reached" : ""}">`
      + `<div class="goal-head"><span class="goal-title">${safe(goal.title)}</span><strong class="goal-pct num">${percent}%</strong>`
      + `<button class="icon-btn goal-edit" type="button" aria-label="Изменить цель «${safe(goal.title)}»" onclick="editPiggyGoal(${goal.id})">✎</button></div>`
      + `<div class="goal-bar" role="progressbar" aria-label="${safe(goal.title)}" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${width}"><i style="width:${width}%"></i></div>`
      + `<div class="goal-sub"><span class="num">${goalMoney(goal.saved)} из ${goalMoney(goal.target)}</span><span>${status}</span></div>`
      + `<div class="goal-actions"><button class="tiny" type="button" onclick="depositToPiggyGoal(${goal.id})">Пополнить</button>`
      + `<button class="tiny" type="button" onclick="withdrawFromPiggyGoal(${goal.id})"${saved ? "" : " disabled"}>Снять</button>`
      + `<button class="tiny" type="button" onclick="movePiggyGoal(${goal.id})"${saved ? "" : " disabled"}>Перенести</button></div>`
      + "</div>";
  }

  function renderGoals(piggy) {
    const box = document.getElementById("piggyGoals");
    if (!box) return;
    const goals = goalsOf(piggy);
    box.innerHTML = goals.length ? goals.map(goalCard).join("")
      : '<div class="empty">Добавьте цель, например «Отпуск» на 50 000 ₽, и здесь будет видно, сколько процентов уже накоплено.</div>';
    // «Без цели» is only a view: total piggy balance minus money assigned
    // to all goals.  Calculate in kopecks to avoid floating-point drift.
    const balanceCents = Math.round(Number(piggy.balance || 0) * 100);
    const goalCents = Math.round(Number(
      piggy.goals_saved ?? goals.reduce((sum, goal) => sum + Number(goal.saved || 0), 0)
    ) * 100);
    const freeCents = Math.max(0, Math.round(Number(piggy.unassigned ?? (balanceCents - goalCents) / 100) * 100));
    const freeBox = document.getElementById("piggyUnassignedCard");
    if (freeBox) {
      freeBox.classList.remove("hidden");
      const pct = balanceCents > 0 ? Math.round(freeCents / balanceCents * 100) : 0;
      setText("piggyGoalsUnassignedPct", `${pct}% копилки`);
      setText("piggyGoalsUnassignedText", goalMoney(freeCents / 100));
      setText("piggyGoalsUnassignedTotal", goalMoney(balanceCents / 100));
      setText("piggyGoalsUnassignedOnGoals", goalMoney(goalCents / 100));
      const putAside = document.getElementById("piggyGoalsPutBtn");
      if (putAside) putAside.disabled = goals.length === 0 || freeCents === 0;
    }
    const gap = Number(piggy.goals_shortfall || 0);
    const warning = document.getElementById("piggyGoalsShortfall");
    if (warning) {
      warning.classList.toggle("hidden", gap <= 0);
      warning.textContent = `На цели отложено на ${goalMoney(gap)} больше, чем лежит в копилке: деньги ушли из копилки без цели. Уменьшите одну из целей кнопкой «Перенести» → «Без цели».`;
    }
  }

  // «На цель» in the deposit dialog, «С цели» in the withdrawal ones.
  function prepareGoalField(mode, goalId = null) {
    const field = document.getElementById("piggyGoalField");
    const select = document.getElementById("piggyGoal");
    if (!field || !select) return;
    const goals = goalsOf();
    const deposit = mode === "deposit" || mode === "dailyToPiggy";
    field.classList.toggle("hidden", !goals.length);
    setText("piggyGoalLabel", deposit ? "На цель" : "С цели");
    const free = Number(bufferState.piggy?.unassigned || 0);
    const options = deposit
      ? goals.map(g => `<option value="${g.id}">${safe(g.title)}</option>`)
      : goals.filter(g => Number(g.saved) > 0 || g.id === Number(goalId))
        .map(g => `<option value="${g.id}">${safe(g.title)} (${goalMoney(g.saved)})</option>`);
    select.innerHTML = `<option value="">${deposit ? "Без цели" : `Без цели (${goalMoney(free)})`}</option>${options.join("")}`;
    // Taking money: from the goal asked for, else from no goal while it has
    // money, else from the first goal that has some.
    const fallback = deposit || free > 0 ? "" : goals.find(g => Number(g.saved) > 0)?.id ?? "";
    select.value = String(goalId ?? fallback);
  }

  function goalPayload() {
    const field = document.getElementById("piggyGoalField");
    const value = document.getElementById("piggyGoal")?.value;
    return field && !field.classList.contains("hidden") && value ? { goal_id: Number(value) } : {};
  }

  function openGoal(goal = null) {
    document.getElementById("piggyGoalId").value = goal ? goal.id : "";
    setText("piggyGoalDialogTitle", goal ? "Изменить цель" : "Новая цель");
    document.getElementById("piggyGoalTitle").value = goal ? goal.title : "";
    const target = document.getElementById("piggyGoalTarget");
    target.value = goal ? String(goal.target).replace(".", ",") : "";
    document.getElementById("deletePiggyGoalBtn")?.classList.toggle("hidden", !goal);
    // A new goal has nothing to delete: «Сохранить» takes the whole row.
    document.getElementById("piggyGoalEditActions")?.classList.toggle("single", !goal);
    document.getElementById("piggyGoalDialog").showModal();
  }

  function goalOptions(selected, { exclude = null } = {}) {
    const free = Number(bufferState.piggy?.unassigned || 0);
    const items = [{ value: "", label: `Без цели (${goalMoney(free)})` },
      ...goalsOf().map(g => ({ value: String(g.id), label: `${g.title} (${goalMoney(g.saved)})` }))];
    return items.filter(item => item.value !== exclude)
      .map(item => `<option value="${item.value}"${item.value === selected ? " selected" : ""}>${safe(item.label)}</option>`)
      .join("");
  }

  // «Перенести»: from a goal (or from no goal) to another one, inside the piggy bank.
  function openGoalMove(fromId = null) {
    const from = fromId === null ? "" : String(fromId);
    const fromSelect = document.getElementById("piggyGoalMoveFrom");
    const toSelect = document.getElementById("piggyGoalMoveTo");
    fromSelect.innerHTML = goalOptions(from);
    fromSelect.value = from;
    const fillTo = () => {
      const current = toSelect.value;
      toSelect.innerHTML = goalOptions(current, { exclude: fromSelect.value });
      if ([...toSelect.options].some(o => o.value === current)) toSelect.value = current;
    };
    toSelect.innerHTML = "";
    fillTo();
    // From no goal: into the first goal; from a goal: back to no goal.
    toSelect.value = from === "" ? String(goalsOf()[0]?.id ?? "") : "";
    fromSelect.onchange = fillTo;
    const source = from === "" ? Number(bufferState.piggy?.unassigned || 0) : Number(goalById(from)?.saved || 0);
    const target = from === "" ? goalById(toSelect.value) : null;
    const suggested = target ? Math.min(source, Number(target.left || 0)) || source : source;
    document.getElementById("piggyGoalMoveAmount").value = suggested > 0
      ? (window.ruMoneyInput?.formatMoney ? window.ruMoneyInput.formatMoney(String(suggested)) : String(suggested)) : "";
    document.getElementById("piggyGoalMoveDialog").showModal();
  }

  document.getElementById("piggyGoalAddBtn")?.addEventListener("click", () => openGoal());
  document.getElementById("piggyGoalsPutBtn")?.addEventListener("click", () => openGoalMove(null));
  window.editPiggyGoal = id => openGoal(goalById(id));
  window.movePiggyGoal = id => openGoalMove(id);
  window.depositToPiggyGoal = id => openMovement("deposit", id);
  window.withdrawFromPiggyGoal = id => openMovement("withdraw", id);

  const parseMoneyInput = raw => (window.ruMoneyInput?.parseMoney ? window.ruMoneyInput.parseMoney(raw) : Number(raw));

  document.getElementById("piggyGoalForm")?.addEventListener("submit", async event => {
    event.preventDefault();
    const id = document.getElementById("piggyGoalId").value;
    const body = {
      title: document.getElementById("piggyGoalTitle").value.trim(),
      target: parseMoneyInput(document.getElementById("piggyGoalTarget").value),
    };
    try {
      bufferState.piggy = await request(id ? `/api/piggy-goals/${id}` : "/api/piggy-goals",
        { method: id ? "PUT" : "POST", body: JSON.stringify(body) });
      document.getElementById("piggyGoalDialog").close();
      renderPiggy();
      if (typeof toast === "function") toast(id ? "Цель сохранена" : "Цель добавлена");
    } catch (error) {
      if (typeof toast === "function") toast(error.message);
    }
  });

  document.getElementById("deletePiggyGoalBtn")?.addEventListener("click", async () => {
    const goal = goalById(document.getElementById("piggyGoalId").value);
    if (!goal) return;
    const kept = Number(goal.saved) > 0 ? ` ${goalMoney(goal.saved)} останутся в копилке без цели.` : "";
    if (!confirm(`Удалить цель «${goal.title}»?${kept}`)) return;
    try {
      bufferState.piggy = await request(`/api/piggy-goals/${goal.id}`, { method: "DELETE" });
      document.getElementById("piggyGoalDialog").close();
      renderPiggy();
      if (typeof toast === "function") toast("Цель удалена");
    } catch (error) {
      if (typeof toast === "function") toast(error.message);
    }
  });

  document.getElementById("piggyGoalMoveForm")?.addEventListener("submit", async event => {
    event.preventDefault();
    const from = document.getElementById("piggyGoalMoveFrom").value;
    const to = document.getElementById("piggyGoalMoveTo").value;
    const body = {
      amount: parseMoneyInput(document.getElementById("piggyGoalMoveAmount").value),
      from_goal_id: from ? Number(from) : null,
      to_goal_id: to ? Number(to) : null,
    };
    try {
      bufferState.piggy = await request("/api/piggy-goals/transfer", { method: "POST", body: JSON.stringify(body) });
      document.getElementById("piggyGoalMoveDialog").close();
      renderPiggy();
      if (typeof toast === "function") toast("Перенесено");
    } catch (error) {
      if (typeof toast === "function") toast(error.message);
    }
  });

  async function refresh(flow) {
    const version = ++refreshVersion;
    try {
      const [buffer, piggy] = await Promise.all([
        flow ? Promise.resolve(flow) : request("/api/buffer"), request("/api/piggy-bank"),
      ]);
      if (version !== refreshVersion) return;
      bufferState = { buffer, piggy };
      renderBuffer();
      renderPiggy();
    } catch (error) {
      if (version !== refreshVersion) return;
      window.renderHomePiggyBreakdown?.(null);
      if (typeof toast === "function") toast(error.message);
    }
  }

  // mode: "deposit" | "withdraw" | "toCard" | "coverOverspend".
  // goalId: the goal the money goes to or is taken from.
  function openMovement(mode, goalId = null) {
    const direction = mode === "withdraw" ? "withdraw" : "deposit";
    const purpose = mode === "coverOverspend" ? "cover_overspend" : "transfer";
    document.getElementById("piggyDirection").value = direction;
    document.getElementById("piggySource").value = "external";
    document.getElementById("piggyPurpose").value = purpose;
    document.getElementById("piggyDialogTitle").textContent = {
      deposit: "Пополнить копилку", withdraw: "Снять из копилки",
      toCard: "Копилка → карта", coverOverspend: "Покрыть перерасход из копилки",
    }[mode];
    document.getElementById("savePiggyBtn").textContent = {
      deposit: "Пополнить", withdraw: "Снять", toCard: "Перевести", coverOverspend: "Покрыть",
    }[mode];
    document.getElementById("piggyForm").dataset.mode = mode;
    // A plain transfer to the card asks whether it is for today or for the
    // whole period; "today" is the usual case of a purchase paid from savings.
    document.getElementById("piggyPurposeField")?.classList.toggle("hidden", mode !== "toCard");
    const choice = document.getElementById("piggyPurposeChoice");
    if (choice) choice.value = "today";
    document.getElementById("piggyAmount").value = "";
    document.getElementById("piggyDate").value = window.budgetDate.today();
    document.getElementById("piggyNote").value = "";
    // Cards and accounts: outside money comes from / goes to a card or outside.
    window.accountsUi?.preparePiggy?.(mode);
    prepareGoalField(mode, goalId);
    // Opened from a goal card: the title names the goal.
    const goal = goalId === null ? null : goalById(goalId);
    if (goal) {
      setText("piggyDialogTitle", mode === "deposit" ? `Пополнить «${goal.title}»` : `Снять с «${goal.title}»`);
    }
    document.getElementById("piggyDialog").showModal();
  }

  document.getElementById("piggyDepositBtn")?.addEventListener("click", () => openMovement("deposit"));
  document.getElementById("piggyTransferBtn")?.addEventListener("click", () => {
    document.getElementById("piggyDirection").value = "deposit";
    document.getElementById("piggySource").value = "daily_budget";
    document.getElementById("piggyPurpose").value = "transfer";
    document.getElementById("piggyDialogTitle").textContent = "Перенести остаток дня";
    document.getElementById("savePiggyBtn").textContent = "Перенести";
    document.getElementById("piggyForm").dataset.mode = "dailyToPiggy";
    document.getElementById("piggyPurposeField")?.classList.add("hidden");
    document.getElementById("piggyAmount").value = "";
    document.getElementById("piggyDate").value = window.budgetDate.today();
    document.getElementById("piggyNote").value = "";
    window.accountsUi?.preparePiggy?.("dailyToPiggy");
    prepareGoalField("dailyToPiggy");
    document.getElementById("piggyDialog").showModal();
  });
  document.getElementById("piggyToCardBtn")?.addEventListener("click", () => openMovement("toCard"));
  document.getElementById("piggyWithdrawBtn")?.addEventListener("click", () => openMovement("withdraw"));
  window.openCoverOverspend = () => openMovement("coverOverspend");

  document.getElementById("piggyForm")?.addEventListener("submit", async event => {
    event.preventDefault();
    const mode = document.getElementById("piggyForm").dataset.mode || "deposit";
    const raw = document.getElementById("piggyAmount").value;
    const amount = window.ruMoneyInput?.parseMoney ? window.ruMoneyInput.parseMoney(raw) : Number(raw);
    const movement_date = document.getElementById("piggyDate").value;
    const note = document.getElementById("piggyNote").value;
    const isToCard = mode === "toCard" || mode === "coverOverspend";
    const purpose = mode === "toCard"
      ? document.getElementById("piggyPurposeChoice")?.value || "today"
      : document.getElementById("piggyPurpose").value;
    const path = isToCard
      ? "/api/piggy-bank/to-card"
      : `/api/piggy-bank/${document.getElementById("piggyDirection").value}`;
    const body = isToCard
      ? { amount, movement_date, note, purpose, ...goalPayload() }
      : { amount, movement_date, note, source: document.getElementById("piggySource").value,
          ...(window.accountsUi?.fieldPayload?.("piggy") || {}), ...goalPayload() };
    try {
      await request(path, { method: "POST", body: JSON.stringify(body) });
      document.getElementById("piggyDialog").close();
      if (typeof toast === "function") {
        toast({
          deposit: "Копилка пополнена", withdraw: "Снято из копилки",
          dailyToPiggy: "Перенесено в копилку", toCard: "Переведено на карту",
          coverOverspend: "Перерасход покрыт",
        }[mode] || "Сохранено");
      }
      await loadAll();
    } catch (error) {
      if (typeof toast === "function") toast(error.message);
    }
  });

  document.getElementById("bufferSpareBtn")?.addEventListener("click", async () => {
    const spare = Number(bufferState.buffer?.spare_buffer || 0);
    if (spare <= 0) return;
    if (!confirm(`Перевести ${formatMoney(spare)} из буфера в копилку?`)) return;
    try {
      await request("/api/buffer/to-piggy", { method: "POST", body: JSON.stringify({ amount: spare }) });
      if (typeof toast === "function") toast("Лишнее из буфера переведено в копилку");
      await loadAll();
    } catch (error) {
      if (typeof toast === "function") toast(error.message);
    }
  });

  window.deletePiggyMovement = async id => {
    if (!confirm("Удалить операцию копилки?")) return;
    try {
      await request(`/api/piggy-bank/movements/${id}`, { method: "DELETE" });
      await loadAll();
    } catch (error) {
      if (typeof toast === "function") toast(error.message);
    }
  };

  document.querySelector('[data-nav="buffer"]')?.addEventListener("click", () => refresh());
  document.querySelector('[data-nav="piggy"]')?.addEventListener("click", () => refresh());
  window.refreshBuffer = refresh;
})();
