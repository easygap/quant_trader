/* Research has its own freshness and errors; it never grants trading permission. */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const escape = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const numeric = (value) => typeof value === "number" && Number.isFinite(value);
  const number = (value, digits = 1) => numeric(value) ? value.toFixed(digits) : "—";
  const signed = (value) => numeric(value) ? `${value > 0 ? "+" : ""}${value.toFixed(1)}` : "—";
  const cohortName = (name) => ({ basket_equities: "계좌 종목", sector_etfs: "업종 ETF" })[name] || name || "기타";
  const issueName = (name) => ({ stale_price: "시세 늦음", adjustment_unverified: "수정주가 확인 안 됨", volume_unavailable: "거래량 없음" })[name] || (/^incomplete_\d+d_window$/.test(name) ? `${name.match(/\d+/)[0]}일치 시세 부족` : name);
  const evidenceName = (status) => ({ CURRENT: "지켜보는 중", STALE: "다시 볼 날 지남", UPCOMING: "발표 대기", UNVERIFIED: "확인 부족" })[status] || "상태 모름";
  const evidenceIssue = (issue) => ({ UNKNOWN_PUBLICATION: "발표 시각을 확인하지 못했습니다.", REVIEW_DUE: "다시 보기로 한 날이 지났습니다.", EXPIRED: "오래된 메모입니다. 그대로 믿지 마세요.", FUTURE_PUBLICATION: "아직 발표되지 않은 자료입니다." })[issue] || issue;
  const eventLabel = (entry) => entry.event_status === "PASSED" || new Date(entry.event_at).valueOf() <= Date.now() ? "지난 일정, 결과 확인" : "예정된 일정";
  const safeUrl = (value) => {
    try {
      const url = new URL(value);
      return ["http:", "https:"].includes(url.protocol) && !url.username && !url.password ? url.href : null;
    } catch { return null; }
  };
  const date = (value) => {
    if (!value) return "기록 없음";
    const parsed = new Date(value);
    return Number.isFinite(parsed.valueOf()) ? new Intl.DateTimeFormat("ko-KR", { timeZone: "Asia/Seoul", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" }).format(parsed) : "기록 없음";
  };
  let desk = null;
  let refreshing = false;
  let reading = false;
  let refreshError = null;
  let errorOrigin = null;

  function renderMarket() {
    const market = desk?.market || {};
    const status = $("researchStatus");
    const old = market.is_stale || market.status === "stale";
    const labels = { ready: "최신 시세", partial: "일부 종목 시세 없음", stale: "이전 거래일 시세", unavailable: "받아 둔 시세 없음" };
    status.dataset.state = refreshError ? "error" : old ? "stale" : market.status;
    status.textContent = refreshing ? "시세를 받는 중입니다. 길면 2분쯤 걸립니다." : refreshError || `${market.replay ? "저장된 시세로 다시 계산한 값 · " : ""}${labels[market.status] || "확인 중"}${market.config_changed ? " · 종목 설정이 바뀜" : ""} · ${market.as_of || market.expected_session || "날짜 모름"} 종가 기준 · ${date(market.generated_at)} 수집`;
    const rows = Array.isArray(market.observations) ? market.observations : [];
    const cohortSelect = $("researchCohort");
    const selected = cohortSelect.value || "all";
    const cohorts = [...new Set(rows.map((row) => row.cohort))];
    cohortSelect.innerHTML = '<option value="all">전체</option>' + cohorts.map((name) => `<option value="${escape(name)}">${escape(cohortName(name))}</option>`).join("");
    cohortSelect.value = cohorts.includes(selected) ? selected : "all";
    const filtered = rows.filter((row) => cohortSelect.value === "all" || row.cohort === cohortSelect.value);
    const horizon = $("researchHorizon").value || "60";
    const benchmark = market.benchmark || {};
    const comparable = (row) => Boolean(market.expected_session) && row.as_of === market.expected_session && benchmark.as_of === market.expected_session && !(row.issues || []).includes("adjustment_unverified") && !(benchmark.issues || []).includes("adjustment_unverified") && numeric(row.horizons?.[horizon]?.excess_pct);
    filtered.sort((a, b) => Number(comparable(b)) - Number(comparable(a)) || (comparable(a) ? b.horizons[horizon].excess_pct - a.horizons[horizon].excess_pct : String(a.symbol).localeCompare(String(b.symbol))));
    const breadth = (market.breadth || []).filter((row) => cohortSelect.value === "all" || row.cohort === cohortSelect.value);
    const eligible = breadth.reduce((sum, row) => sum + (row.sma60_denominator || 0), 0);
    const above = breadth.reduce((sum, row) => sum + (row.above_sma60_count || 0), 0);
    const metric = (label, value, note) => `<div class="research-metric"><span>${escape(label)}</span><strong>${escape(value)}</strong><small>${escape(note)}</small></div>`;
    $("researchMetrics").innerHTML = metric("비교한 종목", `${filtered.filter(comparable).length} / ${filtered.length}`, `최근 ${horizon}거래일`) + metric("60일선 위 종목", eligible ? `${above} / ${eligible}` : "—", "이 목록 안에서만 센 수") + metric(`${benchmark.name || "비교지수"} ${horizon}일`, numeric(benchmark.horizons?.[horizon]?.return_pct) ? `${signed(benchmark.horizons[horizon].return_pct)}%` : "—", "수정주가 기준");
    $("researchRows").innerHTML = filtered.length ? filtered.map((row) => {
      const values = [20, 60, 120].map((period) => {
        const value = row.horizons?.[period]?.excess_pct;
        const width = numeric(value) ? Math.min(100, Math.abs(value) * 2) : 0;
        return `<td class="num">${signed(value)}${String(period) === horizon && numeric(value) ? `<span aria-hidden="true" class="research-bar" style="--bar-width:${width}%"></span>` : ""}</td>`;
      }).join("");
      const issues = (row.issues || []).map(issueName).join(" · ");
      return `<tr><td><strong>${escape(row.name || row.symbol)}</strong><small>${escape(row.symbol)} · ${escape(row.group || cohortName(row.cohort))} · ${row.role === "basket_target" ? "계좌 종목" : "참고용"}</small><small>${escape(row.as_of || "날짜 없음")} · ${escape(row.source?.name || "출처 모름")}${issues ? ` · ${escape(issues)}` : ""}</small></td>${values}<td class="num">${number(row.volume_ratio_20d)}${numeric(row.volume_ratio_20d) ? "배" : ""}</td><td class="num">${number(row.volatility_20d_pct)}${numeric(row.volatility_20d_pct) ? "%" : ""}</td></tr>`;
    }).join("") : '<tr><td colspan="6">시세 다시 받기를 누르면 표가 채워집니다. 계좌 설정은 바뀌지 않습니다.</td></tr>';
    $("researchTableCaption").textContent = `${benchmark.name || "비교지수"} 대비 수익률 차이(%p), 배당 제외. 변동성은 최근 20거래일 기준 연환산입니다.`;
    const limitations = [...(market.limitations || []), "거래량 배수는 마지막 거래일 거래량을 그 전 20거래일 평균으로 나눈 값입니다.", "계좌 종목은 설정에 있는 목록이라 지금 보유 중이 아닐 수 있습니다."];
    const moved = market.lead_changes || [];
    const changes = moved.map((row) => `${row.name || row.symbol} ${row.previous_rank}위 → ${row.rank}위`);
    $("researchLimitations").innerHTML = `<ul>${limitations.map((text) => `<li>${escape(text)}</li>`).join("")}</ul>${changes.length ? `<p>${escape(moved[0].previous_as_of || "지난번")} 이후 순위가 바뀐 종목: ${escape(changes.join(", "))}</p>` : ""}`;
  }

  function renderEvidence() {
    const evidence = desk?.evidence || {};
    const entries = Array.isArray(evidence.entries) ? evidence.entries : [];
    const issues = (evidence.issues || []).map((issue) => `<p class="fine">${escape(issue)}</p>`).join("");
    $("researchTheses").innerHTML = issues + (entries.length ? entries.map((entry) => {
      const links = (entry.sources || []).map((source) => {
        const url = safeUrl(source.url);
        return `<li>${url ? `<a href="${escape(url)}" target="_blank" rel="noopener noreferrer">${escape(source.title || source.url)}<span class="sr-only">, 새 탭</span></a>` : escape(source.title || "출처 없음")} <span class="fine">발표 ${source.published_at ? escape(String(source.published_at).slice(0, 10)) : source.published_date ? `${escape(source.published_date)}` : "날짜 모름"}</span>${source.publication_note ? `<p class="fine">${escape(source.publication_note)}</p>` : ""}</li>`;
      }).join("");
      const symbols = (entry.symbols || []).map((row) => `${row.symbol}. ${row.rationale}`).join(" ");
      return `<article class="research-thesis"><header><h4>${escape(entry.title || entry.theme)}</h4><span class="research-evidence-status">${escape(evidenceName(entry.status))}</span></header><p>${escape(entry.thesis)}</p><p class="fine"><strong>접을 조건</strong> ${escape(entry.invalidation_condition)}</p>${symbols ? `<p class="fine"><strong>관련 종목</strong> ${escape(symbols)}</p>` : '<p class="fine">아직 관련 종목을 정하지 않았습니다.</p>'}${entry.event_at ? `<p class="fine"><strong>${escape(eventLabel(entry))}</strong> ${escape(date(entry.event_at))} · 일정은 원문에서 다시 확인하세요</p>` : ""}<p class="fine">다시 볼 날 ${escape(date(entry.review_at))} · ${escape(date(entry.expires_at))}까지 유효 · ${escape(entry.horizon)}</p><details><summary>출처와 반대 의견 (${escape(date(entry.observed_at))} 작성)</summary><ul>${links}</ul>${(entry.counterevidence || []).map((text) => `<p class="fine">반대 의견: ${escape(text)}</p>`).join("")}${(entry.issues || []).map((text) => `<p class="fine">${escape(evidenceIssue(text))}</p>`).join("")}</details></article>`;
    }).join("") : '<p class="fine">적어 둔 투자 아이디어가 없습니다. 원문과 접을 조건을 함께 등록하면 여기에 나옵니다.</p>');
  }

  function render(data) { desk = data; renderMarket(); renderEvidence(); }

  async function load(refresh = false) {
    if (refreshing || reading) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), refresh ? 130000 : 15000);
    reading = !refresh;
    refreshing = refresh;
    $("researchRefresh").disabled = true;
    if (refresh) { refreshError = null; renderMarket(); }
    try {
      const response = await fetch(refresh ? "/api/research/refresh" : "/api/research", { method: refresh ? "POST" : "GET", headers: refresh ? { "X-Requested-With": "quant-dashboard" } : {}, signal: controller.signal });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "시세를 불러오지 못했습니다.");
      if (refresh || errorOrigin === "read") { refreshError = null; errorOrigin = null; }
      refreshing = false;
      render(data);
    } catch (error) {
      errorOrigin = refresh ? "collection" : "read";
      refreshError = error.name === "AbortError" ? "시간이 너무 걸려 멈췄습니다. 지금 보이는 시세의 날짜를 확인해 주세요." : "시세를 불러오지 못했습니다. 지금 보이는 것은 이전에 받은 시세입니다.";
      refreshing = false;
      renderMarket();
    } finally {
      window.clearTimeout(timer);
      reading = false;
      refreshing = false;
      $("researchRefresh").disabled = false;
    }
  }

  function main() {
    $("researchRefresh").addEventListener("click", () => load(true));
    $("researchCohort").addEventListener("change", renderMarket);
    $("researchHorizon").addEventListener("change", renderMarket);
    load();
    window.setInterval(() => { if (document.visibilityState !== "hidden") load(); }, 60000);
  }
  main();
})();
