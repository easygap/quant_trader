# 모의투자에서 실전까지

> 백테스트에서 좋아 보이는 전략을 제대로 검증하고, 모의투자(paper) 기록을 60영업일 쌓아 안전 조건을 통과한 뒤
> 실전(live)으로 넘어가는 과정을 한곳에 모았다.
> 2026-05-29 작성. 설계는 `quant_trader_design.md`, 구조는 `docs/PROJECT_GUIDE.md`에 있다.

---

## 0. 지금 상태부터

- **수익이 나는 후보는 `target_weight_rotation` 계열 하나뿐이다.** 나머지 기본 전략
  (scoring, mean_reversion, trend_following, breakout_volume, relative_strength_rotation)은
  벤치마크(KOSPI)보다 **수익률이 낮았다.** 실전 후보가 아니다.
- target_weight의 성적(+171%/3년, Sharpe 1.41)은 **부풀려져 있다.**
  - **생존자 편향**: canonical 종목군이 과거 시점에도 지금 상장된 종목만 써서, 상장폐지된 종목이 빠졌다.
    (고쳤음. 아래 §3 참고. 다만 시점별 데이터는 pykrx가 있어야 한다.)
  - **다중검정**: 23개 넘는 변형을 돌려 보고 제일 좋은 걸 고르면 Sharpe가 부풀려진다.
    (deflated Sharpe로 보고한다. 아래 §3.)
  - **따로 남겨 둔 검증 구간(OOS holdout)이 없다**: walk-forward가 전체 구간으로 맞춘 값을 각 구간에 다시 적용해서
    결국 모든 구간이 이미 본 구간이다. (할 일: §6.)
- 그래서 **"안정적인 고수익"은 아직 확인되지 않았다.** 아래 순서대로 정말 시장보다 나은지부터 본다.

---

## 1. 시작하기 전에 (매번)

```bash
# 항상 프로젝트 venv로 실행 (그냥 python에는 라이브러리가 없다)
.venv\Scripts\python.exe -m pytest tests/ -q          # 전부 통과하는지
.venv\Scripts\python.exe tools/paper_runtime_status.py --health   # 전체 상태 한눈에(아침 점검)
.venv\Scripts\python.exe tools/evaluate_and_promote.py --check-only   # 운영 파일이 최신인지
```
- `--health`는 모든 전략 상태와 `current_blockers`를 모아 결과 하나(OK/ATTENTION/BLOCKED)와
  종료코드(0/1/2)로 알려 준다. 스크립트에서는 종료코드로 나누거나 `--json`으로 읽으면 된다.
- `--check-only`가 FAIL(오래됨)이면 §3의 `--canonical`을 다시 돌린다.
- 테스트는 임시 DB를 써서 **운영 `data/quant_trader.db`를 건드리지 않는다**
  (예전에 DB를 자꾸 복구해야 했던 원인이 이거였다. `tests/conftest.py`로 막았다).

## 2. 백테스트로 후보 찾기

```bash
.venv\Scripts\python.exe main.py --mode backtest --strategy scoring --symbols 005930 --start 2023-01-01 --end 2025-12-31
.venv\Scripts\python.exe main.py --mode validate --strategy <name>     # 3~5년, 벤치마크와 비교
```

## 3. 제대로 평가하기 (생존자 편향·다중검정 보정)

```bash
.venv\Scripts\python.exe tools/evaluate_and_promote.py --canonical
```
- 결과 파일 `reports/promotion/`의 `universe_selection.survivorship_controlled`를 **꼭 확인한다.**
  - `true` → pykrx로 그 시점의 종목군을 써서 만든 믿을 만한 수치.
  - `false` → 지금 상장 목록으로 대신한 수치(생존자 편향). **이 수치로 실전을 결정하면 안 된다.**
- ⚠️ **이 저장소(개발용 PC)에서는 pykrx의 과거 상장 목록이 비어 있어서 항상 `false`가 나온다.**
  믿을 만한 수치를 얻으려면 **pykrx로 KRX 과거 조회가 되는 환경**이나 상장폐지 종목까지 들어 있는 데이터로
  `--canonical`을 돌려야 한다.
