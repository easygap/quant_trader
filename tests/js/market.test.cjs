const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const source = fs.readFileSync(path.join(__dirname, "../../monitoring/static/market.js"), "utf8");

function page({ fetch, account = "hold" } = {}) {
  const elements = new Map(), events = [];
  const element = (id) => {
    if (!elements.has(id)) elements.set(id, { innerHTML: "", textContent: "", hidden: false, dataset: {}, setAttribute() {}, addEventListener() {}, querySelector: () => null });
    return elements.get(id);
  };
  const selected = { account };
  const context = vm.createContext({
    AbortController, fetch, setTimeout, clearTimeout,
    CustomEvent: class { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
    document: { getElementById: element, addEventListener() {}, dispatchEvent: (event) => events.push(event), querySelector: () => ({ dataset: { account: selected.account } }) },
    window: { setTimeout, clearTimeout },
  });
  vm.runInContext(source.replace(/\n  main\(\);/, "\n  globalThis.page = { render, load, onBoardClick, renderWatch };"), context);
  return { ...context.page, element, events, selected };
}
const series = (name, month, extra = {}) => ({ symbol: name, name, etf: `${name} ETF`, returns: { week: 1, month, quarter: -2, half: 3, year: null }, trend: [true, false, null], ...extra });
const board = (extra = {}) => ({
  status: "ready", as_of: "2026-12-21", headline: ["국내 대형주는 내림세입니다.", "위기 단계는 3(위기)입니다."], issues: [],
  market: { price: 82410, range: { low: { date: "2025-12-16", level: 55898 }, high: { date: "2026-06-22", level: 147847 } },
    lines: [{ days: 20, level: 80391, distance_pct: 2.5 }, { days: 200, level: 101502, distance_pct: -18.8 }],
    stress: { level: 3, volatility_20d_pct: 58.7, volatility_ratio: 1.0 }, trend: { up: 1, total: 6 } },
  flows: { status: "ready", sum_5d: { foreign: -49000, institution: 31000, individual: 100 }, sum_20d: {}, days: [{ date: "2026-12-21", foreign: -9000 }, { date: "2026-12-18", foreign: 4000 }] },
  assets: [series("국내 대형주", 8.1), series("CD 금리", 0.3, { role: "cash" })],
  themes: Array.from({ length: 12 }, (_, i) => series(`테마${String(i).padStart(2, "0")}`, 12 - i, { state: "반등", hot: i === 0 })),
  styles: [{ key: "a", name: "추세추종", about: "규칙", returns: { month: 1.1, quarter: null, year: 17.5 }, since: null, since_sessions: 0, worst_drop_pct: -14.3, now: [{ symbol: "국내 대형주", weight_pct: 8.3 }, { symbol: "CD 금리", weight_pct: 91.7 }] }],
  styles_since: "2026-12-22", background: [{ name: "원/달러", unit: "원", digits: 0, value: 1341, change_month: 9, about: "설명" }], ...extra,
});
const holding = (name, relative, stage = "ok") => ({ symbol: name, name, return_pct: -31.8, market_pct: -31.6, relative_pct: relative, room_pct: -24.8, stage, lagging: false, note: null });
const desk = (extra = {}) => ({
  status: "ready", todos: [], exceptions: [], defects: [], research: [], calendar: [],
  accounts: [{ key: "hold", name: "대형주", stance: { now: "주식 60%를 유지합니다.", why: [], changes: [] }, holdings: [holding("NAVER", -0.3), holding("KB", 34.5)], holdings_as_of: "2026-12-21", stop_pct: 25, reentry: [] },
    { key: "pocket", name: "적립", stance: { now: "절반으로 줄였습니다.", why: [], changes: [] }, holdings: [], stop_pct: null, reentry: [] }], ...extra,
});

test("market data is escaped and missing returns stay unknown", () => {
  const p = page();
  p.render({ market: board({ headline: ["<img src=x onerror=alert(1)>"], themes: [series("<script>bad</script>", null)] }), desk: desk() });
  const html = p.element("marketBoard").innerHTML + p.element("brief").innerHTML;
  assert.doesNotMatch(html, /<img|<script/);
  assert.match(html, /&lt;script&gt;/);
  const row = html.slice(html.indexOf("&lt;script&gt;bad"));
  assert.match(row.slice(0, row.indexOf("</tr>")), /<td class="num"><span class="flat">—<\/span><\/td>/);
});

test("the ruler places the price and both averages on one scale", () => {
  const p = page();
  p.render({ market: board(), desk: desk() });
  const html = p.element("marketBoard").innerHTML;
  assert.match(html, /종가 <b>82,410원<\/b>/);
  assert.match(html, /class="ruler-here" style="left:28\.83%"/);
  assert.match(html, /고점 대비 −44%/);
  assert.match(html, /20일선\(\+2\.5%\) 위, 200일선\(−18\.8%\) 아래에서 마감했습니다/);
  p.render({ market: board({ market: { price: 82410 } }), desk: desk() });
  assert.doesNotMatch(p.element("marketBoard").innerHTML, /class="ruler"/);
});

test("themes show both ends first and the chosen period changes the figures", () => {
  const p = page();
  p.render({ market: board(), desk: desk() });
  const html = () => p.element("marketBoard").innerHTML;
  assert.match(html(), /나머지 2개 보기/);
  assert.match(html(), /테마00[\s\S]*과열/);
  assert.doesNotMatch(html(), /테마05 ETF/);
  assert.match(html(), /<td class="rank-last">기준<\/td>/);
  const click = (dataset) => p.onBoardClick({ target: { closest: () => ({ dataset }) } });
  click({ themes: "all" });
  assert.match(html(), /테마05 ETF/);
  assert.match(html(), /\+12\.0%/);
  click({ period: "quarter" });
  assert.match(html(), /data-period="quarter" aria-pressed="true"/);
  assert.match(html(), /−2\.0%/);
});

test("amounts in one column share a unit and every weight is written when they differ", () => {
  const p = page();
  p.render({ market: board(), desk: desk() });
  const html = p.element("marketBoard").innerHTML;
  assert.match(html, /−4\.9조/);
  assert.match(html, /0\.0조/);
  assert.match(html, /현재 보유: 국내 대형주 8%, CD 금리 92%/);
  assert.match(html, /1가지 방식을 같은 조건으로 계산한 수익률/);
});

test("an old or missing board says so and the account status stays visible", () => {
  const p = page();
  p.render({ market: board({ status: "stale" }), desk: desk() });
  assert.match(p.element("marketAsOf").textContent, /이후 시세는 아직 못 받았습니다/);
  assert.equal(p.element("marketAsOf").dataset.state, "stale");
  p.render({ market: { status: "unavailable", issues: ["읽을 수 없습니다"] }, desk: desk() });
  assert.match(p.element("marketBoard").innerHTML, /주식 60%를 유지합니다/);
  assert.match(p.element("marketBoard").innerHTML, /읽을 수 없습니다/);
});

test("overdue work leads the page and is handed to the decision card", () => {
  const p = page();
  const todos = [{ id: "a", kind: "owner", title: "인증키", detail: "설명", due: "2026-12-20", days_left: -2, state: "overdue" }, { id: "b", kind: "check", title: "비중", detail: "", due: null, days_left: 2, state: "soon" }];
  p.render({ market: board(), desk: desk({ todos }) });
  assert.match(p.element("deskTodos").innerHTML, /data-state="overdue"[\s\S]*2일 지남/);
  assert.match(p.element("deskTodos").innerHTML, /2거래일 남음/);
  assert.match(p.element("brief").innerHTML, /class="stop">기한 지난 할 일 1건/);
  assert.equal(p.events.at(-1).type, "deskready");
  assert.equal(p.events.at(-1).detail.todos.length, 2);
});

test("distance to the stop follows the selected account", () => {
  const p = page();
  p.render({ market: board(), desk: desk() });
  assert.match(p.element("holdingWatch").innerHTML, /가장 부진한 NAVER도 여기서 시장보다 24\.8% 더 밀려야 손절입니다/);
  p.selected.account = "pocket";
  p.renderWatch(desk());
  assert.equal(p.element("holdingWatch").innerHTML, "");
  p.selected.account = "hold";
  const near = desk();
  near.accounts[0].holdings = [holding("LG화학", -21, "warn"), holding("KB", 34.5)];
  p.renderWatch(near);
  assert.match(p.element("holdingWatch").innerHTML, /LG화학: 시장보다 많이 밀렸습니다\. 왜 부진한지 확인해 보세요/);
  assert.match(p.element("holdingWatch").innerHTML, /손절 임박/);
});

test("a holding whose price was not received says how old its check is", () => {
  const p = page(), partial = desk();
  partial.accounts[0].holdings = [{ ...holding("LG화학", -21, "warn"), as_of: "2026-12-18" }, holding("KB", 34.5)];
  p.render({ market: board(), desk: partial });
  const html = p.element("holdingWatch").innerHTML;
  assert.match(html, /LG화학<span class="sym">12월 18일 종가 기준<\/span>/);
  assert.equal(html.match(/종가 기준<\/span>/g).length, 1);
});

test("an account measured from its purchase price is not compared with the market", () => {
  const p = page(), absolute = desk();
  absolute.accounts[0].holdings = [{ ...holding("가", -13, "review"), market_pct: null }];
  p.render({ market: board(), desk: absolute });
  const html = p.element("holdingWatch").innerHTML;
  assert.match(html, /가: 매수가에서 많이 밀렸습니다/);
  assert.match(html, /매수가에서 15% 밀리면 점검/);
  assert.match(html, /<th scope="col" class="gauge">.*<td class="num measure" data-label="매수 후">.*<td class="gauge">/);   // 칸이 줄어도 눈금 폭은 그대로다
  assert.doesNotMatch(html, /시장|KODEX/);
});

test("trade review names the direction and refuses to conclude from a small sample", () => {
  const p = page();
  const result = (edge, count) => ({ count, edge_pct: edge, helped: 0 });
  const trade_review = { minimum_sample: 40, groups: [{ action: "SELL", group: "손절", count: 4, amount: 2080000, horizons: { month: null, quarter: result(-21.8, 2), latest: result(-15.3, 4) }, enough: false }], trades: [] };
  p.render({ market: board({ trade_review }), desk: desk() });
  const html = p.element("tradeReviewBody").innerHTML;
  assert.match(html, /시장보다 평균 21\.8%p 더 올랐습니다\. 다만 2건뿐이라/);
  assert.match(html, /이유별로 40건은 쌓여야 판단할 수 있는데, 아직 가장 많은 게 2건입니다/);
  assert.match(html, /<td class="num" data-label="한 달 뒤">—<\/td>/);
  trade_review.groups[0] = { ...trade_review.groups[0], enough: true, horizons: { quarter: result(3.1, 44) } };
  p.render({ market: board({ trade_review }), desk: desk() });
  assert.match(p.element("tradeReviewBody").innerHTML, /평균 3\.1%p 덜 올랐습니다\.<\/p>/);
  assert.doesNotMatch(p.element("tradeReviewBody").innerHTML, /건뿐이라|쌓여야 판단/);
});

test("an unchanged answer keeps opened sections and a failed read keeps the last data", async () => {
  let ok = true;
  const p = page({ fetch: async () => ({ ok, json: async () => ({ market: board(), desk: desk() }) }) });
  await p.load();
  const before = p.events.length;
  await p.load();
  assert.equal(p.events.length, before);
  ok = false;
  await p.load();
  assert.match(p.element("marketAsOf").textContent, /새로고침에 실패했습니다/);
  assert.match(p.element("marketBoard").innerHTML, /국내 대형주는 내림세입니다/);
  const q = page({ fetch: async () => { throw new Error("offline"); } });
  await q.load();
  assert.match(q.element("marketBoard").innerHTML, /서버에 연결하지 못했습니다/);
  assert.match(q.element("deskTodos").innerHTML, /할 일 목록을 불러오지 못했습니다/);
});
