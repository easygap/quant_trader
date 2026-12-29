/* 오늘의 시장과 할 일. 저장해 둔 데이터를 보여 주기만 하고 주문이나 비중은 건드리지 않는다. */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const finite = (value) => typeof value === "number" && Number.isFinite(value);
  const comma = (value) => Math.round(value).toLocaleString("ko-KR");
  const clamp = (value, low, high) => Math.min(high, Math.max(low, value));
  const signed = (value, digits = 1) => (finite(value) ? `${value > 0 ? "+" : value < 0 ? "−" : ""}${Math.abs(value).toFixed(digits)}` : "—");
  const tone = (value) => (!finite(value) || Math.abs(value) < 0.05 ? "flat" : value > 0 ? "up" : "down");
  const change = (value, unit = "%") => `<span class="${tone(value)}">${signed(value)}${finite(value) ? unit : ""}</span>`;
  const date = (value) => { const [, month, day] = String(value || "").slice(0, 10).split("-").map(Number); return month && day ? `${month}월 ${day}일` : "—"; };
  const shortDate = (value) => { const [, month, day] = String(value || "").slice(0, 10).split("-").map(Number); return month && day ? `${month}.${day}` : "—"; };
  const weekday = (value) => "일월화수목금토"[new Date(`${String(value).slice(0, 10)}T00:00:00Z`).getUTCDay()] || "";
  const money = (eok) => {
    if (!finite(eok)) return "—";
    const sign = eok > 0 ? "+" : eok < 0 ? "−" : "";
    return Math.abs(eok) >= 10000 ? `${sign}${(Math.abs(eok) / 10000).toFixed(1)}조` : `${sign}${comma(Math.abs(eok))}억`;
  };
  const fold = (summary, body) => `<details class="disclosure"><summary>${summary}</summary>${body}</details>`;

  const PERIODS = [["week", "1주"], ["month", "1개월"], ["quarter", "3개월"], ["year", "1년"]];
  const INVESTORS = [["foreign", "외국인"], ["institution", "기관"], ["individual", "개인"], ["corporate", "기타법인"]];
  const EDGE_THEMES = 5;
  let period = "month";
  let allThemes = false;
  let payload = null;
  let signature = "";

  /* ---------- 오늘의 시장 ---------- */

  function headline(board) {
    const [first, ...rest] = board.headline || [];
    if (!first) return "";
    return `<p class="market-lead">${esc(first)}</p>${rest.length ? `<ul class="market-notes">${rest.map((line) => `<li>${esc(line)}</li>`).join("")}</ul>` : ""}`;
  }

  function stances(accounts) {
    if (!accounts?.length) return "";
    return `<h3>지금 내 계좌는</h3><div class="stances">${accounts.map((account) => {
      const { now, why = [], changes = [] } = account.stance || {};
      return `<article><h4>${esc(account.name)}</h4><p class="stance-now">${esc(now)}</p>${why.length ? `<p>${esc(why.join(" "))}</p>` : ""}${changes.length ? `<ul>${changes.map((line) => `<li>${esc(line)}</li>`).join("")}</ul>` : ""}</article>`;
    }).join("")}</div>`;
  }

  /* 1년 최저가~최고가 눈금 위에 종가와 이동평균선 위치를 찍는다. 작은 눈금은 실제 가격 간격이다. */
  function ruler(board) {
    const { price, range = {}, lines = [], stress = {}, trend = {} } = board.market || {};
    const low = range.low?.level, high = range.high?.level;
    if (!finite(price) || !finite(low) || !finite(high) || high <= low) return "";
    const at = (value) => clamp(((value - low) / (high - low)) * 100, 0, 100);
    const unit = [500, 1000, 2000, 5000, 10000, 20000, 50000, 100000].find((step) => (high - low) / step <= 12) || (high - low) / 10;
    const ticks = [];
    for (let i = Math.ceil(low / (unit / 5)); i * (unit / 5) <= high; i++) ticks.push(`M${(at(i * (unit / 5)) * 10).toFixed(1)} 40V${i % 5 ? 33 : 26}`);
    const align = (x) => (x < 9 ? "start" : x > 91 ? "end" : "middle");
    const rows = [];
    const averages = [...lines].sort((a, b) => a.level - b.level).map((line) => {
      const x = at(line.level);
      let row = rows.findIndex((last) => x - last >= 17);
      if (row < 0) row = rows.push(x) - 1;
      rows[row] = x;
      return `<i class="ruler-mark" style="left:${x.toFixed(2)}%;--row:${row}"></i><span class="ruler-label" data-align="${align(x)}" style="left:${x.toFixed(2)}%;--row:${row}">${line.days}일선<b>${comma(line.level)}</b></span>`;
    }).join("");
    const side = (up) => lines.filter((line) => line.distance_pct >= 0 === up);
    const list = (items) => items.map((line) => `${line.days}일선(${signed(line.distance_pct)}%)`).join(items.length === 2 ? "과 " : ", ");
    const position = [side(true).length ? `${list(side(true))} 위` : "", side(false).length ? `${list(side(false))} 아래` : ""].filter(Boolean);
    const sentence = position.length ? `${position.join(", ")}에서 마감했습니다.` : "";
    const swing = finite(stress.volatility_20d_pct) ? ` 최근 20거래일 변동성은 연 ${stress.volatility_20d_pct.toFixed(0)}%로 ${stress.volatility_ratio >= 1.3 ? `평소의 ${stress.volatility_ratio.toFixed(1)}배입니다.` : stress.volatility_ratio <= 0.7 ? "평소보다 낮습니다." : "평소 수준입니다."}` : "";
    const votes = trend.total ? ` 추세 지표 ${trend.total}개 중 상승 신호는 ${trend.up}개입니다.` : "";
    const here = at(price);
    const gap = 100 - here > 24 ? `<span class="ruler-gap" style="left:${((here + 100) / 2).toFixed(2)}%">고점 대비 −${Math.abs((price / high - 1) * 100).toFixed(0)}%</span>` : "";
    return `<h3>KODEX 200 현재 위치</h3><div class="ruler" role="img" aria-label="1년 최저 ${comma(low)}원, 최고 ${comma(high)}원, 종가 ${comma(price)}원. ${esc(sentence)}" style="--rows:${rows.length}">
      <span class="ruler-now" data-align="${align(here)}" style="left:${here.toFixed(2)}%">종가 <b>${comma(price)}원</b></span>
      <div class="ruler-scale"><svg viewBox="0 0 1000 40" preserveAspectRatio="none" aria-hidden="true"><path d="${ticks.join("")}"/></svg><i class="ruler-fall" style="left:${here.toFixed(2)}%"></i><i class="ruler-here" style="left:${here.toFixed(2)}%"></i>${gap}${averages}</div>
      <p class="ruler-ends"><span>1년 최저 <b>${comma(low)}</b> ${shortDate(range.low.date)}</span><span>1년 최고 <b>${comma(high)}</b> ${shortDate(range.high.date)}</span></p>
    </div><p class="fine">${esc(sentence + swing + votes)}</p>`;
  }

  function flows(board) {
    const data = board.flows || {};
    if (data.status !== "ready") return "";
    const days = [...(data.days || [])].sort((a, b) => String(a.date).localeCompare(String(b.date)));
    const top = Math.max(1, ...days.flatMap((day) => INVESTORS.map(([key]) => Math.abs(day[key] || 0))));
    const bars = (key) => `<svg class="flow-bars" viewBox="0 0 ${days.length * 10} 40" preserveAspectRatio="none" aria-hidden="true"><path class="flow-zero" d="M0 20H${days.length * 10}"/>${days.map((day, i) => {
      const height = (Math.abs(day[key] || 0) / top) * 19;
      return `<rect class="${tone(day[key])}" x="${i * 10 + 2}" width="6" y="${(day[key] > 0 ? 20 - height : 20).toFixed(1)}" height="${height.toFixed(1)}"><title>${shortDate(day.date)} ${money(day[key])} 원</title></rect>`;
    }).join("")}</svg>`;
    const jo = (value) => (Math.abs(value) < 500 ? "0.0" : signed(value / 10000));
    const sum = (value) => (finite(value) ? `<span class="${tone(value)}">${jo(value)}조</span>` : "—");
    const { deposit, credit, as_of: fundDay, status: fundStatus } = board.funds || {};
    const funds = fundStatus === "ready" && deposit && credit ? `<p class="fine">투자자 예탁금은 ${deposit.value}조 원(한 달 새 ${signed(deposit.change_20d)}조), 신용융자 잔고는 ${credit.value}조 원(${signed(credit.change_20d)}조)입니다. 1년 최고치는 각각 ${deposit.high}조 원, ${credit.high}조 원이었습니다. ${date(fundDay)} 기준.</p>` : "";
    return `<h3>투자자별 매매동향</h3><div class="table-scroll" tabindex="0" role="region" aria-label="투자자별 순매수"><table class="flow-table"><caption>코스피 투자자별 순매수</caption><thead><tr><th scope="col">투자자</th><th scope="col">최근 ${days.length}거래일</th><th scope="col" class="num">5일</th><th scope="col" class="num">20일</th></tr></thead><tbody>${INVESTORS.map(([key, name]) => `<tr><th scope="row">${name}${key === "corporate" ? '<span class="sym">자사주 매입 등</span>' : ""}</th><td>${bars(key)}</td><td class="num">${sum(data.sum_5d?.[key])}</td><td class="num">${sum(data.sum_20d?.[key])}</td></tr>`).join("")}</tbody></table></div>${funds}<p class="fine">수급은 참고만 합니다. 외국인·기관을 따라 사도, 반대로 사도 뚜렷한 효과가 없어서 매매에는 쓰지 않습니다.</p>`;
  }

  const allReturns = (row) => PERIODS.map(([key, label]) => `${label} ${signed(row.returns?.[key])}%`).join(", ");

  function rankRows(rows, scale, last) {
    return rows.map((row) => {
      const value = row.returns?.[period];
      const start = finite(value) ? ((Math.min(0, value) - scale.low) / (scale.high - scale.low)) * 100 : 0;
      const width = finite(value) ? (Math.abs(value) / (scale.high - scale.low)) * 100 : 0;
      return `<tr title="${esc(`${row.etf}: ${allReturns(row)}`)}"><th scope="row">${esc(row.name)}<span class="sym">${esc(row.etf)}</span></th><td class="rank-cell" style="--zero:${scale.zero.toFixed(2)}%">${finite(value) ? `<i class="${tone(value)}" style="left:${start.toFixed(2)}%;width:${width.toFixed(2)}%"></i>` : ""}</td><td class="num">${change(value)}</td><td class="rank-last">${last(row)}</td></tr>`;
    }).join("");
  }

  const votes = (row) => {
    if (row.role === "cash") return "기준";
    const names = ["3개월", "6개월", "1년"];
    const words = (row.trend || []).map((up, i) => `${names[i]} ${up == null ? "데이터 없음" : up ? "상승" : "하락"}`).join(", ");
    return `<span class="votes" aria-hidden="true">${(row.trend || []).map((up) => `<i data-up="${up}"></i>`).join("")}</span><span class="sr-only">${words}</span>`;
  };
  const themeState = (row) => `${esc(row.state || "—")}${row.hot ? '<b class="warn">과열</b>' : ""}`;

  function ranks(board) {
    const assets = board.assets || [], themes = [...(board.themes || [])];
    const values = [...assets, ...themes].map((row) => row.returns?.[period]).filter(finite);
    if (!values.length) return "";
    const low = Math.min(0, ...values), high = Math.max(0, ...values);
    const scale = { low, high: high === low ? low + 1 : high, zero: (-low / (high === low ? 1 : high - low)) * 100 };
    themes.sort((a, b) => (b.returns?.[period] ?? -Infinity) - (a.returns?.[period] ?? -Infinity));
    const hidden = themes.length - EDGE_THEMES * 2;
    const button = (target, label) => `<tr class="rank-more"><td colspan="4"><button class="link" type="button" data-themes="${target}">${label}</button></td></tr>`;
    const shown = hidden <= 0 ? rankRows(themes, scale, themeState)
      : allThemes ? rankRows(themes, scale, themeState) + button("edge", `상위·하위 ${EDGE_THEMES}개만 보기`)
        : rankRows(themes.slice(0, EDGE_THEMES), scale, themeState) + button("all", `나머지 ${hidden}개 보기`) + rankRows(themes.slice(-EDGE_THEMES), scale, themeState);
    const inflow = themes.filter((row) => row.money?.week > 0).sort((a, b) => b.money.week - a.money.week).slice(0, 3);
    const table = (label, head, body) => `<div class="table-scroll" tabindex="0" role="region" aria-label="${label}"><table class="rank"><caption>${label}</caption><thead><tr><th scope="col">${head[0]}</th><th scope="col"><span class="sr-only">그래프</span></th><th scope="col" class="num">${PERIODS.find(([key]) => key === period)[1]}</th><th scope="col">${head[1]}</th></tr></thead><tbody>${body}</tbody></table></div>`;
    return `<div class="rank-head"><h3>자산·테마 수익률</h3><div class="periods" role="group" aria-label="수익률 기간">${PERIODS.map(([key, label]) => `<button type="button" data-period="${key}" aria-pressed="${key === period}">${label}</button>`).join("")}</div></div>
      <div class="rank-pair">${table("자산별 수익률", ["자산", "추세"], rankRows(assets, scale, votes))}${table("테마별 수익률", [`테마 ${themes.length}개`, "흐름"], shown)}</div>
      <p class="fine">추세 막대 세 개는 순서대로 3개월, 6개월, 1년 수익률입니다. CD금리보다 높으면 위, 낮으면 아래로 그립니다. 테마에 붙는 과열 표시는 한 달에 25% 넘게, 또는 석 달에 40% 넘게 올랐다는 뜻입니다. 이럴 때 따라 사면 물리기 쉽습니다.${inflow.length ? ` 최근 5거래일 동안 자금이 가장 많이 들어온 테마는 ${esc(inflow.map((row) => `${row.name}(${money(row.money.week)} 원)`).join(", "))}입니다.` : ""}</p>`;
  }

  function styles(board) {
    const rows = board.styles || [];
    if (!rows.length) return "";
    const names = new Map([...(board.assets || []), ...(board.themes || [])].map((row) => [row.symbol, row.name]));
    const started = rows.some((row) => row.since_sessions > 0);
    return `<h3>투자 방식별 수익률</h3><div class="table-scroll" tabindex="0" role="region" aria-label="투자 방식별 수익률"><table class="styles" style="--cols:${started ? 5 : 4}"><caption>${rows.length}가지 방식을 같은 조건으로 계산한 수익률(수수료·세금 반영)</caption><thead><tr><th scope="col">방식</th>${started ? `<th scope="col" class="num">${shortDate(board.styles_since)} 이후</th>` : ""}<th scope="col" class="num">1개월</th><th scope="col" class="num">3개월</th><th scope="col" class="num">1년</th><th scope="col" class="num">1년 최대 낙폭</th></tr></thead><tbody>${rows.map((row) => {
      const uneven = new Set((row.now || []).map((item) => item.weight_pct)).size > 1;
      const now = (row.now || []).map((item) => `${names.get(item.symbol) || item.symbol}${uneven ? ` ${Math.round(item.weight_pct)}%` : ""}`).join(", ");
      const cell = (label, value) => `<td class="num" data-label="${label}">${change(value)}</td>`;
      return `<tr><th scope="row">${esc(row.name)}<span class="sym">${esc(row.about)}</span>${row.now?.length > 1 && now ? `<span class="sym">현재 보유: ${esc(now)}</span>` : ""}</th>${started ? cell(`${shortDate(board.styles_since)} 이후`, row.since) : ""}${cell("1개월", row.returns?.month)}${cell("3개월", row.returns?.quarter)}${cell("1년", row.returns?.year)}<td class="num" data-label="최대 낙폭">${finite(row.worst_drop_pct) ? `${signed(row.worst_drop_pct)}%` : "—"}</td></tr>`;
    }).join("")}</tbody></table></div><p class="fine">실제로 매매하지 않고, 규칙대로 샀다고 치고 계산한 수익률입니다. 규칙은 ${date(board.styles_since)}에 정했습니다. 그 전 수익률은 지난 시세로 거꾸로 계산한 값이라 참고만 하고, 이날부터 쌓이는 성적으로 판단합니다.</p>`;
  }

  function background(board) {
    const rows = (board.background || []).filter((row) => finite(row.value));
    if (!rows.length) return "";
    const digits = (row) => (Number.isInteger(row.digits) ? row.digits : 1);
    return `<h3>환율·해외 지표</h3><dl class="background">${rows.map((row) => `<div><dt>${esc(row.name)}</dt><dd><b>${row.digits === 0 ? comma(row.value) : row.value.toFixed(digits(row))}${esc(row.unit)}</b><span>한 달 새 ${signed(row.change_month, digits(row))}</span></dd><dd class="sym">${esc(row.about)}</dd></div>`).join("")}</dl>`;
  }

  function renderMarket(board, accounts) {
    const node = $("marketBoard"), meta = $("marketAsOf");
    node.setAttribute("aria-busy", "false");
    if (!board || !["ready", "partial", "stale"].includes(board.status)) {
      meta.textContent = "";
      node.innerHTML = `${stances(accounts)}<p class="empty">${board?.status === "not_started" ? "아직 받아 둔 시세가 없습니다. 평일 아침 자동 실행이 끝나면 여기에 나옵니다." : `시장 데이터를 불러오지 못했습니다. ${esc((board?.issues || []).join(" "))}`}</p>`;
      return;
    }
    meta.dataset.state = board.status;
    meta.textContent = board.status === "stale" ? `${date(board.as_of)} 종가 기준. 이후 시세는 아직 못 받았습니다` : `${date(board.as_of)} 종가 기준`;
    node.innerHTML = headline(board) + stances(accounts) + ruler(board) + flows(board) + ranks(board) + styles(board) + background(board)
      + ((board.issues || []).length ? fold(`못 받은 데이터 ${board.issues.length}건`, `<ul class="plain">${board.issues.map((line) => `<li>${esc(line)}</li>`).join("")}</ul>`) : "");
  }

  /* ---------- 할 일 ---------- */

  function when(todo) {
    if (todo.due) return `<b>${shortDate(todo.due)}</b><span>${todo.days_left < 0 ? `${-todo.days_left}일 지남` : todo.days_left === 0 ? "오늘" : `${todo.days_left}일 남음`}</span>`;
    if (finite(todo.days_left)) return `<b>${todo.days_left < 0 ? "지남" : "진행 중"}</b><span>${todo.days_left < 0 ? `${-todo.days_left}거래일 지남` : `${todo.days_left}거래일 남음`}</span>`;
    return `<b>${todo.state === "soon" ? "오늘" : "기한 없음"}</b>`;
  }

  function renderDesk(desk) {
    const todos = desk?.todos || [];
    const node = $("deskTodos");
    node.setAttribute("aria-busy", "false");
    if (desk?.status !== "ready") {
      $("todoCount").textContent = "";
      node.innerHTML = '<p class="empty">할 일 목록을 불러오지 못했습니다. config/operations_desk.yaml 파일과 매매 기록 DB를 확인하세요.</p>';
      return;
    }
    $("todoCount").textContent = todos.length ? `${todos.length}건` : "";
    node.innerHTML = todos.length ? `<ol class="todos">${todos.map((todo) => `<li data-state="${esc(todo.state)}"><p class="todo-when">${when(todo)}</p><div><h3>${esc(todo.title)}</h3><p>${esc(todo.detail)}</p></div></li>`).join("")}</ol>` : '<p class="empty">지금 할 일이 없습니다.</p>';
    const entry = (title, tag, lines) => `<article class="entry"><h4>${esc(title)}<span>${esc(tag)}</span></h4>${lines.filter(Boolean).map((line) => `<p>${esc(line)}</p>`).join("")}</article>`;
    const exceptions = desk.exceptions || [], defects = desk.defects || [], research = desk.research || [];
    $("deskRegister").innerHTML = [
      exceptions.length && fold(`임시로 바꿔 둔 설정 ${exceptions.length}건`, exceptions.map((row) => entry(row.title, `${date(row.due)}에 재검토`, [row.detail, `되돌리는 방법: ${row.revert}.`])).join("")),
      defects.length && fold(`알려진 문제 ${defects.filter((row) => !row.done).length}건, 해결한 문제 ${defects.filter((row) => row.done).length}건`, defects.map((row) => entry(row.title, row.done ? `${date(row.done)} 해결` : `${date(row.due)}까지`, [row.detail])).join("")),
      research.length && fold(`투자 아이디어 검증 ${research.length}건`, `<p class="fine">통과 기준부터 정해 놓고 검증합니다. 탈락한 아이디어도 기록으로 남겨 둡니다.</p>${research.map((row) => entry(row.title, row.label, [row.finding, row.next])).join("")}`),
    ].filter(Boolean).join("");
    const days = desk.calendar || [];
    $("calendar").hidden = !days.length;
    $("calendarList").innerHTML = days.map((row) => `<li><time datetime="${esc(row.date)}">${shortDate(row.date)} ${weekday(row.date)}</time><div><b>${esc(row.title)}</b>${row.detail ? `<span>${esc(row.detail)}</span>` : ""}</div></li>`).join("");
  }

  /* ---------- 손절까지 남은 폭 ---------- */

  const selectedAccount = () => document.querySelector('#accountTabs [aria-pressed="true"]')?.dataset.account;

  function renderWatch(desk) {
    const account = (desk?.accounts || []).find((row) => row.key === selectedAccount());
    const rows = account?.holdings || [];
    const node = $("holdingWatch");
    if (!rows.length || !finite(account.stop_pct)) { node.innerHTML = ""; return; }
    const stop = account.stop_pct;
    const low = Math.min(-stop * 1.2, ...rows.map((row) => row.relative_pct)), high = Math.max(stop, ...rows.map((row) => row.relative_pct));
    const at = (value) => clamp(((value - low) / (high - low)) * 100, 0, 100).toFixed(2);
    const near = rows[0];
    // 매수가 기준으로 손절하는 계좌에는 시장 수익률이 없다. 그때는 시장과 비교하는 말과 칸을 뺀다.
    const compared = rows.some((row) => finite(row.market_pct)), versus = (html) => compared ? html : "", than = compared ? "시장보다" : "매수가에서";
    const lead = near.stage === "ok" ? `손절 기준에 가까운 종목은 없습니다. 가장 부진한 ${near.name}도 여기서 ${versus("시장보다 ")}${Math.abs(near.room_pct).toFixed(1)}% 더 밀려야 손절입니다.` : `${rows.filter((row) => row.stage !== "ok").map((row) => row.name).join(", ")}: ${than} 많이 밀렸습니다. 왜 부진한지 확인해 보세요.`;
    const marks = [[-stop, "stop"], [-stop * 0.8, ""], [-stop * 0.6, ""], [0, "zero"]].map(([value, kind]) => `<i class="watch-tick ${kind}" style="left:${at(value)}%"></i>`).join("");
    const stage = { review: "점검", warn: "손절 임박", stop: "손절 기준 도달" };
    node.innerHTML = `<h3>손절까지 남은 폭</h3><p class="watch-lead">${esc(lead)}</p><div class="table-scroll" tabindex="0" role="region" aria-label="종목별 손절까지 남은 폭"><table class="watch"><caption>매수 후 수익률${versus(", KODEX 200과 비교")}</caption><thead><tr><th scope="col">종목</th><th scope="col" class="num">매수 후</th>${versus('<th scope="col" class="num">KODEX 200</th>')}<th scope="col" class="gauge"><span class="watch-axis"><span style="left:${at(-stop)}%">−${stop}% 손절</span><span style="left:${at(0)}%">${compared ? "시장 수준" : "매수가"}</span></span></th>${versus('<th scope="col" class="num">시장 대비</th>')}</tr></thead><tbody>${rows.map((row) => `<tr data-stage="${esc(row.stage)}"><th scope="row">${esc(row.name)}${row.as_of && row.as_of !== account.holdings_as_of ? `<span class="sym">${date(row.as_of)} 종가 기준</span>` : ""}${stage[row.stage] ? `<span class="sym warn">${stage[row.stage]}</span>` : row.lagging ? `<span class="sym">최근 100거래일 시장 대비 ${signed(row.lag_100d_pct)}%</span>` : ""}</th><td class="num${compared ? "" : " measure"}" data-label="매수 후">${change(row.return_pct)}</td>${versus(`<td class="num bench" data-label="KODEX 200">${change(row.market_pct)}</td>`)}<td class="gauge"><span class="watch-scale">${marks}<i class="watch-dot" style="left:${at(row.relative_pct)}%"></i></span></td>${versus(`<td class="num measure" data-label="시장 대비">${change(row.relative_pct)}</td>`)}</tr>${row.note ? `<tr class="watch-note"><td colspan="${compared ? 5 : 3}">${date(row.note.date)} 메모: ${esc(row.note.why)}</td></tr>` : ""}`).join("")}</tbody></table></div><p class="fine">${date(account.holdings_as_of)} 종가 기준입니다. ${than} ${(stop * 0.6).toFixed(0)}% 밀리면 점검, ${(stop * 0.8).toFixed(0)}% 밀리면 손절 예고가 뜨고, ${stop}%가 되면 다음 날 아침 자동으로 팝니다.${account.reentry?.length ? ` 손절 후 재매수를 막아 둔 종목: ${esc(account.reentry.map((row) => `${row.name}(${date(row.release)}까지)`).join(", "))}.` : ""}</p>`;
  }

  /* ---------- 매매 복기 ---------- */

  function renderReview(review) {
    const node = $("tradeReviewBody");
    node.setAttribute("aria-busy", "false");
    if (!review?.groups?.length) { node.innerHTML = '<p class="empty">아직 복기할 매매가 없습니다.</p>'; return; }
    const cell = (label, value) => `<td class="num" data-label="${label}">${value ? `${change(value.edge_pct, "%p")}<span class="sym">${value.count}건 중 ${value.helped}건 성공</span>` : "—"}</td>`;
    const enough = review.groups.some((group) => group.enough);
    const judged = Math.max(0, ...review.groups.map((group) => group.horizons?.quarter?.count || 0));
    const stops = review.groups.find((group) => group.group === "손절");
    const stop = stops?.horizons?.quarter;
    const lead = stop ? `손절한 종목은 석 달 뒤 시장보다 평균 ${Math.abs(stop.edge_pct).toFixed(1)}%p ${stop.edge_pct < 0 ? "더 올랐습니다" : "덜 올랐습니다"}.${stops.enough ? "" : ` 다만 ${stop.count}건뿐이라 손절 규칙을 바꾸기에는 이릅니다.`}` : "";
    const why = (trade) => {
      const side = trade.action === "SELL" ? "매도" : "매수";
      return String(trade.group).includes(side) ? trade.group : `${side}, ${trade.group}`;
    };
    const trades = (review.trades || []).map((trade) => `<tr><td>${shortDate(trade.date)}</td><td>${esc(trade.name)}<span class="sym">${esc(why(trade))}</span></td>${["month", "quarter"].map((key) => `<td class="num">${change(trade.after?.[key]?.edge_pct, "%p")}</td>`).join("")}<td class="num">${change(trade.latest?.edge_pct, "%p")}</td></tr>`).join("");
    node.innerHTML = `${lead ? `<p class="watch-lead">${esc(lead)}</p>` : ""}<div class="table-scroll" tabindex="0" role="region" aria-label="매매 이유별 결과"><table class="styles" style="--cols:3"><caption>매매 이유별 결과(KODEX 200 대비)</caption><thead><tr><th scope="col">매매 이유</th><th scope="col" class="num">한 달 뒤</th><th scope="col" class="num">석 달 뒤</th><th scope="col" class="num">지금까지</th></tr></thead><tbody>${review.groups.map((group) => `<tr><th scope="row">${esc(group.group)}<span class="sym">${group.action === "SELL" ? "매도" : "매수"} ${group.count}건, ${comma(group.amount / 10000)}만 원</span></th>${cell("한 달 뒤", group.horizons?.month)}${cell("석 달 뒤", group.horizons?.quarter)}${cell("지금까지", group.horizons?.latest)}</tr>`).join("")}</tbody></table></div><p class="fine">플러스면 KODEX 200보다 결과가 좋았다는 뜻입니다. 매도는 판 뒤에 그 종목이 시장보다 덜 올라야 플러스가 됩니다. ${enough ? "" : `석 달 지난 매매가 이유별로 ${review.minimum_sample}건은 쌓여야 판단할 수 있는데, 아직 가장 많은 게 ${judged}건입니다.`}</p>${fold(`매매 내역 ${(review.trades || []).length}건 보기`, `<div class="table-scroll" tabindex="0" role="region" aria-label="매매별 결과"><table><caption>매매별 결과(KODEX 200 대비)</caption><thead><tr><th scope="col">날짜</th><th scope="col">종목</th><th scope="col" class="num">한 달 뒤</th><th scope="col" class="num">석 달 뒤</th><th scope="col" class="num">지금까지</th></tr></thead><tbody>${trades}</tbody></table></div>`)}`;
  }

  /* ---------- 맨 위 한 줄 ---------- */

  function renderBrief(board, desk) {
    const node = $("brief");
    const first = ["ready", "partial", "stale"].includes(board?.status) ? board.headline?.[0] : null;
    const todos = desk?.todos || [];
    const late = todos.filter((todo) => todo.state === "overdue").length;
    const next = todos.find((todo) => todo.due && todo.days_left >= 0);
    const work = !todos.length ? "" : late ? `기한 지난 할 일 ${late}건` : `할 일 ${todos.length}건${next ? `, 가장 빠른 기한은 ${date(next.due)}` : ""}`;
    node.innerHTML = (first ? `<a href="#market">${esc(first)}</a>` : "") + (work ? `<a href="#todo"${late ? ' class="stop"' : ""}>${work}</a>` : "");
    node.hidden = !node.innerHTML;
  }

  function render(data) {
    const next = JSON.stringify(data);
    if (next === signature) return;                    // 바뀐 것이 없으면 펼쳐 둔 항목을 닫지 않는다
    signature = next;
    payload = data;
    const { market, desk } = data;
    renderBrief(market, desk);
    renderMarket(market, desk?.accounts);
    renderDesk(desk);
    renderWatch(desk);
    renderReview(market?.trade_review);
    document.dispatchEvent(new CustomEvent("deskready", { detail: { todos: desk?.todos || [] } }));
  }

  function onBoardClick(event) {
    const button = event.target.closest?.("button[data-period], button[data-themes]");
    if (!button) return;
    const chosen = button.dataset.period || button.dataset.themes;
    if (button.dataset.period) period = chosen;
    else allThemes = chosen === "all";
    renderMarket(payload.market, payload.desk?.accounts);
    $("marketBoard").querySelector(button.dataset.period ? `[data-period="${chosen}"]` : "[data-themes]")?.focus();
  }

  let reading = false;
  async function load() {
    if (reading) return;
    reading = true;
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), 20000);
    try {
      const response = await fetch("/api/market", { signal: controller.signal });
      if (!response.ok) throw new Error("read failed");
      render(await response.json());
    } catch {
      if (payload) $("marketAsOf").textContent = `${date(payload.market?.as_of)} 종가 기준. 새로고침에 실패했습니다`;
      else render({ market: { status: "unavailable", issues: ["서버에 연결하지 못했습니다."] }, desk: null });
    } finally {
      window.clearTimeout(timer);
      reading = false;
    }
  }

  function main() {
    $("marketBoard").addEventListener("click", onBoardClick);
    document.addEventListener("accountchange", () => renderWatch(payload?.desk));
    load();
    window.setInterval(() => { if (document.visibilityState !== "hidden") load(); }, 60000);
  }
  main();
})();