- 다중검정은 스윕 결과의 `multiple_testing.best_by_sharpe_deflated.dsr`(≥0.95 권장)와
  `validation_warnings`에서 본다. `deflated_sharpe_fail`이면 과최적화를 의심한다.

## 4. 모의투자 60영업일 쌓기

```bash
# 한 번만 실행 (확인용)
.venv\Scripts\python.exe main.py --mode paper --strategy <name>

# 계속 켜 두기(권장): 배포 환경에서 systemd로
#   deploy/quant_trader.service : ExecStart=... main.py --mode schedule  (Restart=always)
#   기본은 신호만 낸다. 모의 매수까지 하려면 QUANT_AUTO_ENTRY=true.
```
- 매 영업일 장 마감 뒤 기록이 `reports/paper_evidence/daily_evidence_<strategy>.jsonl`에 한 줄씩 쌓이고,
  다음 날 장 시작 전에 지수 값이 임시(provisional)에서 확정(final)으로 바뀐다.
- 진행 확인은 `tools/paper_runtime_status.py`, `tools/paper_pilot_control.py --status`로 한다.
  target-weight는 `tools/target_weight_rotation_pilot.py --daily-ops-summary`를 쓴다.
- **DB가 지워지면 안 된다.** 운영 DB(`data/quant_trader.db`)는 git에 올라가지 않고 그 PC에만 있다. 60일
  기록이 이어지려면 **DB가 남아 있는 서버 한 대에서 계속 돌려야 한다**(체크아웃·리셋·테스트로 DB가 비면
  기록이 끊긴다. 테스트 때문에 지워지는 건 §1에서 막았다).

## 4-B. 대형주 분산 보유 계좌

`docs/PROFITABILITY_FINDINGS.md`의 결론대로, 대형주에서 종목을 골라 시장을 이기는 건 확인되지 않았고 **나눠서 들고 가며
시장 수익(베타)을 얻는 게 현실적이다.** 실제 운용은 바스켓 리밸런싱으로 한다.
아래 구성은 2026-05에 쓴 그대로다. 지금 종목 수와 비중은 [투자 원칙서](INVESTMENT_POLICY.md) 2장에 있다.

```bash
# 0) 배포 전 점검: 계획·예상 비용·회전율·켜는 방법 요약 (먼저 실행)
.venv\Scripts\python.exe main.py --mode deploy_check --basket kr_diversified_hold
#    과거 날짜로 점검: --as-of 2025-12-30 / 스크립트용: --json

# 1) 계획만 보기 (주문 없음): 목표 비중과 실제 비중 차이, 매수/매도 계획
.venv\Scripts\python.exe main.py --mode rebalance --basket kr_diversified_hold --dry-run

# 2) 모의투자 실행 (config trading.mode=paper 일 때): 허용 범위를 벗어난 만큼만 매매
.venv\Scripts\python.exe main.py --mode rebalance --basket kr_diversified_hold
```
- `config/baskets.yaml`의 `kr_diversified_hold`는 업종을 나눈 10종목 균등(각 10%), 허용 범위 8%p,
  회전 상한 15%로 **매매를 적게 하는 보유형**에 맞췄다(리밸런싱도 비용이라 회전을 줄인다). 기본은
  `enabled: false`이고, 모의투자로 충분히 확인한 뒤 운영자가 `enabled: true`로 켠다.
- 빈 계좌에서 목표 비중까지 산 다음에는 8%p 넘게 벗어났을 때만 일부를 맞춘다.
  회전 상한 때문에 한 번에 다 못 채울 수 있고, 남은 건 다음 리밸런싱에서 채운다(비용을 줄이려고 일부러 이렇게 했다).
- 실전 바스켓 리밸런싱은 §5의 조건(바스켓별 canonical live gate + 계정/태그 일치 + KIS↔DB 동기화)을
  모두 통과해야 실제 주문이 나간다. 그 전 단계까지는 모의투자로 안전하게 확인할 수 있다.

