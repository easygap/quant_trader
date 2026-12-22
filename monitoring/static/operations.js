/* Saved observations only: this panel never starts orders or initializes a ledger. */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const finite = (v) => typeof v === "number" && Number.isFinite(v);
  const num = (v, digits = 1) => finite(v) ? v.toLocaleString("ko-KR", { maximumFractionDigits: digits }) : "—";
  const status = (v) => ({ ready: "정상", completed: "수집 완료", running: "수집 중", partial: "일부 데이터 없음", attention: "확인 필요", unavailable: "데이터 없음", stale: "갱신 늦음", not_started: "아직 실행 안 함", interrupted: "수집 중단", disabled: "자동 수집 꺼짐", collecting: "기록 쌓는 중", insufficient_sample: "기록 부족", observing: "기록 쌓는 중", awaiting_forward: "다음 종가 기다리는 중", ready_for_review: "기간 채움, 성적 확인 필요", data_gaps: "빠진 기록 있음", corrupt: "기록 확인 필요", disk_pressure: "저장 공간 부족", failed: "수집 실패", timeout: "수집 시간 초과", inactive: "진행 중인 검증 없음", observed: "비교 가능", continuity_unverified: "중간에 끊긴 기록 있음", linked: "이어서 계산함", unlinked: "이어서 계산 못 함", awaiting_observations: "종가 기록 기다리는 중" })[String(v).toLowerCase()] || v || "확인 안 됨";
  const when = (v) => {
    if (!v) return "기록 없음";
    const d = new Date(v);
    return Number.isFinite(d.valueOf()) ? new Intl.DateTimeFormat("ko-KR", { timeZone: "Asia/Seoul", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" }).format(d) : "기록 없음";
  };
  const url = (value) => {
    try { const u = new URL(value); return ["https:", "http:"].includes(u.protocol) && !u.username && !u.password ? u.href : null; } catch { return null; }
  };
  const metric = (label, value, note = "") => `<div class="research-metric"><span>${esc(label)}</span><strong>${esc(value)}</strong><small>${esc(note)}</small></div>`;
  const issueLabel = (value) => ({ dart_status_010: "DART 인증키가 등록되지 않았습니다. 키를 갱신해야 공시를 수집할 수 있습니다.", dart_api_key_missing: "DART 인증키 설정이 필요합니다.", close_sessions_missing: "종가 기록이 빠진 거래일이 있습니다.", benchmark_missing: "같은 날짜의 지수 종가가 없습니다.", benchmark_source_changed: "지수 데이터 출처가 바뀌어 비교하지 않습니다.", assessment_stale: "마지막 거래일까지 계산이 안 됐습니다.", collection_stale: "자동 수집이 오래 돌지 않았습니다.", execution_observation_schema_missing: "체결 기록용 테이블이 아직 없습니다. 다음에 실행할 때 만들어집니다.", no_new_execution_observations: "아직 새 체결 기록이 없습니다.",
    nonadjacent_close_sessions: "중간에 종가 기록이 빠져 앞뒤 수익률을 이어서 계산하지 않습니다.", close_baseline_link_unverified: "앞뒤 종가 기록이 같은 매매 기록에서 나온 것인지 알 수 없어 이어서 계산하지 않습니다.", close_link_unverified: "앞뒤 종가 기록이 이어지는지 확인하지 못했습니다.", close_twr_link_mismatch: "저장된 누적 수익률이 앞뒤 종가와 맞지 않습니다.",
    comparison_basis_unverified: "바꾸기 전과 후를 같은 기준으로 잰 기록이 부족합니다.", current_policy_unavailable: "현재 계좌 설정을 읽지 못했습니다.", observed_ledger_revised_or_missing: "종가를 기록한 뒤에 매매 기록이 바뀌었거나 없어졌습니다.", cutoff_ledger_revised_or_missing: "종가를 기록할 때의 매매 기록을 찾지 못했습니다.",
    close_ledger_quantity_mismatch: "종가 기록의 보유 수량이 매매 기록과 다릅니다.", close_ledger_cash_mismatch: "종가 기록의 현금이 매매 기록과 다릅니다.", close_cash_flow_mismatch: "종가 기록의 입출금이 실제 입출금 기록과 다릅니다.", non_session_close: "휴장일에 남은 종가 기록이 있습니다.", late_close_not_appended: "늦게 들어온 종가 기록은 검증에 넣지 않았습니다.",
    return_method_changed: "수익률 계산 방식이 바뀐 구간입니다.", initial_capital_changed: "시작 금액이 바뀐 구간입니다.", trading_calendar_unavailable: "거래일 달력을 읽지 못했습니다.", missing_flow_sessions: "수급 데이터가 빠진 거래일이 있습니다." })[value] || (/^[a-z0-9]+(_[a-z0-9]+)+$/.test(value) ? `기록을 확인해야 합니다(${value}).` : value);
  const issues = (values) => (values || []).map((value) => `<p class="fine">${esc(issueLabel(typeof value === "string" ? value : value.message || value.code || "확인 필요"))}</p>`).join("");
  let names = {};                                      // 내부 이름 → 화면에 보이는 계좌 이름
  const accountName = (row) => names[row.basket] || row.basket || row.account_key;
  const pct = (value, unit = "%") => finite(value) ? `${num(value, 2)}${unit}` : "—";
  const indexName = (benchmark) => ({ KS11: "코스피", KS200: "코스피200" })[benchmark?.symbol] || benchmark?.name || "비교지수";
  const period = (performance = {}) => `${performance?.start_date || "—"} ~ ${performance?.end_date || "—"}`;
  const changeReason = (reason) => ({ first_registration: "최초 등록", config_changed: "계좌 설정 변경", code_changed: "코드 변경", protocol_changed: "검증 기준 변경", source_database_changed: "DB 변경" })[reason] || reason;
  const changeReasons = (values) => (values || []).map(changeReason).join(" · ") || "바뀐 이유 기록 없음";

  function performanceCells(performance = {}) {
    return [performance?.twr_pct, performance?.benchmark_return_pct, performance?.excess_return_pct, performance?.drawdown_pct].map((value, index) => `<td class="num">${pct(value, index === 2 ? "%p" : "%")}</td>`).join("");
  }

  function renderPerformanceHistory(history) {
    const detailKey = (section) => esc(JSON.stringify([history.account_key || history.basket || "", section]));
    const versions = history.versions || [];
    const performance = history.performance || {};
    const disconnected = history.status === "continuity_unverified";
    const summary = disconnected ? {} : performance;
    const versionRows = versions.map((version, index) => `<tr><th scope="row">버전 ${index + 1} · ${version.active ? "현재" : "종료"}<br><small>${esc(String(version.fingerprint?.code || "—").slice(0, 10))}</small></th><td>${esc(period(version.performance))}<br><small>등록 ${esc(when(version.started_at))}${version.ended_at ? ` · 종료 ${esc(when(version.ended_at))}` : ""}<br>${esc(changeReasons(version.registration_reason))}</small></td><td class="num">${num(version.observations, 0)} / ${num(version.return_observations, 0)}</td>${performanceCells(version.performance)}<td>${issues(version.issues) || "—"}</td></tr>`).join("");
    const segments = disconnected ? (history.segments || []).map((segment, index) => `<p class="fine">이어진 기간 ${index + 1} · ${esc(period(segment.performance))} · 종가 ${num(segment.observations, 0)}일치, 하루 수익률 ${num(segment.return_observations, 0)}개 · 수익률 ${pct(segment.performance?.twr_pct)} · 지수 ${pct(segment.performance?.benchmark_return_pct)} · 차이 ${pct(segment.performance?.excess_return_pct, "%p")}</p>`).join("") : "";
    const comparisons = (history.comparisons || []).map((comparison) => {
      const transition = comparison.transition || {};
      const window = comparison.matched_window || {};
      const before = versions.findIndex((version) => version.cohort_id === comparison.before_cohort_id);
      const after = versions.findIndex((version) => version.cohort_id === comparison.after_cohort_id);
      const rows = window.status === "observed" ? [["바꾸기 전", window.before], ["바꾼 뒤", window.after]].map(([label, value]) => `<tr><th scope="row">${label}</th><td>${esc(period(value))}</td>${performanceCells(value)}</tr>`).join("") : "";
      return `<article class="research-thesis"><h4>버전 ${before < 0 ? "—" : before + 1} → 버전 ${after < 0 ? "—" : after + 1} · ${esc(when(comparison.changed_at))}</h4><p class="fine">${esc(changeReasons(comparison.change_reasons))}</p><p class="fine">바꾼 날 전후: ${esc(status(transition.status))} · ${esc(period(transition))}${transition.status === "linked" ? ` · 수익률 ${pct(transition.twr_pct)} · 지수 ${pct(transition.benchmark_return_pct)} · 차이 ${pct(transition.excess_return_pct, "%p")}` : ""}</p>${issues(transition.issues)}<p>같은 기간끼리 비교: ${esc(status(window.status))} · 각각 ${num(window.intervals, 0)}일</p>${rows ? `<div class="table-scroll" tabindex="0" role="region" aria-label="바꾸기 전후 성적 비교"><table class="research-table"><caption>바꾸기 직전과 직후를 같은 길이로 비교. 바꾼 날은 뺐습니다.</caption><thead><tr><th scope="col">구분</th><th scope="col">기간</th><th scope="col" class="num">수익률</th><th scope="col" class="num">지수</th><th scope="col" class="num">차이</th><th scope="col" class="num">최대 낙폭</th></tr></thead><tbody>${rows}</tbody></table></div><p class="fine">바꾸기 전과 비교하면 수익률 ${pct(window.twr_change_pp, "%p")}, 지수 대비로는 ${pct(window.excess_change_pp, "%p")}</p>` : '<p class="fine">바꾸기 전과 후 기록이 모두 쌓이면 숫자가 나옵니다.</p>'}${issues(window.issues)}</article>`;
    }).join("");
    return `<article class="research-thesis"><header><h4>${esc(accountName(history))} · 전체 성적</h4><span class="research-evidence-status">${esc(status(history.status))}</span></header><p>${esc(period(performance))} · 종가 ${num(history.observations, 0)}일치, 하루 수익률 ${num(history.return_observations, 0)}개 · 규칙 버전 ${num(history.version_count, 0)}개</p><p>수익률 ${pct(summary.twr_pct)} · 지수 ${pct(summary.benchmark_return_pct)} · 차이 ${pct(summary.excess_return_pct, "%p")} · 최대 낙폭 ${pct(summary.drawdown_pct)}</p><p class="fine">빠진 기록: 종가 ${num(history.coverage?.missing_sessions?.length, 0)}일, 지수 ${num(history.coverage?.benchmark_missing_sessions?.length, 0)}일</p>${disconnected ? '<p class="fine">중간에 기록이 끊겨 전체 수익률은 계산하지 않았습니다. 끊기지 않은 기간만 아래에 나눠 적었습니다.</p>' : '<p class="fine">코드가 바뀌어도 매매 기록이 이어지면 성적도 이어서 계산합니다. 검증 기간은 버전마다 따로 셉니다.</p>'}${segments}${issues(history.issues)}<details data-validation-detail="${detailKey("versions")}"><summary>버전별 성적 ${num(versions.length, 0)}개</summary><div class="table-scroll" tabindex="0" role="region" aria-label="버전별 성적"><table class="research-table"><caption>끝난 버전도 포함합니다. 기록은 종가 일수 / 하루 수익률 개수입니다.</caption><thead><tr><th scope="col">버전 · 코드</th><th scope="col">기간 · 바꾼 이유</th><th scope="col" class="num">기록</th><th scope="col" class="num">수익률</th><th scope="col" class="num">지수</th><th scope="col" class="num">차이</th><th scope="col" class="num">최대 낙폭</th><th scope="col">확인할 점</th></tr></thead><tbody>${versionRows || '<tr><td colspan="8">등록된 버전이 없습니다.</td></tr>'}</tbody></table></div></details><details data-validation-detail="${detailKey("comparisons")}"><summary>바꾸기 전후 비교 ${num((history.comparisons || []).length, 0)}건</summary><p class="fine">기간 길이만 맞춰 비교한 값입니다. 그사이 시장과 보유 종목도 달라졌으니 코드를 바꾼 효과라고 볼 수는 없습니다.</p>${comparisons || '<p class="fine">아직 비교할 버전이 없습니다.</p>'}</details><details data-validation-detail="${detailKey("limitations")}"><summary>성적 계산 방법</summary>${issues(history.limitations)}</details></article>`;
  }

  function render(data) {
    names = data.account_names || {};
    const ops = data.operations || {};
    const daily = data.daily_observation || {};
    const closeJob = daily.jobs?.close || {};
    $("dailyObservationStatus").dataset.state = daily.status === "completed" ? "ready" : "stale";
    const closeStatus = (value) => ({ awaiting_close: "장 마감 기다리는 중", previous_close_missing: "직전 거래일 종가 없음" })[value] || status(value);
    $("dailyObservationStatus").textContent = `종가 기록: ${closeStatus(closeJob.data_status || closeJob.status || daily.status)} · 자동 수집 전체: ${closeStatus(daily.status)} · 마지막 실행 ${when(daily.updated_at)}${daily.expected_close_session ? ` · ${daily.expected_close_session} 종가 대상` : ""}`;
    $("operationsStatus").dataset.state = ["completed", "running"].includes(ops.status) ? "ready" : "stale";
    const jobs = Object.entries(ops.jobs || {}).map(([key, value]) => `${({ market: "가격", market_board: "오늘의 시장", intelligence: "공시·수급", paper_validation: "검증 기록" })[key] || key}: ${status(value.status)}`).join(" · ");
    $("operationsStatus").textContent = `${status(ops.status)} · 마지막 실행 ${when(ops.updated_at)}${jobs ? ` · ${jobs}` : ""}${ops.automatic_enabled === false ? " · 자동 실행 꺼짐" : ""}`;
    const intel = data.intelligence || {};
    const disclosures = intel.disclosures || {};
    const flows = intel.investor_flows || {};
    const keyNeeded = (disclosures.symbols || []).some((row) => (row.issues || []).some((code) => ["dart_status_010", "dart_api_key_missing"].includes(code)));
    $("intelligenceSummary").innerHTML = metric("공시 원문", keyNeeded ? "인증키 필요" : status(disclosures.status), `OpenDART · ${num(disclosures.coverage?.ready, 0)}/${num(disclosures.coverage?.requested, 0)}종목 조회 완료`) + metric("투자자별 순매수", status(flows.status), `NAVER · ${num(flows.coverage?.ready, 0)}/${num(flows.coverage?.requested, 0)}종목 · 단위 주`) + metric("수급 기준일", intel.expected_session || intel.as_of || "—", `${when(intel.generated_at || intel.observed_at)} 수집`);
    const disclosureRows = [...(disclosures.records || [])].sort((a, b) => String(b.published_date).localeCompare(String(a.published_date))).slice(0, 20).map((row) => {
      const link = url(row.url || row.source_url);
      const title = row.report_nm || row.title || row.report_name || "공시";
      return `<li>${esc(row.published_date || row.rcept_dt || "날짜 모름")} · ${esc(row.corp_name || row.name || row.symbol || "")} · ${link ? `<a href="${esc(link)}" target="_blank" rel="noopener noreferrer">${esc(title)}</a>` : esc(title)}${row.is_correction ? " · 정정" : ""}</li>`;
    }).join("");
    const recentFlows = [...(flows.records || [])].sort((a, b) => String(b.trade_date).localeCompare(String(a.trade_date)) || String(a.symbol).localeCompare(String(b.symbol)));
    const seen = new Set();
    const flowRows = recentFlows.filter((row) => !seen.has(row.symbol) && seen.add(row.symbol)).map((row) => `<tr><td>${esc(row.name || row.symbol)}</td><td>${esc(row.trade_date)}</td><td class="num">${num(row.foreign_net_buy_shares, 0)}</td><td class="num">${num(row.institution_net_buy_shares, 0)}</td><td class="num">${num(row.individual_net_buy_shares, 0)}</td></tr>`).join("");
    const providerIssues = [...new Set([...(disclosures.symbols || []), ...(flows.symbols || [])].flatMap((row) => row.issues || []))];
    $("intelligenceRecords").innerHTML = issues(intel.issues) + issues(providerIssues) + `<p class="fine">공시 ${num((disclosures.records || []).length, 0)}건 · 조회 ${esc(intel.disclosure_window?.start || "—")} ~ ${esc(intel.disclosure_window?.end || "—")}. 공시 시각은 제공되지 않아 날짜만 나옵니다.</p>${disclosureRows ? `<ul class="operations-disclosures">${disclosureRows}</ul>` : '<p class="fine">이 기간에 받은 공시가 없습니다.</p>'}<div class="table-scroll" tabindex="0" role="region" aria-label="투자자별 순매수 수량"><table class="research-table"><caption>네이버 증권 기준 종목별 순매수 수량(주)입니다. 거래대금이나 시장 전체 수급은 아닙니다.</caption><thead><tr><th scope="col">종목</th><th scope="col">기준일</th><th scope="col" class="num">외국인</th><th scope="col" class="num">기관</th><th scope="col" class="num">개인</th></tr></thead><tbody>${flowRows || '<tr><td colspan="5">받아 둔 수급 데이터가 없습니다.</td></tr>'}</tbody></table></div>`;
    renderExecution(data.execution || {});
    renderValidation(data.validation || {});
  }

  function renderExecution(execution) {
    const coverage = execution.coverage || {};
    const groups = Array.isArray(execution.summary_by_basis) ? execution.summary_by_basis : [];
    const brokerLabel = (group) => ({ paper_simulation: "자체 모의투자", vts: "증권사 모의 서버", production: "증권사 실거래 서버", unknown: "서버 구분 안 됨" })[group.broker_environment] || "서버 구분 안 됨";
    $("executionSummary").innerHTML = `<p class="fine">${esc(status(execution.status))} · ${esc(when(execution.as_of))} 조회 · 기준 가격이 없어 계산 못 한 예전 주문 ${num(coverage.legacy_unmeasured_orders, 0)}건${coverage.truncated ? " · 최근 기록 일부만 표시" : ""}</p>` + (groups.length ? groups.map((group) => `<article class="research-thesis"><h4>${esc(({ modeled: "모의 체결", broker_observed: "증권사 체결" })[group.fill_price_basis] || "체결 구분 안 됨")} · ${esc(brokerLabel(group))} · ${esc(group.currency)}</h4><p>주문 시도 ${num(group.attempts, 0)}건 · 체결 ${num(group.filled_orders, 0)}건 · 가격 차이 ${num(group.price_shortfall_bps)} bp · 비용 포함 ${num(group.price_plus_fees_bps)} bp</p><p class="fine">기준 가격: ${esc(({ basket_plan: "매매 계획을 세울 때 가격", decision: "매매를 결정한 때 가격", executor_input: "주문을 넣을 때 가격" })[group.reference_kind] || "기록 없음")} · 수수료·세금: ${esc(({ modeled: "모의 계산", estimated: "추정값", broker_observed: "증권사 기록", unavailable: "기록 없음" })[group.fees_basis] || "기록 없음")} · 1bp = 0.01%p</p></article>`).join("") : '<p class="fine">새 주문의 기준 가격과 체결 기록이 쌓이면 비용이 나옵니다. 기준 가격이 없는 예전 주문은 계산하지 않습니다.</p>') + issues(execution.reason ? [execution.reason] : []) + issues(execution.issues) + `<details><summary>계산 방법</summary>${issues(execution.limitations)}</details>`;
  }

  function renderValidation(validation) {
    const panel = $("paperValidation");
    const detailNodes = () => [...(panel.querySelectorAll?.("details[data-validation-detail]") || [])];
    const openDetails = new Set(detailNodes().filter((node) => node.open).map((node) => node.dataset.validationDetail));
    const cohorts = (validation.cohorts || []).filter((row) => row.active !== false);
    const history = (validation.performance_history || []).map(renderPerformanceHistory).join("");
    panel.innerHTML = issues(validation.issues) + history + (history ? '<p class="fine">지금 규칙의 검증 상황입니다. 규칙을 바꾼 날부터 새로 셉니다.</p>' : "") + (cohorts.length ? cohorts.map((row) => {
      const performance = row.performance || {};
      const regime = (key, label) => { const r = row.regimes?.[key] || {}; return `<p class="fine">${label} ${num(r.observations, 0)} / ${num(row.minimum_regime_observations, 0)}일 · 계좌 ${pct(r.portfolio_return_pct)}, 지수 ${pct(r.benchmark_return_pct)}</p>`; };
      return `<article class="research-thesis"><header><h4>${esc(accountName(row))}</h4><span class="research-evidence-status">${esc(status(row.status))}</span></header><p>${num(row.return_observations ?? row.observations, 0)} / ${num(row.minimum_observations, 0)}거래일 · 달력으로 ${num(row.calendar_days, 0)} / ${num(row.minimum_calendar_days, 0)}일 · ${esc(when(row.started_at))} 시작</p><p class="fine">수익률 ${pct(performance.twr_pct)} · ${esc(indexName(row.benchmark))} ${pct(performance.benchmark_return_pct)} · 차이 ${pct(performance.excess_return_pct, "%p")}</p>${regime("up", "지수가 오른 날")}${regime("down", "지수가 내린 날")}<p class="fine">빠진 기록 ${num(row.coverage?.missing_sessions?.length, 0)}일 · 비용 ${num(row.costs?.explicit_cost, 0)}원 · 매매금액은 평균 자산의 ${num(row.costs?.gross_turnover_ratio, 2)}배</p>${issues(row.issues)}<details><summary>검증 ID와 계산 방법</summary><p class="fine operations-wrap">${esc(row.cohort_id)} · ${esc(row.account_key)}</p><p class="fine">입출금은 그날 장 시작 전에 들어온 것으로 보고 계산한 수익률입니다. 비용은 총자산에 이미 빠져 있어 따로 빼지 않습니다. 규칙을 바꾸기 전 기록은 날짜에 넣지 않습니다. 기간을 채워도 실전 전환이 승인되거나 앞으로의 수익이 보장되는 것은 아닙니다.</p></details></article>`;
    }).join("") : '<p class="fine">아직 기록이 없습니다. 자동 수집이 돌면 쌓이기 시작합니다.</p>');
    for (const node of detailNodes()) node.open = openDetails.has(node.dataset.validationDetail);
  }
  let reading = false;
  async function load() {
    if (reading) return;
    reading = true;
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch("/api/research/operations", { signal: controller.signal });
      if (!response.ok) throw new Error("read failed");
      render(await response.json());
    } catch {
      $("operationsStatus").dataset.state = "error";
      $("operationsStatus").textContent = "새로 불러오지 못했습니다. 지금 보이는 내용은 이전에 받은 것입니다.";
    } finally { window.clearTimeout(timer); reading = false; }
  }
  function main() { load(); window.setInterval(() => { if (document.visibilityState !== "hidden") load(); }, 60000); }
  main();
})();