**모의투자 매수가 막히는 이유(2026-06-01에 확인):**
바스켓은 `config/baskets.yaml`에 적은 포트폴리오라서 `strategies/__init__.py`의 STRATEGY_STATUS 목록
(신호 전략 목록)과는 별개다. 그래서:
- `--dry-run`은 계정이나 전략 등록과 상관없이 항상 된다(계획 확인용).
- **모의투자에서 새로 사는 주문**은 `OrderExecutor`의 진입 검사를 통과해야 한다. 이 검사는
  `account_key`로 전략을 찾아 준비 상태를 본다. 바스켓으로 모의투자 기록까지 쌓으려면
  두 방법 중 하나를 쓴다.
  - (A) 바스켓을 신호 전략처럼 다루지 않는다. 보유형은 60일 기록으로 승격하는 게 목적이 아니므로
    모의투자에서는 `--dry-run`과 계획·비용 점검으로 확인하고, 실거래는 §5의 **바스켓 전용
    live gate**(`basket_rebalance:<name>`)로 바로 넘어간다. 원래 이렇게 쓰려고 만들었다.
  - (B) 그래도 모의투자 기록을 쌓고 싶으면 바스켓에 해당하는 전략 이름을 STRATEGY_STATUS에 paper
    허용으로 등록하고, `tools/paper_bootstrap.py --mode shadow`로 첫 기록을 만든 뒤
    `tools/paper_preflight.py`로 사전 점검을 통과시킨다.
- **보유형 바스켓은 보통 (A)로 간다.** 모의투자는 dry-run으로 확인하고 실거래는 바스켓 live gate를 쓴다.
  사전 점검이 바스켓 매수를 막는 건 버그가 아니다. 등록 안 된 전략의 모의 주문을 막는 안전장치다.

## 5. 실전 전환 (4중 안전 조건)

`current_blockers.go_live=true` + canonical live gate 통과 + 전략 목록에서 live 허용
+ `ENABLE_LIVE_TRADING=true` + `--confirm-live`가 **모두** 맞아야 한다.
```bash
.venv\Scripts\python.exe main.py --mode live --strategy <name> --confirm-live
```
그 전에 갖춰야 할 것: 실제 체결 기록이 있는 60영업일 모의투자, 플러스인 모의투자 Sharpe와 벤치마크보다 높은 수익률,
MDD/PF/turnover 기준 통과, **생존자 편향을 없앤 백테스트에서도 시장보다 나은 성적**.

## 6. 더 검증할 것 (과거 조회가 되는 환경에서)

1. **시점별 종목군으로 다시 검증**(#5): pykrx가 되는 환경에서 `--canonical` → `survivorship_controlled=true`로
   target_weight가 정말 시장보다 나은지 잰다. 지금 성적에서 얼마나 남는지 본다.
2. **따로 남겨 둔 검증 구간**(#6): 만들어서 연결해 뒀다. sweep을 돌릴 때 `--oos-holdout-split YYYY-MM-DD`를
   주면 그 전(train) 구간으로만 변형을 고르고, 손대지 않은 뒤(test) 구간의 성적과 얼마나 나빠졌는지를
   결과 파일의 `oos_holdout`에 적는다. 예:
   ```bash
   .venv\Scripts\python.exe tools/research_candidate_sweep.py \
     --candidate-family target_weight_drawdown_guard --top-n 200 --oos-holdout-split 2025-01-01
   ```
   `oos_holdout.holdout_passes=false`이거나 `sharpe_degradation`이 크면 고르는 과정에서 과최적화된 것이다.
   생존자 편향을 없앤 환경에서 실제로 돌려 얼마나 나빠지는지 확인하는 일이 남았다.
3. **deflated Sharpe를 조건에 넣기**: 지금은 보고만 하는 DSR·생존자 편향 경고를 승격 조건에 넣을지 검토한다.
